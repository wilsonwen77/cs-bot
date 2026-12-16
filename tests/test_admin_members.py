"""會員後台頁的守門測試：個資頁的權限、遮罩、跳脫與確認。

為什麼這一組測試以「讀原始碼」為主而不是打真的 HTTP：
    這些頁面要保證的是**結構性質**——每個端點都先查品牌再比對權限、
    每個個資欄位都經過跳脫、識別碼一律遮罩。這種性質用一兩個 HTTP 案例
    測不出來（測得到的是「這一條路徑當時是對的」），但用原始碼斷言可以
    釘住「所有路徑都是這樣寫的」。tests/test_service_hours_admin.py 的
    EndpointGuardTests 用的是同一招，2026-09-01 的 tenants/save IDOR
    就是這樣被擋在門外的。

純函式（遮罩、規則建議、長條寬度）另外用一般單元測試釘住行為。
"""
import asyncio
import ast
import pathlib
import re
import sys
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import admin_members
from app.admin_auth import Actor
from app.admin_members import (CONTACT_KINDS, _bar_percent, _confirm, _mask_contact,
                               _mask_external_id, _next_steps, router)

SOURCE = (ROOT / "app" / "admin_members.py").read_text(encoding="utf-8")

# 把每個端點的程式碼切出來，之後對「這一段」做斷言而不是對整個檔案——
# 對整檔斷言的話，某個端點漏掉檢查也會因為別的端點有寫而通過。
BLOCKS = {
    match.group(2): match.group(0)
    for match in re.finditer(r'@router\.(get|post)\("([^"]+)".*?(?=\n@router\.|\Z)',
                             SOURCE, re.S)
}

# 每個端點都要被這組測試涵蓋。少一個就代表有頁面沒有人守。
#
# ID_ADDRESSED 是「先查品牌再比對權限」那一族：權限檢查就寫在端點裡，
# 所以下面幾條測試直接對端點那一段程式碼斷言。
ID_ADDRESSED = {
    "/members/{member_id}": "_member_tenant",
    "/members/{member_id}/contact": "_member_tenant",
    "/members/{member_id}/consent": "_member_tenant",
    "/members/{member_id}/staff": "_member_tenant",
    "/members/{member_id}/tags": "_member_tenant",
    "/members/{member_id}/tags/{slug}/remove": "_member_tenant",
    "/forms/{form_id}": "_form_tenant",
}

# 標籤管理那一族走的是共同關卡 `_guard_tag`（回 (actor, row) 或 (None, 回應)），
# 沿用 admin_lottery._guard_lottery 與 admin_campaigns 的形狀。後者 2026-09-06 拆成兩支：
# `_guard_view`（登入→存在→歸屬，給唯讀的詳情頁）與 `_guard_act`（再加 supervisor/admin
# 角色，給核准／取消／預演）。分兩支的理由是逼新增端點的人選一個——
# 「這個端點是看還是做」——而不是讓預設值替他決定。標籤這一族目前只有「做」的端點，
# 所以一支關卡就夠；哪天加了唯讀的標籤詳情頁，就該比照拆開。
# 為什麼另立一族而不是也塞進 ID_ADDRESSED：那組斷言要求端點裡出現
# 「查品牌 → 比對 → _forbidden()」三行，而關卡族把那三行收進了關卡本身。
# 硬要它們長一樣，等於逼人把關卡拆回每個端點各抄一次——
# 那正是 2026-09-01 稽核抓到 IDOR 的形狀。
# 代價是關卡本身必須另外被證明會擋，所以有 test_the_tag_guard_really_denies。
GUARDED_BY_TAG_GUARD = {
    "/members/tags/{tag_id}/rename",
    "/members/tags/{tag_id}/active",
}

ALL_ENDPOINTS = (set(ID_ADDRESSED) | GUARDED_BY_TAG_GUARD
                 | {"/members", "/members/tags", "/brands", "/forms"})


def _function(name: str) -> str:
    """抓一個 def／async def 的整段程式碼（到下一個頂層定義為止）。"""
    match = re.search(rf"\n(?:async )?def {name}\(.*?(?=\n(?:async def |def |@router\.|_|# ---))",
                      SOURCE, re.S)
    assert match, f"找不到函式 {name}"
    return match.group(0)


def _without_comments(text: str) -> str:
    """去掉整行註解。註解裡出現的字不算「程式碼有做這件事」——
    否則一句「這裡不查 credentials」的註解會讓「不准查 credentials」的測試變紅。"""
    return "\n".join(line for line in text.splitlines() if not line.strip().startswith("#"))


