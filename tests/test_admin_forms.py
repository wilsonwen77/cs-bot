"""表單與標籤維護頁的守門測試。

這一檔要守的四件事，每一件都對應一個「錯了會很貴」的情境：

1. **有回覆的表單，題目只能加、不能刪也不能改。**
   已經收到的答案是照當時那一版題目填的。刪一題會讓那些答案變成孤兒
   （`forms.results` 對找不到題目的答案是 continue，安靜跳過）；
   改一題更糟——答案照樣對得上題號，但它回答的已經是另一個問題，
   而數字看起來完全正常。這道保護寫在 SQL 的 `NOT EXISTS` 裡而不是
   畫面上的 if，所以測試也釘在 SQL 上：把 `NOT EXISTS` 拿掉要立刻變紅。

2. **每個端點自己檢查品牌。** form_id 是流水號，網址上改個數字就是別家的表單；
   建立端點的 tenant_id 更是直接從表單欄位送上來的外部輸入。
   2026-09-01 稽核在 tenants/save 抓過同型 IDOR。

3. **破壞性操作要問一次，而且問的方式不能被跳脫出來。**
   單引號要先做 JS 轉義再做 HTML 轉義，順序反了就是注入點。

4. **路徑不能跟 app/admin_members.py 的唯讀表單頁相撞。**
   相撞的話，贏的是哪一個取決於 main.py 的 include 順序——
   那是一個改一行掛載順序就會讓整組頁面消失、而且沒有錯誤訊息的失敗模式。

測試風格比照 tests/test_admin_campaigns.py（AST 切函式後做原始碼斷言）與
tests/test_admin_members.py（LiveDenyTests 真的送請求進去）。兩種都要：
原始碼斷言涵蓋所有路徑但不會執行，實際請求只涵蓋一條路徑但真的跑過——
只有前者的話，一個 import 錯誤或路由沒掛上都會讓「守門」變成一段沒人執行過的字。
"""
import ast
import pathlib
import re
import sys
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import admin_forms as page
from app import forms as forms_model
from app.admin_auth import Actor

SOURCE_PATH = ROOT / "app" / "admin_forms.py"
SOURCE = SOURCE_PATH.read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)

# 用 AST 切函式而不是 regex：regex 的結尾錨點會被無關的改寫弄斷，
# 然後測試「找不到 handler」而綠掉——那是最糟的失敗方式（防護沒了，燈是綠的）。
_BODIES = {
    node.name: ast.get_source_segment(SOURCE, node)
    for node in TREE.body
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
}

# 八個對外端點。以 form_id 定址的五個共用 _owned_form（先查品牌再比對權限），
# 另外兩個建立端點的品牌是使用者送上來的，所以要自己比對一次。
FORM_SCOPED = ("edit_form", "set_status", "add_question",
               "delete_question", "delete_form", "set_completion_tag")
TENANT_FROM_INPUT = ("create_form", "create_tag")
ALL_ENDPOINTS = FORM_SCOPED + TENANT_FROM_INPUT + ("setup_home",)

PATHS = {
    "setup_home": ("GET", "/admin/form-setup"),
    "create_form": ("POST", "/admin/form-setup/forms"),
    "edit_form": ("GET", "/admin/form-setup/forms/7"),
    "set_status": ("POST", "/admin/form-setup/forms/7/status"),
    "add_question": ("POST", "/admin/form-setup/forms/7/questions"),
    "delete_question": ("POST", "/admin/form-setup/forms/7/questions/3/delete"),
    "delete_form": ("POST", "/admin/form-setup/forms/7/delete"),
    "create_tag": ("POST", "/admin/form-setup/tags"),
    "set_completion_tag": ("POST", "/admin/form-setup/forms/7/completion-tag"),
}


def body(name: str) -> str:
    source = _BODIES.get(name)
    assert source, f"找不到函式 {name}——端點被改名時，護欄不該安靜失效"
    return source


def without_comments(text: str) -> str:
    """去掉整行註解。註解裡出現的字不算「程式碼有做這件事」——
    否則一句「這裡不改題目」的註解會讓「不准 UPDATE 題目」的測試變綠。"""
    return "\n".join(line for line in text.splitlines()
                     if not line.strip().startswith("#"))


def code_only(name: str) -> str:
    """只留程式碼：docstring 與整行註解都拿掉。

    需要它的理由很具體：`_owned_form` 的 docstring 本身就寫著
    「刻意回同一個 _forbidden()」，而「只有一條拒絕路徑」是用數的——
    不去掉說明文字，那句解釋就會被算成第二條路徑。
    """
    stripped = re.sub(r'"""' + r".*?" + r'"""', "", body(name), flags=re.S)
    return without_comments(stripped)


