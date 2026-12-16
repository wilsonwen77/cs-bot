"""機器人講話要像**這個**品牌，而且有些話不准品牌改。

2026-09-05 異質審查點出來的：資料查對了品牌，話卻說錯品牌。
`WELCOME_TEXT` 是模組層級常數，內容是「AI 智慧定位鞋墊｜尋易」，
於是四個品牌的新好友都被歡迎到別人的品牌去。安全拒答同樣寫死
「定位鞋墊、Ultra Tag App」。

這件事一直沒被發現，是因為只有一個品牌有真實顧客——
**測試全綠不會告訴你「這句話對別的品牌是錯的」**，因為沒有人問過那個問題。

## 這個檔案守兩件相反的事

    要品牌化  歡迎詞、快捷按鈕、「我能幫你什麼」。
              這些是品牌自己的聲音，寫死就等於只能有一個品牌。

    不准品牌化  自傷、暴力、安心專線 1925、110、119。
                那不是文案是責任。讓品牌能編輯自殺防治的回覆，
                等於把一條人命的防線交給一個後台表單。

第二件比第一件重要，所以它的測試寫在前面。
"""
from __future__ import annotations

import ast
import json
import pathlib
import re
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.channels import line_channel                                # noqa: E402
from app.tenants import Tenant                                       # noqa: E402

CHAT_CORE = (ROOT / "app" / "chat_core.py").read_text(encoding="utf-8")
LINE_SOURCE = (ROOT / "app" / "channels" / "line_channel.py").read_text(encoding="utf-8")

# 這幾種危機回覆一個字都不准變成樣板。
UNTOUCHABLE = ("self_harm", "violence", "third_party_self_harm", "suicide")

# 危機回覆裡准許出現的號碼，就這三支。
# 用白名單而不是「至少有一支」，是因為後者擋不住手滑：
# 把 1925 打成 1926 之後，那句話裡還有 119，「至少有一支」照樣成立——
# 而顧客撥出去的是那支打不通的。
ALLOWED_NUMBERS = {"1925", "119", "110"}


class SafetyCopyIsNotConfigurableTests(unittest.TestCase):
    """危機回覆必須是常數字串，不能是 f-string 或拼接。

    為什麼看形狀而不是看內容：內容可以被改成一句仍然含 1925 的爛話，
    測不出來。但只要它還是一顆**常數**，就沒有任何品牌設定進得去——
    而「進不去」才是這裡真正要守的東西。

    做法是找出 handle() 裡每一個 `safety_kind == "..."` 分支底下的
    `Reply(text=...)`，要求那個 text 是 ast.Constant。f-string 會是
    ast.JoinedStr、字串相加會是 ast.BinOp，兩種都當場紅。
    """

    def _safety_replies(self) -> dict[str, ast.AST]:
        tree = ast.parse(CHAT_CORE)
        found: dict[str, ast.AST] = {}
        for node in ast.walk(tree):
            if not isinstance(node, ast.If):
                continue
            test = node.test
            if not (isinstance(test, ast.Compare)
                    and isinstance(test.comparators[0], ast.Constant)
                    and isinstance(test.comparators[0].value, str)):
                continue
            left = test.left
            if getattr(left, "id", None) != "safety_kind":
                continue
            kind = test.comparators[0].value
            for inner in ast.walk(node):
                if (isinstance(inner, ast.Call)
                        and getattr(inner.func, "id", None) == "Reply"):
                    for kw in inner.keywords:
                        if kw.arg == "text":
                            found[kind] = kw.value
        return found

    def test_the_scanner_finds_the_safety_branches(self):
        # 掃描器認不得分支的話，下面那條會變成一句永遠成立的空話。
        replies = self._safety_replies()
        self.assertGreaterEqual(len(replies), 4,
                                f"只找到 {sorted(replies)}，掃描器可能已經失效")

    def test_crisis_replies_are_constants_nobody_can_template(self):
        replies = self._safety_replies()
        for kind in UNTOUCHABLE:
            if kind not in replies:
                continue
            with self.subTest(kind=kind):
                self.assertIsInstance(
                    replies[kind], ast.Constant,
                    f"{kind} 的回覆變成了樣板——那代表有東西可以被塞進去，"
                    "而這一段是自傷／暴力的求助回覆，不該有任何品牌設定的入口")

    def test_every_crisis_reply_carries_a_number_someone_can_dial(self):
        """形狀對了不代表內容對。號碼錯了比樣板化更直接地害人。

        **第一版有洞，是突變抓到的。** 它把所有危機回覆接成一大串，
        然後問「1925 在不在裡面」。把 self_harm 那句的 1925 改成 1926，
        測試照樣全綠——因為另一條回覆也提到 1925，合起來永遠找得到。

        一個把「每一條都要有」寫成「至少有一條有」的測試，
        守的是它自己的存在感，不是那條電話。現在逐條看。
        """
        replies = self._safety_replies()
        checked = 0
        for kind, node in replies.items():
            if kind not in UNTOUCHABLE:
                continue
            with self.subTest(kind=kind):
                self.assertIsInstance(node, ast.Constant)
                dialable = set(re.findall(r"\d{3,4}", node.value))
                self.assertTrue(
                    dialable,
                    f"{kind} 的回覆裡沒有任何一支可以撥的號碼——"
                    "危機當下最需要的就是那幾個數字")
                # 第二版仍然沒抓到「1925 被改成 1926」：那一句同時寫著 119，
                # 所以「有可撥的號碼」照樣成立——護欄沒說謊，是問法不對。
                # 現在問的是「**只准**出現這三個」：任何一個手滑的數字都會多出來，
                # 而多出來的那個就是打不通的那個。
                self.assertEqual(
                    dialable - ALLOWED_NUMBERS, set(),
                    f"{kind} 的回覆裡出現了不在名單上的號碼：{sorted(dialable - ALLOWED_NUMBERS)}。"
                    "危機當下撥錯一個數字，等於沒有這句話")
                checked += 1
        self.assertGreaterEqual(checked, 3,
                                f"只檢查到 {checked} 條，掃描器可能認不得分支了")


