"""圖文選單的測試：這裡測的重點不是「換得上去」，是「不會亂換」。

圖文選單有一個這個系統其他功能都沒有的性質：**「設為預設」按下去的那一秒，
這個官方帳號的每一位顧客下一次打開聊天室看到的就是新的畫面。**
不是排程、不是等一下、也沒有還原鍵——LINE 沒有「回到上一個預設」。

所以 deny 面比 allow 面重要得多，而這一份特別盯住四件事：

1. **規格不合的底圖，一趟 API 都不准打。**
   證明方式是「假的呼叫函式的 calls 是空的」，不是相信註解說它擋下來了
   （沿用 tests/test_broadcast_sender.py 的 FakePush 手法）。
   規格檢查若被拿掉，LINE 會回一句英文 400，而使用者手上是一張
   Photoshop 匯出的圖——那句話不會告訴他該改哪裡。

2. **越權按不動別家品牌的「設為預設」。**
   別的後台頁被越權讀到的是資料；這一頁被越權按下去，改變的是另一個品牌
   所有顧客手機上的畫面，而那個品牌的人不會收到任何通知。

3. **多官方帳號的座標不能猜。**
   偷懶的寫法是「拿這個品牌的第一個 LINE 通道」，它在只有一個帳號的品牌上
   永遠是對的——所以會一路綠到某個客戶開了第二個官方帳號那一天。

4. **LINE 呼叫失敗時，資料庫不能留下「以為成功了」的紀錄。**

**這一整份測試永遠不會碰到真的 LINE。**每一個對外呼叫都走注入的 `call`，
預設是一個會把每次呼叫記下來的假物件；真的打出去會動到顧客看得到的畫面。

寫法上刻意避開一個這個專案踩過四次的坑：**不用字串比對原始碼來斷言
「某段程式不存在」。**註解裡解釋「為什麼不這樣做」的那句話會讓比對兩個方向
都判斷錯誤（比對「有出現」→ 被註解騙成紅；比對「沒出現」→ 被註解騙成永遠紅）。
要斷言呼叫或參數值，一律走 `ast.walk(ast.parse(SOURCE))` 看 `ast.Call`。
"""
import ast
import io
import pathlib
import sys
import unittest
import uuid
from datetime import datetime, timezone
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from fastapi import FastAPI                                    # noqa: E402
from fastapi.testclient import TestClient                      # noqa: E402
from PIL import Image                                          # noqa: E402

from db_isolated_schema import IsolatedSchemaTestCase          # noqa: E402
from app import admin_rich_menus as page                       # noqa: E402
from app import member_activity, rich_menus                    # noqa: E402
from app.admin_auth import Actor                               # noqa: E402

DATA_SOURCE = (ROOT / "app" / "rich_menus.py").read_text(encoding="utf-8")
PAGE_SOURCE = (ROOT / "app" / "admin_rich_menus.py").read_text(encoding="utf-8")


# ------------------------------------------------------------------ 假的 LINE

class FakeLine:
    """記下每一次呼叫。「規格不合就一趟 API 都沒打」的證明就靠它的 calls 是空的。

    形狀刻意與 tests/test_broadcast_sender.py 的 FakePush 一致：
    兩個模組的對外呼叫都是注入的，測試手法就不該有兩套。
    """

    def __init__(self, *, rich_menu_id: str = "richmenu-fake", fail=None):
        self.calls: list[tuple[str, str, dict]] = []
        self.rich_menu_id = rich_menu_id
        self.fail = fail            # 例外物件，或 (method 片段 → 例外) 的 dict

    async def __call__(self, method, url, *, token="", payload=None,
                       data=None, content_type=""):
        self.calls.append((method, url, {"token": token, "payload": payload,
                                         "bytes": len(data or b""),
                                         "content_type": content_type}))
        boom = self.fail
        if isinstance(boom, dict):
            boom = next((exc for key, exc in boom.items() if key in url), None)
        if boom is not None:
            raise boom
        if method == "POST" and url.endswith("/richmenu"):
            return {"richMenuId": self.rich_menu_id}
        if url.endswith("/richmenu/list"):
            return {"richmenus": [{"richMenuId": self.rich_menu_id}]}
        return {}

    def urls(self, method: str = "") -> list[str]:
        return [u for m, u, _ in self.calls if not method or m == method]


class LineThenBrokenDb(FakeLine):
    """LINE 那趟成功，然後資料庫在下一刻斷線——半成功狀態的精確模擬。

    這是 Codex 抓到的那個破口：外部副作用已經發生（顧客看到新選單了），
    本地狀態卻沒有提交。原本的測試涵蓋了「LINE 失敗→不翻」與「全成功→翻」，
    唯獨沒有中間這一格。

    用「LINE 呼叫完就把連線池打壞」而不是「數到第 N 次取連線才壞」：
    數次數的寫法會在程式多查一次或少查一次時安靜地失去意義——
    它還是綠的，但壞掉的已經不是我們要模擬的那一刻。
    """

    def __init__(self, pool, **kwargs):
        super().__init__(**kwargs)
        self.pool = pool

    async def __call__(self, *args, **kwargs):
        result = await super().__call__(*args, **kwargs)
        self.pool.break_now()
        return result


class BreakableDb:
    """可以在指定的那一刻斷線的連線池外殼。斷掉之後每一次取連線都失敗。"""

    def __init__(self, pool):
        self.inner = pool
        self.broken = False

    def break_now(self) -> None:
        self.broken = True

    def acquire(self):
        return _DeadConnection() if self.broken else self.inner.acquire()


class _DeadConnection:
    async def __aenter__(self):
        raise ConnectionError("資料庫在這一刻斷線了（測試模擬）")

    async def __aexit__(self, *exc):
        return False


# ------------------------------------------------------------------ 假的圖片

def png_bytes(width: int, height: int) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), (210, 120, 60)).save(buf, "PNG")
    return buf.getvalue()


def jpeg_bytes(width: int, height: int) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), (30, 90, 160)).save(buf, "JPEG")
    return buf.getvalue()


GOOD_PNG = png_bytes(2500, 1686)
GOOD_COMPACT = png_bytes(2500, 843)


def a_button(action: str = "order", label: str = "查訂單") -> dict:
    return {"label": label, "action": action}


THREE_BUTTONS = [a_button("order", "查訂單"), a_button("coupon", "優惠"),
                 a_button("agent", "找客服")]


