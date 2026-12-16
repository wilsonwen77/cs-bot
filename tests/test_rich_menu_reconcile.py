"""圖文選單對帳：我方紀錄與 LINE 實況並排。

清單頁顯示的是我們自己的紀錄，那是刻意的——拉 LINE 實況的那一趟會失敗，
而失敗時清單頁仍然要看得到東西。代價是兩邊會漂移而看不出來：有人從 LINE
官方後台動過、某次刪除只成功一半、或某個操作其實成功了只是沒記到。
那些情況下清單頁會信心十足地顯示一個**錯的**狀態，而錯得毫無跡象。

這個檔案測兩件事，而第二件是這一刀真正的教訓：

    比對邏輯對不對（純函式，好測）。
    **這一頁真的打得開。**
"""
import ast
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import admin_rich_menus as page  # noqa: E402

SOURCE = (ROOT / "app" / "admin_rich_menus.py").read_text(encoding="utf-8")


def _ours(line_id, name="秋季選單", is_default=False, deleted=False):
    return {"line_rich_menu_id": line_id, "name": name,
            "is_default": is_default, "deleted_at": "2026-01-01" if deleted else None,
            "tenant_id": 1, "channel_account_id": 0}


def _theirs(line_id, name="秋季選單"):
    return {"richMenuId": line_id, "name": name}


class DiffTests(unittest.TestCase):
    def test_the_same_menu_on_both_sides_is_matched(self):
        rows = page._diff_menus([_ours("richmenu-a")], [_theirs("richmenu-a")])
        self.assertEqual([r["state"] for r in rows], [page._MATCHED])

    def test_a_menu_we_think_is_live_but_line_lost_is_flagged(self):
        """我們以為在用的選單，LINE 那邊已經不存在——顧客現在看到的不是這一個。"""
        rows = page._diff_menus([_ours("richmenu-a")], [])
        self.assertEqual(rows[0]["state"], page._MISSING_THERE)
        self.assertIsNone(rows[0]["theirs"])

    def test_an_orphan_on_line_is_flagged(self):
        """LINE 有、我們沒有：有人從官方後台建的，或我們刪除只成功一半留下的。
        孤兒會佔用這個帳號的選單數量上限，所以不是無害的。"""
        rows = page._diff_menus([], [_theirs("richmenu-z")])
        self.assertEqual(rows[0]["state"], page._MISSING_HERE)
        self.assertIsNone(rows[0]["ours"])

    def test_a_menu_that_never_reached_line_is_not_a_drift(self):
        """建立時就失敗、沒有 LINE 編號的紀錄不參與比對——
        它從來沒有到過 LINE，把它算成「LINE 弄丟了」是假警報，
        而假警報多了之後，真的那一筆就沒有人看了。"""
        rows = page._diff_menus([_ours(None)], [])
        self.assertEqual(rows, [])

    def test_a_deleted_menu_of_ours_is_not_expected_on_line(self):
        # 我們自己刪掉的，LINE 那邊沒有是正確的，不該報成漂移。
        rows = page._diff_menus([_ours("richmenu-a", deleted=True)], [])
        self.assertEqual(rows, [])

    def test_both_sides_empty_produces_nothing(self):
        self.assertEqual(page._diff_menus([], []), [])

    def test_mixed_state_reports_each_one(self):
        rows = page._diff_menus(
            [_ours("same"), _ours("only-ours")],
            [_theirs("same"), _theirs("only-theirs")])
        self.assertEqual(
            sorted(r["state"] for r in rows),
            sorted([page._MATCHED, page._MISSING_THERE, page._MISSING_HERE]))


class RouteOrderTests(unittest.TestCase):
    """這一組是這一刀真正的教訓。

    第一版把 `/reconcile` 掛在 `/{menu_id}` 後面。路由列表看起來完全正常
    ——兩條都在——但 FastAPI 按註冊順序比對，`{menu_id}` 宣告成 int，
    所以 `reconcile` 這個字會先撞上它、轉型失敗直接回 422，永遠走不到對帳頁。

    只看「路由有沒有註冊」是抓不到的，只有真的打一個請求進去才知道。
    這與 Codex 抓到的那個 Major 是同一種病：端點存在不等於端點能用。
    """

    def test_reconcile_is_registered_before_the_id_route(self):
        paths = [r.path for r in page.router.routes]
        self.assertIn("/admin/rich-menus/reconcile", paths)
        self.assertLess(
            paths.index("/admin/rich-menus/reconcile"),
            paths.index("/admin/rich-menus/{menu_id}"),
            "對帳頁掛在 id 路由後面，會被當成 menu_id 解析而回 422")

    def test_the_page_actually_answers(self):
        """真的送一個請求進去。未登入會被導到登入頁，但那也證明它走到了
        對帳頁自己的關卡——422 代表根本沒走到。"""
        from fastapi.testclient import TestClient
        from app.main import app
        client = TestClient(app, raise_server_exceptions=False)
        response = client.get("/admin/rich-menus/reconcile", follow_redirects=False)
        self.assertNotEqual(response.status_code, 422,
                            "對帳頁被 id 路由吃掉了")
        self.assertLess(response.status_code, 500, response.text[:200])


class FailureHandlingTests(unittest.TestCase):
    def test_one_account_failing_does_not_blank_the_whole_page(self):
        """對帳頁的價值就是「看得出哪裡不對」。一個帳號連不上就整頁空白的話，
        它自己就變成了另一個看不出問題的畫面。"""
        index = SOURCE.index("async def reconcile")
        body = SOURCE[index:index + 3000]
        self.assertIn("continue", body, "某個帳號失敗時沒有繼續處理其他帳號")

    def test_a_failed_lookup_says_so_instead_of_showing_no_differences(self):
        index = SOURCE.index("async def reconcile")
        body = SOURCE[index:index + 3000]
        self.assertIn("問不到", body,
                      "問不到 LINE 時沒有明說，會顯示成一張「沒有差異」的空表")

    def test_the_reconcile_page_is_the_only_caller_of_line_menus(self):
        """`line_menus` 不能變成清單頁的資料來源——那一趟會失敗，
        而失敗時清單頁仍然要看得到東西（sql/034 檔頭第 3 點）。"""
        calls = [
            node
            for node in ast.walk(ast.parse(SOURCE))
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == "line_menus"
        ]
        self.assertEqual(len(calls), 1,
                         "line_menus 有不只一個呼叫端，清單頁可能也在用它")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
