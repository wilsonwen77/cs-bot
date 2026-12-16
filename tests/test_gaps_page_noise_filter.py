"""缺口頁要回答「知識庫缺什麼」，不是「誰被轉接過」。

2026-09-03 解剖：474 列「缺口」裡第一名是「請轉人工」×75——那是顧客
主動要真人，不是答不出來。Codex 複查（Major）：頁面文案宣稱「知識庫
答不出來」但資料源是所有 handoff。本檔釘住降噪清單與預設行為。
"""
import ast
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.admin import GAP_NOISE_REASONS, GAP_REASON_LABELS

ADMIN_SOURCE = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")
ADMIN_TREE = ast.parse(ADMIN_SOURCE)


def _chunk_search_call():
    """知識段落搜尋的那一次 conn.fetch。

    認人條件是「查 kb_chunks」＋「用 ILIKE 找內容」。只認 kb_chunks 不夠——
    第一版就是這樣寫的，結果先撞到總覽頁那句數段落數量的 SQL，
    護欄從此對著錯的節點斷言。認人條件裡刻意不放品牌條件：
    那正是這條測試要驗的東西，拿它來認人的話，違規會變成「找不到節點」
    而不是「範圍錯了」。
    """
    for node in ast.walk(ADMIN_TREE):
        if not (isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "fetch" and node.args):
            continue
        sql = node.args[0]
        if (isinstance(sql, ast.Constant) and isinstance(sql.value, str)
                and "kb_chunks" in sql.value and "c.content ILIKE" in sql.value):
            return node
    return None


def _enclosing_function(target: ast.AST):
    for node in ast.walk(ADMIN_TREE):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if any(inner is target for inner in ast.walk(node)):
                return node
    return None


def _narrowed_by_allowed(func: ast.AST, name: str, depth: int = 4) -> bool:
    """`name` 這個變數，往回追是不是由 `_allowed(...)` 篩出來的。

    直接比對 `allowed_ids` 這個名字不夠：那只證明「有人叫這個名字」，
    不證明它裝的是這個帳號看得到的品牌。所以往回追賦值，
    追到一個含 `_allowed(...)` 的算式才算數。目前是兩跳
    （allowed ← _allowed 篩選、allowed_ids ← allowed），留 4 跳的餘裕。
    """
    if depth <= 0:
        return False
    for node in ast.walk(func):
        if not isinstance(node, ast.Assign):
            continue
        if not any(getattr(t, "id", None) == name for t in node.targets):
            continue
        calls = {getattr(c.func, "id", "") for c in ast.walk(node.value)
                 if isinstance(c, ast.Call)}
        if "_allowed" in calls:
            return True
        names = {n.id for n in ast.walk(node.value) if isinstance(n, ast.Name)}
        if any(_narrowed_by_allowed(func, other, depth - 1) for other in names):
            return True
    return False


class NoiseListTests(unittest.TestCase):
    def test_the_noise_list_covers_the_agreed_reasons(self):
        # 雙 AI 共識清單（docs/SYSTEM-HEALTH-CHECK-20260903.md §六）＋ llm_error。
        for reason in ("user_request", "confirmation-response", "offered_not_created",
                       "medical_device", "high_risk", "contact_start", "llm_error"):
            self.assertIn(reason, GAP_NOISE_REASONS, reason)

    def test_true_gap_reasons_are_never_filtered(self):
        # 這四種才是「知識庫答不出來」的證據；濾掉它們＝把病人趕出診間。
        for reason in ("low_confidence", "model_declined", "repeated", "self_low_confidence"):
            self.assertNotIn(reason, GAP_NOISE_REASONS, reason)

    def test_every_noise_reason_has_a_readable_label(self):
        for reason in GAP_NOISE_REASONS:
            self.assertIn(reason, GAP_REASON_LABELS, reason)


