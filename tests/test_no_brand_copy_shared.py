# -*- coding: utf-8 -*-
"""「一個品牌都沒有」這件事，全站要用同一種說法，而且要看讀的人是誰。

2026-09-09 異質審查（F2）：`_no_brand_rows_empty_state` 只修了快取監控與使用量兩處，
**同型的錯全站還有 9 處**——都不分角色，一律說「你的帳號還沒有被授權」。
對 admin 那句話是錯的：他的 `tenant_ids` 是 None，空白代表「一個啟用中的品牌都沒有」，
叫他去請管理員授權是循環指路，他照做也走不出去。

這一輪接上兩個最該修的：
  `admin_tag_rules.py`         全角色看得到的**活頁**（不在 HIDDEN_HREFS）
  `admin_knowledge_import.py`  **admin 專屬頁**——所以那句話對它的每一個讀者都是錯的

母體是「有呼叫 `no_brand_empty_state` 的模組」。剩下 7 處在隱藏的行銷頁，
記在殘留清單裡，不在這一份的守備範圍——`test_all_known_offenders_are_listed`
會把那份清單釘住，免得它被默默忘掉。
"""
from __future__ import annotations

import ast
import pathlib
import sys
import unittest
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.admin import no_brand_empty_state  # noqa: E402

APP = ROOT / "app"

ADMIN = SimpleNamespace(role="admin", tenant_ids=set())
SUPERVISOR = SimpleNamespace(role="supervisor", tenant_ids=set())
AGENT = SimpleNamespace(role="agent", tenant_ids=set())

# 接上共用文案的模組。2026-09-09 分兩批做完：
#   第一批（審查當下）：admin.py、admin_tag_rules.py（活頁）、admin_knowledge_import.py（admin 專屬頁）
#   第二批（團隊「還缺啥立刻補」）：剩下 7 個行銷頁，共 8 處
# 加一個新的呼叫端時要一起加進來，否則下面的對帳框不到它。
WIRED = ("admin.py", "admin_tag_rules.py", "admin_knowledge_import.py",
         "admin_birthdays.py", "admin_campaigns.py", "admin_catalog.py",
         "admin_journeys.py", "admin_lottery.py", "admin_rich_menus.py",
         "admin_short_links.py")

# 舊的那句話。**全站一個字都不該再出現**——留著這個常數是為了讓「已經清乾淨」
# 這件事有人在守，而不是靠記憶。
OLD_WORDING = "沒有被授權管理任何品牌"


class WhatEachRoleIsToldTests(unittest.TestCase):
    def test_admin_is_told_there_are_no_brands(self):
        html = no_brand_empty_state(ADMIN, "測試理由。")
        self.assertIn("沒有啟用中的品牌", html)
        self.assertNotIn("被授權", html, "又把「沒有品牌」說成「你沒被授權」了")
        self.assertNotIn("請管理員", html, "管理員被叫去找管理員＝循環指路")

    def test_admin_gets_a_way_out(self):
        self.assertIn("/admin/tenants", no_brand_empty_state(ADMIN, "測試理由。"))

    def test_non_admin_is_told_it_is_a_permission_thing(self):
        for actor in (SUPERVISOR, AGENT):
            with self.subTest(role=actor.role):
                html = no_brand_empty_state(actor, "測試理由。")
                self.assertIn("還沒有被授權任何品牌", html)

    def test_non_admin_gets_no_link_it_cannot_open(self):
        """帳號與稽核只有 admin 開得了。給他一個會 403 的連結比不給更糟。"""
        for actor in (SUPERVISOR, AGENT):
            with self.subTest(role=actor.role):
                self.assertNotIn("href=", no_brand_empty_state(actor, "測試理由。"))

    def test_the_page_supplies_its_own_reason(self):
        """共用的是標題與出路，理由各頁自己給——磨成通則就沒有人看得懂。"""
        html = no_brand_empty_state(ADMIN, "貼標規則綁在品牌上，沒有品牌就沒有規則可設。")
        self.assertIn("貼標規則綁在品牌上", html)

    def test_missing_actor_falls_back_to_the_safe_wording(self):
        self.assertIn("還沒有被授權", no_brand_empty_state(None, "測試理由。"))

    def test_it_says_it_is_not_a_fault(self):
        for actor in (ADMIN, AGENT):
            self.assertIn("不是故障", no_brand_empty_state(actor, "測試理由。"))


