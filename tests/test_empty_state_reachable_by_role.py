# -*- coding: utf-8 -*-
"""空狀態裡的連結，**看的人的角色打不打得開**。

專案已經有兩支守空狀態的測試：
    test_empty_state_links.py       連結不是 404
    test_empty_state_can_create.py  指到的頁下面真的有 POST（能建東西）

**兩支都不檢查角色。**於是一個「連得到、頁面存在、也能建東西，但這個角色點下去 403」
的連結會全部通過——那正是假出口最完整的形狀：三道檢查都綠，使用者還是走不通。

2026-09-09 實際抓到三個（唯讀分析代理發現，我確認）：
`/admin/adaptive-learning`、`/admin/knowledge-import`、`/admin/audit`
在功能表上標成全角色，實際閘門寫在同檔的 helper 裡、只放行 admin。
**團隊 本人用 supervisor 帳號撞到其中一個才發現。**

這一份補上第三個問題：**這個角色點下去會不會被擋**。

判準來源是 `ADMIN_FEATURES`（它已由 `test_admin_feature_map.py` 與 handler 的
實際閘門對帳過），所以這裡不重複做 AST 推理——重複做的話兩邊會分岔，
而分岔的那天沒有人會發現。
"""
import importlib
import pathlib
import re
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.admin import ADMIN_FEATURES, HIDDEN_HREFS, _can_open, _defang_for  # noqa: E402

APP = ROOT / "app"
ROLES = ("admin", "supervisor", "agent")

# 空狀態區塊：<div class='empty'>…</div>，中間可能跨行、可能有巢狀 span。
EMPTY_BLOCK = re.compile(r"class='empty'>(.*?)</div>", re.S)
HREF = re.compile(r"href='(/admin[^']*)'")


def _roles_of(href):
    """這個路徑在功能表上宣告給哪些角色；None = 不在功能表裡。"""
    path = href.split("?")[0].split("#")[0].rstrip("/") or "/admin"
    for _group, items in ADMIN_FEATURES:
        for _name, _desc, h, roles in items:
            if h.rstrip("/") == path:
                return set(roles)
    return None


def _paths_served_by(path):
    """這個模組自己負責哪些 /admin 路徑。

    走 `module.router.routes` 而不是 `app.routes`——掛進 app 的 router
    在 `app.routes` 上看不到自己的 prefix（2026-09-08 踩過）。

    `route.path` **已經含 prefix**（實測 `admin_lottery` 是 `/admin/lottery`
    而不是 `/lottery`），所以這裡不再自己接一次；接了會變
    `/admin/lottery/admin/lottery`，比對永遠不中、排除永遠失效。
    """
    module = importlib.import_module(f"app.{path.stem}")
    router = getattr(module, "router", None)
    if router is None:
        return set()
    return {r.path.rstrip("/") or "/admin" for r in router.routes}


def _empty_state_links():
    """(檔名, 連結) —— 所有空狀態區塊裡的 /admin 連結。"""
    found = []
    for f in sorted(APP.glob("admin*.py")):
        src = f.read_text(encoding="utf-8")
        for block in EMPTY_BLOCK.findall(src):
            for href in HREF.findall(block):
                found.append((f.name, href))
    return found