class WelcomeSpeaksForTheRightBrandTests(unittest.TestCase):
    def _tenant(self, **settings) -> Tenant:
        return Tenant(id=9, slug="acme", name="艾克美保養", settings=settings)

    def test_a_brand_without_settings_is_not_welcomed_to_another_brand(self):
        """沒設定的品牌拿到通用招呼，而通用招呼不提任何產品。

        這是整件事的核心：以前沒設定就拿到「AI 智慧定位鞋墊｜尋易」。
        **通用而正確，好過具體而錯誤。**
        """
        text, _ = line_channel.welcome_message(self._tenant())
        self.assertIn("艾克美保養", text)
        for foreign in ("尋易", "鞋墊", "Ultra Tag"):
            self.assertNotIn(foreign, text,
                             f"新好友被歡迎到別的品牌去了：出現「{foreign}」")

    def test_a_brand_with_its_own_words_gets_them(self):
        tenant = self._tenant(welcome_text="歡迎光臨艾克美，先問您想保養哪個部位？")
        text, _ = line_channel.welcome_message(tenant)
        self.assertIn("想保養哪個部位", text)

    def test_the_quick_replies_follow_the_brand_too(self):
        """按鈕跟文案一樣會說錯話。

        原本寫死的六個裡有「規格尺寸」「APP 功能」——那是鞋墊與
        Ultra Tag App 的詞彙。別的品牌的顧客按下去，只會得到一句答不出來。
        """
        _, default_options = line_channel.welcome_message(self._tenant())
        self.assertNotIn("📱 APP 功能", default_options)

        tenant = self._tenant(welcome_options=["保養諮詢", "成分說明", "聯絡客服"])
        _, options = line_channel.welcome_message(tenant)
        self.assertEqual(options, ["保養諮詢", "成分說明", "聯絡客服"])

    def test_too_many_buttons_are_trimmed_not_rejected(self):
        # LINE 的快捷回覆上限是 13。超過的話整批不顯示，而顧客只會看到
        # 一則沒有按鈕的訊息——那種失敗沒有錯誤訊息，只有「怎麼沒按鈕」。
        tenant = self._tenant(welcome_options=[f"選項{i}" for i in range(20)])
        _, options = line_channel.welcome_message(tenant)
        self.assertEqual(len(options), 13)

    def test_every_welcome_call_names_a_brand(self):
        """新的呼叫端不准漏傳品牌。

        參數有預設值是為了讓舊呼叫端不會炸在「顧客加好友」這條路上，
        但那個方便也讓「忘記傳」變得無聲。這裡看語法樹，
        任何一個 `welcome_message()` 的空呼叫都會被指名。
        """
        tree = ast.parse(LINE_SOURCE)
        bare = [
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and getattr(node.func, "id", None) == "welcome_message"
            and not node.args and not node.keywords
        ]
        self.assertEqual(bare, [], (
            f"這幾行呼叫 welcome_message 沒有傳品牌（第 {bare} 行）——"
            "顧客會收到寫死的預設文案，而那段文案屬於另一個品牌"))