# ============================================================ 一、底圖規格
class ImageSpecTests(unittest.TestCase):
    """規格檢查是這一刀最會被實際用到的一段：每一次上傳都會經過它。

    LINE 對底圖的要求很硬，而它拒絕時回的是一句英文 400。
    這一組確認我們在送出去之前就把話講完、而且講的是人話。
    """

    def test_a_png_and_a_jpeg_are_both_read_without_decoding_them(self):
        """兩種格式的尺寸都要讀得出來。

        讀的是檔頭，不是把圖解開——把一張來路不明的圖交給解碼器展開，
        是一個用 1 MB 換掉幾 GB 記憶體的已知攻擊。
        """
        self.assertEqual(rich_menus.inspect_image(GOOD_PNG).fmt, "png")
        self.assertEqual((rich_menus.inspect_image(GOOD_PNG).width,
                          rich_menus.inspect_image(GOOD_PNG).height), (2500, 1686))
        facts = rich_menus.inspect_image(jpeg_bytes(2500, 843))
        self.assertEqual((facts.fmt, facts.width, facts.height), ("jpeg", 2500, 843))

    def test_a_gif_is_refused_even_if_someone_renames_it_to_png(self):
        """判斷看的是檔案內容。副檔名與瀏覽器送來的 Content-Type 都是
        使用者那端說了算的字串。"""
        buf = io.BytesIO()
        Image.new("RGB", (2500, 1686), (0, 0, 0)).save(buf, "GIF")
        with self.assertRaises(rich_menus.RichMenuError) as caught:
            rich_menus.check_image(buf.getvalue(), "full")
        self.assertIn("JPEG", str(caught.exception))

    def test_the_wrong_size_is_refused_and_the_message_says_the_numbers(self):
        """錯誤訊息要能讓人直接去改圖，而不是再回來問一次。"""
        with self.assertRaises(rich_menus.RichMenuError) as caught:
            rich_menus.check_image(png_bytes(2500, 1440), "full")
        message = str(caught.exception)
        self.assertIn("2500×1440", message)
        self.assertIn("2500×1686", message)
        self.assertIn("246", message, "沒有算出差多少像素，等於要人自己減一次")

    def test_a_file_over_the_limit_is_refused(self):
        """尺寸對、格式對，只有檔案太大。

        故意在一張合格的 PNG 後面補一堆位元組，而不是真的產生一張 1 MB 的圖：
        這一條測的是「位元組數」這條規則本身，而檔頭仍然是合法的，
        所以它同時證明了大小檢查不是靠尺寸或格式順便擋掉的。
        """
        padded = GOOD_PNG + b"\0" * rich_menus.IMAGE_MAX_BYTES
        with self.assertRaises(rich_menus.RichMenuError) as caught:
            rich_menus.check_image(padded, "full")
        self.assertIn("太大", str(caught.exception))

    def test_all_the_problems_are_reported_at_once(self):
        """尺寸不對又太大時，兩句話一起說。

        一次講一個問題的話，使用者改完尺寸再傳一次，才發現檔案還太大——
        那是兩趟本來可以省下來的來回。
        """
        padded = png_bytes(1200, 810) + b"\0" * rich_menus.IMAGE_MAX_BYTES
        with self.assertRaises(rich_menus.RichMenuError) as caught:
            rich_menus.check_image(padded, "full")
        message = str(caught.exception)
        self.assertIn("尺寸", message)
        self.assertIn("太大", message)

    def test_a_compact_menu_wants_the_compact_size(self):
        """版型與圖是綁在一起的：大版的圖放進小版，按鈕座標會全部落在圖外。"""
        rich_menus.check_image(GOOD_COMPACT, "compact")      # 不該拋
        with self.assertRaises(rich_menus.RichMenuError):
            rich_menus.check_image(GOOD_PNG, "compact")

    def test_an_empty_or_truncated_file_says_so_instead_of_crashing(self):
        with self.assertRaises(rich_menus.RichMenuError):
            rich_menus.check_image(b"", "full")
        with self.assertRaises(rich_menus.RichMenuError):
            rich_menus.check_image(rich_menus.PNG_MAGIC + b"\x00\x01", "full")


# ============================================================ 二、按鈕形狀
class ButtonTests(unittest.TestCase):
    """按鈕一律 postback，而且事後查得出他按的是哪一顆。"""

    def test_every_button_is_a_postback_never_a_message(self):
        """message 型別會在顧客自己的對話裡憑空多出一句他沒說過的話。

        這裡看的是**產出的資料**而不是原始碼裡有沒有出現 'message' 這個字——
        檔頭正好有一整段在解釋「為什麼不用 message」，字串比對會被那段話騙。
        """
        for size_key in rich_menus.SIZES:
            areas = rich_menus.build_areas(size_key, "autumn", THREE_BUTTONS)
            for area in areas:
                self.assertEqual(area["action"]["type"], "postback")
                self.assertNotIn("displayText", area["action"],
                                 "displayText 一樣會在顧客的對話裡多出一句話")

    def test_the_postback_data_says_which_button_on_which_menu(self):
        areas = rich_menus.build_areas("full", "autumn-main", THREE_BUTTONS)
        data = [a["action"]["data"] for a in areas]
        self.assertEqual(data[1], "action=coupon&menu=autumn-main&i=1")

    def test_our_own_recorder_can_read_every_button_back(self):
        """按鈕產出的 data 一定要能被顧客按下去那一刻真的會跑的那一支讀回來。

        記不下來的按鈕與不存在的按鈕價值相同——差別只在前者會讓人以為自己有資料。
        """
        areas = rich_menus.build_areas("full", "autumn", THREE_BUTTONS)
        for expected, area in zip(("order", "coupon", "agent"), areas):
            source, payload = member_activity.parse_postback(area["action"]["data"])
            self.assertEqual(source, member_activity.MENU_PREFIX + expected)
            self.assertEqual(payload["params"]["menu"], "autumn")

    def test_a_dotted_action_with_nothing_after_the_dot_is_refused(self):
        """`form.` 這種寫法存得進去、按得下去，但按了永遠不會有反應。

        `ACTION_PATTERN` 只管字元集，所以它讓 `form.` 通過（實測 match 為 True）。
        但點號簡寫的意思是 `form.<表單代號>`——後面空著時，通道層拆出來的代號
        是空字串，那顆按鈕不會啟動任何流程。品牌管理人少打一個字就做得出這種
        按鈕，而後台不會有任何異狀。

        **斷言的是「建不出來」，不是「按了沒反應」**——後者是把失敗推給顧客，
        而且那時候按鈕已經在他的選單上了。
        """
        for bad in ("form.", "lottery.", "a..b"):
            with self.assertRaises(rich_menus.RichMenuError) as caught:
                rich_menus.build_areas("full", "autumn", [
                    {"label": "報名", "action": bad},
                    {"label": "查訂單", "action": "order"},
                    {"label": "找真人", "action": "agent"},
                ])
            self.assertIn("點號後面空著", str(caught.exception),
                          f"{bad!r} 被擋下來了，但訊息沒說清楚問題在哪")

    def test_a_dotted_action_that_names_something_still_works(self):
        """放行面：點號簡寫本身是合法的，擋的只有「後面空著」。

        沒有這一條，把整個點號寫法一起擋掉也會綠——那會擋死表單入口的
        `form.<表單代號>`，而那正是顧客開始填表單的唯一途徑。
        """
        areas = rich_menus.build_areas("full", "autumn", [
            {"label": "報名", "action": "form.sep-signup"},
            {"label": "抽獎", "action": "lottery.autumn"},
            {"label": "找真人", "action": "agent"},
        ])
        self.assertEqual("action=form.sep-signup&menu=autumn&i=0",
                         areas[0]["action"]["data"])
        source, _payload = member_activity.parse_postback(areas[1]["action"]["data"])
        self.assertEqual(member_activity.MENU_PREFIX + "lottery.autumn", source,
                         "抽獎簡寫記下來的來源不對，貼標規則頁就選不到它")

    def test_a_button_whose_action_cannot_be_read_back_is_refused(self):
        """代號裡放空白或中文標點時，記下來的會是別的東西。"""
        for bad in ("", "查 訂單", "ORDER!!"):
            with self.assertRaises(rich_menus.RichMenuError):
                rich_menus.build_areas("full", "autumn", [a_button(bad)])

    def test_the_grid_covers_every_pixel_with_no_gaps_or_overlaps(self):
        """縫隙在手機上真的按得到，而按在縫裡什麼都不會發生——
        那是最讓人以為「壞掉了」的一種手感。重疊則是 LINE 收下不報錯、
        顧客按到的是先定義的那一格，而畫面上看起來完全正常。"""
        size = rich_menus.SIZES["full"]
        buttons = [a_button(f"b{i}", f"按鈕{i}") for i in range(6)]
        areas = rich_menus.build_areas("full", "m", buttons)
        covered = 0
        seen = []
        for area in areas:
            b = area["bounds"]
            covered += b["width"] * b["height"]
            box = (b["x"], b["y"], b["x"] + b["width"], b["y"] + b["height"])
            for other in seen:
                overlap = (min(box[2], other[2]) - max(box[0], other[0]) > 0
                           and min(box[3], other[3]) - max(box[1], other[1]) > 0)
                self.assertFalse(overlap, f"兩格重疊：{box} 與 {other}")
            seen.append(box)
        self.assertEqual(covered, size.width * size.height,
                         "格子加起來不等於整張圖，中間有縫")

    def test_an_unsupported_button_count_is_refused_with_the_valid_ones(self):
        with self.assertRaises(rich_menus.RichMenuError) as caught:
            rich_menus.build_areas("full", "m", [a_button(f"b{i}") for i in range(5)])
        self.assertIn("6", str(caught.exception))

    def test_the_menu_body_starts_collapsed(self):
        """展開的選單會擋掉約一半的對話畫面。第一次進來的顧客該看到的是
        「有人在跟我說話」，不是一整片按鈕。"""
        body = rich_menus.menu_body("秋季", "開啟選單", "full",
                                    rich_menus.build_areas("full", "m", THREE_BUTTONS))
        self.assertFalse(body["selected"])
        self.assertEqual(body["size"], {"width": 2500, "height": 1686})