class EmptyStateLinksAreReachableTests(unittest.TestCase):
    def test_population_is_not_empty(self):
        """母體先立起來。抓不到空狀態時，底下每一條都是空斷言。"""
        links = _empty_state_links()
        self.assertGreaterEqual(len(links), 10,
                                f"只抓到 {len(links)} 個空狀態連結，正則量錯對象了")

    def test_every_empty_state_link_is_reachable_by_every_role_that_sees_it(self):
        """空狀態的連結，不可以指向「看到它的人打不開」的頁。

        這一條的判準是**保守的**：只要那一頁在功能表上不是全角色，
        就要求它不要出現在空狀態裡——因為空狀態不知道現在是誰在看。

        （真正的解法是空狀態依角色決定放不放連結，`/admin/tenants` 已經那樣做了；
        在那之前，不放比放一個會 403 的好。）
        """
        # 2026-09-10 改判準：空狀態不知道誰在看，但**所有頁面都經過 `_page()`**，
        # 它會把「看的人打不開的頁」的連結換成純文字（`_defang_for`）。
        # 所以要問的不是「原始碼裡有沒有這條連結」，而是「送到打不開的人手上時，
        # 它還是不是一條可以點的連結」。用真的函式跑，不讀字串推理。
        #
        # 舊判準只看功能表的角色標記，而那份標記把三個中介層擋的頁寫成全角色，
        # 於是 16 處空狀態連到 403 的頁，這條測試一直是綠的。
        offenders = []
        for filename, href in _empty_state_links():
            for role in ROLES:
                if _can_open(role, href):
                    continue
                rendered = _defang_for(role, f"<div class='empty'><a href='{href}'>x</a></div>")
                if f"href='{href}'" in rendered:
                    offenders.append(f"{filename} 的空狀態連到 {href}，"
                                     f"{role} 打不開，送到他手上時仍是可點的連結——點下去會 403")
        self.assertEqual([], offenders,
                         "空狀態出現了會 403 的連結：\n  " + "\n  ".join(offenders))

    def test_empty_states_do_not_point_at_hidden_pages(self):
        """也不可以叫人去一個側欄與總覽都看不到的頁。

        2026-09-08 實犯：`/admin/tag-rules` 的空狀態叫人「先到圖文選單建一個」，
        而 `/admin/rich-menus` 在 `HIDDEN_HREFS` 裡——**那句話指向一個沒有入口的頁**。
        跟 `form-setup` 是同一種形狀：東西在，但找不到。
        """
        self.assertTrue(HIDDEN_HREFS, "沒有隱藏項時這條是空斷言，先確認母體")
        offenders = []
        for filename, href in _empty_state_links():
            path = href.split("?")[0].split("#")[0].rstrip("/")
            if path in HIDDEN_HREFS:
                offenders.append(f"{filename} 的空狀態連到 {href}，"
                                 f"但那一頁目前不列在側欄與總覽——"
                                 f"叫人去一個他找不到的地方")
        self.assertEqual([], offenders,
                         "空狀態指向被隱藏的頁：\n  " + "\n  ".join(offenders))


    def test_empty_states_do_not_name_hidden_pages_in_prose(self):
        """也不可以用**文字**叫人去一個隱藏的頁——沒有連結一樣是死路。

        上一條只看 `href`。2026-09-09 抓到的實犯沒有 href：
        `admin_tag_rules.py` 的空狀態寫「還沒有選單的話先到『圖文選單』建一個」，
        而「圖文選單」＝ `/admin/rich-menus`，正在 `HIDDEN_HREFS` 裡。
        **一個沒有連結的指路，比壞掉的連結更難被發現**，因為所有查連結的檢查都放它過。

        判準用功能表上的顯示名稱，不是路徑——使用者看得到的就是名稱。
        """
        hidden = {name: h for _g, items in ADMIN_FEATURES for name, _d, h, _r in items
                  if h in HIDDEN_HREFS}
        self.assertGreaterEqual(len(hidden), 5,
                                f"只對到 {len(hidden)} 個隱藏功能名，母體量錯對象了")
        offenders = []
        for f in sorted(APP.glob("admin*.py")):
            # 自己這一頁提到自己的名字不算誤導——人已經在那裡了。
            # 要抓的是「A 頁叫你去找不到的 B 頁」。
            own = _paths_served_by(f)
            for block in EMPTY_BLOCK.findall(f.read_text(encoding="utf-8")):
                for name, href in hidden.items():
                    if name in block and href not in own:
                        offenders.append(f"{f.name} 的空狀態叫人去「{name}」，"
                                         f"但那一頁目前不列在側欄與總覽")
        self.assertEqual([], offenders,
                         "空狀態用文字指向被隱藏的頁：\n  " + "\n  ".join(offenders))


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