class EndpointGuardTests(unittest.TestCase):
    """權限。會員頁顯示的是個資，這一組測試是它唯一的門。"""

    def test_a_every_endpoint_exists(self):
        paths = {route.path.removeprefix("/admin") for route in router.routes}
        self.assertEqual(paths, ALL_ENDPOINTS)
        self.assertEqual(set(BLOCKS), ALL_ENDPOINTS, "有端點沒有被切出來，斷言會落空")

    def test_every_endpoint_is_behind_login_and_role_check(self):
        for path, block in BLOCKS.items():
            with self.subTest(path=path):
                if path in GUARDED_BY_TAG_GUARD:
                    # 關卡族：登入與品牌歸屬都在 _guard_tag 裡，端點只負責
                    # 「沒過就把關卡給的回應原樣送出去」。關卡本身會不會擋，
                    # 由 test_the_tag_guard_really_denies 另外證明。
                    self.assertIn("await _guard_tag(request, csbot_admin, tag_id)", block,
                                  f"{path} 沒有走標籤關卡")
                    continue
                self.assertIn("_guard(csbot_admin)", block,
                              f"{path} 沒有先確認登入與 actor")
                self.assertTrue("_allowed(" in block or "_allowed_tenants(" in block,
                                f"{path} 沒有做品牌權限檢查")

    def test_the_tag_guard_really_denies(self):
        """關卡族的門是關著的：登入、找得到、是你家品牌的，三關缺一不可。

        沒有這一條的話，把 `_guard_tag` 改成永遠回 (actor, row) 也全綠——
        端點照樣「有呼叫關卡」，而 A 品牌的人改得動 B 品牌的標籤名稱。
        """
        guard = _function("_guard_tag")
        self.assertIn("_guard(csbot_admin)", guard, "關卡沒有先確認登入與 actor")
        self.assertIn("row is None or not _allowed(actor, row[\"tenant_id\"])", guard,
                      "關卡沒有拿資料庫那一列的 tenant_id 去比對權限")
        self.assertIn("return None, _forbidden()", guard)
        # 依據要是資料庫裡那一列，不是網址上的參數。
        self.assertIn("FROM member_tags WHERE id = $1", admin_members._TAG_OWNER)

    def test_tag_writes_take_the_brand_from_the_row_not_from_the_request(self):
        """寫入時的品牌與 slug 只能來自關卡查回來的那一列。

        若改成收表單上的 tenant_id，等於讓送出的人自己宣告他有權限——
        關卡驗了 A 標籤，實際寫的卻是 B 品牌，而畫面上完全看不出來。
        """
        for name in ("rename_member_tag", "set_member_tag_active"):
            with self.subTest(function=name):
                body = _without_comments(_function(name))
                self.assertIn('tenant_id=row["tenant_id"]', body)
                self.assertIn('slug=row["slug"]', body)
                self.assertNotIn("tenant_id: int = Form", body,
                                 f"{name} 讓表單自己指定品牌了")

    def test_the_shared_guards_really_deny(self):
        """上一條測的是「有呼叫」，這一條測「被呼叫的東西真的會擋」。

        兩條都要有：只測前者的話，把 _guard 改成永遠放行也會全綠。
        """
        guard = _function("_guard")
        self.assertIn("_login_page()", guard)
        self.assertIn("_forbidden()", guard)
        self.assertIn("_allowed(actor, t.id)", _function("_allowed_tenants"))

    def test_id_addressed_pages_look_up_the_tenant_before_checking_permission(self):
        """member_id／form_id 是流水號，網址上改個數字就是別人的顧客。

        所以順序必須是「先查這筆資料屬於哪個品牌 → 再比對 actor 的權限」。
        反過來（信任網址上的 tenant 參數）等於讓對方自己宣告他有權限。
        """
        for path, lookup in ID_ADDRESSED.items():
            with self.subTest(path=path):
                block = BLOCKS[path]
                self.assertIn(f"await {lookup}(request,", block,
                              f"{path} 沒有先查出這筆資料屬於哪個品牌")
                self.assertIn("not _allowed(actor, tenant_id)", block)
                self.assertIn("return _forbidden()", block)
                self.assertLess(block.index(lookup), block.index("_allowed(actor, tenant_id)"),
                                f"{path} 先檢查權限才查品牌，順序反了")

    def test_the_tenant_lookup_reads_the_row_itself(self):
        """權限檢查的依據要是資料庫裡那一列，不是網址上的參數。"""
        self.assertIn("SELECT tenant_id FROM members WHERE id = $1", _function("_member_tenant"))
        self.assertIn("SELECT tenant_id FROM forms WHERE id = $1", _function("_form_tenant"))

    def test_not_yours_and_not_found_look_identical(self):
        """不存在與沒有權限回同一個 _forbidden()。

        分成兩種回應等於免費送對方一台探測器：他可以用連號的 id 掃出
        「哪些會員存在」，而那本身就是可以拿去賣的資訊。
        """
        pattern = ("if tenant_id is None or not _allowed(actor, tenant_id):\n"
                   "        return _forbidden()")
        self.assertEqual(SOURCE.count(pattern), len(ID_ADDRESSED),
                         "有 id 定址的端點沒有把「不存在」與「不是你的」講成同一句話")

    def test_the_member_list_refuses_a_brand_you_cannot_see(self):
        """清單頁的 ?tenant= 參數也要擋，不能只是「忽略無效值顯示全部」。"""
        block = BLOCKS["/members"]
        self.assertIn("if tenant not in names:", block)
        self.assertIn("return _forbidden()", block)


