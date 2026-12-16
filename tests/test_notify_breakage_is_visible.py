"""轉真人通知壞掉時，後台第一眼就要看得到。

2026-09-01 入口查證實測：`HANDOFF_NOTIFY_TO` 是空的、uttec 的 notify_email 也是空的，
所以顧客按下轉真人之後，工單進了資料庫但**沒有任何人收到通知**。
累積結果：44 張未結案、0 張曾被指派。

程式其實有處理——`app/notify.py:75` 會寫一行 warning log 然後回 False。
問題是沒有人在看 log，而後台只在總覽頁最下面一行小字寫「收件人：未設定」。
靜默失敗最貴的地方就在這裡：東西壞了好幾天，沒人知道。
"""
from __future__ import annotations

import ast
import asyncio
import pathlib
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # db_isolated_schema

import db_isolated_schema
from app import notify
from app.store import Store

ADMIN_SOURCE = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")
NOTIFY_SOURCE = (ROOT / "app" / "notify.py").read_text(encoding="utf-8")

TENANT = SimpleNamespace(id=31, slug="uttec", name="UT 尋易", settings={})


def _smtp_configured():
    """讓通知走到真正的寄送那一步——沒設定的話會提早 return False，什麼都沒驗到。"""
    return patch.multiple(notify.settings, smtp_host="smtp.example.com",
                          smtp_user="bot@example.com", smtp_from="bot@example.com",
                          handoff_notify_to="fallback@example.com")


def _smtp_that_explodes():
    def _boom(msg):
        raise RuntimeError("SMTP down")
    return patch.object(notify, "_send_sync", _boom)


def _alert_block() -> str:
    """總覽頁裡以 `notify_broken` 為條件的那一段警示，用 AST 框出來。

    舊寫法是 `ADMIN_SOURCE[ADMIN_SOURCE.index("notify_broken"):][:1200]`——
    一個用字元數框出來的視窗。文案或旁邊的 SQL 一長，視窗就會滑到別的區塊去，
    而滑掉之後它是綠是紅都不代表任何事。改成讓 AST 告訴我們區塊到哪裡結束。
    """
    blocks = [n for n in ast.walk(ast.parse(ADMIN_SOURCE))
              if isinstance(n, ast.If) and isinstance(n.test, ast.Name)
              and n.test.id == "notify_broken"]
    assert len(blocks) == 1, f"以 notify_broken 為條件的區塊有 {len(blocks)} 個，掃描沒掃準"
    return ast.unparse(blocks[0])


class NotifyAlertTests(unittest.TestCase):
    """總覽頁的警示只能守在原始碼層——它長在 `/admin` 路由中段，
    要真的渲染得先有資料庫、登入 cookie 與一整頁 KPI 假資料。

    但 2026-09-07 普查發現舊寫法連「守在原始碼層」都沒做到：
    `assertIn("notify_broken", ADMIN_SOURCE)` 的 needle 在真程式碼命中 2 次
    （指派一次、判斷一次），把整個 `if notify_broken:` 區塊——也就是警示本體——
    刪光，它照樣是綠的。其餘四條則靠字元數切片框範圍，框歪了不會有人知道。

    現在改成：用 AST 框出警示區塊，四條文案斷言都在**區塊內**比對
    （區塊被刪 → 四條一起紅），觸發條件則直接讀 AST 節點、不比對文字。
    """

    def test_the_overview_warns_when_notifications_cannot_be_sent(self):
        self.assertIn("轉真人通知目前送不出去", _alert_block())

    def test_the_warning_names_the_consequence_not_just_the_setting(self):
        # 「收件人未設定」對讀的人沒有意義；要講「顧客按了會怎樣」。
        self.assertIn("不會有任何人收到通知", _alert_block())

    def test_the_warning_shows_how_many_tickets_are_already_waiting(self):
        # 數字才會讓人真的去修——「已有 44 張待處理」比「請設定」有力。
        self.assertIn("張待處理工單", _alert_block())

    def test_the_warning_says_where_to_fix_it(self):
        block = _alert_block()
        self.assertIn("HANDOFF_NOTIFY_TO", block)
        self.assertIn("品牌管理", block)

    def test_the_alert_only_appears_when_something_is_actually_broken(self):
        """常態掛著的警示會被忽略，那就等於沒有警示。

        直接讀 `notify_broken = ...` 的條件式節點：`or` 改成 `and`、
        少掉任何一個 `not`、或少掉其中一項設定，這裡都會紅。
        舊寫法是把整份原始碼從 `"notify_broken ="` 切到行尾再比對兩段字，
        條件式一換行或改成呼叫函式，那條切片就悄悄失去意義了。
        """
        assigns = [n for n in ast.walk(ast.parse(ADMIN_SOURCE))
                   if isinstance(n, ast.Assign) and len(n.targets) == 1
                   and getattr(n.targets[0], "id", "") == "notify_broken"]
        self.assertEqual(len(assigns), 1, "notify_broken 的指派不只一處，這個掃描沒掃準")
        cond = assigns[0].value
        self.assertIsInstance(cond, ast.BoolOp)
        self.assertIsInstance(cond.op, ast.Or, "少任何一項就算壞掉，這裡必須是 or")
        missing = set()
        for operand in cond.values:
            self.assertIsInstance(operand, ast.UnaryOp)
            self.assertIsInstance(operand.op, ast.Not)
            missing.add(ast.unparse(operand.operand))
        self.assertEqual(missing, {"settings.handoff_notify_to", "settings.smtp_host"})


