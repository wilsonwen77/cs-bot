"""使用點的品牌牆：看得到，不等於可以拿來用。

團隊 2026-09-05：「可以看，但是在自己使用上還是要依據各自品牌那些限制點。」

這兩件事是不同的層次，而它們的漏洞形狀也不一樣：

    觀看點  列表與搜尋。牆的形狀是「只撈得到我管得到的品牌」——
            `_allowed(actor)` 篩出 allowed_ids，帶進每一句列表 SQL。
    使用點  拿著一個編號去核准、去開獎、去設為預設、去改內容。
            牆的形狀是「這個編號指的東西，是不是我管得到的品牌的」。

已經有一支掃描器在守觀看點（`test_admin_tenant_authorization.py`），
但它有一行明文寫著 `if "tenant_id" not in params: continue`——
而使用點的路由**正好都沒有 tenant_id 參數**，品牌要從物件本身反推。
那支掃描器也只掃 `app/admin.py`，`admin_lottery.py`、`admin_journeys.py`、
`admin_rich_menus.py` 都在它視線之外。

所以 2026-09-05 實查的結論是：48 條使用點路由裡有 45 條守住了，
**而它們守住是因為寫的人記得，不是因為有東西在擋**。這個檔案補上那個東西。

## 為什麼不是比對原始碼字串

同一天的教訓：一條護欄用 `assertIn` 比對 SQL 長相，
而真正決定查哪幾個品牌的 `allowed_ids` 是在呼叫點另外傳進去的——
字串裡看不到參數。SQL 一字不動、只換掉傳進去的名單，跨品牌後門就開了，
十條測試全綠。這裡看語法樹，問的是「這個函式有沒有問過歸屬」。
"""
from __future__ import annotations

import ast
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# 驗過歸屬的痕跡。認**命名慣例**不是認清單。
#
# 第一版我只列了幾個字面名字，於是 24 條被報成沒守——其中 draw_now、
# set_status 一眼就看得到 `_guard_lottery`、`_guard_journey`。
# 掃描器的漏報會變成下一個誤判，而誤判比漏掉更貴：它會讓人花時間去
# 修一個不存在的洞，然後對這支工具失去信任。
OWNERSHIP_EXACT = {"_allowed", "_review_actor", "_knowledge_row_tenant", "load_menu"}
OWNERSHIP_PREFIX = ("_guard", "_owned", "_authorized")


def _is_ownership_call(name: str) -> bool:
    return (name in OWNERSHIP_EXACT
            or name.startswith(OWNERSHIP_PREFIX)
            or "owns" in name)


# 放行理由。每一條例外都要落在其中一類，而且理由要能被下一個人檢查。
ROLE_GATED = "角色把關"        # 限定全域 admin；帳號管理本來就跨品牌
NO_TENANT_YET = "尚無品牌"      # 建立品牌的當下沒有品牌可以比對
CURSOR_NOT_OBJECT = "分頁游標"  # 那個 _id 是翻頁位置，不是拿來動手的物件
GUARDED_IN_STORE = "領域層把關"  # 牆寫在 store 的 SQL 裡，路由層看不到
NO_TENANT_DIMENSION = "子系統無品牌欄位"   # 做不到，不是忘了做；見下方說明與反向斷言

# 「子系統無品牌欄位」指的是哪一個子系統。
#
# 寫成常數是因為下面那條反向斷言要拿它去開檔：理由講的是這個模組的**現況**，
# 而現況會變。指名一個檔案，才有東西可以驗。
NO_TENANT_DIMENSION_MODULE = "adaptive_phrases.py"

VALID_REASONS = {ROLE_GATED, NO_TENANT_YET, CURSOR_NOT_OBJECT,
                 GUARDED_IN_STORE, NO_TENANT_DIMENSION}

# 「領域層把關」的那幾條，牆長什麼樣。
#
# 這不是註解，是下面那條測試要用的：一句「store 有擋」寫在例外清單上，
# 哪天有人把那個 JOIN 條件拿掉，清單不會自己變成假的——它會安靜地繼續放行。
# 所以放行的理由本身也要能被驗證，否則例外清單就是一份會過期的承諾。
# (方法名, 牆長在哪一句查詢裡, 那句必須有的條件)
#
# 為什麼要指名「哪一句」：只問「這個方法的 SQL 裡有沒有 tenant_id」太鬆——
# 第一句 SELECT 本來就會把 c.tenant_id 撈出來，所以那個字**永遠都在**，
# 就算把第二句的比對條件整個拿掉也一樣綠。那正是今天早上抓到的假綠形狀：
# 字面出現不等於條件生效。所以條件要綁在它該生效的那一句上。
STORE_GUARDS = (
    ("claim_handoff", "agent_presence", "tenant_id=$2"),
    ("reassign_handoff", "agent_presence", "tenant_id=$2"),
)