# ============================================================ 三、原始碼護欄
class SourceGuardTests(unittest.TestCase):
    """用 AST 看真正的呼叫，不用字串比對。

    這個專案今天已經被字串比對坑了四次：註解裡解釋「為什麼不這樣做」的
    那句話，會讓比對在兩個方向上都判斷錯誤。
    """

    def _called_names(self, source: str, inside: str = "") -> set[str]:
        tree = ast.parse(source)
        if inside:
            tree = next(node for node in ast.walk(tree)
                        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                        and node.name == inside)
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name):
                    names.add(node.func.id)
                elif isinstance(node.func, ast.Attribute):
                    names.add(node.func.attr)
        return names

    def test_uploading_an_image_really_runs_the_spec_check(self):
        """突變驗證 (a) 的原始碼側偵測器：拿掉 check_image 這裡要紅。"""
        self.assertIn("check_image", self._called_names(DATA_SOURCE, "upload_image"))

    def test_the_shared_guard_really_checks_the_brand(self):
        """突變驗證 (b) 的原始碼側偵測器：拿掉 _allowed 這裡要紅。

        「設為預設」是整個後台唯一一個會立刻改變顧客畫面的動作，
        而它的品牌牆與其他端點共用同一支 `_guard_menu`。
        """
        self.assertIn("_allowed", self._called_names(PAGE_SOURCE, "_guard_menu"))

    def test_every_endpoint_goes_through_a_guard(self):
        """漏掉一個端點就是一個 IDOR，而它不會有任何症狀。"""
        def is_route(decorator) -> bool:
            # 形狀是 @router.get(...) / @router.post(...)
            return (isinstance(decorator, ast.Call)
                    and isinstance(decorator.func, ast.Attribute)
                    and getattr(decorator.func.value, "id", "") == "router")

        endpoints = [node for node in ast.parse(PAGE_SOURCE).body
                     if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                     and any(is_route(d) for d in node.decorator_list)]
        self.assertGreaterEqual(len(endpoints), 6, "端點數比預期少，這個掃描沒掃到")
        for node in endpoints:
            called = self._called_names(ast.unparse(node))
            self.assertTrue({"_guard", "_guard_menu"} & called,
                            f"{node.name} 沒有經過登入／品牌關卡")

    def test_every_action_on_an_existing_menu_records_its_intent_first(self):
        """三個動作都要在呼叫 LINE 之前先寫下意圖，之後再把它結案。

        少掉任何一支，那一支就退回成 Codex 抓到的那個形狀：外部副作用發生了、
        本地狀態沒提交、而後台畫面看起來一切正常。

        「建立」不在這裡：`rich_menu_events.rich_menu_id` 指的那一列還不存在，
        意圖無處可寫。它用的是另一種補救——回頭把 LINE 上那個選單刪掉。
        """
        for name in ("upload_image", "set_default", "delete_menu"):
            called = self._called_names(DATA_SOURCE, name)
            self.assertIn("_intent", called, f"{name} 沒有在呼叫 LINE 之前記下意圖")
            self.assertIn("_settle", called, f"{name} 沒有把意圖結案")
        self.assertIn("_rollback_remote", self._called_names(DATA_SOURCE, "create_menu"))

    def test_the_dangerous_endpoints_check_the_confirmation_server_side(self):
        """JS confirm 關掉 JavaScript 就沒了，也擋不住一個重新整理。"""
        for name in ("set_default", "delete_menu"):
            self.assertIn("_wants_confirm", self._called_names(PAGE_SOURCE, name),
                          f"{name} 只靠畫面上的確認")