class NotifyFailsSoftlyTests(unittest.IsolatedAsyncioTestCase):
    """寄信炸掉不能連累轉真人——真的呼叫 notify_handoff，不是查原始碼有沒有那句話。

    為什麼改寫（2026-09-06 缺口查證）：舊斷言是
    `assertIn("失敗只記 log，絕不往上拋", NOTIFY_SOURCE)`。查證結果是那句話
    **只存在於 `notify_handoff` 的 docstring**，程式碼裡一次都沒有出現。
    也就是說 `except Exception` 整段拿掉、改成往上拋，舊測試照樣是綠的——
    它的測試名字承諾的是行為，斷言查的卻是散文。
    當時全 repo 也沒有任何一條測試呼叫過 `notify_handoff`。

    掉了會怎樣：後台「寄一封測試信」那條路是 `ok = await notify_handoff(...)`
    直接接住回傳值的（app/admin.py），SMTP 一有閃失就是一個 500，
    而不是頁面上那顆「寄送失敗，請看服務 log」的黃燈。
    """

    async def test_smtp_blowing_up_returns_false_instead_of_raising(self):
        with _smtp_configured(), _smtp_that_explodes():
            ok = await notify.notify_handoff(
                TENANT, "user_request", "想確認尺寸", "顧客：想確認尺寸\n")
        self.assertFalse(
            ok, "寄信失敗要回 False；往上拋會讓呼叫端整條炸掉")

    async def test_a_successful_send_still_reports_true(self):
        # 只驗「不炸」會被一個永遠回 False 的實作騙過去；成功面也要有人守。
        sent = []
        with _smtp_configured(), patch.object(notify, "_send_sync", sent.append):
            ok = await notify.notify_handoff(
                TENANT, "user_request", "想確認尺寸", "顧客：想確認尺寸\n")
        self.assertTrue(ok)
        self.assertEqual(len(sent), 1)