# 具名例外。**這份清單只出不進**——新的使用點請直接把歸屬驗證寫進去。
#
# 標成「子系統無品牌欄位」的三條，理由是**做不到**而不是忘了做：
# `app/adaptive_phrases.py` 全檔沒有一個 tenant，它學到的
# 「顧客這樣講 → 對應到哪個意圖」存在共用 JSON 裡，由 line_menu.py 與
# smalltalk.py 在顧客面前使用。核准按鈕沒辦法問品牌，因為根本沒有品牌可問。
#
# 2026-09-07 團隊 裁定：共用是對的——快取詞對應的是罐頭選單與閒聊，
# 不是品牌知識，所以資料格式不改，這三條也就不會「有一天補上品牌牆」。
# 補的是另一件事：`/admin/adaptive-learning` 整頁改成只有全域 admin 開得了
# （tests/test_adaptive_learning_admin_only.py 送真的請求驗兩面）。
# 沒有品牌可比對的東西，就只給跨品牌的人。
#
# 這三條留在清單上，但理由不再只是一句話——見
# test_the_no_tenant_dimension_reason_is_still_true：它斷言那個模組
# **確實仍然沒有** tenant 欄位。理由一旦不成立，測試自己會逼人來拿掉例外。
EXEMPT: dict[str, str] = {
    "reset_account_password": ROLE_GATED,
    "create_account_invite": ROLE_GATED,
    "disable_account": ROLE_GATED,
    "create_tenant": NO_TENANT_YET,
    "conversation_list": CURSOR_NOT_OBJECT,
    "claim_handoff": GUARDED_IN_STORE,
    "reassign_handoff": GUARDED_IN_STORE,
    "approve_adaptive_learning": NO_TENANT_DIMENSION,
    "reject_adaptive_learning": NO_TENANT_DIMENSION,
    "review_adaptive_learning": NO_TENANT_DIMENSION,
}


def _route_methods(func) -> list[str]:
    return [deco.func.attr
            for deco in func.decorator_list
            if isinstance(deco, ast.Call)
            and isinstance(deco.func, ast.Attribute)
            and isinstance(deco.func.value, ast.Name)
            and deco.func.value.id == "router"]


def _asks_who_owns_it(func) -> bool:
    """這個函式有沒有問過「這個東西是誰家的」。

    三種算數，因為這個 repo 三種都在用，而且各有各的道理：

      呼叫關卡      `_guard_lottery(request, token, lottery_id)`——
                    每個模組一支，回傳 (actor, row) 或 (None, 回應)。
      把牆帶下去    `load_menu(pool, menu_id, tenant_id=tenant_id)`——
                    領域函式自己帶條件查，查不到就是不是你的。
      篩好的名單    `tenant_ids` 傳進 SQL，非全域 admin 只拿得到自己的品牌。

    第三種特別容易被漏掉：它沒有呼叫任何看起來像關卡的函式，
    牆是一個變數。只認函式名的話 conversation_detail 會被誤報。
    """
    for node in ast.walk(func):
        if isinstance(node, ast.Call):
            name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            if name and _is_ownership_call(name):
                return True
            if any(kw.arg in ("tenant_id", "tenant_ids") for kw in node.keywords):
                return True
        if isinstance(node, ast.Name) and node.id in ("tenant_ids", "allowed_ids"):
            return True
    return False


def _use_point_routes():
    """回傳 [(檔名, 行號, 函式名)]：拿物件編號動手、卻沒有 tenant_id 參數的路由。

    有 tenant_id 參數的那一族交給 test_admin_tenant_authorization——
    兩支掃描器守不同的維度，重疊會讓人以為某一邊壞掉時還有另一邊頂著。
    """
    found = []
    for path in sorted((ROOT / "app").glob("admin*.py")):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        for func in ast.walk(tree):
            if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if not _route_methods(func):
                continue
            args = [a.arg for a in func.args.args + func.args.kwonlyargs]
            if "tenant_id" in args:
                continue
            if not any(a.endswith("_id") and a != "tenant_id" for a in args):
                continue
            found.append((path.name, func.lineno, func.name, func))
    return found