class LiveDenyTests(unittest.TestCase):
    """真的送一個請求進去，證明門是關著的。

    上面那組是原始碼斷言（涵蓋所有路徑但不會執行），這一條是實際執行
    （只涵蓋一條路徑但真的跑過）。兩種都要：只有前者的話，一個
    import 錯誤或路由沒掛上都會讓「守門」變成一段沒人執行過的字。
    不需要資料庫——沒登入在碰到任何查詢之前就被擋下來了，這本身就是結論。
    """

    def test_an_anonymous_request_never_reaches_the_data(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app.admin_members import router as members_router

        app = FastAPI()
        app.include_router(members_router)
        client = TestClient(app)
        for path in ("/admin/members", "/admin/members/1", "/admin/members/tags",
                     "/admin/brands", "/admin/forms", "/admin/forms/1"):
            with self.subTest(path=path):
                response = client.get(path)
                # 沒登入時回的是登入頁（200 但內容是登入表單），
                # 而不是資料——關鍵是它沒有去碰 app.state.pool（本測試沒有 pool，
                # 真的走進查詢會是 AttributeError 而不是這個回應）。
                self.assertEqual(response.status_code, 200)
                self.assertIn("password", response.text.lower())

    def test_the_literal_tag_path_is_not_eaten_by_the_member_id_route(self):
        """/admin/members/tags 與 /admin/members/{member_id} 形狀一樣（三段）。

        FastAPI 按註冊順序比對，參數路由若先註冊，「tags」會被拿去轉 int，
        使用者收到一頁 422——而路由清單、log、openapi 全部看起來正常。
        上面那條測試順帶蓋到這件事（422 不會是登入頁），這裡把它講明：
        比對的是「字面路徑的註冊順序在前」，改動檔案順序時才看得懂為什麼紅。
        """
        from app.admin_members import router as members_router
        paths = [route.path for route in members_router.routes]
        self.assertLess(paths.index("/admin/members/tags"),
                        paths.index("/admin/members/{member_id}"),
                        "字面路徑註冊在參數路由後面，/admin/members/tags 會回 422")


class PrivacyTests(unittest.TestCase):
    """個資顯示到剛好夠工作為止。後台會被截圖，攤開的東西收不回來。"""

    def test_external_ids_are_always_masked_in_the_rendering_path(self):
        """外部識別碼只能以遮罩形態進到 HTML。

        **第一版有洞，而且是實測抓到的。** 它用正則掃 f-string 樣板裡的槽位
        （`{...}`），所以只看得到寫在字串插值裡的那些。把第 170 行那個
        `return html.escape(_mask_external_id(...))` 改成不遮罩直接印，
        51 條測試全綠——一個原封不動的 LINE userId 就這樣進了 HTML。

        現在改成走 AST：找出每一個讀 `external_user_id` 的地方，
        然後要求它外面包著遮罩呼叫。樣板內外都掃得到，因為看的是語法樹
        不是字串長相。
        """
        tree = ast.parse(SOURCE)

        # 每個讀取 external_user_id 的節點：r['external_user_id']、
        # row.get("external_user_id")、member['external_user_id'] 都算。
        def reads_the_id(node) -> bool:
            if isinstance(node, ast.Subscript):
                return getattr(node.slice, "value", None) == "external_user_id"
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                return (node.func.attr == "get"
                        and any(getattr(a, "value", None) == "external_user_id"
                                for a in node.args))
            return False

        # 包在遮罩呼叫裡的那些。
        masked = set()
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call)
                    and getattr(node.func, "id", "").startswith("_mask")):
                continue
            for inner in ast.walk(node):
                if reads_the_id(inner):
                    masked.add((inner.lineno, inner.col_offset))

        bare = [
            f"第 {node.lineno} 行"
            for node in ast.walk(tree)
            if reads_the_id(node)
            and (node.lineno, node.col_offset) not in masked
        ]
        self.assertEqual(bare, [], (
            "這些地方讀了 external_user_id 卻沒有經過遮罩就用掉了："
            f"{bare}。後台會被截圖，攤開的東西收不回來。"))

    def test_the_member_list_never_even_selects_the_contact_values(self):
        """清單頁只需要「有沒有留」，所以電話與 Email 根本不查出來。

        少查一個欄位比多寫一段小心處理可靠：沒查出來的值不可能被印出去。
        """
        from app.admin_members import _MEMBER_LIST
        self.assertIn("AS has_contact", _MEMBER_LIST)
        self.assertIsNone(re.search(r"m\.contact_phone\s*,", _MEMBER_LIST),
                          "清單頁把電話查出來了")
        self.assertIsNone(re.search(r"m\.contact_email\s*,", _MEMBER_LIST),
                          "清單頁把 Email 查出來了")

    def test_contact_values_are_masked_by_default_and_escaped_always(self):
        """聯絡方式的原值只准拿來問「有沒有留」，要現出來就得先遮罩再跳脫。

        **舊版是一句整檔字串比對**：`assertIn("html.escape(_mask_contact(value))", SOURCE)`。
        它擋得住「把遮罩拿掉」——那一行會從檔案裡消失，assertIn 當場落空。
        擋不住的是另一種：**遮罩留著、旁邊另外再印一次原值**。
        那一行原封不動地還在檔案裡，所以 assertIn 永遠是真的，
        而一個完整的電話號碼已經進了 HTML。

        這跟同一天 external_user_id 那條護欄被實測抓到的洞是同一族：
        比對字串長相的護欄只看得見它被叮囑要看的那一處，
        看不見旁邊新開的第二條路。

        所以改成走語法樹：先找出讀到聯絡欄位的節點，把接住它的變數標成原值，
        再要求原值的每一次使用都包在遮罩呼叫裡、外面還有一層跳脫。
        唯一放行的用途是判斷真假（`if not value: continue`）——
        那不會把任何一個字送進 HTML。

        掃不到的邊界要自己講明，不要讓人以為這條護欄比實際範圍大：
        `reveal_contact` 走的是 `SELECT ... AS value`，它讀的鍵不是聯絡欄位名，
        所以不在這條的視線裡。那是刻意的——那支端點的職責就是把完整值交出去，
        守它的是「先寫稽核再給值」與 `_private_page`，見本檔另外兩條測試。
        """
        tree = ast.parse(SOURCE)
        parent = {child: node for node in ast.walk(tree)
                  for child in ast.iter_child_nodes(node)}

        # 欄位名直接讀 CONTACT_KINDS，不在測試裡另抄一份字串：
        # 抄一份的那天起，新增第四種聯絡方式就會安靜地不被這條看見。
        columns = {column for _label, column, _sql in CONTACT_KINDS.values()}

        def bindings(node):
            """回傳 (綁定的來源運算式, 綁定目標)。只認 for 與 = 這兩種。"""
            if isinstance(node, (ast.For, ast.AsyncFor)):
                return node.iter, [node.target]
            if isinstance(node, ast.Assign):
                return node.value, node.targets
            return None, []

        def names_in(node):
            return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}

        def bind(collection, targets):
            for target in targets:
                collection |= names_in(target)

        # 哪些變數會被拿去當索引鍵。認的是「從 CONTACT_KINDS 拆出來」這件事，
        # 不是一份寫死的名字清單——寫死的清單認不得改名，
        # 而 tests/test_tenant_use_points.py 已經吃過一次「只認得列出來的那幾個」的虧。
        keys: set[str] = set()
        for node in ast.walk(tree):
            value, targets = bindings(node)
            if value is not None and "CONTACT_KINDS" in names_in(value):
                bind(keys, targets)
        for node in ast.walk(tree):
            # 第二輪是為了 `entry = CONTACT_KINDS.get(kind)` 之後那句
            # `label, _column, sql = entry`——名字要再轉一手才落地。
            value, targets = bindings(node)
            if isinstance(value, ast.Name) and value.id in keys:
                bind(keys, targets)

        def reads_contact(node) -> bool:
            """這個節點是不是在讀某一位顧客的聯絡方式原值。"""
            if isinstance(node, ast.Subscript):
                container, key = node.value, node.slice
            elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                  and node.func.attr == "get" and node.args):
                container, key = node.func.value, node.args[0]
            else:
                return False
            # 讀 CONTACT_KINDS 自己讀到的是欄位名與 SQL，不是任何人的號碼。
            if isinstance(container, ast.Name) and container.id == "CONTACT_KINDS":
                return False
            if isinstance(key, ast.Constant):
                return key.value in columns
            return isinstance(key, ast.Name) and key.id in keys

        def ancestors(node):
            while node in parent:
                node = parent[node]
                yield node

        def only_tested(node) -> bool:
            """這次使用是不是只拿來問「有沒有值」。這種用法一個字都不會進 HTML。"""
            for up in ancestors(node):
                if isinstance(up, (ast.UnaryOp, ast.BoolOp, ast.Compare)):
                    continue
                return isinstance(up, (ast.If, ast.IfExp, ast.While, ast.Assert))
            return False

        # 一個函式一個帳，因為 `value` 這種名字在別的函式裡是別的東西：
        # reveal_contact 的 value 來自 `SELECT ... AS value`，跟這裡的原值無關，
        # 全檔混在一起算的話那一條會被誤報成裸露。
        bare, guarded = [], []
        for func in ast.walk(tree):
            if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            tainted: set[str] = set()
            for node in ast.walk(func):
                value, targets = bindings(node)
                if value is None or not any(reads_contact(n) for n in ast.walk(value)):
                    continue
                bind(tainted, targets)
            for node in ast.walk(func):
                # 兩種形態都要看：接進變數再用（held），以及直接寫在樣板裡（inline）。
                held = (isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
                        and node.id in tainted)
                inline = reads_contact(node) and any(
                    isinstance(up, ast.JoinedStr) for up in ancestors(node))
                if not (held or inline) or only_tested(node):
                    continue
                wrappers = [getattr(up.func, "id", None) or getattr(up.func, "attr", None) or ""
                            for up in ancestors(node) if isinstance(up, ast.Call)]
                where = f"{func.name}() 第 {node.lineno} 行"
                if any(w.startswith("_mask") for w in wrappers) and "escape" in wrappers:
                    guarded.append(where)
                else:
                    bare.append(where)

        offenders = sorted(set(bare))
        self.assertEqual(offenders, [], (
            f"這些地方把顧客的聯絡方式原值直接用掉了（沒遮罩，或沒跳脫）：{offenders}。"
            "完整值只能從 reveal_contact 出去，因為只有那一條會先把"
            "「誰、看了誰的、哪一種」寫進稽核紀錄。"))

        # 掃描器自己失效的話，上面那句會空得很安穩——找到 0 個讀取點的掃描器，
        # 跟一條永遠成立的斷言長得一模一樣。這正是同一天
        # tests/test_tenant_use_points.py 補上自我檢查的理由。
        self.assertTrue(guarded, (
            "掃描器沒有看到任何一個被遮罩的聯絡方式原值，代表它已經認不得"
            "CONTACT_KINDS 或會員頁的形狀了——這時候上面那句「沒有裸露」是空的。"))

    def test_the_member_page_has_no_way_to_unfold_the_full_value_in_place(self):
        """完整值不准用 <details>（或任何純畫面折疊）藏在會員頁上。

        折疊只發生在瀏覽器裡：值在頁面送出的那一刻就已經離開伺服器了，
        「他點開了」是猜的，而檢視原始碼的人拿得到值卻不留痕跡。
        完整值必須要另外送一次請求才拿得到，那一次才有資格被記成「看過」。
        """
        page = BLOCKS["/members/{member_id}"]
        self.assertNotIn("<details>", page, "完整聯絡方式又被折在頁面裡了")
        self.assertIn("action='/admin/members/{member_id}/contact'", page,
                      "會員頁沒有把「顯示完整」指向那個會留紀錄的端點")

    def test_personal_fields_are_escaped(self):
        """顧客可控的欄位進 HTML 之前一律跳脫。

        只檢查「這一行有 HTML 標籤」的插值——那才是會被瀏覽器當標記解讀的地方。
        白名單裡的東西都會讓值安全落地：html.escape、遮罩、URL 編碼，
        或是把值交給另一個自己會跳脫的函式。
        """
        safe = ("html.escape", "_mask", "quote(", "_confirm", "_member_label")
        fields = ("display_name", "join_source", "'title'", "'prompt'", "'name'",
                  "e['source']", "'event_type'", "'channel'", "'kind'", "'slug'")
        for line in SOURCE.splitlines():
            if "<" not in line:
                continue
            for slot in re.findall(r"\{[^{}]*\}", line):
                if not any(field in slot for field in fields):
                    continue
                with self.subTest(slot=slot):
                    self.assertTrue(any(marker in slot for marker in safe),
                                    f"顧客可控的值沒有跳脫就進 HTML：{slot}")

    def test_page_titles_are_escaped_by_the_shared_layout(self):
        """頁面標題（例如表單名稱）沒有在這裡跳脫，是因為 admin._page 自己會跳脫。

        這一條測試存在的理由：上一條測試刻意放過標題那一行，
        而「放過它」只有在這個前提成立時才安全——所以把前提也釘住。
        """
        admin_source = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")
        self.assertIn("<title>{html.escape(title)}", admin_source)

    def test_the_member_page_is_not_cached(self):
        """整頁都是個資，不該被瀏覽器或中間層留下來。"""
        self.assertIn("_private_page(", BLOCKS["/members/{member_id}"])
        self.assertIn("_private_page(", BLOCKS["/forms/{form_id}"])
        # 完整聯絡方式那一頁整頁只有一個個資，更不能被留在快取裡。
        self.assertIn("_private_page(", BLOCKS["/members/{member_id}/contact"])

    def test_the_brand_overview_never_reads_line_credentials(self):
        """官方帳號名稱只要 label，不要 credentials（裡面是 LINE 憑證）。"""
        block = BLOCKS["/brands"]
        self.assertIn("SELECT id, tenant_id, kind, label FROM tenant_channels", block)
        self.assertNotIn("credentials", _without_comments(block))


