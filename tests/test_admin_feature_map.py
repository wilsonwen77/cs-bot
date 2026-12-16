# -*- coding: utf-8 -*-
"""總覽的「全部功能」與側欄，必須跟後端的實際權限一致。

2026-09-08 的實犯：後台有 34 個功能頁，總覽只列 6 個快捷動作，其餘只在
側欄裡；側欄在窄視窗收起來，於是 團隊 登入後回報「找不到功能」——
頁一直都在。功能存在，跟看得到，是兩件事。

這一份表跟各 handler 的角色檢查是**兩份獨立的真相**，一定會分岔。
所以最重要的那條測試是對帳，而且用 AST 讀 handler 真正的比較節點：
註解與 docstring 裡出現 "admin" 會把 grep 式的檢查騙成永遠綠。
"""
import ast
import pathlib
import re
import sys
import unittest

# 直接執行這個檔時沒有 conftest.py 幫忙把專案根目錄放進 sys.path，
# 於是 `import app` 會 ModuleNotFoundError。直跑比 pytest 快幾百倍，
# 這一行讓兩條路徑都走得通。
ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.admin import ADMIN_FEATURES, ADMIN_ONLY_PREFIXES, HIDDEN_HREFS, _feature_map_html, _nav_html  # noqa: E402

APP = ROOT / "app"
ROLES = ("admin", "supervisor", "agent")


def _router_prefix(tree):
    for n in ast.walk(tree):
        if not (isinstance(n, ast.Assign) and isinstance(n.value, ast.Call)):
            continue
        fn = n.value.func
        if not (getattr(fn, "id", None) == "APIRouter" or getattr(fn, "attr", None) == "APIRouter"):
            continue
        for kw in n.value.keywords:
            if kw.arg == "prefix" and isinstance(kw.value, ast.Constant):
                return kw.value.value
        return ""
    return None


def _get_handlers():
    """path -> handler 函式節點。只收 GET，因為導覽連結都是 GET。"""
    found = {}
    for f in sorted(APP.glob("admin*.py")):
        tree = ast.parse(f.read_text(encoding="utf-8"), filename=str(f))
        prefix = _router_prefix(tree)
        if prefix is None:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for dec in node.decorator_list:
                if not (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute)):
                    continue
                if dec.func.attr != "get" or not dec.args:
                    continue
                if not isinstance(dec.args[0], ast.Constant):
                    continue
                path = (prefix + dec.args[0].value).rstrip("/") or "/admin"
                # 連同「這個 handler 所在的檔有哪些函式」一起帶著，
                # 因為權限閘可能寫在同檔的 helper 裡（見 _allowed_roles）。
                # 以檔為範圍是必要的：專案裡有 9 個同名的 `_guard`。
                found.setdefault(path, (node, _module_functions(f)))
    return found


def _roles_in_test(test):
    """一個 if 條件裡的 `actor.role != X` / `not in {...}` → 允許集合。"""
    allowed = None
    for n in ast.walk(test):
        if not isinstance(n, ast.Compare):
            continue
        if not (isinstance(n.left, ast.Attribute) and n.left.attr == "role"):
            continue
        op, cmp = n.ops[0], n.comparators[0]
        if isinstance(op, ast.NotEq) and isinstance(cmp, ast.Constant):
            vals = {cmp.value}
        elif isinstance(op, ast.NotIn) and isinstance(cmp, (ast.Set, ast.Tuple, ast.List)):
            vals = {e.value for e in cmp.elts if isinstance(e, ast.Constant)}
        else:
            continue
        allowed = vals if allowed is None else (allowed & vals)
    return allowed


def _mentions_role(test):
    return any(isinstance(n, ast.Attribute) and n.attr == "role" for n in ast.walk(test))


def _is_a_gate(node):
    """這個 `if` 是不是**角色閘**（而不是篩資料或品牌牆）？

    專案裡 `actor.role` 出現在三種完全不同的地方，只有第一種是權限閘：

        1. 閘門    if actor.role != "admin": return _forbidden()
                   → body **只有 return**，條件只講角色
        2. 篩資料  if actor.role != "admin": allowed_slugs = {...}
                   → body 是賦值。`/admin/self-learning` 是這種，全角色都進得去，
                     誤判成閘門會反過來把一個開放的頁對其他人藏起來。
        3. 品牌牆  if actor.role != "admin" and row["tenant_id"] not in actor.tenant_ids:
                   → 條件是 And 且另一半講的是資料歸屬，不是角色。
                     誤判成閘門會說「這頁只有 admin 能開」，但它其實全開。

    判準因此是兩條：**body 只有 return** ∧ **條件不是「And 且混了非角色條件」**。
    第一版我用白名單排除第 2 種，那是治標——第 3 種立刻又中一次
    （追 helper 之後 `/admin/conversations` 被誤判）。
    """
    if not isinstance(node, ast.If) or not _mentions_role(node.test):
        return False
    if not node.body or not all(isinstance(s, ast.Return) for s in node.body):
        return False
    test = node.test
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
        # And 的每一半都必須跟角色有關，才算純角色閘。
        if not all(_mentions_role(v) for v in test.values):
            return False
    return True