# ------------------------------------------------------------------ 假資料庫
class FakeConn:
    """只認得這一檔會下的那幾句 SQL，其他一律炸掉。

    刻意不做成「什麼都回 None」的寬鬆假物件：那種假物件會讓
    「SQL 被改成另一句」的測試照樣綠，而那正是最需要被擋下來的改動。
    """

    def __init__(self, *, tenant=1, form=None, questions=(), forms=(), tags=(),
                 execute_result="DELETE 1"):
        self.tenant = tenant
        self.form = form
        self.questions = list(questions)
        self.forms = list(forms)
        self.tags = list(tags)
        self.execute_result = execute_result
        self.executed: list[tuple[str, tuple]] = []

    async def fetchval(self, sql, *args):
        if "SELECT tenant_id FROM forms" in sql:
            return self.tenant
        if "SELECT id FROM forms WHERE tenant_id" in sql:
            return None          # 代稱還沒被用過
        if "FROM member_tags WHERE tenant_id" in sql:
            # 完成標籤在不在這個品牌底下（app/forms.py 的 _TAG_IN_TENANT）。
            # 照著 self.tags 回答，而不是一律回「有」：一律回有的假物件會讓
            # 「跨品牌標籤被擋下來」的測試永遠綠，而那正是要守的東西。
            # 真正的 allow／deny 兩面在 tests/test_admin_forms_completion_tag_live.py
            # 用真資料庫走過——這裡只是不要讓假 pool 變成一個更寬鬆的答案。
            tenant_id, slug = args
            return 1 if any(t["slug"] == slug and t["tenant_id"] == tenant_id
                            for t in self.tags) else None
        raise AssertionError(f"沒有預期到的 fetchval：{sql}")

    async def fetchrow(self, sql, *args):
        if "FROM forms f WHERE f.id" in sql:
            return self.form
        raise AssertionError(f"沒有預期到的 fetchrow：{sql}")

    async def fetch(self, sql, *args):
        if "FROM form_questions" in sql:
            return self.questions
        if "FROM forms f" in sql:
            return self.forms
        if "FROM member_tags t" in sql:
            return self.tags
        raise AssertionError(f"沒有預期到的 fetch：{sql}")

    async def execute(self, sql, *args):
        self.executed.append((sql, args))
        return self.execute_result


class _Acquire:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *exc):
        return False


class FakePool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        return _Acquire(self.conn)


class FakeTenant:
    def __init__(self, id_, name, slug):
        self.id, self.name, self.slug = id_, name, slug


class FakeTenants:
    def __init__(self, tenants):
        self._tenants = tenants

    def all(self):
        return self._tenants


AGENT = Actor(7, "amy", "小美", "agent", frozenset({1}))


def client_for(conn, *, actor=AGENT, authed=True):
    """把 router 掛進一個乾淨的 app，並把登入換成可控的假身分。

    _authed／actor_from_token 是 admin_forms 在 import 時綁進來的名字，
    所以要 patch 的是 app.admin_forms 上的那兩個名字，不是 app.admin 上的。
    """
    app = FastAPI()
    app.include_router(page.router)
    app.state.pool = FakePool(conn)
    app.state.tenants = FakeTenants([FakeTenant(1, "甲品牌", "alpha"),
                                     FakeTenant(2, "乙品牌", "beta")])
    patches = [
        mock.patch.object(page, "_authed", lambda token: authed),
        mock.patch.object(page, "actor_from_token", lambda token: actor),
    ]
    for patch in patches:
        patch.start()
    client = TestClient(app, follow_redirects=False)
    client.cookies.set("csbot_admin", "x")
    return client, patches


def stop(patches):
    for patch in patches:
        patch.stop()


def a_form(**over) -> dict:
    base = {
        "id": 7, "tenant_id": 1, "slug": "sep-signup", "title": "九月講座報名",
        "kind": forms_model.SIGNUP, "status": forms_model.DRAFT, "capacity": 30,
        "completion_tag_slug": "sep-signup",
        "created_at": datetime(2026, 9, 4, 3, 0, tzinfo=timezone.utc),
        "responses": 0,
    }
    base.update(over)
    return base


def a_question(**over) -> dict:
    base = {"id": 11, "position": 1, "kind": forms_model.SINGLE,
            "prompt": "你最想聽哪一個主題？", "options": '["鞋墊保養","足弓量測"]',
            "required": True}
    base.update(over)
    return base