PHONE = "0912345678"
EMAIL = "wilson@example.com"
LANDLINE = "0223456789"
BRAND_ID = 7


class FakeConn:
    """會員頁與稽核寫入會用到的那幾句 SQL，照內容分派。

    不用「問什麼都回同一包」的假物件：那種假物件在查詢被改掉之後仍然全綠，
    測到的就只剩「程式沒有爆炸」。這裡查到沒預期的 SQL 會直接叫出來。
    """

    def __init__(self, member, *, audit_fails=False):
        self.member = member
        self.audit_fails = audit_fails
        self.audit_rows = []      # 寫進 admin_audit_logs 的參數
        self.contact_reads = []   # 真的去撈完整聯絡方式的次數

    async def fetchval(self, sql, *args):
        if "model_used = 'memory-card'" in sql:
            # 顧客卡那句（T-3）。這裡只驗 SQL 帶了牆，**不驗參數傳對**——
            # SQL 一字不動、只把 $2 換成別家品牌，這裡照樣過（那正是 2026-09-06 早上
            # 知識缺口頁那個假綠的形狀）。參數傳錯的情況由
            # test_admin_member_card_live.py 的 test_b／test_c 用真資料擋。
            assert "mb.tenant_id = $2" in sql, sql
            return None
        assert "SELECT tenant_id FROM members" in sql, sql
        return self.member["tenant_id"]

    async def fetchrow(self, sql, *args):
        if "FROM handoffs h" in sql:
            # 曾轉人工的統計（T-3）。同上：只驗 SQL 帶了牆、不驗參數傳對，
            # 參數傳錯由 test_admin_member_card_live.py 的 test_b／test_c 擋。
            assert "mb.tenant_id = $2" in sql, sql
            return {"handoffs": 0, "urgings": 0, "last_at": None}
        if "AS value" not in sql:          # 一人一頁那句
            return dict(self.member)
        # 完整聯絡方式那句一定要連 tenant_id 一起查——這是權限之外的第二道牆。
        assert "tenant_id = $2" in sql, sql
        column = next(c for c in ("contact_phone", "contact_email", "contact_landline")
                      if f"{c} AS value" in sql)
        self.contact_reads.append(column)
        assert "external_user_id" not in sql, "揭露頁不需要識別碼，不要順手撈出來"
        if args[1] != self.member["tenant_id"]:
            return None
        return {"value": self.member[column],
                "display_name": self.member["display_name"]}

    async def fetch(self, sql, *args):
        if "member_events" in sql:
            return []
        if "FROM member_tags WHERE tenant_id" in sql:
            return []
        if "member_tag_links" in sql or "form_responses" in sql:
            return []
        raise AssertionError(f"沒預期到的查詢：{sql}")

    async def execute(self, sql, *args):
        assert "admin_audit_logs" in sql, sql
        if self.audit_fails:
            raise RuntimeError("稽核資料庫掛了")
        self.audit_rows.append(args)
        return "INSERT 0 1"

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False