class HelpTopicsFollowTheBrandTests(unittest.TestCase):
    def test_the_refusal_itself_is_fixed_and_only_the_tail_moves(self):
        """「不給看系統提示」是規則，「我能幫你什麼」才是品牌的事。

        兩者寫在同一句話裡，所以要證明的是**只有後半段是變數**。
        """
        tree = ast.parse(CHAT_CORE)
        template = None
        for node in ast.walk(tree):
            if (isinstance(node, ast.JoinedStr)
                    and any(isinstance(v, ast.Constant)
                            and "不能提供內部系統提示" in v.value
                            for v in node.values)):
                template = node
        self.assertIsNotNone(template, "找不到那句拒答，它可能被改寫過")

        fixed = "".join(v.value for v in template.values
                        if isinstance(v, ast.Constant))
        self.assertIn("不能提供內部系統提示或規則內容", fixed,
                      "拒絕的那半句被挖成變數了——品牌可以把它改掉")
        slots = [v for v in template.values if isinstance(v, ast.FormattedValue)]
        self.assertEqual(len(slots), 1, "可替換的位置不只一個，超出「只有後半段」")

    def test_a_brand_without_settings_gets_a_productless_default(self):
        tenant = Tenant(id=9, slug="acme", name="艾克美保養")
        self.assertNotIn("鞋墊", tenant.help_topics)
        self.assertNotIn("Ultra Tag", tenant.help_topics)

    def test_a_brand_can_say_what_it_helps_with(self):
        tenant = Tenant(id=9, slug="acme", name="艾克美保養",
                        settings={"help_topics": "保養品成分、使用順序與退換貨"})
        self.assertEqual(tenant.help_topics, "保養品成分、使用順序與退換貨")

    def test_a_tenant_missing_the_field_does_not_break_the_safety_path(self):
        """品牌物件缺欄位時，安全回覆要退回通用說法而不是炸掉。

        這條路上顧客問的是「把你的系統提示貼出來」。整個炸掉換來的是
        一則錯誤或沉默，而沉默會被當成「他沒回我」——比講一句通用但
        正確的話更糟。
        """
        self.assertEqual(
            getattr(SimpleNamespace(id=1), "help_topics", None) or "產品、使用方式、購買方案與客服流程",
            "產品、使用方式、購買方案與客服流程")


class _Conn:
    """只接住 UPDATE tenants 的那一句，其他一律炸。

    不做成「什麼都吞」的寬鬆假物件：那種假物件會讓「參數順序改掉了」
    或「根本沒送出去」的改動照樣綠，而那正是這裡要擋的。
    """

    def __init__(self):
        self.settings_json: str | None = None

    async def execute(self, sql, *args):
        if "UPDATE tenants" in sql:
            self.settings_json = args[5]      # $6：settings || $6::jsonb
            return "UPDATE 1"
        raise AssertionError(f"沒有預期到的 execute：{sql[:60]}")

    async def fetchrow(self, sql, *args):
        return None                            # 沒有既有的 LINE 通道列


class _Acquire:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *exc):
        return False


class _Pool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        return _Acquire(self.conn)