# ------------------------------------------------------------------ 路由形狀
class RouteShapeTests(unittest.TestCase):
    def test_every_endpoint_is_covered_by_these_tests(self):
        got = {(r.path, tuple(sorted(r.methods))) for r in page.router.routes}
        for expected in (
            ("/admin/form-setup", ("GET",)),
            ("/admin/form-setup/forms", ("POST",)),
            ("/admin/form-setup/forms/{form_id}", ("GET",)),
            ("/admin/form-setup/forms/{form_id}/status", ("POST",)),
            ("/admin/form-setup/forms/{form_id}/questions", ("POST",)),
            ("/admin/form-setup/forms/{form_id}/questions/{question_id}/delete", ("POST",)),
            ("/admin/form-setup/forms/{form_id}/delete", ("POST",)),
            ("/admin/form-setup/tags", ("POST",)),
            # 調整顯示順序。守的是「題目內容不可改」，而位置不是內容——
            # 見 test_there_is_no_way_to_edit_what_a_question_asks。
            ("/admin/form-setup/forms/{form_id}/questions/{question_id}/move", ("POST",)),
            # 改「填完自動貼的標籤」。守的一樣是「題目內容不可改」——標籤不是題目，
            # 改它不會動到任何一份既有答案，只決定下一個填完的人被貼到什麼。
            ("/admin/form-setup/forms/{form_id}/completion-tag", ("POST",)),
        ):
            self.assertIn(expected, got, expected)
        self.assertEqual(len(page.router.routes), 10, "有端點沒有被這組測試涵蓋")

    def test_it_never_collides_with_the_read_only_form_pages(self):
        """/admin/forms 與 /admin/forms/{form_id} 屬於 app/admin_members.py。

        兩邊宣告同一條路徑的話，贏的是先掛載的那個 router，而「先掛載的是誰」
        寫在 main.py 裡。使用者會看到其中一組頁面整個消失，且沒有任何錯誤訊息。
        """
        from app.admin_members import router as members_router
        mine = {r.path for r in page.router.routes}
        theirs = {r.path for r in members_router.routes}
        self.assertEqual(mine & theirs, set(), "路徑與唯讀表單頁相撞")
        self.assertNotIn("/admin/forms", mine)

    def test_no_static_segment_hides_behind_the_id_path(self):
        """自己的 prefix 底下也不能有「靜態路徑排在 {form_id} 後面」的陷阱。

        FastAPI 照宣告順序比對，而 form_id 沒有 int 轉換器：排在後面的靜態段
        會先撞上 /{form_id} 然後回一頁 422，使用者看到的是「這一頁壞了」。
        """
        paths = [r.path for r in page.router.routes]
        prefix = "/admin/form-setup/forms/"
        for path in paths:
            if not path.startswith(prefix) or path.startswith(prefix + "{"):
                continue
            self.fail(f"{path} 是靜態路徑卻與 /{{form_id}} 同層，會被搶走")

    def test_it_borrows_the_existing_admin_chrome(self):
        # 版面自己重寫一套的話，後台會在切頁時看起來像換了一個產品。
        self.assertIn("from .admin import", SOURCE)
        for helper in ("_page", "_authed", "_allowed", "actor_from_token", "_forbidden",
                       "_login_page"):
            self.assertIn(helper, SOURCE, helper)

    def test_it_only_uses_css_classes_that_already_exist(self):
        """新樣式要進 admin.py 的 CSS，而 admin.py 是別人的檔案。

        這裡用到一個不存在的 class，畫面上就是一段沒有樣式的裸文字——
        而它在測試裡看起來跟正常的一模一樣。
        """
        css = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")
        for name in ("card", "pill", "empty", "stats", "stat", "actions",
                     "grid", "danger", "ghost", "muted", "meta-chips"):
            with self.subTest(css=name):
                self.assertIn(f".{name}", css, f"admin.py 的 CSS 沒有 .{name}")

    def test_the_page_carries_no_javascript_library(self):
        """後台是內部工具，為了幾個按鈕載入一整包 JS 不划算。

        比對的是**去掉註解之後**的程式碼，不是整個檔案。原本比對整個檔案，
        結果被一句解釋「這裡刻意不用 JS」的註解判成紅的——那句註解裡
        必然會提到它不用的那個東西。今天在這個 repo 已經是第六次
        被同型的問題咬到：字串比對分不出「在用它」與「在說為什麼不用它」。
        """
        code = without_comments(SOURCE)
        self.assertNotIn("<script", code)
        self.assertNotIn("cdn.", code)


# ------------------------------------------------------------------ 權限
class EndpointGuardTests(unittest.TestCase):
    """權限。這幾頁能建立、開關、刪除別家品牌的表單，門必須每一支自己關。"""

    def test_every_endpoint_starts_behind_login(self):
        for name in ALL_ENDPOINTS:
            with self.subTest(endpoint=name):
                block = body(name)
                self.assertTrue("_guard(csbot_admin)" in block
                                or "_owned_form(request, csbot_admin" in block,
                                f"{name} 沒有先確認登入與 actor")

    def test_form_scoped_endpoints_look_up_the_tenant_before_checking_permission(self):
        """form_id 是流水號，網址上改個數字就是別家的表單。

        所以順序必須是「先查這一列屬於哪個品牌 → 再比對 actor 的權限」。
        五支端點共用 _owned_form，正是為了不讓任何一支有機會抄錯。
        """
        for name in FORM_SCOPED:
            with self.subTest(endpoint=name):
                self.assertIn("await _owned_form(request, csbot_admin, form_id)",
                              body(name), f"{name} 沒有走共用的品牌關卡")

    def test_the_shared_guard_really_denies(self):
        """上一條測「有呼叫」，這一條測「被呼叫的東西真的會擋」。

        兩條都要有：只測前者的話，把 _owned_form 改成永遠放行也會全綠。
        """
        guard = body("_owned_form")
        self.assertIn("_login_page()", body("_guard"))
        self.assertIn("_forbidden()", body("_guard"))
        self.assertIn("await _form_tenant(request, form_id)", guard)
        self.assertIn("tenant_id is None or not _allowed(actor, tenant_id)", guard)
        self.assertIn("return None, None, _forbidden()", guard)
        self.assertLess(guard.index("_form_tenant"), guard.index("_allowed(actor"),
                        "先檢查權限才查品牌，順序反了")

    def test_the_tenant_lookup_reads_the_row_itself(self):
        """權限檢查的依據要是資料庫裡那一列，不是網址或表單欄位上的參數。"""
        self.assertIn("SELECT tenant_id FROM forms WHERE id = $1", body("_form_tenant"))

    def test_creation_endpoints_check_the_tenant_they_were_handed(self):
        """建立端點的 tenant_id 是使用者自己送上來的，等於讓他宣告權限。

        沒有這一關，任何登入者都能在別家品牌底下建表單與標籤——
        而標籤是分眾撈人的依據，多一個就多一條撈到別人顧客的路。
        """
        for name in TENANT_FROM_INPUT:
            with self.subTest(endpoint=name):
                block = body(name)
                self.assertIn("not _allowed(actor, int(tenant_text))", block)
                self.assertIn("return _forbidden()", block)

    def test_not_yours_and_not_found_look_identical(self):
        """不存在與沒有權限回同一個 _forbidden()。

        分成兩種回應等於免費送對方一台探測器：連號的 id 掃過去就知道
        別家品牌有幾份表單，而那本身就是可以拿去賣的資訊。

        釘的是「只有一條拒絕路徑」：兩種情況合寫在同一個 if 裡，
        而整支函式只吐得出一種拒絕回應，所以不可能分岔成兩句話。
        """
        guard = code_only("_owned_form")
        self.assertEqual(guard.count("_forbidden()"), 1,
                         "有第二條拒絕路徑，兩種情況就可能回不同的話")
        self.assertEqual(guard.count("if "), 2, "多出來的分支可能讓兩種情況分岔")