class FakePool:
    def __init__(self, conn):
        self._conn = conn

    def acquire(self):
        return self._conn


def _member(**over) -> dict:
    base = {
        "id": 42, "tenant_id": BRAND_ID, "channel": "line", "channel_account_id": 3,
        "external_user_id": "U0123456789abcdef", "display_name": "王小明",
        "join_source": "qr", "joined_at": datetime(2026, 2, 1, tzinfo=timezone.utc),
        "last_seen_at": datetime(2026, 9, 3, tzinfo=timezone.utc), "is_blocked": False,
        "blocked_at": None, "consent_version": "v1",
        "consent_at": datetime(2026, 2, 1, tzinfo=timezone.utc),
        "contact_phone": PHONE, "contact_email": EMAIL, "contact_landline": LANDLINE,
        "kind": "member",
    }
    base.update(over)
    return base


def _actor(**over) -> Actor:
    """一個只管得到 BRAND_ID 的客服。

    刻意不用 admin：admin 對每個品牌都放行，用它做測試會讓品牌牆
    整段沒被走到，而那正是這裡最需要證明還在的東西。
    """
    fields = {"user_id": 3, "username": "amy", "display_name": "小美",
              "role": "agent", "tenant_ids": frozenset({BRAND_ID})}
    fields.update(over)
    return Actor(**fields)


def _request(conn, path: str):
    tenants = SimpleNamespace(all=lambda: [SimpleNamespace(id=BRAND_ID, name="尋易")])
    return SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(pool=FakePool(conn), tenants=tenants)),
        url=SimpleNamespace(path=path),
        client=SimpleNamespace(host="10.0.0.9"))


def _detail(conn, actor):
    request = _request(conn, "/admin/members/42")
    with patch.object(admin_members, "_authed", return_value=True), \
         patch.object(admin_members, "actor_from_token", return_value=actor):
        return asyncio.run(admin_members.member_detail(
            42, request, notice="", error="", csbot_admin="x"))


def _reveal(conn, actor, kind):
    request = _request(conn, "/admin/members/42/contact")
    with patch.object(admin_members, "_authed", return_value=True), \
         patch.object(admin_members, "actor_from_token", return_value=actor):
        return asyncio.run(admin_members.reveal_contact(
            42, request, kind=kind, csbot_admin="x"))


