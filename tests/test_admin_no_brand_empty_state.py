# -*- coding: utf-8 -*-
"""「逐品牌列出」的頁空白時，說的話要對得上看的人是誰。

2026-09-09（唯讀分析代理抓到，我確認）：快取監控與使用量兩頁都印同一句
「您目前沒有被授權的品牌／請管理員到『帳號與稽核』為您加上品牌授權」。

**那句話對 admin 是錯的。**admin 的 `tenant_ids` 是 None、查詢條件是
`WHERE t.is_active`，所以空白代表「一個啟用中的品牌都沒有」，不是「沒被授權」。
叫一個管理員去請管理員幫他授權，是循環指路——他照做也走不出去。

這一份釘三件事：
1. admin 看到的是「沒有啟用中的品牌」，而且有一條真的走得出去的路；
2. 非 admin 看到的是「還沒被授權」，而且**不放連結**（帳號與稽核只有 admin 開得了，
   放一個他點不動的連結比不放更糟）；
3. 兩個呼叫點都走同一支 helper——各寫一份的話一定會分岔。
"""
import ast
import pathlib
import sys
import unittest
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.admin import _no_brand_rows_empty_state  # noqa: E402

ADMIN_SOURCE = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")

ADMIN = SimpleNamespace(role="admin", tenant_ids=set())
AGENT = SimpleNamespace(role="agent", tenant_ids=set())
SUPERVISOR = SimpleNamespace(role="supervisor", tenant_ids=set())


class NoBrandEmptyStateTests(unittest.TestCase):
    def test_admin_is_not_told_to_ask_an_admin(self):
        html = _no_brand_rows_empty_state(ADMIN, 7)
        self.assertIn("沒有啟用中的品牌", html)
        self.assertNotIn("被授權", html, "又把「沒有品牌」說成「你沒被授權」了")
        self.assertNotIn("請管理員", html, "管理員被叫去找管理員＝循環指路")

    def test_admin_gets_a_way_out(self):
        # 空狀態沒有出口，跟壞掉長得一樣。
        self.assertIn("/admin/tenants", _no_brand_rows_empty_state(ADMIN, 7))

    def test_non_admin_is_told_it_is_a_permission_thing(self):
        for actor in (AGENT, SUPERVISOR):
            html = _no_brand_rows_empty_state(actor, 7)
            self.assertIn("還沒有被授權任何品牌", html, f"{actor.role} 看到的說法不對")

    def test_non_admin_gets_no_link_it_cannot_open(self):
        """刻意不給連結：帳號與稽核只有 admin 開得了。

        指向一個「這個角色點下去 403」的頁，是假出口的完整形狀——
        頁面在、連結對、點下去走不通。不放比放好。
        """
        for actor in (AGENT, SUPERVISOR):
            html = _no_brand_rows_empty_state(actor, 7)
            self.assertNotIn("href=", html,
                             f"{actor.role} 的空狀態放了連結，先確認他點得開再放")

    def test_both_roles_say_it_is_not_a_fault(self):
        for actor in (ADMIN, AGENT):
            self.assertIn("不是故障", _no_brand_rows_empty_state(actor, 7))

    def test_colspan_follows_the_table_it_sits_in(self):
        # 兩頁欄數不同（快取 7、使用量 11）；寫死一個會讓其中一頁排版跑掉。
        self.assertIn("colspan='7'", _no_brand_rows_empty_state(ADMIN, 7))
        self.assertIn("colspan='11'", _no_brand_rows_empty_state(ADMIN, 11))

    def test_missing_actor_falls_back_to_the_safe_wording(self):
        """actor 拿不到時走非 admin 那一支——寧可少說，不要對管理員說錯話。"""
        html = _no_brand_rows_empty_state(None, 7)
        self.assertIn("還沒有被授權任何品牌", html)


class BothPagesShareOneHelperTests(unittest.TestCase):
    """兩份一模一樣的文案分岔的那天，沒有人會發現。"""

    HANDLERS = ("cache_observability", "usage_observability")

    def test_both_handlers_call_the_helper(self):
        tree = ast.parse(ADMIN_SOURCE)
        found = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.AsyncFunctionDef) and node.name in self.HANDLERS:
                found[node.name] = any(
                    isinstance(c, ast.Call) and isinstance(c.func, ast.Name)
                    and c.func.id == "_no_brand_rows_empty_state"
                    for c in ast.walk(node))
        self.assertEqual(set(self.HANDLERS), set(found), "handler 名字改過了，這條測空了")
        for name, ok in found.items():
            self.assertTrue(ok, f"{name} 沒有走共用 helper，文案會分岔")

    def test_the_old_circular_wording_is_gone_everywhere(self):
        self.assertNotIn("您目前沒有被授權的品牌", ADMIN_SOURCE.replace(
            # 這一句只准出現在 helper 的說明文字裡（記錄它為什麼被換掉）。
            "「您目前沒有被授權的品牌／請管理員為您加上品牌授權」。", ""))


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