# ============================================================ 四、真資料庫
class RichMenuDbTests(IsolatedSchemaTestCase):
    WHAT = "圖文選單（多帳號 token、規格檢查、設為預設的不可逆）"
    PREFIX = "richmenu"
    EXTRA_MIGRATIONS = ("034-rich-menus.sql",)

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"rm-{stamp}", f"選單測試服務 {stamp}")
            self.tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"rm-{stamp}", "選單測試品牌", sid)
            # 品牌牆要驗，就一定要有第二個品牌可以被跨過去。
            self.other_tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"rm2-{stamp}", "隔壁品牌", sid)
            # 同一個品牌兩個官方帳號（sql/026）：這是整份測試裡最重要的一組資料，
            # 只有一個帳號的話，「拿第一個」那種寫法會永遠是對的。
            self.account_a = await self._channel(conn, self.tenant_id, "門市帳號",
                                                 f"Ua{stamp}", "token-A")
            self.account_b = await self._channel(conn, self.tenant_id, "電商帳號",
                                                 f"Ub{stamp}", "token-B")
            self.other_account = await self._channel(conn, self.other_tenant_id,
                                                     "隔壁帳號", f"Uc{stamp}", "token-C")

    async def _channel(self, conn, tenant_id, label, destination, token) -> int:
        return await conn.fetchval(
            "INSERT INTO tenant_channels(tenant_id, kind, label, credentials)"
            " VALUES($1,'line',$2,$3::jsonb) RETURNING id",
            tenant_id, label,
            '{"destination":"%s","channel_token":"%s","channel_secret":"s"}'
            % (destination, token))

    async def _create(self, *, slug="autumn", account=None, line=None,
                      buttons=None, size_key="full", tenant_id=None):
        line = line or FakeLine(rich_menu_id=f"richmenu-{uuid.uuid4().hex[:8]}")
        menu_id = await rich_menus.create_menu(
            self.pool, tenant_id=tenant_id or self.tenant_id,
            channel_account_id=account if account is not None else self.account_a,
            slug=slug, name=f"選單 {slug}", chat_bar_text="開啟選單",
            buttons=buttons or THREE_BUTTONS, token="token-A", size_key=size_key,
            created_by="amy", call=line)
        return menu_id, line

    async def _ready(self, **kwargs):
        """建好、而且已經上傳過底圖的選單——也就是「可以被換上去」的狀態。"""
        menu_id, line = await self._create(**kwargs)
        await rich_menus.upload_image(self.pool, menu_id, GOOD_PNG,
                                      tenant_id=kwargs.get("tenant_id") or self.tenant_id,
                                      token="t", actor="amy", call=line)
        return menu_id, line

    async def _events(self, menu_id) -> list[str]:
        return [e["event"] for e in await rich_menus.history(self.pool, menu_id)]

    # -------------------------------------------------- 多官方帳號的座標
    async def test_each_account_gets_its_own_token(self):
        """一個品牌兩個帳號，各自有各自的 channel_token。

        拿錯 token 的後果不是報錯，是「後台顯示 A 帳號換好了，
        而實際被換掉的是 B 帳號所有顧客的畫面」——兩邊都不會有任何提示。
        """
        self.assertEqual(
            await rich_menus.account_token(self.pool, self.tenant_id, self.account_a),
            "token-A")
        self.assertEqual(
            await rich_menus.account_token(self.pool, self.tenant_id, self.account_b),
            "token-B")

    async def test_with_two_accounts_not_saying_which_one_is_refused(self):
        """`sql/026-multi-oa.sql` 之後，「第一個」不再是一個有意義的答案。"""
        with self.assertRaises(rich_menus.RichMenuError) as caught:
            await rich_menus.account_token(self.pool, self.tenant_id, 0)
        self.assertIn("必須指定", str(caught.exception))

    async def test_an_account_from_another_brand_is_refused(self):
        """帳號 id 是流水號，猜得到。不擋的話這裡就是跨品牌的方向盤。"""
        with self.assertRaises(rich_menus.RichMenuError):
            await rich_menus.account_token(self.pool, self.tenant_id,
                                           self.other_account)

    async def test_a_brand_with_one_account_need_not_say_which(self):
        """反面證明：擋的是「猜不出來」，不是所有不指定的呼叫。"""
        self.assertEqual(
            await rich_menus.account_token(self.pool, self.other_tenant_id, 0),
            "token-C")

    # ------------------------------------------------------------ 建立
    async def test_creating_calls_line_first_then_writes_the_row(self):
        menu_id, line = await self._create()
        self.assertEqual(line.urls("POST"), [f"{rich_menus.LINE_API}/richmenu"])
        menu = await rich_menus.load_menu(self.pool, menu_id,
                                          tenant_id=self.tenant_id)
        self.assertEqual(menu["line_rich_menu_id"], line.rich_menu_id)
        self.assertEqual(menu["channel_account_id"], self.account_a)
        self.assertFalse(menu["is_default"], "剛建好的選單不該是使用中的")
        self.assertIsNone(menu["image_uploaded_at"])
        self.assertEqual(await self._events(menu_id), ["created"])

    async def test_a_failed_line_call_leaves_no_row_behind(self):
        """資料庫不能留下「以為成功了」的紀錄。"""
        line = FakeLine(fail=rich_menus.RichMenuError("LINE 拒絕了（400）", status=400))
        with self.assertRaises(rich_menus.RichMenuError):
            await self._create(line=line)
        self.assertEqual(await rich_menus.list_menus(self.pool, [self.tenant_id]), [])

    async def test_a_failed_write_takes_the_line_menu_back(self):
        """LINE 建好了、我們寫不進去時，要回頭把它刪掉。

        不刪的話 LINE 上會留下一個沒有人管得到的選單：它不會自己消失，
        會佔用每個帳號 1000 個的額度，而且沒有任何畫面看得到它。
        這裡用「重複的代號」讓寫入必定失敗。
        """
        await self._create(slug="autumn")
        second = FakeLine(rich_menu_id="richmenu-orphan")
        with self.assertRaises(rich_menus.RichMenuError) as caught:
            await self._create(slug="autumn", line=second)
        self.assertIn("代號", str(caught.exception))
        self.assertIn(f"{rich_menus.LINE_API}/richmenu/richmenu-orphan",
                      second.urls("DELETE"), "孤兒選單沒有被撤回")
        self.assertEqual(len(await rich_menus.list_menus(self.pool, [self.tenant_id])), 1)

    async def test_a_bad_button_never_reaches_line(self):
        """本地驗不過的東西，一趟 API 都不打。"""
        line = FakeLine()
        with self.assertRaises(rich_menus.RichMenuError):
            await self._create(buttons=[a_button("有 空 白")], line=line)
        self.assertEqual(line.calls, [])

    # ------------------------------------------------------------ 上傳圖片
    async def test_a_bad_image_never_reaches_line_and_writes_nothing(self):
        """突變驗證 (a) 的行為側偵測器。

        規格檢查若被拿掉，這一張 2500×1440 的圖會被送出去，
        `line.calls` 就不再是空的——而 LINE 會回一句英文 400，
        使用者永遠不知道差在哪裡。
        """
        menu_id, _ = await self._create()
        line = FakeLine()
        with self.assertRaises(rich_menus.RichMenuError):
            await rich_menus.upload_image(self.pool, menu_id, png_bytes(2500, 1440),
                                          tenant_id=self.tenant_id, token="t",
                                          call=line)
        self.assertEqual(line.calls, [], "規格不合的圖竟然被送出去了")
        menu = await rich_menus.load_menu(self.pool, menu_id)
        self.assertIsNone(menu["image_uploaded_at"], "沒上傳成功卻記成上傳過了")

    async def test_a_good_image_goes_to_the_data_host_with_the_right_type(self):
        """底圖與選單本體**不在同一個 host 上**——這是官方文件裡最容易漏看的
        一行，而打錯 host 得到的是 404，看起來像「選單不存在」。"""
        menu_id, _ = await self._create()
        line = FakeLine()
        facts = await rich_menus.upload_image(
            self.pool, menu_id, GOOD_PNG, tenant_id=self.tenant_id,
            token="t", actor="amy", call=line)
        method, url, extra = line.calls[0]
        self.assertTrue(url.startswith(rich_menus.LINE_DATA_API), url)
        self.assertEqual(extra["content_type"], "image/png")
        self.assertEqual(extra["bytes"], len(GOOD_PNG))
        self.assertEqual((facts["width"], facts["height"]), (2500, 1686))
        menu = await rich_menus.load_menu(self.pool, menu_id)
        self.assertIsNotNone(menu["image_uploaded_at"])
        self.assertIn("image_uploaded", await self._events(menu_id))

    async def test_uploading_to_another_brands_menu_is_refused(self):
        menu_id, _ = await self._create()
        line = FakeLine()
        with self.assertRaises(rich_menus.RichMenuError):
            await rich_menus.upload_image(self.pool, menu_id, GOOD_PNG,
                                          tenant_id=self.other_tenant_id,
                                          token="t", call=line)
        self.assertEqual(line.calls, [])

    # ------------------------------------------------------ 設為預設（不可逆）
    async def test_a_menu_without_an_image_cannot_go_live(self):
        """沒有底圖的選單，顧客看到的是一塊按不出東西的空白。"""
        menu_id, _ = await self._create()
        line = FakeLine()
        with self.assertRaises(rich_menus.RichMenuError) as caught:
            await rich_menus.set_default(self.pool, menu_id,
                                         tenant_id=self.tenant_id, token="t", call=line)
        self.assertIn("底圖", str(caught.exception))
        self.assertEqual(line.calls, [])

    async def test_setting_default_switches_and_records_both_sides(self):
        """換上新的那一秒舊的就被換下來了，兩邊都要留痕。

        只記「誰被換上去」是不夠的：被換下來的那一次，在「目前的預設」
        那一列上不會留下任何痕跡，而「上禮拜三顧客看到的是哪一個」
        正是之後真的會被問的問題。
        """
        first, _ = await self._ready(slug="spring")
        second, _ = await self._ready(slug="autumn")
        line = FakeLine()
        await rich_menus.set_default(self.pool, first, tenant_id=self.tenant_id,
                                     token="t", actor="amy", call=line)
        result = await rich_menus.set_default(self.pool, second,
                                              tenant_id=self.tenant_id, token="t",
                                              actor="bob", call=line)

        self.assertTrue(result["changed"])
        self.assertEqual(result["replaced"]["id"], first)
        self.assertFalse((await rich_menus.load_menu(self.pool, first))["is_default"])
        self.assertTrue((await rich_menus.load_menu(self.pool, second))["is_default"])
        self.assertIn("unset_default", await self._events(first))
        self.assertIn("set_default", await self._events(second))
        # 「誰在什麼時候換上去的」——這一句是這張歷史表存在的理由。
        latest = (await rich_menus.history(self.pool, second))[0]
        self.assertEqual((latest["event"], latest["actor"]), ("set_default", "bob"))

    async def test_switching_one_account_leaves_the_other_account_alone(self):
        """只用 tenant_id 圈範圍的話，換 A 帳號會把 B 帳號的預設一起清掉——
        而 B 帳號的顧客畫面其實一點都沒變，紀錄會開始說謊。"""
        on_a, _ = await self._ready(slug="a-menu", account=self.account_a)
        on_b, _ = await self._ready(slug="b-menu", account=self.account_b)
        line = FakeLine()
        await rich_menus.set_default(self.pool, on_a, tenant_id=self.tenant_id,
                                     token="token-A", call=line)
        await rich_menus.set_default(self.pool, on_b, tenant_id=self.tenant_id,
                                     token="token-B", call=line)
        self.assertTrue((await rich_menus.load_menu(self.pool, on_a))["is_default"],
                        "換 B 帳號的選單時把 A 帳號的也一起清掉了")
        self.assertTrue((await rich_menus.load_menu(self.pool, on_b))["is_default"])

    async def test_a_failed_line_call_does_not_flip_the_flag(self):
        """LINE 那趟失敗了，我們這邊就不能顯示「已經換上去」。"""
        menu_id, _ = await self._ready()
        line = FakeLine(fail=rich_menus.RichMenuError("LINE 不認得 token（401）",
                                                      status=401))
        with self.assertRaises(rich_menus.RichMenuError):
            await rich_menus.set_default(self.pool, menu_id, tenant_id=self.tenant_id,
                                         token="t", call=line)
        self.assertFalse((await rich_menus.load_menu(self.pool, menu_id))["is_default"])

    # ------------------------------------ 半成功：LINE 成功了、我們沒寫成功
    async def test_a_write_that_breaks_after_line_leaves_a_visible_mark(self):
        """這是整個模組最危險的一格，而原本沒有任何測試站在這裡。

        原本涵蓋的是兩端：「LINE 失敗 → 不翻」與「全成功 → 翻」。
        中間這一格是 LINE 已經換好、我們的交易掛掉——那一刻顧客手上是新選單，
        後台顯示的卻是舊的預設，而且那個畫面看起來完全正常。
        沒有症狀的錯不會有人去查。

        所以這一條斷言的不是「有沒有拋例外」，是崩潰之後**後台看得出有問題**。
        """
        old, _ = await self._ready(slug="spring")
        new, _ = await self._ready(slug="autumn")
        await rich_menus.set_default(self.pool, old, tenant_id=self.tenant_id,
                                     token="t", actor="amy", call=FakeLine())

        db = BreakableDb(self.pool)
        line = LineThenBrokenDb(db)
        with self.assertRaises(rich_menus.RichMenuError) as caught:
            await rich_menus.set_default(db, new, tenant_id=self.tenant_id,
                                         token="t", actor="bob", call=line)

        # 真的是「LINE 成功之後才壞」，不是還沒出門就被前置檢查擋下來——
        # 少了這一句，這條測試在「什麼都沒做就拋例外」時也會綠。
        self.assertEqual(
            line.urls("POST"),
            [f"{rich_menus.LINE_API}/user/all/richmenu/"
             f"{(await rich_menus.load_menu(self.pool, new))['line_rich_menu_id']}"])
        self.assertIn("LINE", str(caught.exception))

        # 我們這邊沒翻：清單頁會繼續說舊的那一個在使用中，而那是錯的。
        self.assertTrue((await rich_menus.load_menu(self.pool, old))["is_default"])
        self.assertFalse((await rich_menus.load_menu(self.pool, new))["is_default"])

        # ……但那個錯是看得見的：這一筆留在待確認清單上。
        stuck = await rich_menus.unresolved(self.pool, [self.tenant_id])
        self.assertEqual([(s["rich_menu_id"], s["event"]) for s in stuck],
                         [(new, "set_default")],
                         "半成功之後沒有留下任何看得見的記號")
        self.assertEqual(await rich_menus.unresolved(self.pool,
                                                     [self.other_tenant_id]), [],
                         "待確認清單漏給了隔壁品牌")

    async def test_doing_it_again_clears_the_mark(self):
        """錯誤訊息叫人「再按一次」，那就必須真的能把警告消掉。

        消不掉的話，清單頁會永遠掛著一條沒有人處理得了的紅字——
        而一條永遠亮著的警告，等於沒有警告。
        """
        menu_id, _ = await self._ready()
        db = BreakableDb(self.pool)
        with self.assertRaises(rich_menus.RichMenuError):
            await rich_menus.set_default(db, menu_id, tenant_id=self.tenant_id,
                                         token="t", call=LineThenBrokenDb(db))
        self.assertEqual(len(await rich_menus.unresolved(self.pool,
                                                         [self.tenant_id])), 1)

        await rich_menus.set_default(self.pool, menu_id, tenant_id=self.tenant_id,
                                     token="t", actor="bob", call=FakeLine())

        self.assertEqual(await rich_menus.unresolved(self.pool, [self.tenant_id]), [],
                         "重做成功了，警告卻沒有收回去")
        self.assertTrue((await rich_menus.load_menu(self.pool, menu_id))["is_default"])
        # 歷史上留兩筆是對的：那一次沒有結果的嘗試本來就發生過。
        self.assertEqual((await self._events(menu_id)).count("set_default"), 2)

    async def test_a_refused_line_call_is_not_left_looking_unfinished(self):
        """LINE 拒絕＝顧客畫面完全沒變，那不是「不知道結果」。

        把它也算成待確認的話，清單頁會被一堆 token 填錯的紀錄淹掉，
        而真正需要人去 LINE 看一眼的那一筆就混在裡面看不見了。
        """
        menu_id, _ = await self._ready()
        line = FakeLine(fail=rich_menus.RichMenuError("LINE 不認得 token（401）",
                                                      status=401))
        with self.assertRaises(rich_menus.RichMenuError):
            await rich_menus.set_default(self.pool, menu_id, tenant_id=self.tenant_id,
                                         token="t", call=line)
        self.assertEqual(await rich_menus.unresolved(self.pool, [self.tenant_id]), [])
        self.assertFalse((await rich_menus.load_menu(self.pool, menu_id))["is_default"])

    async def test_the_other_two_actions_leave_the_same_mark(self):
        """上傳圖與刪除是同一個形狀，半成功之後後台顯示的一樣是錯的：
        一個說「還缺底圖」（圖其實已經在 LINE 上了）、
        一個說「這個選單還在」（LINE 上已經沒有了）。"""
        uploading, _ = await self._create(slug="upload-half")
        db = BreakableDb(self.pool)
        with self.assertRaises(rich_menus.RichMenuError):
            await rich_menus.upload_image(db, uploading, GOOD_PNG,
                                          tenant_id=self.tenant_id, token="t",
                                          actor="amy", call=LineThenBrokenDb(db))
        self.assertIsNone(
            (await rich_menus.load_menu(self.pool, uploading))["image_uploaded_at"])

        deleting, _ = await self._create(slug="delete-half")
        db2 = BreakableDb(self.pool)
        with self.assertRaises(rich_menus.RichMenuError):
            await rich_menus.delete_menu(db2, deleting, tenant_id=self.tenant_id,
                                         token="t", actor="amy",
                                         call=LineThenBrokenDb(db2))
        self.assertIsNone((await rich_menus.load_menu(self.pool, deleting))["deleted_at"])

        marked = {(s["rich_menu_id"], s["event"]) for s in
                  await rich_menus.unresolved(self.pool, [self.tenant_id])}
        self.assertEqual(marked, {(uploading, "image_uploaded"), (deleting, "deleted")})

    async def test_setting_the_same_menu_twice_changes_nothing(self):
        """重打不會出錯，但會在歷史上多一筆看起來像「有人換過」的紀錄。"""
        menu_id, _ = await self._ready()
        line = FakeLine()
        await rich_menus.set_default(self.pool, menu_id, tenant_id=self.tenant_id,
                                     token="t", call=line)
        again = await rich_menus.set_default(self.pool, menu_id,
                                             tenant_id=self.tenant_id, token="t",
                                             call=line)
        self.assertFalse(again["changed"])
        self.assertEqual(len(line.calls), 1, "第二次又打了一趟 LINE")
        self.assertEqual((await self._events(menu_id)).count("set_default"), 1)

    async def test_the_database_refuses_two_defaults_on_one_account(self):
        """程式那一層會被改，這條唯一索引不會。

        兩列 is_default 的後果是後台顯示兩個「使用中」，而其中一個是假的——
        人會照著那個假的去做決定。
        """
        import asyncpg

        first, _ = await self._ready(slug="spring")
        second, _ = await self._ready(slug="autumn")
        async with self.pool.acquire() as conn:
            await conn.execute("UPDATE rich_menus SET is_default=TRUE WHERE id=$1", first)
            with self.assertRaises(asyncpg.UniqueViolationError):
                await conn.execute(
                    "UPDATE rich_menus SET is_default=TRUE WHERE id=$1", second)

    # ------------------------------------------------------------ 刪除
    async def test_the_menu_in_use_cannot_be_deleted(self):
        """刪掉使用中的選單，顧客的聊天室下方會空出一塊，而且沒有任何提示。"""
        menu_id, _ = await self._ready()
        line = FakeLine()
        await rich_menus.set_default(self.pool, menu_id, tenant_id=self.tenant_id,
                                     token="t", call=line)
        line.calls.clear()
        with self.assertRaises(rich_menus.RichMenuError) as caught:
            await rich_menus.delete_menu(self.pool, menu_id, tenant_id=self.tenant_id,
                                         token="t", call=line)
        self.assertIn("使用中", str(caught.exception))
        self.assertEqual(line.calls, [], "擋下來了卻還是打了一趟刪除")

    async def test_deleting_keeps_the_history(self):
        """硬刪會把「這個選單曾經上線過、是誰換上去的」一起刪掉，
        而那正是這張表存在的第一個理由。"""
        menu_id, line = await self._ready()
        await rich_menus.delete_menu(self.pool, menu_id, tenant_id=self.tenant_id,
                                     token="t", actor="amy", call=line)
        menu = await rich_menus.load_menu(self.pool, menu_id)
        self.assertIsNotNone(menu["deleted_at"])
        self.assertIn("deleted", await self._events(menu_id))
        # 清單頁預設看不到它，但歷史還在。
        listed = await rich_menus.list_menus(self.pool, [self.tenant_id])
        self.assertEqual(listed, [])
        self.assertEqual(len(await rich_menus.list_menus(
            self.pool, [self.tenant_id], include_deleted=True)), 1)

    async def test_a_menu_already_gone_from_line_can_still_be_cleaned_up(self):
        """有人從 LINE 官方後台手動刪過。硬要報錯只會讓那一列永遠卡在清單上。"""
        menu_id, _ = await self._create()
        line = FakeLine(fail={"richmenu/": rich_menus.RichMenuError("找不到（404）",
                                                                   status=404)})
        await rich_menus.delete_menu(self.pool, menu_id, tenant_id=self.tenant_id,
                                     token="t", call=line)
        self.assertIsNotNone(
            (await rich_menus.load_menu(self.pool, menu_id))["deleted_at"])

    async def test_deleting_someone_elses_menu_is_refused(self):
        menu_id, _ = await self._create()
        line = FakeLine()
        with self.assertRaises(rich_menus.RichMenuError):
            await rich_menus.delete_menu(self.pool, menu_id,
                                         tenant_id=self.other_tenant_id,
                                         token="t", call=line)
        self.assertEqual(line.calls, [])
        self.assertIsNone((await rich_menus.load_menu(self.pool, menu_id))["deleted_at"])

    # ------------------------------------------------------------ 清單
    async def test_the_list_never_leaks_another_brands_menus(self):
        mine, _ = await self._create(slug="mine")
        theirs, _ = await self._create(slug="theirs", tenant_id=self.other_tenant_id,
                                       account=self.other_account)
        listed = await rich_menus.list_menus(self.pool, [self.tenant_id])
        self.assertEqual([m["id"] for m in listed], [mine])
        self.assertIsNone(await rich_menus.load_menu(self.pool, theirs,
                                                     tenant_id=self.tenant_id))

    async def test_the_account_list_never_returns_the_token_itself(self):
        """憑證值一旦離開這一層，它就會出現在 HTML、在網址、在瀏覽器歷史、
        在某個人截圖給同事的畫面上。"""
        accounts = await rich_menus.accounts_for(self.pool, self.tenant_id)
        self.assertTrue(all(a["has_token"] for a in accounts))
        blob = repr(accounts)
        self.assertNotIn("token-A", blob)
        self.assertNotIn("token-B", blob)