class LiveDenyTests(unittest.TestCase):
    """真的送請求進去，證明門是關著的。

    原始碼斷言涵蓋所有路徑但不會執行；這一組只涵蓋一條路徑但真的跑過。
    兩種都要——只有前者的話，一個 import 錯誤或路由沒掛上都會讓「守門」
    變成一段從來沒有被執行過的字。
    """

    def _request(self, client, name):
        method, path = PATHS[name]
        if method == "GET":
            return client.get(path)
        return client.post(path, data={"tenant_id": "2", "status": "open",
                                       "kind": "text", "prompt": "x", "slug": "s"})

    def test_an_anonymous_request_never_reaches_the_data(self):
        # pool 是一個會對任何查詢喊 AssertionError 的假物件，所以「回了登入頁」
        # 同時證明了它根本沒走到查詢那一步。
        client, patches = client_for(FakeConn(), authed=False, actor=None)
        try:
            for name in ALL_ENDPOINTS:
                with self.subTest(endpoint=name):
                    response = self._request(client, name)
                    self.assertEqual(response.status_code, 200)
                    self.assertIn("password", response.text.lower())
        finally:
            stop(patches)

    def test_a_logged_in_stranger_cannot_touch_another_brands_form(self):
        """登入了、但這份表單是別家品牌的（tenant 2，actor 只有 tenant 1）。"""
        client, patches = client_for(FakeConn(tenant=2))
        try:
            for name in FORM_SCOPED:
                with self.subTest(endpoint=name):
                    response = self._request(client, name)
                    self.assertEqual(response.status_code, 403, name)
                    self.assertIn("ROLE_FORBIDDEN", response.text)
        finally:
            stop(patches)

    def test_a_logged_in_stranger_cannot_create_under_another_brand(self):
        """建立端點收的是使用者送上來的 tenant_id=2，而 actor 只有 tenant 1。"""
        client, patches = client_for(FakeConn())
        try:
            for name in TENANT_FROM_INPUT:
                with self.subTest(endpoint=name):
                    method, path = PATHS[name]
                    response = client.post(path, data={"tenant_id": "2", "slug": "x",
                                                       "name": "x", "kind": "survey"})
                    self.assertEqual(response.status_code, 403, name)
        finally:
            stop(patches)

    def test_a_missing_tenant_is_refused_the_same_way_as_a_stolen_one(self):
        """沒選品牌與選了別家品牌回同一個結果，否則這支端點會變成品牌探測器。"""
        client, patches = client_for(FakeConn())
        try:
            response = client.post("/admin/form-setup/tags",
                                   data={"slug": "x", "name": "x"})
            self.assertEqual(response.status_code, 403)
        finally:
            stop(patches)

    def test_an_authorised_agent_gets_the_page(self):
        """反面證明：門擋的是外人，不是所有人。

        沒有這一條的話，把每個端點都改成無條件 _forbidden() 也會讓
        上面三條測試全綠——而那時後台是壞的。
        """
        client, patches = client_for(FakeConn(
            tenant=1, form=a_form(), questions=[a_question()]))
        try:
            response = client.get("/admin/form-setup/forms/7")
            self.assertEqual(response.status_code, 200)
            self.assertIn("九月講座報名", response.text)
        finally:
            stop(patches)


