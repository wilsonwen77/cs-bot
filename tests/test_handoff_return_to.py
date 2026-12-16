# -*- coding: utf-8 -*-
"""按下接手／回覆／結案之後，回到剛剛那一頁。

2026-09-09（唯讀分析代理抓到，我確認）：工單的六個 POST
（claim / reply / resolve / reassign / note / summarize）全都寫死
`RedirectResponse("/admin/handoffs")`。**同一組表單也長在「工單查詢」上**——
從那裡搜完再按接手，人會被丟到工作台第 1 頁，搜尋字、時間範圍、狀態全部消失。
在工作台第 3 頁結案也一樣，會被丟回第 1 頁。

修法是讓表單自己說要回哪裡（隱藏欄位 `return_to`）。
**那個值來自請求，所以它是開放轉址的入口**——這一份的重點有一半在拒絕面：
只收站內 `/admin` 路徑，其他一律回預設值。
"""
import ast
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.admin import _safe_return_to  # noqa: E402

ADMIN_SOURCE = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")

HANDLERS = ("claim_handoff", "reassign_handoff", "resummarize_handoff",
            "add_note", "resolve", "reply_handoff")


class SafeReturnToTests(unittest.TestCase):
    def test_allows_the_two_pages_that_actually_host_these_forms(self):
        for path in ("/admin/handoffs",
                     "/admin/handoffs?page=3",
                     "/admin/customers?range=30d&q=%E6%9E%97&status=open"):
            self.assertEqual(path, _safe_return_to(path))

    def test_blank_falls_back_to_the_workbench(self):
        # 舊版的表單（快取住的頁面）不會帶這個欄位，行為要跟以前一樣。
        for value in ("", None, "   "):
            self.assertEqual("/admin/handoffs", _safe_return_to(value))

    def test_refuses_to_send_the_user_off_site(self):
        """開放轉址的拒絕面。每一條都是一個真的會被試的形狀。"""
        hostile = [
            "https://evil.example/steal",          # 絕對網址
            "http://evil.example",
            "//evil.example/steal",                # 協議相對——瀏覽器當成外站
            "/\\evil.example",                     # 反斜線，某些瀏覽器等同 //
            "/admin@evil.example",                 # 前綴像 /admin，其實是帳號@主機
            "/adminevil",                          # 前綴相同但不是 /admin 底下
            "javascript:alert(1)",
            "/admin/handoffs\r\nSet-Cookie: a=b",  # 響應拆分
            "/login",                              # 站內但不在後台
            "../../etc",
        ]
        for value in hostile:
            self.assertEqual("/admin/handoffs", _safe_return_to(value),
                             f"{value!r} 不該被當成安全的回頁位置")

    def test_the_default_is_a_parameter_not_a_hardcoded_assumption(self):
        self.assertEqual("/admin/members", _safe_return_to("", "/admin/members"))


class EveryHandlerHonoursItTests(unittest.TestCase):
    """六個都要改到。漏一個，就有一條路徑還是會把人丟回第 1 頁。"""

    def setUp(self):
        self.funcs = {n.name: n for n in ast.walk(ast.parse(ADMIN_SOURCE))
                      if isinstance(n, ast.AsyncFunctionDef) and n.name in HANDLERS}

    def test_all_six_handlers_are_still_here(self):
        # 名字改過就代表這一份在測空氣。
        self.assertEqual(set(HANDLERS), set(self.funcs))

    def test_each_accepts_a_return_to_form_field(self):
        for name, fn in self.funcs.items():
            names = [a.arg for a in fn.args.args + fn.args.kwonlyargs]
            self.assertIn("return_to", names, f"{name} 沒有收 return_to")

    def test_none_of_them_still_hardcodes_the_workbench(self):
        for name, fn in self.funcs.items():
            for node in ast.walk(fn):
                if isinstance(node, ast.Constant) and node.value == "/admin/handoffs":
                    self.fail(f"{name} 還寫死回 /admin/handoffs")

    def test_each_redirects_through_the_guard(self):
        for name, fn in self.funcs.items():
            guarded = any(
                isinstance(c, ast.Call) and isinstance(c.func, ast.Name)
                and c.func.id == "_safe_return_to" for c in ast.walk(fn))
            self.assertTrue(guarded, f"{name} 沒有經過 _safe_return_to，等於開放轉址")


class BothPagesSendTheFieldTests(unittest.TestCase):
    """handler 收得到，不代表表單送得出去——兩邊都要有東西才成立。"""

    def test_the_worksheet_sends_where_to_come_back_to(self):
        start = ADMIN_SOURCE.index("async def customer_worksheet(")
        block = ADMIN_SOURCE[start:ADMIN_SOURCE.index("\n@router", start)]
        self.assertIn("name='return_to'", block)
        self.assertIn("/admin/customers?", block, "回頁位置要帶著這一頁的篩選")
        # 三個表單（reply／resolve／claim）都要帶，漏一個那個動作就會跳走。
        self.assertEqual(3, block.count("{return_field}"),
                         "工單查詢上有三個表單，每一個都要帶 return_to")

    def test_the_workbench_keeps_the_page_number(self):
        start = ADMIN_SOURCE.index("async def handoffs(")
        block = ADMIN_SOURCE[start:ADMIN_SOURCE.index("\n@router", start)]
        self.assertIn("/admin/handoffs?page={current_page}", block)
        # 雙欄改版（2026-10-05）在每列加了「接手」快速鈕，它也 POST /claim、
        # 一樣要帶 return_to，否則從清單接手會被踢回第 1 頁。所以原本的
        # claim/reply/resolve/reassign/note/summarize 六個表單 → 變七個
        # （claim 出現兩次：工單控制區一個、列上快速鈕一個）。七個都要帶。
        self.assertEqual(7, block.count("{return_field}"),
                         "工作台上有七個表單（含列上接手鈕），每一個都要帶 return_to")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