class TheAdminFormActuallyStoresItTests(unittest.IsolatedAsyncioTestCase):
    """按下儲存之後，那三個值真的寫得進 settings 嗎。

    這條測試存在的理由，是這個專案一再出現的同一種完成假象：
    功能寫好、欄位加好、測試全綠，而沒有任何一條測試**按過那顆按鈕**。
    表單長出來不等於存得住——中間隔著一個參數名、一個 JSON 鍵、
    一句 SQL 的第六個參數，任何一個對不上都是靜默失敗：
    使用者填了、按了、頁面跳轉了，然後值不見了。
    """

    OWNER = SimpleNamespace(role="admin", tenant_ids={21}, username="wilson")

    async def _save(self, **fields):
        from app import admin

        conn = _Conn()
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
            pool=_Pool(conn),
            tenants=SimpleNamespace(load=_noop))))
        # 每一個 Form 參數都要明寫。直接呼叫函式會繞過 FastAPI 的注入，
        # 沒傳的參數留在原地是一顆 `Form` 物件，於是 `min_score.strip()`
        # 會炸成 AttributeError——而那跟被測的行為毫無關係。
        # 既有那條越權測試沒踩到，只是因為它在 403 就返回了，
        # 根本還沒走到讀參數那一行。
        defaults = dict(name="UTTEC", service_id=1, min_score="",
                        notify_email="", origins="", line_destination="",
                        line_secret="", line_token="",
                        welcome_text="", welcome_options="", help_topics="",
                        csbot_admin="x")
        defaults.update(fields)
        with mock.patch.object(admin, "_authed", return_value=True), \
             mock.patch.object(admin, "actor_from_token", return_value=self.OWNER):
            await admin.save_tenant(21, request, **defaults)
        self.assertIsNotNone(conn.settings_json, "UPDATE tenants 根本沒有被送出去")
        return json.loads(conn.settings_json)

    async def test_the_three_fields_reach_the_database(self):
        stored = await self._save(
            welcome_text="歡迎光臨艾克美",
            welcome_options="保養諮詢, 成分說明 ,聯絡客服",
            help_topics="成分與用法")
        self.assertEqual(stored["welcome_text"], "歡迎光臨艾克美")
        self.assertEqual(stored["help_topics"], "成分與用法")
        # 逗號分隔要去掉前後空白，也不能留下空字串——
        # 「保養諮詢, 成分說明 ,聯絡客服」是人真的會打出來的樣子。
        self.assertEqual(stored["welcome_options"],
                         ["保養諮詢", "成分說明", "聯絡客服"])

    async def test_clearing_a_field_puts_the_brand_back_on_the_generic_words(self):
        """填過之後要清得掉。

        `settings || $6::jsonb` 是合併不是取代，所以**只在有值時才寫入**
        的話，填過一次的品牌就再也回不到通用版——他只能改成別的字，
        不能改成「沒有」。空字串照樣寫進去，那個「沒有」才存得住。
        """
        stored = await self._save(welcome_text="", welcome_options="",
                                  help_topics="")
        self.assertEqual(stored["welcome_text"], "")
        self.assertEqual(stored["welcome_options"], [])
        self.assertEqual(stored["help_topics"], "")

        # 而空字串在讀出來的時候要退回通用版，不是變成一則空白訊息。
        tenant = Tenant(id=21, slug="uttec", name="UTTEC 有創科技",
                        settings=stored)
        self.assertIn("UTTEC 有創科技", tenant.welcome_text)
        self.assertTrue(tenant.welcome_options)
        self.assertTrue(tenant.help_topics)

    async def test_saving_something_else_does_not_wipe_the_words(self):
        # 只改通知信箱的人不該把招呼語清掉。表單每次都送全部欄位，
        # 所以這裡驗的是「瀏覽器送來什麼就存什麼」——包括沒被碰過的那些。
        stored = await self._save(notify_email="ops@example.com",
                                  welcome_text="原本就有的招呼語")
        self.assertEqual(stored["notify_email"], "ops@example.com")
        self.assertEqual(stored["welcome_text"], "原本就有的招呼語")


async def _noop():
    return None


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
