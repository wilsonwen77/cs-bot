"""V4 人性化狀態層：空狀態要指路，危險操作要先問。

設計研究實測：23 處空狀態全是「目前沒有 XXX」，沒有一處告訴使用者下一步；
4 個危險按鈕只有 2 個有確認——停用帳號、駁回提案按下去就直接執行。

團隊 兩次回饋「介面不夠人性化」。V2 修了顏色語意，這裡修文字與互動。
"""
from __future__ import annotations

import pathlib
import re
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

ADMIN_SOURCE = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")


def _confirm_prompts() -> list[str]:
    """抓出每個 confirm() 的提示文字。

    不能用 confirm\\('([^']+)'\\) —— 這些字串在 f-string 裡，內容本身會出現
    單引號（例如 {html.escape(u['username'])}），簡單的 regex 會在那裡斷掉。
    改成從 confirm( 之後抓到該行結尾的 ')" 之前。
    """
    prompts = []
    for match in re.finditer(r"confirm\(\\?'", ADMIN_SOURCE):
        tail = ADMIN_SOURCE[match.end():match.end() + 400]
        # 提示文字結束於 ') 或 \')，取最先出現的那個
        ends = [i for i in (tail.find("\\')"), tail.find("')")) if i != -1]
        prompts.append(tail[:min(ends)] if ends else tail)
    return prompts


class DangerousActionsTests(unittest.TestCase):
    def test_every_danger_button_asks_before_acting(self):
        """危險按鈕不能按下去就執行——尤其是別人看不到後果的那種。"""
        unguarded = []
        for match in re.finditer(r"<form[^>]*?>(?:(?!</form>).)*?class=['\"]danger['\"]",
                                 ADMIN_SOURCE, re.S):
            block = match.group(0)
            if "confirm(" not in block:
                action = re.search(r"action=['\"]([^'\"]+)", block)
                unguarded.append(action.group(1) if action else block[:60])
        self.assertEqual(
            unguarded, [],
            f"這些危險操作按下去就直接執行，沒有問過使用者：{unguarded}",
        )

    def test_confirmations_say_what_happens_not_just_are_you_sure(self):
        """「確定嗎？」等於沒問。要說會發生什麼、能不能救回來。"""
        prompts = _confirm_prompts()
        self.assertGreaterEqual(len(prompts), 4, "四個危險操作都該有確認")
        for prompt in prompts:
            self.assertGreater(
                len(prompt), 20,
                f"確認文字太短，沒說清楚後果：{prompt}")

    def test_disabling_an_account_explains_it_is_reversible(self):
        # 停用不是刪除。不講清楚，管理員會不敢按。
        # 這段確認文字跨了多行 f-string，直接在原始碼裡找完整語句最可靠。
        self.assertIn("確定停用", ADMIN_SOURCE)
        self.assertIn("之後可以重新啟用", ADMIN_SOURCE,
                      "要講清楚停用可以復原，否則管理員不敢按")
        self.assertIn("最慢一分鐘內失效", ADMIN_SOURCE,
                      "要說出既有登入多久失效，那是管理員真正在問的事")


class EmptyStateTests(unittest.TestCase):
    def test_empty_states_tell_the_reader_what_to_do_next(self):
        """只說「沒有資料」等於把「所以呢」丟給使用者自己想。"""
        blocks = re.findall(r"<div class='empty'>(.*?)</div>", ADMIN_SOURCE, re.S)
        self.assertGreaterEqual(len(blocks), 6, "至少六處常見空狀態要改成有指引的版本")
        for block in blocks:
            self.assertIn("<b>", block, "空狀態要有標題說明現況")
            self.assertIn("<span>", block, "空狀態要有第二行說明下一步")
            # 指路可以是連結，也可以是明確的指令名稱。
            has_direction = ("href=" in block or "scripts/" in block
                             or "請管理員" in block)
            self.assertTrue(has_direction,
                            f"這個空狀態沒告訴使用者下一步：{block[:70]}")

    def test_no_empty_state_falls_back_to_a_single_grey_line(self):
        """2026-09-02：`.empty` 元件當時只用在 7 處，另外 18 處是單行灰字。

        那些長這樣：`or "<tr><td colspan=5 class='muted'>尚無品牌</td></tr>"`。
        單行灰字只回答了「這裡是空的」，沒回答「所以我現在該做什麼」——
        而空狀態最常出現的時機，正好是使用者第一次打開這一頁、最不知道要做什麼的時候。

        比對的是「清單為空時的那個 or 後備字串」，不是任何含有『沒有』的灰字。
        後者會誤傷正常的說明文案（報表頁就有一段講「沒有樣本的欄位顯示 0 分」）。
        寫這條的當下，這支正則在改動前的備份上抓到 17 處，一處不多一處不少；
        另有 1 處寫成 `if candidates else "<p class='muted'>…"`（自我學習的候選清單），
        一起改掉了，總共 18 處。`else` 沒有寫進正則裡是刻意的——加進去會連
        「已結案 / 已由其他客服接手」這種正常的條件式行內灰字一起抓，變成假警報。
        那一處由下面 `.empty` 的總數把關。
        """
        offenders = re.findall(
            r"""\bor\s*\(?\s*(?:f?['"])<(?:tr|td|p|li|span|div)\b"""
            r"""[^\n]*?class=\s*\\?['"]?muted""",
            ADMIN_SOURCE)
        self.assertEqual(
            offenders, [],
            "這些空狀態還是單行灰字，請改用 .empty 並寫出下一步："
            f"{offenders}")

    def test_every_empty_state_uses_the_shared_component(self):
        # 18 處改完之後總數是 25；再少就是有人把某一處改回單行了。
        self.assertGreaterEqual(
            ADMIN_SOURCE.count("class='empty'"), 25,
            "空狀態的數量變少了，確認是不是有人把某一處改回 muted 單行")

    def test_no_permission_is_not_presented_as_a_malfunction(self):
        # 「沒有可查看的品牌」很容易被當成系統壞了。
        blocks = re.findall(r"<div class='empty'>(.*?)</div>", ADMIN_SOURCE, re.S)
        permission = [b for b in blocks if "沒有被授權" in b]
        self.assertTrue(permission, "權限造成的空清單要明說是權限，不是故障")
        for block in permission:
            self.assertIn("不是故障", block)

    def test_the_empty_and_notice_components_exist_in_css(self):
        from app.admin import CSS
        for selector in (".empty{", ".empty b{", ".empty span{", ".notice{"):
            self.assertIn(selector, CSS, selector)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