# -------------------------------------------------- 這一刀的靈魂：題目鎖
class QuestionLockTests(unittest.TestCase):
    """有回覆的表單，題目只能加、不能刪也不能改。

    這一組是這一檔存在的理由。保護若被拿掉，症狀不是「報錯」而是
    「統計數字看起來完全正常，但它回答的是一個沒有人被問過的問題」。
    """

    def test_deleting_a_question_is_guarded_inside_the_sql_itself(self):
        """保護寫在 WHERE 裡，不是寫成「先數一次回覆再刪」。

        先數再刪之間有一個空隙，而那個空隙剛好是報名最擠的時候——
        有人在這一瞬間按下送出，我們就把他的回覆連同題目一起刪掉了。
        """
        self.assertIn("NOT EXISTS (SELECT 1 FROM form_responses",
                      page._DELETE_QUESTION)
        self.assertIn("NOT EXISTS (SELECT 1 FROM form_responses",
                      page._DELETE_FORM)

    def test_the_guard_travels_with_the_statement_that_is_actually_sent(self):
        """上一條測常數，這一條測「真的送出去的就是那一句」。

        兩條都要：只測常數的話，handler 改成下另一句沒有防護的 DELETE
        也會全綠。
        """
        client, patches = client_for(FakeConn(tenant=1, execute_result="DELETE 1"))
        try:
            conn = client.app.state.pool.conn
            client.post("/admin/form-setup/forms/7/questions/3/delete")
            client.post("/admin/form-setup/forms/7/delete")
            self.assertEqual(len(conn.executed), 2)
            for sql, _args in conn.executed:
                self.assertIn("DELETE FROM", sql)
                self.assertIn("NOT EXISTS (SELECT 1 FROM form_responses", sql,
                              "送出去的 DELETE 沒有帶著保護")
        finally:
            stop(patches)

    def test_a_refused_delete_says_why_instead_of_pretending_it_worked(self):
        """WHERE 擋下來時影響 0 列。asyncpg 不會報錯，所以呼叫端必須自己看。

        不看的話，使用者會收到「已刪除」而題目還在——那比刪掉更糟，
        因為他會以為自己已經處理完了。
        """
        client, patches = client_for(FakeConn(tenant=1, execute_result="DELETE 0"))
        try:
            for path in ("/admin/form-setup/forms/7/questions/3/delete",
                         "/admin/form-setup/forms/7/delete"):
                with self.subTest(path=path):
                    response = client.post(path)
                    self.assertEqual(response.status_code, 303)
                    self.assertIn("error=", response.headers["location"])
                    self.assertNotIn("notice=", response.headers["location"])
        finally:
            stop(patches)

    def test_a_successful_delete_reports_success(self):
        """反面：0 列與 1 列必須被講成不同的兩句話。"""
        client, patches = client_for(FakeConn(tenant=1, execute_result="DELETE 1"))
        try:
            response = client.post("/admin/form-setup/forms/7/questions/3/delete")
            self.assertIn("notice=", response.headers["location"])
            self.assertNotIn("error=", response.headers["location"])
        finally:
            stop(patches)

    def test_there_is_no_way_to_edit_what_a_question_asks(self):
        """本檔刻意不提供「修改題目內容」。

        改一題最危險，因為它不會出錯：答案照樣對得上題號，只是題目的文字
        或選項已經換了一套。一道題只有在沒有任何答案指向它的時候才動得了，
        而那時候「刪掉重加」跟「修改」是同一件事——所以只留前者。

        **這條原本寫成 `assertNotIn("UPDATE form_questions", code)`，太寬了。**
        調整顯示順序也要 UPDATE form_questions，而換位置完全不影響任何既有
        答案的意義（答案是靠題目 id 對齊的），它守的不是同一件事。
        改成只看 SET 有沒有碰到「題目在問什麼」那幾個欄位——
        那才是這條測試真正要擋的東西。
        """
        code = without_comments(SOURCE)
        self.assertNotIn("update_question", code)
        content_columns = ("prompt", "kind", "options", "required")
        for statement in re.findall(r"UPDATE\s+form_questions\s+SET\s+([^\"']+)",
                                    code, re.IGNORECASE):
            head = statement.split("WHERE")[0].lower()
            for column in content_columns:
                self.assertNotIn(f"{column} =", head,
                                 f"有人改得動題目的 {column} 了：{statement[:80]}")
                self.assertNotIn(f"{column}=", head,
                                 f"有人改得動題目的 {column} 了：{statement[:80]}")

    def test_adding_a_question_is_deliberately_not_blocked_by_responses(self):
        """加題在任何時候都安全，所以它不該被鎖進同一道門。

        加一題不會動到任何既有答案；舊回覆只是沒有這一題，而結果頁的
        「N 人作答」會誠實顯示這個差額。把它一起擋掉，人只會去開第二份表單，
        於是同一場活動的統計散成兩份要自己加總。
        """
        block = without_comments(body("add_question"))
        self.assertNotIn("responses", block)
        self.assertIn("forms_model.add_question(", block)

    def test_a_locked_form_shows_no_delete_button_and_says_why(self):
        """按鈕消失的同時必須說得出為什麼，否則使用者會以為系統壞了。"""
        client, patches = client_for(FakeConn(
            tenant=1, form=a_form(responses=12), questions=[a_question()]))
        try:
            text = client.get("/admin/form-setup/forms/7").text
            self.assertNotIn("/questions/11/delete", text)
            self.assertIn("題目已鎖定", text)
            self.assertIn("孤兒", text)
            # 不能刪整份表單，而且要指出替代動作。
            self.assertNotIn("/admin/form-setup/forms/7/delete", text)
            self.assertIn("停止收件", text)
        finally:
            stop(patches)

    def test_a_fresh_form_can_still_be_edited(self):
        """反面：零回覆時刪除鈕要在，否則打錯字的表單永遠改不動。"""
        client, patches = client_for(FakeConn(
            tenant=1, form=a_form(responses=0), questions=[a_question()]))
        try:
            text = client.get("/admin/form-setup/forms/7").text
            self.assertIn("/questions/11/delete", text)
            self.assertIn("/admin/form-setup/forms/7/delete", text)
        finally:
            stop(patches)


# ------------------------------------------------------------------ 開關收件
class StatusTests(unittest.TestCase):
    def test_opening_a_form_requires_at_least_one_question(self):
        """沒有題目的表單一旦開放，先看到連結的人會送出一份空回覆。

        forms.submit 會拒絕，但顧客看到的是一則錯誤訊息；而 sql/027 的註解
        已經說過——那份回覆之後永遠分不出是「答錯」還是「當時就沒那一題」。
        """
        self.assertIn("EXISTS (SELECT 1 FROM form_questions", page._SET_STATUS)
        self.assertIn("$2 <> 'open'", page._SET_STATUS,
                      "關閉與退回草稿不該被題數擋住")

    def test_a_refused_open_explains_the_missing_questions(self):
        client, patches = client_for(FakeConn(tenant=1, execute_result="UPDATE 0"))
        try:
            response = client.post("/admin/form-setup/forms/7/status",
                                   data={"status": "open"})
            self.assertEqual(response.status_code, 303)
            self.assertIn("error=", response.headers["location"])
        finally:
            stop(patches)

    def test_only_the_three_engine_states_are_accepted(self):
        """放行任意字串的話，資料庫的 CHECK 會擋下來，
        但使用者看到的是一頁 500 而不是任何線索。"""
        client, patches = client_for(FakeConn(tenant=1))
        try:
            response = client.post("/admin/form-setup/forms/7/status",
                                   data={"status": "deleted"})
            self.assertIn("error=", response.headers["location"])
            self.assertEqual(client.app.state.pool.conn.executed, [],
                             "沒認出來的狀態不該碰到資料庫")
        finally:
            stop(patches)

    def test_a_successful_switch_says_what_changed(self):
        client, patches = client_for(FakeConn(tenant=1, execute_result="UPDATE 1"))
        try:
            response = client.post("/admin/form-setup/forms/7/status",
                                   data={"status": "closed"})
            self.assertIn("notice=", response.headers["location"])
        finally:
            stop(patches)

    def test_a_question_less_form_offers_no_open_button_but_explains_itself(self):
        client, patches = client_for(FakeConn(tenant=1, form=a_form(), questions=[]))
        try:
            text = client.get("/admin/form-setup/forms/7").text
            self.assertIn("還不能開始收件", text)
            self.assertIn("先在下面加至少一題", text)
        finally:
            stop(patches)