# ============================================================ 五、後台守門
AGENT = Actor(7, "amy", "小美", "agent", frozenset({1}))


class FakeTenant:
    def __init__(self, id_, name, slug):
        self.id, self.name, self.slug = id_, name, slug


class FakeTenants:
    def all(self):
        return [FakeTenant(1, "甲品牌", "alpha"), FakeTenant(2, "乙品牌", "beta")]


class RefusingPool:
    """任何查詢都喊 AssertionError 的假連線池。

    「回了 403」同時證明了它根本沒走到查詢那一步——沿用 test_admin_forms
    的手法：門若是開的，這裡會炸在別的地方，而那也是紅的。
    """

    def acquire(self):
        raise AssertionError("守門沒有攔住，程式已經走到資料庫了")


UPLOADED = datetime(2026, 9, 4, 3, 0, tzinfo=timezone.utc)


def a_menu(**over) -> dict:
    base = {"id": 5, "tenant_id": 2, "channel_account_id": 9, "slug": "autumn",
            "name": "秋季主選單", "chat_bar_text": "開啟選單", "size_key": "full",
            "width": 2500, "height": 1686, "areas": [], "line_rich_menu_id": "rm-1",
            "image_uploaded_at": None, "image_bytes": None, "image_format": None,
            "is_default": False, "created_by": "amy", "created_at": None,
            "deleted_at": None}
    base.update(over)
    return base


