"""中獎與生日的「建立草稿」按鈕。

`campaign_handoff` 那一刀把名單交給群發的能力做好了，但後台沒有按鈕呼叫它——
這是這個專案反覆出現的同一件事第八次：能力做好了，沒有人碰得到。

這個檔案測兩件事，第二件比第一件重要：

    按鈕真的在畫面上、端點真的按得到。
    **按下去不會送出任何訊息。**

第二件是整個發送路徑的紅線。這兩顆按鈕做的是「幫你把名單交過去」，
不是「幫你送出去」——它們只建草稿，而草稿仍然要走完審核、明確的
allow_list 與狀態檢查才送得出去。
"""
import ast
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

LOTTERY = (ROOT / "app" / "admin_lottery.py").read_text(encoding="utf-8")
BIRTHDAYS = (ROOT / "app" / "admin_birthdays.py").read_text(encoding="utf-8")
HANDOFF = (ROOT / "app" / "campaign_handoff.py").read_text(encoding="utf-8")


def _called(source: str) -> set[str]:
    """實際被呼叫的名字。用 AST 不用字串比對——這兩個檔案的說明卡裡
    都在解釋「為什麼不直接送出」，字串比對會被那些話騙
    （這個 repo 已經被同型問題咬過六次）。"""
    return {
        node.func.attr
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }


class TheButtonsExistTests(unittest.TestCase):
    def test_the_lottery_page_offers_a_draft_button(self):
        self.assertIn("/notify-draft", LOTTERY, "中獎名單旁邊沒有建立草稿的按鈕")
        self.assertIn("建立通知草稿", LOTTERY)

    def test_the_birthday_page_offers_a_draft_button(self):
        self.assertIn("/greeting-draft", BIRTHDAYS)
        self.assertIn("建立祝福草稿", BIRTHDAYS)

    def test_both_endpoints_answer_instead_of_being_swallowed(self):
        """真的送請求進去。422 代表被別的路由當成參數吃掉了——
        路由列表看起來會完全正常，只有打一個請求才知道
        （對帳頁那一刀就是這樣發現的）。"""
        from fastapi.testclient import TestClient
        from app.main import app
        client = TestClient(app, raise_server_exceptions=False)
        for path in ("/admin/lottery/7/notify-draft",
                     "/admin/birthdays/greeting-draft"):
            response = client.post(path, follow_redirects=False)
            self.assertNotEqual(response.status_code, 422, f"{path} 被路由吃掉了")
            self.assertLess(response.status_code, 500, f"{path}：{response.text[:150]}")


class TheButtonsDoNotSendTests(unittest.TestCase):
    """這一組是紅線。"""

    def test_neither_admin_calls_the_sender(self):
        for name, source in (("抽獎", LOTTERY), ("生日", BIRTHDAYS)):
            called = _called(source)
            self.assertNotIn("send_campaign", called, f"{name}後台開始能真的送訊息了")
            self.assertNotIn("run_journey", called)

    def test_no_send_related_call_passes_apply_true(self):
        """`apply=True` 本身不是紅線——要看是**哪一個函式**的 apply。

        第一版斷言「後台不准出現任何 apply=True」，結果紅在開獎那一行：
        `lottery.draw(apply=True)` 是這顆按鈕存在的理由，它抽的是獎不是
        送訊息。把兩種 apply 混為一談，等於要求開獎按鈕不能開獎。

        真正的紅線是送訊息那幾支：`send_campaign` 與 `run_journey`。
        """
        senders = {"send_campaign", "run_journey", "push", "send"}
        for name, source in (("抽獎", LOTTERY), ("生日", BIRTHDAYS)):
            for node in ast.walk(ast.parse(source)):
                if not isinstance(node, ast.Call):
                    continue
                target = getattr(node.func, "attr", None)
                if target not in senders:
                    continue
                for keyword in node.keywords:
                    if keyword.arg == "apply":
                        self.assertNotEqual(
                            getattr(keyword.value, "value", None), True,
                            f"{name}後台第 {node.lineno} 行對 {target} 開了 apply")

    def test_drawing_a_lottery_still_really_draws(self):
        """反面：開獎那一行必須留著 apply=True。

        上面那條放寬之後，若有人把開獎也改成預演，這一頁會安靜地變成
        「按了沒反應」——而抽獎的價值就在於它真的抽。
        """
        found = [
            node for node in ast.walk(ast.parse(LOTTERY))
            if isinstance(node, ast.Call)
            and getattr(node.func, "attr", None) == "draw"
            and any(k.arg == "apply" and getattr(k.value, "value", None) is True
                    for k in node.keywords)
        ]
        self.assertTrue(found, "開獎端點不再真的開獎了")

    def test_the_handoff_module_only_creates_drafts(self):
        """轉交模組自己也不能有送出的路徑——按鈕擋住了，但下一個呼叫端未必。"""
        called = _called(HANDOFF)
        self.assertNotIn("send_campaign", called)
        self.assertNotIn("approve", called,
                         "轉交時就把活動審核掉，等於把三道鎖拿掉一道")

    def test_the_lottery_page_says_it_will_not_send(self):
        """按鈕旁邊要寫「不會送出」。寫在下面那張說明卡裡不夠——
        按鈕旁邊才是人真的會讀的地方。"""
        index = LOTTERY.index("/notify-draft")
        nearby = LOTTERY[index:index + 700]
        self.assertIn("不會送出", nearby)

    def test_the_birthday_page_says_it_will_not_send(self):
        index = BIRTHDAYS.index("/greeting-draft")
        nearby = BIRTHDAYS[index:index + 700]
        self.assertIn("不會送出", nearby)


class TheNoticeMatchesRealityTests(unittest.TestCase):
    """說明卡與程式碼不能互相矛盾。

    抽獎後台原本的說明寫著「這個後台按不出通知中獎者」，而現在畫面上
    有一顆按鈕了。留著那句話比沒有說明更糟：它會讓人以為按鈕不存在，
    或以為那顆按鈕會送訊息——兩種誤解都很貴。
    """

    def test_the_notice_does_not_claim_there_is_no_button(self):
        self.assertNotIn("這個後台按不出「通知中獎者」", LOTTERY,
                         "說明卡還在說沒有按鈕，但按鈕已經加上去了")

    def test_the_notice_explains_the_two_steps(self):
        index = LOTTERY.index("_NO_NOTIFY_NOTICE")
        card = LOTTERY[index:index + 900]
        self.assertIn("草稿", card)
        self.assertIn("送不出", card)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
