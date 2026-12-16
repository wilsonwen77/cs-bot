"""後台建立與啟用旅程。

這一段補的是「三條旅程一條都開不了」——原本頁面只寫著「請工程端呼叫
journeys.create_journey」，那句話的意思是這個功能對使用者不存在。

但補上按鈕的同時多了一個風險：介面上出現了會改變發送狀態的東西。
所以這裡測的重點有兩個，而且第二個比第一個重要：

    建得起來、啟用得了。
    **這一頁仍然沒有任何辦法真的送出訊息。**

第二點有 tests/test_journey_runner.py 的護欄盯著整個模組，這裡再從
新增的端點這一側確認一次——保護最容易在「順手加個按鈕」的那次改版中消失。
"""
import ast
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import admin, admin_journeys, journeys, line_messages  # noqa: E402

SOURCE = (ROOT / "app" / "admin_journeys.py").read_text(encoding="utf-8")


class SuggestedContentTests(unittest.TestCase):
    """建議文案是顧客真的會收到的字，不是佔位符。"""

    def test_every_journey_kind_has_a_draft_ready(self):
        for kind in journeys.KINDS:
            self.assertIn(kind, admin_journeys._SUGGESTED,
                          f"{kind} 沒有建議內容，按下按鈕會炸掉")

    def test_the_suggested_text_becomes_a_valid_line_message(self):
        """組不成合法的 LINE 訊息物件的話，草稿建得起來但送出時才會爆——
        而那時候是排程在跑，沒有人看著。"""
        for kind in journeys.KINDS:
            messages = admin_journeys._suggested_messages(kind)
            self.assertTrue(messages)
            self.assertEqual(messages[0]["type"], "text")
            self.assertTrue(messages[0]["text"].strip())

    def test_the_winback_message_tells_people_they_need_not_reply(self):
        """喚回訊息最容易被讀成推銷，而封鎖不可逆——顧客不會自己加回來。
        一句「不用特別回覆」換來的是他不必為了不理我們而封鎖我們。"""
        text = admin_journeys._SUGGESTED[journeys.WINBACK]["text"]
        self.assertIn("不用特別回覆", text)

    def test_the_welcome_waits_hours_and_the_winback_waits_weeks(self):
        # 兩者搞反的話，新好友三十天後才收到歡迎、沉默的人三小時就被追著跑。
        welcome = admin_journeys._SUGGESTED[journeys.WELCOME]["delay_hours"]
        winback = admin_journeys._SUGGESTED[journeys.WINBACK]["delay_hours"]
        self.assertLess(welcome, 24)
        self.assertGreaterEqual(winback, 24 * 14)

    def test_the_drafts_address_the_person_and_the_brand(self):
        # 這兩個變數在送出時才會被代入。少了它們，三個品牌會發出一模一樣
        # 而且沒有稱呼的罐頭訊息。
        for kind in journeys.KINDS:
            text = admin_journeys._SUGGESTED[kind]["text"]
            self.assertIn("{{會員姓名}}", text, f"{kind} 沒有稱呼顧客")


class StillNoSendButtonTests(unittest.TestCase):
    """新增端點之後，這一頁仍然送不出任何訊息。"""

    def test_the_admin_never_calls_run_journey(self):
        """看實際呼叫，不看字串。

        `run_journey` 這幾個字在檔頭出現過——那是在解釋「為什麼這裡不呼叫它」。
        用字串比對的話，這條測試會被那句解釋騙成紅的；而反過來寫（比對
        「沒出現」）則會被同一句解釋騙成永遠紅。兩種都不是在測程式。
        （代理在 tests/test_journey_runner.py 也踩過同型的坑，那次是被
        docstring 裡的 "apply=False" 騙成永遠綠。）
        """
        called = {
            node.func.attr
            for node in ast.walk(ast.parse(SOURCE))
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        }
        self.assertNotIn("run_journey", called,
                         "後台開始能真的送訊息了——那道鎖是給沒有人看著的排程用的")

    def test_the_admin_never_passes_apply_true(self):
        """同樣看 AST：找每一個叫 apply 的關鍵字參數，值不可以是 True。"""
        for node in ast.walk(ast.parse(SOURCE)):
            if not isinstance(node, ast.Call):
                continue
            for keyword in node.keywords:
                if keyword.arg == "apply":
                    self.assertNotEqual(
                        getattr(keyword.value, "value", None), True,
                        f"第 {node.lineno} 行在後台開了 apply，"
                        "等於把送出那道鎖從介面繞過去")

    def test_creating_makes_a_draft_not_an_active_journey(self):
        """建立就啟用的話，按錯的代價從零變成「開始排人」。"""
        index = SOURCE.index("async def create_journey")
        body = SOURCE[index:index + 2000]
        self.assertNotIn("activate", body,
                         "建立的同時就啟用了，建立與啟用分兩步的意義就沒了")

    def test_activating_only_enrols_and_says_so(self):
        # 使用者按下「啟用」時要知道自己按了什麼。這裡釘住的是那句說明，
        # 因為「啟用」兩個字很容易被讀成「開始發訊息」。
        index = SOURCE.index("async def set_status")
        body = SOURCE[index:index + 2000]
        self.assertIn("排進隊伍", body)


class GuardTests(unittest.TestCase):
    def test_both_new_endpoints_check_the_login_first(self):
        for name in ("create_journey", "set_status"):
            index = SOURCE.index(f"async def {name}")
            head = SOURCE[index:index + 900]
            self.assertIn("_guard", head, f"{name} 沒有登入檢查")

    def test_an_unknown_kind_is_refused_before_it_reaches_the_table(self):
        """`_SUGGESTED[kind]` 對沒見過的 kind 是 KeyError，
        而一個 500 頁面比一句話難懂得多。"""
        index = SOURCE.index("async def create_journey")
        body = SOURCE[index:index + 1500]
        self.assertIn("kind not in _SUGGESTED", body)

    def test_the_brand_comes_from_the_form_so_it_must_be_checked(self):
        # tenant_id 是使用者送上來的，沒有比對授權的話，
        # 換個數字就能替別人家品牌建旅程。
        index = SOURCE.index("async def create_journey")
        body = SOURCE[index:index + 1500]
        self.assertIn("_allowed(actor", body)

    def test_both_new_paths_are_closed_to_the_emergency_token(self):
        """緊急權杖是全部帳號都進不去時的救援鑰匙，
        不該能決定誰會被自動發訊息。"""
        for path in ("/admin/journeys/create", "/admin/journeys/5/status"):
            self.assertTrue(path.startswith(admin.EMERGENCY_ADMIN_DENIED),
                            f"{path} 沒有被擋在緊急權杖之外")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