def a_stuck(**over) -> dict:
    """一列「做了、但不知道結果」的紀錄，形狀與 rich_menus.unresolved 回的一致。"""
    base = {"id": 11, "rich_menu_id": 5, "tenant_id": 1, "event": "set_default",
            "actor": "amy", "occurred_at": UPLOADED, "name": "秋季主選單",
            "slug": "autumn", "channel_account_id": 9, "line_rich_menu_id": "rm-1"}
    base.update(over)
    return base


def client_for(*, menu=None, actor=AGENT, authed=True, stuck=(), listed=()):
    """把 router 掛進一個乾淨的 app，並把登入與資料層換成可控的替身。

    `_authed` / `actor_from_token` 是 admin_rich_menus 在 import 時綁進來的名字，
    所以要 patch 的是 app.admin_rich_menus 上的那兩個，不是 app.admin 上的。

    `rich_menus.*` 全部換成假的，理由只有一個：**這一組測試絕對不能打到真的
    LINE。**真的打出去會動到顧客看得到的畫面，而那不是一個測試該有的副作用。
    """
    recorder = {"set_default": [], "delete": [], "upload": [], "create": []}

    async def fake_load(pool, menu_id, *, tenant_id=None):
        if menu is None:
            return None
        if tenant_id is not None and menu["tenant_id"] != tenant_id:
            return None
        return dict(menu)

    async def fake_token(pool, tenant_id, account_id):
        return "token-x"

    async def fake_set_default(pool, menu_id, **kw):
        recorder["set_default"].append(menu_id)
        return {"changed": True, "replaced": None}

    async def fake_delete(pool, menu_id, **kw):
        recorder["delete"].append(menu_id)

    async def fake_upload(pool, menu_id, data, **kw):
        recorder["upload"].append((menu_id, len(data)))
        return {"format": "png", "width": 2500, "height": 1686, "bytes": len(data)}

    async def fake_create(pool, **kw):
        recorder["create"].append(kw)
        return 5

    async def fake_history(pool, menu_id, limit=50):
        return []

    async def fake_list(pool, tenant_ids, **kw):
        return [dict(m) for m in listed]

    async def fake_unresolved(pool, tenant_ids):
        return [dict(s) for s in stuck]

    async def fake_accounts(pool, tenant_id):
        return [{"id": 9, "label": "門市帳號", "destination": "U1", "has_token": True}]

    app = FastAPI()
    app.include_router(page.router)
    app.state.pool = RefusingPool()
    app.state.tenants = FakeTenants()
    patches = [
        mock.patch.object(page, "_authed", lambda token: authed),
        mock.patch.object(page, "actor_from_token", lambda token: actor),
        mock.patch.object(page.rich_menus, "load_menu", fake_load),
        mock.patch.object(page.rich_menus, "account_token", fake_token),
        mock.patch.object(page.rich_menus, "set_default", fake_set_default),
        mock.patch.object(page.rich_menus, "delete_menu", fake_delete),
        mock.patch.object(page.rich_menus, "upload_image", fake_upload),
        mock.patch.object(page.rich_menus, "create_menu", fake_create),
        mock.patch.object(page.rich_menus, "history", fake_history),
        mock.patch.object(page.rich_menus, "list_menus", fake_list),
        mock.patch.object(page.rich_menus, "unresolved", fake_unresolved),
        mock.patch.object(page.rich_menus, "accounts_for", fake_accounts),
    ]
    for patch in patches:
        patch.start()
    client = TestClient(app, follow_redirects=False)
    client.cookies.set("csbot_admin", "x")
    return client, patches, recorder