class ContactDisclosureTests(unittest.TestCase):
    """「誰看了誰的個資」要答得出來，而且答案要是真的。

    這一組的存在理由：先前完整電話是隨頁面一起送出去、由 <details> 決定顯不顯示。
    在那種寫法下，稽核就算記了也是假的——不點開的人（檢視原始碼、存整頁）
    一樣拿得到值卻不留痕跡。所以第一條測的不是「有沒有寫稽核」，
    而是「完整值到底有沒有離開伺服器」。那一條不成立，後面全部都只是裝飾。
    """

    def test_the_full_contact_values_never_reach_the_member_page(self):
        """整組的地基：完整電話不在頁面 HTML 裡，遮罩版才在。"""
        conn = FakeConn(_member())
        body = _detail(conn, _actor()).body.decode()
        for value in (PHONE, EMAIL, LANDLINE):
            with self.subTest(value=value):
                self.assertNotIn(value, body,
                                 "完整聯絡方式還是跟著頁面送出去了——"
                                 "那代表點不點開它都已經在瀏覽器裡，稽核記的是假的")
        self.assertIn("678", body, "遮罩版也不見了，客服連尾號都對不了")
        self.assertEqual(conn.contact_reads, [], "頁面不該去撈完整值")

    def test_the_page_offers_a_button_that_actually_asks_the_server(self):
        conn = FakeConn(_member())
        body = _detail(conn, _actor()).body.decode()
        self.assertIn("action='/admin/members/42/contact'", body)
        self.assertIn("method='post'", body)
        for kind in CONTACT_KINDS:
            with self.subTest(kind=kind):
                self.assertIn(f"value='{kind}'", body)

    def test_looking_at_a_full_number_records_who_looked_at_whose_which(self):
        """稽核那一列要答得出四件事：誰、看了誰、什麼時候、哪一種。"""
        conn = FakeConn(_member())
        response = _reveal(conn, _actor(), kind="phone")
        self.assertIn(PHONE, response.body.decode(), "按了之後反而看不到號碼")
        self.assertEqual(len(conn.audit_rows), 1, "看了完整電話卻沒有留下紀錄")
        user_id, username, role, action, path, status, ip = conn.audit_rows[0]
        self.assertEqual(user_id, 3)                 # 誰（帳號 id）
        self.assertEqual(username, "amy")            # 誰（看得懂的那一欄）
        self.assertEqual(role, "agent")
        self.assertEqual(path, "/admin/members/42/contact")   # 看了誰
        self.assertEqual(action, "VIEW_CONTACT:phone")        # 哪一種
        self.assertEqual(status, 200)
        self.assertEqual(ip, "10.0.0.9")

    def test_each_kind_is_recorded_as_a_different_kind(self):
        """三種聯絡方式要分得出來。全部記成「看了聯絡方式」等於沒記——
        顧客問的是「誰看了我的手機」，不是「誰碰過我的檔案」。"""
        seen = {}
        for kind in CONTACT_KINDS:
            conn = FakeConn(_member())
            _reveal(conn, _actor(), kind=kind)
            seen[kind] = conn.audit_rows[0][3]
        self.assertEqual(len(set(seen.values())), len(CONTACT_KINDS), seen)

    def test_when_is_stamped_by_the_database_not_by_the_caller(self):
        """「什麼時候」不靠呼叫端傳時間——傳進來的時間是可以造假的。"""
        schema = (ROOT / "sql" / "006-admin-rbac.sql").read_text(encoding="utf-8")
        self.assertIn("created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()", schema)

    def test_no_number_is_handed_over_when_the_audit_write_fails(self):
        """稽核寫不進去就不給看。

        反過來（先給值、稽核失敗只寫 log）看起來比較體貼，但那正好就是
        這支端點要修的那個洞：有人看過而查不到。
        """
        conn = FakeConn(_member(), audit_fails=True)
        response = _reveal(conn, _actor(), kind="phone")
        self.assertEqual(response.status_code, 303)
        self.assertNotIn(PHONE, str(dict(response.headers)))
        self.assertNotIn(PHONE, response.body.decode())

    def test_the_audit_is_written_before_the_value_is_rendered(self):
        """上一條測行為，這一條測順序——順序反了在正常情況下測不出差別。"""
        body = _function("reveal_contact")
        self.assertLess(body.index("await audit("), body.index("_private_page("),
                        "先把號碼交出去才寫稽核，那寫失敗時就是「看了沒紀錄」")

    def test_a_member_from_a_brand_you_cannot_see_is_refused_silently(self):
        conn = FakeConn(_member())
        response = _reveal(conn, _actor(tenant_ids=frozenset({99})), kind="phone")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(conn.contact_reads, [], "沒有權限卻還是去撈了號碼")
        self.assertEqual(conn.audit_rows, [])

    def test_an_unknown_kind_never_becomes_a_query(self):
        """kind 是外面送進來的字串。三種以外一律擋，而且擋在查詢之前。"""
        conn = FakeConn(_member())
        response = _reveal(conn, _actor(), kind="password_hash")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(conn.contact_reads, [])
        self.assertEqual(conn.audit_rows, [])

    def test_the_kind_is_chosen_from_a_whitelist_not_pasted_into_sql(self):
        for kind, (_label, _column, sql) in CONTACT_KINDS.items():
            with self.subTest(kind=kind):
                self.assertNotIn("{", sql, "SQL 裡有插值——欄位名不能是拼出來的")
                self.assertIn("tenant_id = $2", sql, "少了品牌牆這道第二道牆")
        body = _function("reveal_contact")
        self.assertIn("CONTACT_KINDS.get(kind)", body)
        self.assertNotIn(".format(", body)

    def test_a_customer_with_nothing_on_file_is_not_recorded_as_a_view(self):
        """什麼都沒看到就不寫「看過」——這張表要能回答「誰看到了什麼」，
        混進一堆沒看到東西的列只會讓它更難讀。那一次請求本身仍然被
        app/main.py 的中介層記成一筆後台 POST，追得到有人來按過。"""
        conn = FakeConn(_member(contact_phone=None))
        response = _reveal(conn, _actor(), kind="phone")
        self.assertEqual(response.status_code, 303)
        self.assertEqual(conn.audit_rows, [])

    def test_the_revealed_value_is_escaped(self):
        """聯絡方式是自由文字欄位，裡面可能有任何東西。"""
        conn = FakeConn(_member(contact_phone="<script>alert(1)</script>"))
        body = _reveal(conn, _actor(), kind="phone").body.decode()
        self.assertNotIn("<script>alert", body)
        self.assertIn("&lt;script&gt;", body)

    def test_the_audit_reuses_the_existing_table_instead_of_starting_a_second_one(self):
        """稽核只有一份。分兩個地方存的話，事後追查要先記得翻兩本帳。"""
        self.assertIn("from .admin_auth import audit", SOURCE)
        # 看真正會被送到資料庫的字串常數，不看整份原始碼：解釋「為什麼不自己
        # 開一張表」的註解裡就含有 CREATE TABLE 這幾個字，而那句解釋正是
        # 這條測試存在的理由——用字串比對整份檔案，等於禁止自己說明自己。
        statements = [
            node.value.upper()
            for node in ast.walk(ast.parse(SOURCE))
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        ]
        for forbidden in ("CREATE TABLE", "INSERT INTO"):
            offenders = [s[:60] for s in statements if forbidden in s]
            self.assertEqual(offenders, [],
                             f"這個檔案自己寫了 {forbidden}：{offenders}")


