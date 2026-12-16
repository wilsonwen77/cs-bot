"""M1 導覽分群：15 個連結一個都不能掉，5 個群組標籤都要在。

分群前後台是一排 15 個等權重連結（見 docs/ADMIN-UI-OPTIMIZATION-PLAN-20260901.md §1-1），
團隊 的原話是「很不直觀」。這組測試鎖住兩件事：分群後沒有任何入口消失，
以及群組結構真的存在——避免下次有人「順手整理」時默默弄丟一個頁面。
"""
from __future__ import annotations

import ast
import pathlib
import re
import sys
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]
# 2026-09-08 起這個檔要 import app.admin（改看渲染結果，不再切原始碼字串）。
# 直接執行時不經過 conftest.py，所以根目錄要自己加。
sys.path.insert(0, str(ROOT))
ADMIN_SOURCE = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")

# 分群前既有的 15 個後台入口，一個都不准少。
EXPECTED_ROUTES = {
    "/admin", "/admin/services", "/admin/handoffs", "/admin/customer-summary",
    "/admin/media", "/admin/knowledge", "/admin/adaptive-learning",
    "/admin/self-learning", "/admin/preview", "/admin/conversations",
    "/admin/usage", "/admin/cache", "/admin/gaps", "/admin/tenants",
    "/admin/accounts",
}

GROUP_LABELS = ("客服工作台", "顧客與紀錄", "會員與行銷", "知識與學習",
                "統計報表", "系統設定")


def _header_block() -> str:
    """導覽區塊的**渲染結果**，不是原始碼裡那段樣板。

    2026-09-01：導覽從頂部 <header> 搬進側邊欄 <aside class="sidebar">，
    所以錨點跟著換。這幾個測試問的是「入口有沒有少、群組還在不在」，
    跟它掛在哪個標籤底下無關——搬家不該讓它們變紅，改結構才該。

    2026-09-08：**這裡本來是從原始碼切出 <aside> 那一段。**側欄改成由
    `_nav_html()` 產生之後，樣板裡只剩 `{_nav_html()}`，於是「找得到
    <span>客服工作台</span>」這一族斷言全部變紅——**而側欄本身好好的**
    （實測 `_nav_html()` 渲染出 6 個群組、24 條連結）。

    一次重構讓 10 條測試變紅、而被測的東西沒壞，這是**比對原始碼字串**
    的代價：它鎖住的是「這段字長什麼樣」，不是「使用者看到什麼」。
    同一個檔的 `test_active_state_is_marked_once_not_per_route` 早就示範過
    正確做法（看 AST 的實際簽名，不比對字串），它這次一條都沒紅。

    所以改成渲染整頁再切出側欄，實作放在 `tests/sidebar_render.py`——
    同一次重構弄紅了十條測試，它們要換的問法完全一樣，寫十份會變成
    「改一次側欄要同步十個地方」，那是把今天的痛換成明天的痛。
    """
    from sidebar_render import sidebar_html
    return sidebar_html()


class AdminNavGroupTests(unittest.TestCase):
    def test_no_admin_entry_was_lost_in_the_regrouping(self):
        header = _header_block()
        found = set(re.findall(r'href="(/admin[^"]*)"', header))
        missing = EXPECTED_ROUTES - found
        self.assertEqual(missing, set(), f"導覽列少了這些入口：{sorted(missing)}")
        self.assertGreaterEqual(len(found), 15)

    def test_five_navigation_groups_are_present(self):
        header = _header_block()
        for label in GROUP_LABELS:
            self.assertIn(f"<span>{label}</span>", header, label)

    def test_active_state_is_marked_once_not_per_route(self):
        """R32：選中態靠一段 script，而不是給 `_page()` 加參數再改 15 個呼叫點。

        看 `_page` 的實際簽名，不比對原始碼字串——比對字串的話，任何一句
        解釋「為什麼不給 _page 加 active 參數」的註解都會讓它永遠紅，
        而那句解釋正是這條測試想保護的決定（見 tests/test_guard_quality.py）。
        """
        self.assertIn("classList.add('active')", ADMIN_SOURCE)
        signature = next(
            (node for node in ast.walk(ast.parse(ADMIN_SOURCE))
             if isinstance(node, ast.FunctionDef) and node.name == "_page"),
            None)
        self.assertIsNotNone(signature, "找不到 _page，這條測試已經失去對象")
        names = [arg.arg for arg in signature.args.args
                 + signature.args.kwonlyargs]
        self.assertNotIn("active", names,
                         "_page 長出了 active 參數——選中態又要在 15 個呼叫點各傳一次了")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