class HandoffSurvivesMailFailureDbTests(db_isolated_schema.IsolatedSchemaTestCase):
    """SMTP 全程炸掉時，工單仍然要留在資料庫裡——顧客的訴求不能跟著信一起消失。

    誠實說明證明力：`store._notify_safely` 自己還有一層 try/except，
    所以就算 `notify_handoff` 改成往上拋，這條測試也不會紅。
    它守的是另一件事：建單與寄信的先後與隔離——
    工單在放掉連線、丟出寄信背景任務之前就已經 commit，
    寄信整條路徑爆炸不會回頭吃掉那一列。真正會被「拿掉 except Exception」殺掉的，
    是上面 NotifyFailsSoftlyTests 那條。
    """

    WHAT = "轉真人通知寄送失敗時工單仍然入庫，"
    PREFIX = "qf_notifysoft"
    POOL_MAX_SIZE = 4

    async def asyncSetUp(self):
        await super().asyncSetUp()
        async with self.pool.acquire() as conn:
            service = await conn.fetchval("SELECT id FROM services ORDER BY id LIMIT 1")
            self.tenant_id = await conn.fetchval(
                "INSERT INTO tenants(service_id,slug,name,allowed_origins)"
                " VALUES($1,'mailfail','Mail Fail','{}') RETURNING id", service)
            self.conversation_id = await conn.fetchval(
                "INSERT INTO conversations(tenant_id,channel,external_user_id,preferred_lang)"
                " VALUES($1,'line','U-mailfail','zh-TW') RETURNING id", self.tenant_id)

    async def _drain_background(self):
        # create_handoff 用 create_task 丟通知，而通知走 asyncio.to_thread；
        # 光靠 sleep(0) 收不乾淨，要真的等那些任務結束才能斷言「沒有東西炸出來」。
        pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        if pending:
            await asyncio.wait(pending, timeout=10)

    async def test_the_ticket_is_in_the_database_even_when_the_mail_explodes(self):
        with _smtp_configured(), _smtp_that_explodes():
            await Store(self.pool).create_handoff(
                self.conversation_id, "user_request", "zh-TW")
            await self._drain_background()
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT reason, resolved_at FROM handoffs WHERE conversation_id=$1",
                self.conversation_id)
            status = await conn.fetchval(
                "SELECT status FROM conversations WHERE id=$1", self.conversation_id)
        self.assertEqual(len(rows), 1, "信寄不出去，工單還是得留著——不然顧客等於白按")
        self.assertEqual(rows[0]["reason"], "user_request")
        self.assertIsNone(rows[0]["resolved_at"])
        self.assertEqual(status, "handoff")


class EmbedCopyTests(unittest.TestCase):
    def test_the_embed_note_no_longer_claims_origins_are_required(self):
        """原文說不填「允許嵌入的網域」瀏覽器就會擋下聊天請求。

        2026-09-01 查證：embed.js 注入的是 iframe，視窗內的請求走同源、不經 CORS，
        而且全專案沒有設定 X-Frame-Options 或 frame-ancestors。
        留空不會讓聊天視窗失效——這句誤導文案可能讓人以為還沒設定好而延後上線。
        """
        self.assertNotIn("否則瀏覽器會擋下聊天請求", ADMIN_SOURCE)
        self.assertIn("不影響嵌入能不能用", ADMIN_SOURCE)


class ReplyToRegressionTests(unittest.TestCase):
    """Reply-To 曾經讓整條通知線靜默死亡六天，不能再回來。

    2026-09-01 標頭階梯實測（內文固定 "Hello."，一次只加一個標頭）：
        From/To/Subject               → 過
        ＋Date＋Message-ID            → 過
        ＋Reply-To                    → 550 classified as SPAM
        Date＋Message-ID＋User-Agent  → 過
    團隊 從 Gmail 收信端獨立確認：收到第 1、2、5 封，第 3、4 封沒收到。

    原因：Reply-To 被設成收件人自己的地址，等於「寄給你、又要你回覆給你自己」，
    這是釣魚信的典型特徵。主機的 ImunifyEmail 就是抓這個。
    """

    def test_the_notification_mail_carries_no_reply_to_header(self):
        from app.notify import _build_message

        msg = _build_message("ops@example.com", "測試品牌", "user_request",
                             "想確認尺寸", "顧客：想確認尺寸\n")
        self.assertIsNone(
            msg["Reply-To"],
            "Reply-To 會讓主機把通知信判成垃圾信（550 SPAM），整條轉真人通知會靜默失效",
        )

    def test_the_headers_that_were_proven_safe_are_still_there(self):
        # 這三個實測過是安全的，別為了「再保險一點」把它們也砍掉。
        from app.notify import _build_message

        msg = _build_message("ops@example.com", "測試品牌", "user_request",
                             "想確認尺寸", "顧客：想確認尺寸\n")
        self.assertIsNotNone(msg["Date"])
        self.assertIsNotNone(msg["Message-ID"])
        self.assertIsNotNone(msg["Auto-Submitted"])

    def test_the_reason_is_written_down_where_the_next_person_will_look(self):
        # 沒有理由的話，下一個人會覺得「加個 Reply-To 比較貼心」而重蹈覆轍。
        self.assertIn("Reply-To", NOTIFY_SOURCE)
        self.assertIn("釣魚信", NOTIFY_SOURCE)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