def stop(patches):
    for patch in patches:
        patch.stop()


class AdminGuardTests(unittest.TestCase):
    """真的送請求進去，證明門是關著的。

    原始碼斷言涵蓋所有路徑但不會執行；這一組只涵蓋一條路徑但真的跑過。
    兩種都要——只有前者的話，一個 import 錯誤或路由沒掛上都會讓「守門」
    變成一段從來沒有被執行過的字。
    """

    def test_an_anonymous_request_never_reaches_the_data(self):
        client, patches, _ = client_for(menu=a_menu(tenant_id=1), authed=False,
                                        actor=None)
        try:
            for method, path in (("GET", "/admin/rich-menus"),
                                 ("GET", "/admin/rich-menus/5"),
                                 ("POST", "/admin/rich-menus/5/default"),
                                 ("POST", "/admin/rich-menus/5/delete")):
                with self.subTest(path=path):
                    response = (client.get(path) if method == "GET"
                                else client.post(path, data={"confirm": "yes"}))
                    self.assertEqual(response.status_code, 200)
                    self.assertIn("password", response.text.lower())
        finally:
            stop(patches)

    def test_a_stranger_cannot_swap_another_brands_menu(self):
        """突變驗證 (b) 的行為側偵測器。

        品牌牆若被拿掉，這一次越權的 POST 會走完整條路，
        `recorder['set_default']` 就不再是空的——而它代表的是
        **另一個品牌所有顧客手機上的畫面被換掉了**，而他們不會收到通知。
        """
        client, patches, recorder = client_for(menu=a_menu(tenant_id=2))
        try:
            response = client.post("/admin/rich-menus/5/default",
                                   data={"confirm": "yes"})
            self.assertEqual(response.status_code, 403)
            self.assertIn("ROLE_FORBIDDEN", response.text)
            self.assertEqual(recorder["set_default"], [],
                             "越權還是把別家品牌的選單換掉了")
        finally:
            stop(patches)

    def test_a_stranger_cannot_delete_or_upload_either(self):
        client, patches, recorder = client_for(menu=a_menu(tenant_id=2))
        try:
            self.assertEqual(
                client.post("/admin/rich-menus/5/delete",
                            data={"confirm": "yes"}).status_code, 403)
            self.assertEqual(
                client.post("/admin/rich-menus/5/image",
                            files={"image": ("m.png", GOOD_PNG, "image/png")}
                            ).status_code, 403)
            self.assertEqual(recorder["delete"], [])
            self.assertEqual(recorder["upload"], [])
        finally:
            stop(patches)

    def test_creating_under_another_brand_is_refused(self):
        """tenant_id 是從表單欄位送上來的外部輸入。"""
        client, patches, recorder = client_for(menu=None)
        try:
            response = client.post("/admin/rich-menus/create", data={
                "tenant_id": "2", "channel_account_id": "9", "slug": "x",
                "name": "x", "chat_bar_text": "x", "label0": "a", "action0": "a"})
            self.assertEqual(response.status_code, 303)
            self.assertIn("error=", response.headers["location"])
            self.assertEqual(recorder["create"], [])
        finally:
            stop(patches)

    def test_going_live_without_ticking_the_box_changes_nothing(self):
        """伺服器端的二次確認。JS confirm 擋不住一個重新整理。"""
        client, patches, recorder = client_for(menu=a_menu(tenant_id=1))
        try:
            response = client.post("/admin/rich-menus/5/default", data={})
            self.assertEqual(response.status_code, 303)
            self.assertEqual(recorder["set_default"], [],
                             "沒勾確認就把所有顧客的畫面換掉了")
        finally:
            stop(patches)

    def test_an_authorised_agent_can_actually_do_it(self):
        """反面證明：門擋的是外人，不是所有人。

        沒有這一條的話，把每個端點都改成無條件 _forbidden() 也會讓
        上面幾條測試全綠——而那時後台是壞的。
        """
        client, patches, recorder = client_for(
            menu=a_menu(tenant_id=1, image_uploaded_at=UPLOADED))
        try:
            response = client.post("/admin/rich-menus/5/default",
                                   data={"confirm": "yes"})
            self.assertEqual(response.status_code, 303)
            self.assertEqual(recorder["set_default"], [5])
        finally:
            stop(patches)

    def test_an_oversized_upload_is_stopped_before_it_is_all_read(self):
        """上傳的大小是對方決定的。不設上限的話，一個很大的檔案可以在
        規格檢查有機會說話之前就把這台機器的記憶體吃掉。"""
        client, patches, recorder = client_for(menu=a_menu(tenant_id=1))
        big = GOOD_PNG + b"\0" * (rich_menus.IMAGE_MAX_BYTES + 10)
        try:
            response = client.post("/admin/rich-menus/5/image",
                                   files={"image": ("m.png", big, "image/png")})
            self.assertEqual(response.status_code, 303)
            self.assertIn("error=", response.headers["location"])
            self.assertEqual(recorder["upload"], [])
        finally:
            stop(patches)

    def test_the_page_warns_that_going_live_is_immediate_and_irreversible(self):
        """找不到那句話的人會以為這只是「儲存設定」。

        這一頁其他每一個動作都可以放心亂按，只有這一個不行——
        所以警語必須出現在按鈕旁邊，而不是只寫在文件裡。
        """
        client, patches, _ = client_for(
            menu=a_menu(tenant_id=1, image_uploaded_at=UPLOADED))
        try:
            text = client.get("/admin/rich-menus/5").text
            self.assertIn("所有顧客", text)
            self.assertIn("下一次打開聊天室", text)
            self.assertIn("return confirm(", text)
            self.assertIn('name="confirm"', text)
        finally:
            stop(patches)

    def test_an_operation_without_a_result_reaches_the_screen(self):
        """資料庫裡的 pending 只是一列沒有人看的資料。

        半成功處理的整個重點是「不一致要看得見」，而看得見的地方只有畫面。
        這一條走真的 HTTP 請求，證明那一列真的到得了使用者眼前——
        而且**蓋在最會騙人的那一格上**：狀態欄。
        """
        client, patches, _ = client_for(
            menu=a_menu(tenant_id=1),
            listed=[a_menu(id=5, tenant_id=1, channel_account_id=9,
                           is_default=True, image_uploaded_at=UPLOADED)],
            stuck=[a_stuck()])
        try:
            text = client.get("/admin/rich-menus").text
            self.assertIn("沒有結果", text)
            self.assertIn("秋季主選單", text)
            self.assertIn("狀態不確定", text)
            self.assertNotIn("使用中（顧客現在看到的就是它）", text,
                             "狀態不明的選單還在畫面上宣稱自己是使用中的")
        finally:
            stop(patches)

    def test_a_clean_list_says_nothing_about_unfinished_operations(self):
        """沒事的時候不能有任何警告。常態下就在喊的警告，出事那天沒有人會看。"""
        client, patches, _ = client_for(
            menu=a_menu(tenant_id=1),
            listed=[a_menu(id=5, tenant_id=1, channel_account_id=9,
                           is_default=True, image_uploaded_at=UPLOADED)])
        try:
            text = client.get("/admin/rich-menus").text
            self.assertNotIn("沒有結果", text)
            self.assertNotIn("狀態不確定", text)
            self.assertIn("使用中（顧客現在看到的就是它）", text)
        finally:
            stop(patches)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