class DestructiveActionTests(unittest.TestCase):
    def test_removing_a_tag_asks_first(self):
        """撕標會改變分眾名單，而分眾名單是拿去打擾真人的。"""
        block = BLOCKS["/members/{member_id}"]
        self.assertIn("/tags/{quote(t['slug'])}/remove", block)
        self.assertIn("_confirm(", block, "移除標籤沒有 confirm")
        self.assertIn("確定要移除標籤", block)

    def test_the_confirmation_cannot_be_broken_out_of(self):
        """單引號要先做 JS 轉義、再做 HTML 轉義，順序反了就是注入點。"""
        body = _function("_confirm")
        self.assertLess(body.index(r"""replace("'", "\\'")"""), body.index("html.escape"))
        attr = _confirm("刪掉 'x' 嗎？")
        self.assertTrue(attr.startswith('onsubmit="return confirm(\''))
        self.assertNotIn("'x'", attr)

    def test_writes_check_permission_too(self):
        """按鈕只是畫面，POST 是誰都能自己發的。"""
        for path in ("/members/{member_id}/tags", "/members/{member_id}/tags/{slug}/remove"):
            with self.subTest(path=path):
                self.assertIn("return _forbidden()", BLOCKS[path])


class MaskingTests(unittest.TestCase):
    def test_only_four_characters_survive_on_each_side(self):
        self.assertEqual(_mask_external_id("U0123456789abcdef"), "U012…cdef")

    def test_short_identifiers_are_hidden_completely(self):
        # 八碼以內留前後四碼等於整串照印，所以短的一律全遮。
        self.assertEqual(_mask_external_id("U1234567"), "••••")

    def test_missing_identifier_reads_as_a_dash_not_as_an_error(self):
        self.assertEqual(_mask_external_id(None), "—")
        self.assertEqual(_mask_external_id("   "), "—")

    def test_a_phone_number_keeps_only_its_last_three_digits(self):
        masked = _mask_contact("0912345678")
        self.assertTrue(masked.endswith("678"))
        self.assertNotIn("0912", masked)
        self.assertNotIn("345", masked)

    def test_an_email_keeps_the_domain_and_one_letter(self):
        masked = _mask_contact("wilson@example.com")
        self.assertTrue(masked.startswith("w"))
        self.assertTrue(masked.endswith("@example.com"))
        self.assertNotIn("wilson", masked)

    def test_no_contact_means_empty_not_a_fake_value(self):
        self.assertEqual(_mask_contact(None), "")
        self.assertEqual(_mask_contact(""), "")


class NextStepTests(unittest.TestCase):
    """下一步建議是規則不是 AI，所以它可以被釘死。"""

    NOW = datetime(2026, 9, 4, 12, 0, tzinfo=timezone.utc)

    def _member(self, **over) -> dict:
        base = {
            "is_blocked": False,
            "contact_phone": "0912345678",
            "contact_email": None,
            "contact_landline": None,
            "consent_version": "v1",
            "joined_at": self.NOW - timedelta(days=200),
            "last_seen_at": self.NOW - timedelta(days=1),
        }
        base.update(over)
        return base

    def _texts(self, member, tags=({"slug": "vip"},)):
        return [text for _cls, text in _next_steps(member, tags=list(tags), now=self.NOW)]

    def test_the_action_advice_comes_from_the_shared_rule_not_a_second_copy(self):
        """行動建議只有一份規則，住在 app/member_activity。

        後台自己再寫一套的話，同一位顧客在兩個畫面會被建議做不同的事，
        而兩套各自都「看起來對」——沒有人會發現它們早就對不上了。
        """
        body = _function("_next_steps")
        self.assertIn("member_activity.suggest_next_action(", body)
        # 也不准偷偷複製門檻數字：喚回是幾天由 member_activity 說了算。
        self.assertNotIn("timedelta", SOURCE)

    def test_a_healthy_member_gets_one_reassuring_line_not_an_empty_box(self):
        steps = _next_steps(self._member(), tags=[{"slug": "vip"}], now=self.NOW)
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0][0], "pill ok")

    def test_no_contact_suggests_asking_for_one(self):
        texts = self._texts(self._member(contact_phone=None, contact_email=None))
        self.assertTrue(any("聯絡方式" in t for t in texts), texts)

    def test_a_quiet_member_is_suggested_for_win_back(self):
        texts = self._texts(self._member(last_seen_at=self.NOW - timedelta(days=45)))
        self.assertTrue(any("喚回" in t for t in texts), texts)

    def test_a_member_quiet_for_29_days_is_left_alone(self):
        # 門檻是 30 天；29 天就催會讓這一格永遠有東西，而永遠有東西等於沒有訊號。
        texts = self._texts(self._member(last_seen_at=self.NOW - timedelta(days=29)))
        self.assertFalse(any("喚回" in t for t in texts), texts)

    def test_a_blocked_member_is_flagged_first_and_in_warning_colour(self):
        steps = _next_steps(self._member(is_blocked=True), tags=[{"slug": "vip"}],
                            now=self.NOW)
        self.assertIn("封鎖", steps[0][1])
        self.assertEqual(steps[0][0], "pill warn")

    def test_an_untagged_member_is_told_segmentation_cannot_find_him(self):
        texts = self._texts(self._member(), tags=[])
        self.assertTrue(any("標籤" in t for t in texts), texts)

    def test_missing_consent_is_surfaced(self):
        texts = self._texts(self._member(consent_version=None))
        self.assertTrue(any("同意" in t for t in texts), texts)

    def test_the_suggestions_come_from_rules_not_from_a_model(self):
        """接模型的話，這一格每開一頁就燒一次錢，而且沒有人能複述它為什麼這樣說。"""
        self.assertNotIn("llm", SOURCE.split('"""', 2)[2])
        self.assertIn("這是**規則**不是 AI", _function("_next_steps"))