class EveryWiredModuleUsesItTests(unittest.TestCase):
    def _calls(self, filename):
        tree = ast.parse((APP / filename).read_text(encoding="utf-8"))
        return [n for n in ast.walk(tree)
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                and n.func.id == "no_brand_empty_state"]

    def test_population_is_not_empty(self):
        self.assertEqual(10, len(WIRED), "接上的模組數量變了，先確認母體")
        for filename in WIRED:
            self.assertTrue((APP / filename).exists(), f"{filename} 不見了")

    def test_each_wired_module_actually_calls_it(self):
        for filename in WIRED:
            with self.subTest(module=filename):
                self.assertTrue(self._calls(filename),
                                f"{filename} 沒有走共用文案，會自己長出一份")

    def _wrappers(self, tree):
        """自己會呼叫 `no_brand_empty_state` 的函式——它們也吃 actor，也會弄丟。"""
        names = set()
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if any(isinstance(c, ast.Call) and isinstance(c.func, ast.Name)
                   and c.func.id == "no_brand_empty_state" for c in ast.walk(node)):
                names.add(node.name)
        return names

    def test_every_call_passes_an_actor_not_a_literal_none(self):
        """把 `None` 寫死進去＝永遠走非 admin 那一支，等於沒修。

        2026-09-09 蓄意違規 F3 存活的教訓：這一條原本只看**直接**呼叫
        `no_brand_empty_state` 的地方。`admin_knowledge_import` 中間包了一層
        `_empty_no_brands(actor)`，所以把那一層改成 `_empty_no_brands(None)`
        整條路就啞了，而測試全綠——**actor 可以在任何一跳被弄丟，不是只有最後一跳**。
        現在連「會呼叫它的那些函式」的呼叫點一起看。
        """
        for filename in WIRED:
            tree = ast.parse((APP / filename).read_text(encoding="utf-8"))
            watched = {"no_brand_empty_state"} | self._wrappers(tree)
            for call in ast.walk(tree):
                if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                        and call.func.id in watched):
                    continue
                first = call.args[0] if call.args else None
                with self.subTest(module=filename, fn=call.func.id):
                    self.assertFalse(
                        isinstance(first, ast.Constant) and first.value is None,
                        f"{filename} 的 {call.func.id}() 把 None 寫死當 actor 傳進去")

    def test_the_old_wording_is_gone_from_the_wired_modules(self):
        for filename in WIRED:
            src = (APP / filename).read_text(encoding="utf-8")
            body = "\n".join(line for line in src.splitlines()
                             if not line.strip().startswith("#"))
            with self.subTest(module=filename):
                self.assertNotIn("你的帳號還沒有被授權管理任何品牌", body,
                                 f"{filename} 還留著舊的不分角色文案")

    def test_the_old_wording_is_gone_from_the_whole_app(self):
        """舊文案在**整個 app/** 都不該再出現。

        上一條只掃 WIRED 裡的檔案，所以「有人新開一頁、又抄了那句話」抓不到。
        這一條掃全部 `admin*.py`——母體不是我列的清單，是磁碟上真正有幾個檔。

        2026-09-09 的兩批修正之前，這句話在 10 個地方出現過；審查抓到我第一批
        只修了 3 個。這一條讓「修的範圍比病灶小」下次會紅，而不是等下一次審查。
        """
        modules = sorted(APP.glob("admin*.py"))
        self.assertGreaterEqual(len(modules), 15,
                                f"只掃到 {len(modules)} 個模組，母體量錯對象了")
        offenders = [f.name for f in modules
                     if OLD_WORDING in f.read_text(encoding="utf-8")]
        self.assertEqual([], offenders,
                         "這些頁還在把「沒有品牌」說成「你沒被授權」：\n  "
                         + "\n  ".join(offenders))


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