class UsePointsAskWhoOwnsItTests(unittest.TestCase):
    def test_every_use_point_verifies_brand_ownership(self):
        """拿編號動手之前，要先問這個東西是誰家的。

        漏掉的後果不是報錯，是**動作成功**——別家品牌的抽獎被開了、
        別家的圖文選單被換掉了，而顧客當場就看到。
        """
        offenders = [
            f"{name}:{line} {func}()"
            for name, line, func, node in _use_point_routes()
            if not _asks_who_owns_it(node) and func not in EXEMPT
        ]
        self.assertEqual(offenders, [], (
            "這些路由拿了一個物件編號就動手，沒有先確認那個東西屬於哪個品牌。"
            "登入不等於有權管這個品牌，而使用點的漏洞不會報錯——它會成功：\n  "
            + "\n  ".join(offenders)))

    def test_the_scanner_actually_finds_use_points(self):
        """掃描器自己失效的話，上面那條會永遠是綠的。

        這不是假想：既有那支越權掃描器就配了同型的自我檢查，
        而它的註解寫得很清楚——regex 失效掃到 0 條，測試會綠得毫無意義。
        2026-09-05 實測是 48 條，門檻取一半，留改動的餘裕。
        """
        self.assertGreaterEqual(len(_use_point_routes()), 24)

    def test_the_scanner_covers_more_than_one_file(self):
        # 既有掃描器只看 app/admin.py，而抽獎、旅程、圖文選單各自一個檔——
        # 影響顧客最直接的那幾個動作全都在它視線之外。
        files = {name for name, _, _, _ in _use_point_routes()}
        self.assertGreaterEqual(len(files), 3, f"只掃到 {files}，其他路由檔沒被看到")

    def test_every_exemption_states_why(self):
        """放行要有理由，而且理由要是可辨識的那四類之一。

        「暫時放著」如果不用寫原因，這份清單會變成一個誰都不敢動的黑箱：
        沒有人知道哪幾條是真的該放、哪幾條只是當初沒時間查。
        """
        bad = sorted(k for k, v in EXEMPT.items() if v not in VALID_REASONS)
        self.assertEqual(bad, [], f"這些放行沒有可辨識的理由：{bad}")

    def test_the_exemption_list_has_no_stale_entries(self):
        # 路由改名或刪掉之後，清單上那一行就該移除。
        # 過期的清單比沒有清單更浪費人——它會讓人去找不存在的東西。
        names = {func for _, _, func, _ in _use_point_routes()}
        stale = sorted(set(EXEMPT) - names)
        self.assertEqual(stale, [], f"清單上有已經不存在的路由，請移除：{stale}")

    def test_the_store_layer_exemption_is_still_true(self):
        """放行說「store 有擋」，那就去看 store 到底擋了沒。

        接手與轉派的牆不在路由層，而在 `store.claim_handoff` 的 SQL 裡：
        客服的 `agent_presence` 必須配得上這張工單所屬對話的品牌，
        配不上就回 AGENT_NOT_ACTIVE。這是好設計——牆和查詢在同一句，
        不會有人「忘記帶條件」。

        但寫在例外清單上的那句話會過期：拿掉那個條件，A 品牌的客服就能
        接手 B 品牌顧客的對話，而上面那條掃描器仍然放行，因為它信了這裡。
        所以理由本身要被檢查，不是被相信。
        """
        store_source = (ROOT / "app" / "store.py").read_text(encoding="utf-8")
        tree = ast.parse(store_source)
        for method, table, condition in STORE_GUARDS:
            func = next(
                (node for node in ast.walk(tree)
                 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                 and node.name == method),
                None)
            with self.subTest(method=method):
                self.assertIsNotNone(func, f"store.{method} 不見了，例外清單失去依據")
                # 只看**那一句**查詢，不是整個方法的字串通通接起來。
                lookup = next(
                    (node.value for node in ast.walk(func)
                     if isinstance(node, ast.Constant)
                     and isinstance(node.value, str) and table in node.value),
                    None)
                self.assertIsNotNone(
                    lookup, f"store.{method} 裡找不到查 {table} 的那一句")
                self.assertIn(condition, " ".join(lookup.split()), (
                    f"store.{method} 查 {table} 的那一句少了 {condition}——"
                    "例外清單上寫著「領域層把關」，但那道牆已經不在了。"
                    "別家品牌的客服現在接得走這張工單。"))

    def test_the_no_tenant_dimension_reason_is_still_true(self):
        """例外的理由是「做不到」，那就證明現在仍然做不到。

        2026-09-07 的教訓：`test_admin_tenant_authorization.py` 的白名單把
        create_tenant 列為豁免，理由寫著「由 admin 角色檢查把關」——**而那個檢查
        當時並不存在**。掃描器讀著一句假話放它過去，於是任何登入的客服都建得了
        新品牌。清單上的理由如果沒人驗，它就只是一句話，而一句話不會自己過期。

        「子系統無品牌欄位」這條的可驗證形式是反向的：不是去證明某道牆存在，
        是去證明**那個欄位真的還不存在**。哪天有人在 adaptive_phrases 補上
        tenant，這條會紅，紅的意思是「例外的前提沒了，去把那三條路由改成真的
        品牌驗證」，而不是「這裡壞了」。

        為什麼看語法樹而不是 `"tenant" not in 原始碼`：註解跟 docstring 會把
        這條測試變成永遠紅——例如有人在那個檔案裡寫下「這裡沒有 tenant 欄位」
        的說明。同一天已經有兩個人各中一次字串比對的假訊號。這裡只認識別字
        （變數、參數、屬性、函式名）與字典字面的字串鍵；後者要看，是因為
        寫進 JSON／JSONL 的欄位名就是從那些鍵來的——資料裡有沒有品牌，
        跟程式碼裡有沒有品牌，是同一個問題的兩面。
        """
        module = ROOT / "app" / NO_TENANT_DIMENSION_MODULE
        self.assertTrue(module.exists(),
                        f"{NO_TENANT_DIMENSION_MODULE} 不見了，例外清單失去依據")
        tree = ast.parse(module.read_text(encoding="utf-8"))

        identifiers: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                identifiers.add(node.id)
            elif isinstance(node, ast.Attribute):
                identifiers.add(node.attr)
            elif isinstance(node, ast.arg):
                identifiers.add(node.arg)
            elif isinstance(node, ast.keyword) and node.arg:
                identifiers.add(node.arg)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                identifiers.add(node.name)
            elif isinstance(node, ast.Dict):
                identifiers.update(
                    key.value for key in node.keys
                    if isinstance(key, ast.Constant) and isinstance(key.value, str))

        carriers = sorted(name for name in identifiers if "tenant" in name.lower())
        self.assertEqual(carriers, [], (
            f"app/{NO_TENANT_DIMENSION_MODULE} 現在有品牌欄位了：{carriers}。\n"
            f"那 EXEMPT 上那幾條「{NO_TENANT_DIMENSION}」就不再是理由——"
            "請把 approve/reject/review_adaptive_learning 改成真的比對品牌歸屬，"
            "再把它們從 EXEMPT 拿掉。這條測試紅了代表缺口可以補了，不是這裡壞了。"))

    def test_the_reverse_assertion_would_notice_a_tenant_field(self):
        """反向斷言自己失效的話，上面那條會永遠是綠的。

        它的失效形狀很具體：`ast.walk` 收識別字時漏了某一種節點，於是
        `identifiers` 幾乎是空的，`carriers` 當然也空——看起來就跟「模組乾淨」
        一模一樣。所以這裡拿一段**確實帶品牌欄位**的程式碼餵給同一套收集邏輯，
        確認它抓得出來。

        用同一支測試的實作而不是複製一份：複製出來的第二份不會跟著改，
        改壞的是上面那份時，這裡仍然會綠。
        """
        sample = (
            "def save(tenant_id, note):\n"
            "    row = {'tenant_id': tenant_id, 'note': note}\n"
            "    return row\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            fake = pathlib.Path(tmp) / "app" / NO_TENANT_DIMENSION_MODULE
            fake.parent.mkdir(parents=True)
            fake.write_text(sample, encoding="utf-8")
            with mock.patch.object(sys.modules[__name__], "ROOT", pathlib.Path(tmp)):
                with self.assertRaises(AssertionError) as caught:
                    self.test_the_no_tenant_dimension_reason_is_still_true()
        self.assertIn("tenant_id", str(caught.exception))

    def test_the_known_gap_stays_visible(self):
        """自適應學習那個缺口不准靜悄悄地變大。

        它現在是三條路由，因為 app/adaptive_phrases.py 沒有品牌維度。
        數字往上跑代表有人在一個已知有洞的子系統上又加了新的使用點，
        而那正是「反正本來就沒守」開始擴散的樣子。
        """
        gap = sorted(k for k, v in EXEMPT.items() if v == NO_TENANT_DIMENSION)
        self.assertLessEqual(len(gap), 3, (
            f"沒有品牌維度的使用點變多了（現在 {len(gap)} 條）：{gap}。"
            "在 adaptive_phrases 補上品牌欄位之前，不要再加新的。"))


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