class SearchAndManualEditTests(unittest.TestCase):
    """知識與學習區要可搜尋、可人工介入（團隊 2026-09-03）。

    人工介入不開直改後門：搜尋結果一鍵帶入既有 propose→approve 審核流，
    有稽核、有版本、可撤回。
    """

    def test_gaps_page_has_a_search_box(self):
        self.assertIn("搜尋顧客問句", ADMIN_SOURCE)
        self.assertIn("user_question ILIKE", ADMIN_SOURCE)

    def test_knowledge_page_can_search_chunks(self):
        self.assertIn("搜尋知識段落", ADMIN_SOURCE)
        self.assertIn("c.content ILIKE $2", ADMIN_SOURCE)

    def test_chunk_search_is_tenant_scoped(self):
        """搜尋不能變成跨品牌翻庫的後門。

        **第一版只盯 SQL 字面，而字面不是範圍。** 2026-09-05 用突變實測：
        SQL 一個字都不動，只把餵給 `$1` 的 `allowed_ids` 換成
        `[t.id for t in request.app.state.tenants.all()]`——跨品牌後門就開了，
        這個檔的 10 條測試全綠。`WHERE c.tenant_id = ANY($1::int[])` 從頭到尾
        都在，它只是換了一份名單。

        所以現在三件事一起看：SQL 有沒有那個條件、`$1` 收到的是哪個變數、
        那個變數是不是真的從 `_allowed(...)` 篩出來的。
        """
        call = _chunk_search_call()
        self.assertIsNotNone(call, "找不到知識段落搜尋那一次 conn.fetch")
        self.assertIn("c.tenant_id = ANY($1::int[]) AND c.content ILIKE $2",
                      call.args[0].value)
        self.assertGreaterEqual(len(call.args), 2, "$1 沒有被餵任何東西")
        scope = call.args[1]
        self.assertIsInstance(scope, ast.Name, (
            "$1 應該是一個追得回去的變數名，而不是就地算出來的清單——"
            "就地算的話沒人看得出它有沒有過濾"))
        func = _enclosing_function(call)
        self.assertTrue(
            _narrowed_by_allowed(func, scope.id),
            f"餵給 $1 的 {scope.id} 追不到 _allowed(...)——"
            "SQL 上的品牌條件還在，但名單本身可能已經是全部品牌了")

    def test_manual_edit_goes_through_the_review_flow(self):
        # 帶入表單＝預填 target_chunk_id，寫入仍走 propose→approve。
        self.assertIn("帶入上方表單修改", ADMIN_SOURCE)
        self.assertIn('"target_chunk_id": h["id"]', ADMIN_SOURCE)
        self.assertIn('id="propose"', ADMIN_SOURCE)


class DefaultViewTests(unittest.TestCase):
    def test_the_default_view_filters_noise_in_sql(self):
        # 預設（focus）必須在 SQL 層排除雜訊；全部樣貌只在 view=all 時出現。
        # 2026-09-03 加搜尋後 WHERE 改為動態組裝；護欄盯「預設條件仍在」。
        self.assertIn('conds = [] if show_all else ["NOT (handoff_reason = ANY($1))"]',
                      ADMIN_SOURCE)
        self.assertIn('show_all = view == "all"', ADMIN_SOURCE)

    def test_the_page_no_longer_claims_every_row_is_a_gap(self):
        # 舊文案對著「請轉人工」×75 說「這些是知識庫答不出來的問題」。
        self.assertNotIn("這些是客戶問了、但知識庫答不出來的問題", ADMIN_SOURCE)
        self.assertIn("只列「知識庫真的答不出來」的問題", ADMIN_SOURCE)

    def test_the_full_view_is_still_reachable(self):
        # 降噪不是隱藏：轉接軌跡仍要看得到（P9 訪客側驗收路徑）。
        self.assertIn("/admin/gaps?view=all", ADMIN_SOURCE)
        self.assertIn("原因分佈", ADMIN_SOURCE)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