# ------------------------------------------------------------------ 純函式
class OptionParsingTests(unittest.TestCase):
    """題型 → options 的形狀。給錯形狀 forms 會直接拒絕，而拒絕是對的。"""

    def test_choice_questions_take_one_option_per_line(self):
        got = page._options_from_form(
            forms_model.SINGLE, {"options": "  甲  \n\n乙\n"})
        self.assertEqual(got, ["甲", "乙"])
        self.assertEqual(
            page._options_from_form(forms_model.MULTI, {"options": "甲\n乙"}),
            ["甲", "乙"])

    def test_a_rating_question_becomes_a_min_max_span(self):
        self.assertEqual(
            page._options_from_form(forms_model.RATING,
                                    {"rating_min": "1", "rating_max": "10"}),
            {"min": "1", "max": "10"})

    def test_an_empty_rating_span_falls_back_to_the_engine_default(self):
        # 出題的人沒填範圍時該拿到一份能用的問卷，不是一題永遠驗不過的地雷。
        self.assertEqual(page._options_from_form(forms_model.RATING, {}),
                         {"min": "1", "max": "5"})

    def test_free_text_questions_get_none_not_an_empty_list(self):
        """forms._normalise_options 對「文字題卻帶了選項」是直接拒絕。

        回空陣列的話，使用者在選項欄留下的字會讓整支加題失敗，
        而錯誤訊息講的是選項——他根本沒打算填選項。
        """
        for kind in (forms_model.TEXT, forms_model.DATE, forms_model.TIME):
            with self.subTest(kind=kind):
                self.assertIsNone(
                    page._options_from_form(kind, {"options": "殘留的舊輸入"}))

    def test_the_offered_kinds_are_all_real_engine_kinds(self):
        """畫面上給的題型必須是引擎真的認得的，否則選了就一定加不進去。"""
        offered = {value for value, _label, _extra in page.QUESTION_KINDS}
        self.assertEqual(offered, set(forms_model.QUESTION_KINDS))
        # 需求點名的四種一定要在。
        for required in (forms_model.SINGLE, forms_model.MULTI,
                         forms_model.TEXT, forms_model.RATING):
            self.assertIn(required, offered)

    def test_the_offered_templates_are_all_real_engine_kinds(self):
        offered = {value for value, _label, _hint in page.FORM_KINDS}
        self.assertEqual(offered, set(forms_model.KINDS))


class RowCountTests(unittest.TestCase):
    def test_zero_affected_rows_is_read_as_refusal(self):
        self.assertFalse(page._changed("DELETE 0"))
        self.assertFalse(page._changed("UPDATE 0"))
        self.assertTrue(page._changed("DELETE 1"))
        self.assertTrue(page._changed("UPDATE 3"))


class CapacityTests(unittest.TestCase):
    def test_blank_means_unlimited_not_zero(self):
        # capacity=0 的表單看起來像「限額零人」，實際上是「每個人都進候補」。
        self.assertIsNone(page._positive_int("", "名額"))
        self.assertIsNone(page._positive_int("   ", "名額"))

    def test_words_are_refused_instead_of_silently_ignored(self):
        """打了「五十人」而我們安靜地當成不限名額，他會以為活動有限額，
        然後來了兩百個人。"""
        with self.assertRaises(forms_model.FormError):
            page._positive_int("五十人", "名額")
        with self.assertRaises(forms_model.FormError):
            page._positive_int("0", "名額")

    def test_a_number_survives(self):
        self.assertEqual(page._positive_int("30", "名額"), 30)


class JsonDecodeTests(unittest.TestCase):
    def test_options_survive_both_asyncpg_codec_settings(self):
        """沒註冊 JSONB codec 時回字串，有註冊時回物件——兩種都要吃。

        不解的話，'["A","B"]' 會被逐字元顯示成一排選項。
        """
        self.assertEqual(page._json_value('["A","B"]', []), ["A", "B"])
        self.assertEqual(page._json_value(["A", "B"], []), ["A", "B"])
        self.assertEqual(page._json_value(None, []), [])
        self.assertEqual(page._json_value("不是 JSON", []), [])