class ChartTests(unittest.TestCase):
    def test_bars_are_percentages_not_a_javascript_library(self):
        self.assertNotIn("<script", SOURCE)
        self.assertNotIn("cdn.", SOURCE)
        self.assertIn("width:{pct}%", SOURCE)

    def test_a_bar_with_no_votes_is_empty_not_a_crash(self):
        self.assertEqual(_bar_percent(0, 0), 0)
        self.assertEqual(_bar_percent(0, 10), 0)

    def test_a_bar_is_proportional(self):
        self.assertEqual(_bar_percent(1, 4), 25)
        self.assertEqual(_bar_percent(4, 4), 100)

    def test_one_vote_among_thousands_still_shows(self):
        # 四捨五入成 0 的話，有票跟沒票在畫面上長得一模一樣。
        self.assertEqual(_bar_percent(1, 1000), 1)


class CustomerCardTests(unittest.TestCase):
    """會員頁顧客卡（T-3 之 1）。行為在 test_admin_member_card_live.py 用真資料庫驗，
    這裡守的是兩個不能靠跑一次就看出來的形狀。"""

    def test_the_card_never_branches_on_a_brand_name(self):
        """判不出來時的提示對每個品牌都成立，不可用 slug 分岔。

        用品牌名判斷「哪些算特例」的話，第五個品牌上線時這行不會報錯，只會默默把它
        歸到另一類——跟 2026-09-06 早上修掉的寫死歡迎詞是同一種病。
        """
        import ast
        import pathlib
        src = (pathlib.Path(__file__).resolve().parents[1] / "app" / "admin_members.py"
               ).read_text(encoding="utf-8")
        tree = ast.parse(src)
        names = {"member_detail", "_card_value_html", "_handoff_stats_html",
                 "_customer_card_of", "_handoff_stats_of"}
        literals = [
            node.value for fn in ast.walk(tree)
            if isinstance(fn, (ast.AsyncFunctionDef, ast.FunctionDef)) and fn.name in names
            for node in ast.walk(fn)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        ]
        offenders = [s for s in literals
                     if any(brand in s.lower() for brand in ("uttec", "fit-notes", "60b", "尋易"))]
        self.assertEqual([], offenders, "顧客卡的顯示邏輯寫死了品牌名")

    def test_the_hint_says_it_is_keyword_matching(self):
        # 提示要講真相：這是關鍵詞比對不是理解。客服知道之後才會自己去翻對話。
        self.assertIn("關鍵詞", admin_members.CARD_UNDETERMINED_HINT)
        self.assertNotIn(admin_members.CARD_UNDETERMINED, admin_members.CARD_UNDETERMINED_HINT)

    def test_both_card_queries_carry_the_tenant(self):
        # 同一個 external_user_id 在兩個品牌是兩個顧客，少了 tenant_id 隔壁家的資料就混進來。
        for sql in (admin_members._LATEST_CARD_SQL, admin_members._HANDOFF_STATS_SQL):
            self.assertIn("mb.id = $1", sql)
            self.assertIn("mb.tenant_id = $2", sql, "少了品牌牆：只用 member_id 定址的話，"
                          "任何知道編號的人都拿得到別家品牌的卡")


class MemberStateCardTests(unittest.TestCase):
    """節點2：會員卡五要素之「內外部標記」與「階段」。

    這兩項的資料本來就查得到（members.kind、suggest_next_action 已算出的階段），
    只是沒有露到畫面上。這一組釘住「露出來了」而且「階段跟著規則引擎走、
    不是頁面自己另算一套」。階段的渲染測試用封鎖會員（規則第一分支、與時間無關），
    另加一條固定時鐘的單元測試，避免測試跟著牆上時鐘在不同日子變色。
    """

    def test_an_internal_staff_member_is_marked_on_the_card(self):
        conn = FakeConn(_member(kind="staff"))
        body = _detail(conn, _actor()).body.decode()
        self.assertIn("內部人員", body,
                      "會員是內部人員（members.kind=staff）卻沒在卡上標出來，"
                      "客服會把自己人當一般顧客追")

    def test_an_ordinary_member_is_not_marked_internal(self):
        conn = FakeConn(_member(kind="member"))
        body = _detail(conn, _actor()).body.decode()
        self.assertNotIn("內部人員", body,
                         "一般顧客被標成內部人員：那會讓他被健檢排除、群發漏掉")
        self.assertIn("一般顧客", body)

    def test_the_stage_is_shown_and_follows_the_blocked_branch(self):
        # 封鎖是規則引擎的第一分支，與 last_seen／現在幾點都無關，
        # 所以這條不會在某個日子突然變色。
        conn = FakeConn(_member(is_blocked=True,
                                blocked_at=datetime(2026, 9, 1, tzinfo=timezone.utc)))
        body = _detail(conn, _actor()).body.decode()
        self.assertIn("封鎖中", body,
                      "沒有把「他在哪個階段」露出來——五要素缺一角")

    def test_member_stage_maps_the_rule_output_with_a_fixed_clock(self):
        # 用固定的 now，證明階段是從 suggest_next_action 的判定映射來的，
        # 不是頁面另算一套；也不吃真實時鐘。
        now = datetime(2026, 9, 30, tzinfo=timezone.utc)
        dormant = _member(last_seen_at=datetime(2026, 7, 1, tzinfo=timezone.utc))
        self.assertEqual(admin_members._member_stage(dormant, tags=[], now=now),
                         "沉睡待喚回")
        active = _member(last_seen_at=datetime(2026, 9, 20, tzinfo=timezone.utc))
        self.assertEqual(admin_members._member_stage(active, tags=[], now=now),
                         "活躍觀察")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