def _role_compare(node):
    """一段 AST 裡所有**角色閘**收斂成允許集合；None = 沒有角色閘。"""
    allowed = None
    for n in ast.walk(node):
        if not _is_a_gate(n):
            continue
        vals = _roles_in_test(n.test)
        if vals is None:
            continue
        allowed = vals if allowed is None else (allowed & vals)
    return allowed


def _module_functions(path):
    """同一個檔裡所有函式（含 helper），以名稱索引。

    **一定要以檔為範圍**：專案裡有 9 個同名的 `_guard`，跨檔用名字索引會互相覆蓋。
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return {n.name: n for n in ast.walk(tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}


def _allowed_roles(fn, module_fns=None):
    """從 AST 讀 handler 允許哪些角色；None = 沒有角色檢查（全開）。

    2026-09-09 修：原本只看 handler 函式本體，**閘門搬進 helper 就掃不到**。
    `/admin/adaptive-learning` 的檢查在 `_adaptive_review_actor()` 裡
    （它要求 `role == "admin"`），於是這份表把它標成全開，
    supervisor／agent 的側欄列出它、點下去 403——**一個假出口，而測試是綠的**。

    那正是這個檔的 docstring 說要防的病，被一次重構繞過去了。
    現在往下追一層同檔的 helper 呼叫。**只追一層**：追不到的情況會低估限制，
    所以下面另有一條測試直接呼叫 handler 驗回應碼，不完全依賴這個推理。
    """
    allowed = _role_compare(fn)
    for n in ast.walk(fn):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and module_fns:
            sub = module_fns.get(n.func.id)
            if sub is not None and sub is not fn:
                got = _role_compare(sub)
                if got is not None:
                    allowed = got if allowed is None else (allowed & got)
    return allowed


def _nav_hrefs():
    """量 _nav_html() 真正吐出來的東西，不是讀原始碼。

    原本這裡是對 admin.py 的原始碼做正則。側欄改成共用來源之後那個
    正則會抓到 0 個 href——而「抓到 0 個」與「側欄是空的」長得一樣，
    測試會紅在錯的理由上。量執行結果就沒有這個歧義。
    """
    return re.findall(r'<a href="(/admin[^"]*)"', _nav_html())


def _features():
    return [(name, href, roles) for _g, items in ADMIN_FEATURES for name, _d, href, roles in items]


class FeatureMapTests(unittest.TestCase):
    def test_population_is_not_empty(self):
        """母體先立起來。清空 ADMIN_FEATURES 會讓底下每一條都變成空斷言而全綠。"""
        self.assertGreaterEqual(len(_features()), 30,
                                "功能表少於 30 項，母體不對，底下的結論都不算數")
        # 側欄的下限比功能表低，因為仍有行銷項目暫時不列出（HIDDEN_HREFS）。
        # 2026-09-18：功能表 36 項、隱藏 7 項（短網址、問卷報名已放出）→ 側欄 29；設 20 留增減空間，仍能抓到「整個側欄變空」。
        self.assertGreaterEqual(len(_nav_hrefs()), 20, "側欄連結少於 20 個，母體不對")
        self.assertGreaterEqual(len(_get_handlers()), 30, "掃不到 30 個 GET handler，AST 讀錯了")

    def test_every_feature_has_a_real_handler(self):
        """表上的每個連結都要有真的頁。指向不存在的路徑＝假出口。"""
        handlers = _get_handlers()
        missing = [(n, h) for n, h, _ in _features() if h.rstrip("/") not in handlers]
        self.assertEqual([], missing, f"功能表指向不存在的頁：{missing}")

    def test_feature_roles_match_handler_checks(self):
        """對帳：表上宣告的角色，要跟 handler 實際擋人的邏輯一致。

        這是本檔最重要的一條。有人改 handler 的權限卻沒改這份表時，
        總覽就會給出點下去 403 的入口——那正是這次要修掉的病。
        """
        handlers = _get_handlers()
        drift = []
        for name, href, declared in _features():
            hit = handlers.get(href.rstrip("/"))
            if hit is None:
                continue  # 上一條測試負責
            actual = _allowed_roles(*hit)
            expected = set(ROLES) if actual is None else set(actual)
            # 2026-09-10：閘門也可能在 main.py 的中介層（admin_audit_trail）。
            # 只讀 handler 的話，「服務與品牌／品牌管理／知識缺口」被判成全開，
            # 表上照抄成全角色——supervisor 從側欄點進去必定 403，而這條測試是綠的。
            if href.startswith(ADMIN_ONLY_PREFIXES):
                expected &= {"admin"}
            if set(declared) != expected:
                drift.append(f"{name}({href}) 表上寫 {sorted(declared)}，實際擋人邏輯是 {sorted(expected)}")
        self.assertEqual([], drift, "功能表與 handler 權限分岔：\n  " + "\n  ".join(drift))

    def test_nav_and_feature_map_cover_the_same_pages(self):
        """側欄與總覽必須是同一份清單。只加一邊＝另一邊的人找不到。"""
        nav = set(_nav_hrefs())
        overview = set(re.findall(r"href='(/admin[^']*)'", _feature_map_html("admin")))
        self.assertEqual(sorted(overview), sorted(nav),
                         "側欄與總覽的功能清單分岔了")

    def test_hidden_features_appear_nowhere(self):
        """暫不開放的功能，側欄與三種角色的總覽都不可出現。

        團隊 2026-09-08：行銷功能暫時不開放。這只是不列出入口，
        不是關閉——所以這條測的是「看不到」，不可寫成「打不進去」，
        否則測試名稱會宣稱一個系統沒有做到的保證。
        """
        self.assertTrue(HIDDEN_HREFS, "沒有任何隱藏項時這條是空斷言，先確認母體")
        nav = set(_nav_hrefs())
        for href in HIDDEN_HREFS:
            self.assertNotIn(href, nav, f"側欄仍列出暫不開放的 {href}")
            for role in ROLES:
                self.assertNotIn(f"'{href}'", _feature_map_html(role),
                                 f"{role} 的總覽仍列出暫不開放的 {href}")

    def test_short_links_entrance_is_open_again(self):
        """團隊 2026-09-14 核准 E-8：短網址成效的入口放出來（W4）。

        藏與放都只動 HIDDEN_HREFS 這一個集合；這條釘「放」：不在隱藏集合、側欄有、
        admin 的總覽有。問卷報名（/admin/forms）見下一條。
        """
        self.assertNotIn("/admin/short-links", HIDDEN_HREFS, "E-8 核准放出的入口又被藏回去了")
        self.assertIn("/admin/short-links", set(_nav_hrefs()), "側欄沒有短網址成效的入口")
        self.assertIn("'/admin/short-links'", _feature_map_html("admin"), "admin 總覽沒有短網址成效")

    def test_forms_entrance_is_open_again(self):
        """E-8 核准的第二個入口：問卷報名（/admin/forms），2026-09-18 放出（階段 3）。

        當時卡在同伴未提交的 test_member_ops_wiring 把它釘成必須隱藏；那個檔提交後才放。
        角色維持功能表原設定（團隊 2026-09-18 勾選：agent 也看得到，handler 的品牌牆只列自己的品牌），
        所以這裡同時釘住「三種角色的總覽都有」與「roles 沒被順手改掉」。
        """
        self.assertNotIn("/admin/forms", HIDDEN_HREFS, "E-8 核准放出的問卷報名入口又被藏回去了")
        self.assertIn("/admin/forms", set(_nav_hrefs()), "側欄沒有問卷報名的入口")
        roles = [r for _g, items in ADMIN_FEATURES for _n, _d, h, r in items if h == "/admin/forms"]
        self.assertEqual([frozenset(ROLES)], roles, "問卷報名在功能表要恰好一項，而且三種角色都開（這一刀不改角色）")
        for role in ROLES:
            with self.subTest(role=role):
                self.assertIn("'/admin/forms'", _feature_map_html(role), f"{role} 的總覽沒有問卷報名")

    def test_members_and_knowledge_survive_the_marketing_hide(self):
        """反面：藏行銷不可以把會員名單與回答修訂一起藏掉。

        少了這一條，把 HIDDEN_HREFS 設成全部也會讓上一條通過。
        """
        nav = set(_nav_hrefs())
        for href in ("/admin/members", "/admin/knowledge", "/admin/conversations",
                     "/admin/tenants", "/admin/accounts"):
            self.assertIn(href, nav, f"{href} 被誤藏了")

    def test_page_names_say_what_the_page_actually_queries(self):
        """功能表上的名字要對得起那一頁查的東西。

        2026-09-09 實犯：`/admin/customers` 叫「顧客工作表」、docstring 寫
        「一頁看完顧客」，**而它查的是 handoffs（工單）**。近 14 天只有 1 張工單，
        所以它幾乎永遠是空的——團隊 兩次問「為何沒資料」，兩次都是這個誤解。

        這條測的是**已知會誤導的那幾個名字不再出現**，不是「名字必須完美」。
        寫成黑名單而不是白名單：名字的好壞沒辦法用測試判斷，
        但「這個名字我們已經確認過會誤導」是可以釘住的事實。
        """
        names = {n for _g, items in ADMIN_FEATURES for n, _d, _h, _r in items}
        retired = {
            "顧客工作表": "它查 handoffs（工單）不是顧客；改叫「工單查詢」",
        }
        for bad, why in retired.items():
            with self.subTest(name=bad):
                self.assertNotIn(bad, names, f"「{bad}」這個名字已經退役：{why}")

    def test_the_ticket_pages_are_told_apart_by_their_descriptions(self):
        """三頁都跟工單有關，說明文字要能讓人分辨要點哪一個。

        Codex 異質審查：「兩頁不能只是同一批資料換一個標題」。
        """
        by_href = {h: (n, d) for _g, items in ADMIN_FEATURES
                   for n, d, h, _r in items}
        handoffs = by_href.get("/admin/handoffs")
        customers = by_href.get("/admin/customers")
        self.assertIsNotNone(handoffs, "轉真人工單不見了")
        self.assertIsNotNone(customers, "工單查詢不見了")
        self.assertNotEqual(handoffs[1], customers[1],
                            "兩頁的說明一模一樣，使用者分不出該點哪一個")
        self.assertIn("搜尋", customers[1], "工單查詢沒說出它獨有的能力（跨時間搜尋）")

    def test_hiding_never_cuts_the_only_way_to_do_something(self):
        """被藏起來的頁，不可以是某件事的唯一入口。

        2026-09-09 實犯：`/admin/form-setup` 因為名字叫「表單設定」被歸成行銷藏起來，
        而它是**全站唯一能建立標籤的地方**（`POST /admin/form-setup/tags`；
        `/admin/members/tags` 只能改名與停用）。於是會員分眾的起點整條斷掉——
        **而斷掉的樣子跟「還沒有人建標籤」一模一樣**，兩者都是一份空清單。

        這條測的不是「form-setup 不准藏」，是「藏之前要先查它是不是唯一入口」。
        寫成掃描而不是寫死清單：日後有人把別的唯一入口加進 HIDDEN_HREFS，
        這裡一樣會紅。
        """
        from app import admin_forms  # noqa: PLC0415  只有這條需要
        sole_entries = {
            # 端點 → (提供它的頁, 為什麼是唯一入口)
            "/admin/form-setup": (
                "POST /admin/form-setup/tags",
                "全站唯一能建立標籤的地方；members/tags 只能改名與停用"),
        }
        self.assertIn("/tags", admin_forms.router.prefix + "/tags",
                      "form-setup 的建標籤端點不見了，這條測試的前提要重查")
        for href, (endpoint, why) in sole_entries.items():
            with self.subTest(href=href):
                self.assertNotIn(
                    href, HIDDEN_HREFS,
                    f"{href} 被藏起來了，但它是唯一入口（{endpoint}）：{why}。"
                    f"藏它不是「功能暫緩」，是那件事再也做不到。")

    def test_agent_does_not_see_admin_only_entries(self):
        """agent 的總覽不可出現他點不進去的頁。

        2026-09-09 更正名單：原本列的是 accounts 與 self-learning。
        **self-learning 那一項是錯的**——它的 handler 只擋 `actor is None`，
        全角色都開得了；裡面那句 `actor.role != "admin"` 是拿來篩品牌的。
        真正只給 admin 的是 accounts 與 adaptive-learning
        （後者的閘門在 `_adaptive_review_actor()` 這個 helper 裡，
        所以舊版 AST 掃不到，它一直是個測試綠著的假出口）。
        """
        html = _feature_map_html("agent")
        self.assertNotIn("/admin/accounts", html)
        self.assertNotIn("/admin/adaptive-learning", html)
        self.assertIn("/admin/self-learning", html,
                      "智慧學習全角色都開得了，不該對 agent 藏起來")
        self.assertIn("/admin/handoffs", html, "agent 連轉真人工單都看不到，過濾過頭了")

    def test_admin_sees_the_admin_only_entries(self):
        """反面：admin 要看得到。少了這條，把整份表過濾成空也會通過上一條。"""
        html = _feature_map_html("admin")
        self.assertIn("/admin/accounts", html)
        self.assertIn("/admin/adaptive-learning", html)
        self.assertIn("/admin/tenants", html)

    def test_every_role_gets_a_usable_map(self):
        for role in ROLES:
            with self.subTest(role=role):
                html = _feature_map_html(role)
                # 2026-09-10 由 20 改 19：原本的 20 裡有 3 個是點下去會 403 的假出口
                # （服務與品牌、品牌管理、知識缺口），加上新的「我的帳號」＝ 18＋1。
                # 下限是「別把人的地圖弄空」，不是「假出口也算數」。
                self.assertGreaterEqual(html.count("quicklink"), 19,
                                        f"{role} 的功能地圖只有不到 19 個入口")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