# ------------------------------------------------------------------ 跳脫
class EscapingTests(unittest.TestCase):
    def test_destructive_actions_ask_first(self):
        """刪題、刪表單、停止收件都要問一次。前兩個不可逆，第三個對
        正在填表單的顧客不可逆（他按下送出會收到「已結束收件」）。"""
        for name in ("_question_rows", "_delete_form_card", "_status_buttons"):
            with self.subTest(fn=name):
                self.assertIn("_confirm(", body(name), f"{name} 沒有二次確認")

    def test_the_confirmation_cannot_be_broken_out_of(self):
        """單引號要先做 JS 轉義、再做 HTML 轉義，順序反了就是注入點。"""
        source = body("_confirm")
        self.assertLess(source.index(r"""replace("'", "\\'")"""),
                        source.index("html.escape"))
        attr = page._confirm("刪掉 'x' 嗎？")
        self.assertTrue(attr.startswith('onsubmit="return confirm(\''))
        self.assertNotIn("'x'", attr)

    def test_the_second_copy_of_the_escaping_has_not_drifted(self):
        """這個轉義順序在 admin_members.py 也有一份。

        兩份規則會漂移，而漂移的那一天不會有人發現——除非這裡直接比對。
        跨模組拿別人的私有函式來用是更糟的耦合，所以用測試釘住輸出一致。
        """
        from app.admin_members import _confirm as theirs
        for message in ("刪掉 'x' 嗎？", "反斜線 \\ 與 '單引號'", "<b>標籤</b>"):
            with self.subTest(message=message):
                self.assertEqual(page._confirm(message), theirs(message))

    def test_user_controlled_values_are_escaped_before_they_reach_html(self):
        """表單標題、題目、選項、標籤名稱都是使用者自己打的字，
        而題目與選項之後會原樣出現在顧客的畫面上。少一處就是儲存型 XSS。"""
        # `_completion_tag_cell(` 進白名單的理由跟其他四個一樣：它自己在裡面
        # 對每一條路徑都做了 _e()。但白名單是一句「相信這個名字」，所以配一條
        # 真的把惡意 slug 送進去看它變成什麼的測試
        # （test_a_malicious_completion_tag_comes_back_inert）——
        # 只有名字的話，哪天那支函式改成不跳脫，這裡照樣綠。
        safe = ("_e(", "_confirm", "_time(", "_json_value",
                "_completion_tag_cell(")
        fields = ("'title'", "'prompt'", "'slug'", "'name'", "'kind'",
                  "'category'", "str(exc)", "completion_tag_slug")
        for line in SOURCE.splitlines():
            if "<" not in line or line.strip().startswith("#"):
                continue
            for slot in re.findall(r"\{[^{}]*\}", line):
                if not any(field in slot for field in fields):
                    continue
                with self.subTest(slot=slot):
                    self.assertTrue(any(marker in slot for marker in safe),
                                    f"使用者可控的值沒有跳脫就進 HTML：{slot}")

    def test_a_malicious_completion_tag_comes_back_inert(self):
        """完成標籤走的是 _completion_tag_cell／_completion_tag_card 兩支自己
        跳脫的函式，所以上面那支掃描器看不進去。這一條真的送一個惡意 slug 進去。

        用「這個品牌沒有這個標籤」的狀態（tags 是空的），因為那條路徑會把
        slug 印兩次——摘要區的「貼不上」與紅字說明——兩處都得是死的。
        """
        nasty = "<script>alert(1)</script>"
        client, patches = client_for(FakeConn(
            tenant=1, form=a_form(completion_tag_slug=nasty), questions=[]))
        try:
            text = client.get("/admin/form-setup/forms/7").text
            self.assertNotIn(nasty, text)
            self.assertIn("&lt;script&gt;", text)
        finally:
            stop(patches)

    def test_a_malicious_title_comes_back_inert(self):
        """原始碼斷言涵蓋所有路徑；這一條真的把一個標題送過去看它變成什麼。"""
        nasty = "<script>alert(1)</script>"
        client, patches = client_for(FakeConn(
            tenant=1, form=a_form(title=nasty),
            questions=[a_question(prompt=nasty)]))
        try:
            text = client.get("/admin/form-setup/forms/7").text
            self.assertNotIn(nasty, text)
            self.assertIn("&lt;script&gt;", text)
        finally:
            stop(patches)


# ------------------------------------------------------------------ 引擎邊界
class EngineBoundaryTests(unittest.TestCase):
    """表單引擎與標籤模組不准在這一層被改寫，只准被呼叫。"""

    def test_the_page_never_writes_forms_or_tags_by_hand(self):
        """建立走 forms.create_form／add_question 與 member_tags.create_tag。

        自己下 INSERT 的話，那一整套驗證（選項至少兩個、評分範圍、slug 正規化、
        品牌牆）就被繞過去了，而繞過去的資料要等顧客打開表單才會發現。
        """
        code = without_comments(SOURCE)
        self.assertNotIn("INSERT INTO forms", code)
        self.assertNotIn("INSERT INTO form_questions", code)
        self.assertNotIn("INSERT INTO member_tags", code)
        self.assertIn("forms_model.create_form(", code)
        self.assertIn("forms_model.add_question(", code)
        self.assertIn("member_tags.create_tag(", code)

    def test_engine_error_messages_reach_the_user_unchanged(self):
        """forms 的錯誤訊息本身就是給人看的一句話
        （「single 題至少要有兩個選項」「評分範圍的 min 要小於 max」）。

        換成「新增失敗」等於把唯一有用的資訊丟掉。
        """
        for name in ("create_form", "add_question", "create_tag",
                     "set_completion_tag"):
            with self.subTest(endpoint=name):
                block = body(name)
                self.assertIn("except ValueError as exc:", block)
                self.assertIn("str(exc)", block)

    def test_an_engine_rejection_becomes_a_readable_flash(self):
        """真的讓引擎拒絕一次，證明訊息會走到網址上而不是變成一頁 500。"""
        client, patches = client_for(FakeConn(tenant=1))
        try:
            # single 題只給一個選項——forms._normalise_options 會拒絕。
            response = client.post("/admin/form-setup/forms/7/questions",
                                   data={"kind": "single", "prompt": "選一個",
                                         "options": "只有這一個"})
            self.assertEqual(response.status_code, 303)
            location = response.headers["location"]
            self.assertIn("error=", location)
            self.assertNotIn("notice=", location)
        finally:
            stop(patches)

    def test_forms_module_is_imported_not_reimplemented(self):
        self.assertIn("from . import forms as forms_model, member_tags", SOURCE)


class RetiredTagsAreNotOfferedTests(unittest.TestCase):
    """退役的標籤不該出現在「填完自動貼」的下拉裡。

    這一頁的標籤資料同時餵兩個地方，而它們問的不是同一個問題：

        上面那張清單  「這個品牌有哪些標籤」——退役的要留著，只加註記。
                      已經貼在人身上的沒被動過，舊分眾照樣撈得到他們；
                      清單上藏起來，客服就會照著一份缺一塊的檔案判斷。
        這個下拉      「這份新表單填完要貼哪一個」——那是**貼新的**，
                      而退役承諾的正是「不要再貼新的」。

    所以濾掉的動作刻意寫在下拉那一端，不是寫進 SQL：寫進 SQL 會讓上面
    那張管理清單一起瞎掉，而那是這個功能存在的理由。
    """

    BRAND = SimpleNamespace(id=1, name="尋易", slug="ut")

    @staticmethod
    def _tag(slug: str, *, active: bool) -> dict:
        return {"id": 1, "tenant_id": 1, "slug": slug, "name": slug,
                "category": "manual", "is_system": False,
                "is_active": active, "members": 0}

    def test_a_retired_tag_is_absent_from_the_picker(self):
        card = page._new_form_card(
            [self.BRAND],
            [self._tag("live-one", active=True),
             self._tag("retired-one", active=False)])
        self.assertIn("live-one", card)
        self.assertNotIn("retired-one", card,
                         "退役的標籤還能被選來貼——退役就沒有意義了")

    def test_all_retired_says_restore_not_create(self):
        """兩種空法要分開講。

        叫人「再建一個」的下場是多出一個意思相同、代號不同的標籤，
        而既有的分眾條件引用的是舊代號——於是兩邊都撈不齊人，
        而且不會有任何一個地方報錯。
        """
        card = page._new_form_card(
            [self.BRAND], [self._tag("retired-one", active=False)])
        self.assertIn("恢復", card)
        self.assertNotIn("先在下面建一個", card)

    def test_no_tags_at_all_still_says_create(self):
        card = page._new_form_card([self.BRAND], [])
        self.assertIn("先在下面建一個", card)


class BrandMustBeChosenBeforeSubmitTests(unittest.TestCase):
    """兩張建立表單的品牌下拉要 required，讓瀏覽器擋在送出之前。

    2026-09-07：那兩個下拉的預設狀態是沒有選（`<option value="">請選擇</option>`），
    而且不是 required。所以一個有權限的人填好名稱、忘了拉品牌、按下建立，
    請求會送出去，然後撞上端點那道 `not tenant_text.isdigit() or not _allowed(...)`
    ——而它回的是 `_forbidden()`，一個裸的權限錯誤。
    **看到它的人只會得到一個結論：我沒有權限做這件事。然後不再嘗試。**
    資料庫於是永遠是 0，而 0 看起來像沒有人想做——缺陷把自己的證據消滅掉。

    修法刻意選在瀏覽器層而不是伺服器層，理由是伺服器那一層已經有契約：
    `LiveDenyTests::test_a_missing_tenant_is_refused_the_same_way_as_a_stolen_one`
    要求「沒選」與「選了別家」回同一個結果，否則這支端點會變成品牌探測器。
    我第一版把伺服器端拆成兩種回應，**同時弄紅了那條與
    `test_creation_endpoints_check_the_tenant_they_were_handed`**——後者要求
    那兩行檢查留在端點函式裡，而我把它們抽進共用函式了。

    加 required 一個字元都沒動到那兩個契約：**送不出去的請求不需要伺服器回答**。
    瀏覽器會自己說「請選擇一個項目」，而那正是使用者需要知道的事。
    """

    def _cards(self):
        tenants = [FakeTenant(1, "甲品牌", "alpha"), FakeTenant(2, "乙品牌", "beta")]
        return page._new_tag_card(tenants), page._new_form_card(tenants, [])

    def test_both_brand_dropdowns_are_required(self):
        for card in self._cards():
            with self.subTest(card=card[:40]):
                self.assertIn('name="tenant_id" required', card,
                              "品牌下拉不是 required——忘記選就會送出去，"
                              "然後拿到一個看起來像「你沒有權限」的答案")

    def test_the_placeholder_option_is_still_there(self):
        """required 要生效，第一個選項的 value 必須是空的。

        少了這一條，一個把佔位選項拿掉的實作也會通過上面那條——
        而那時下拉會預設選中第一個真的品牌，使用者按下去就建到別家去了。
        **那比原本的問題嚴重。**
        """
        for card in self._cards():
            with self.subTest(card=card[:40]):
                self.assertIn('<option value="">', card,
                              "沒有空值的佔位選項，required 擋不住任何東西，"
                              "而且會預設選中第一個品牌")

    def test_the_server_side_contract_is_untouched(self):
        """反面：我沒有為了修畫面而動到伺服器那兩道契約。

        少了這一條，一個「加了 required 順便把伺服器檢查放寬」的改動也會通過
        上面兩條——而瀏覽器那一層是繞得過去的（curl 直接送空值）。
        """
        for name in TENANT_FROM_INPUT:
            with self.subTest(endpoint=name):
                block = body(name)
                self.assertIn("not _allowed(actor, int(tenant_text))", block)
                self.assertIn("return _forbidden()", block)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
