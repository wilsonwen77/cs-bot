"""顧客不該收到沉默。

這個檔案守兩種沉默，它們的成因不同，但顧客看到的一模一樣：

    沒說     程式走到某個分支就 return 了，一句話都沒送。
    說了沒到  送出去了，LINE 拒收（權杖過期／限流／500），而失敗被丟掉。

第二種是 2026-09-06 補的。原本 `reply()` 把 `_post()` 的成敗丟掉，
19 個呼叫端沒有一個接得住；而呼叫端的順序是**先寫進對話紀錄、再送出**，
所以結果是顧客什麼都沒收到、紀錄說我們回了、沒有人知道。那筆「沒答到」
也不會出現在知識缺口報表裡——它同時污染了我們用來發現問題的工具。

對照組是人工客服：`admin.py` 的回覆路徑會檢查送達，失敗回 502。
同一件事，真人會叫，機器人靜音。

兩種放在同一個檔，是因為下一個查「顧客怎麼沒收到」的人只會打開一個檔案。
"""
from __future__ import annotations

import ast
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.channels import line_channel                                # noqa: E402

SOURCE = (ROOT / "app" / "channels" / "line_channel.py").read_text(encoding="utf-8")


class LineNoSilentTerminalTests(unittest.TestCase):
    """第一種沉默：分支走到底卻沒送任何東西。"""

    def test_handoff_branch_replies_instead_of_silent_return(self):
        start = SOURCE.index('        if conv["status"] == "handoff":')
        end = SOURCE.index('        if lang != conv["preferred_lang"]:', start)
        block = SOURCE[start:end]
        self.assertIn("await reply", block)
        self.assertIn("我有收到，這句會一起留在客服紀錄裡", block)

    def test_menu_routing_precedes_handoff_lock(self):
        self.assertLess(SOURCE.index("if menu_kind:"), SOURCE.index('if conv["status"] == "handoff":'))

    def test_support_waiting_precedes_handoff_lock(self):
        self.assertLess(SOURCE.index("if _is_support_command(text):"), SOURCE.index('if conv["status"] == "handoff":'))
        self.assertIn("每 10 秒", SOURCE)
        self.assertIn("30 秒", SOURCE)

    def test_contact_form_flow_precedes_handoff_lock(self):
        self.assertLess(SOURCE.index('if flow and flow.get("step") != "idle":'), SOURCE.index('if conv["status"] == "handoff":'))


class ReplyReportsWhetherItArrivedTests(unittest.IsolatedAsyncioTestCase):
    """第二種沉默：送出去了但沒到，而且沒有人知道。

    這裡守的不是「修好了」——送失敗之後要做什麼還沒決定（重試多半沒用，
    reply token 約一分鐘就失效；改用 push 要錢，輕用量方案每月 200 則
    不可加購；標記對話要有人看）。守的是**它變得數得出來**：
    在那之前連「一週發生幾次」都答不出來，而答不出來就沒辦法決定
    值不值得花那個代價。
    """

    async def test_a_refused_reply_comes_back_as_false(self):
        with mock.patch.object(line_channel, "_post",
                               new=mock.AsyncMock(return_value=False)):
            delivered = await line_channel.reply("token", "您好", "access")
        self.assertFalse(delivered, "送失敗卻回報成功——呼叫端就沒有機會知道")

    async def test_a_delivered_reply_comes_back_as_true(self):
        with mock.patch.object(line_channel, "_post",
                               new=mock.AsyncMock(return_value=True)):
            delivered = await line_channel.reply("token", "您好", "access")
        self.assertTrue(delivered)

    async def test_carousels_report_the_same_way(self):
        # reply_messages 是輪播卡走的路，跟純文字同一種失敗方式。
        with mock.patch.object(line_channel, "_post",
                               new=mock.AsyncMock(return_value=False)):
            delivered = await line_channel.reply_messages(
                "token", [{"type": "text"}], "access")
        self.assertFalse(delivered)

    async def test_the_failure_leaves_a_countable_mark(self):
        """要能被搜尋、被計數、被告警。

        `_post` 本來就會記一行錯誤，但那行跟「載入動畫送失敗」「推播送失敗」
        混在一起。要回答「顧客問了問題卻沒得到答案，一週幾次」，
        需要一個只屬於這件事的標記。
        """
        with mock.patch.object(line_channel, "_post",
                               new=mock.AsyncMock(return_value=False)), \
                self.assertLogs(line_channel.logger, level="ERROR") as captured:
            await line_channel.reply("token", "您好", "access")
        self.assertIn(line_channel.REPLY_NOT_DELIVERED, "\n".join(captured.output))

    async def test_a_successful_reply_says_nothing(self):
        # 成功也記一行的話，那個標記就沒辦法拿來計數了。
        with mock.patch.object(line_channel, "_post",
                               new=mock.AsyncMock(return_value=True)):
            with self.assertNoLogs(line_channel.logger, level="ERROR"):
                await line_channel.reply("token", "您好", "access")

    async def test_the_mark_carries_no_customer_text_or_identifier(self):
        """計數用的那一行不准夾帶個資。

        這條規則本身由 tests/test_provider_online_usage.py 的 log 護欄守著，
        這裡再驗一次實際輸出——因為這是新開的一條記錄路徑，
        而那個護欄看的是靜態的呼叫形狀，不是跑出來的字。
        """
        with mock.patch.object(line_channel, "_post",
                               new=mock.AsyncMock(return_value=False)), \
                self.assertLogs(line_channel.logger, level="ERROR") as captured:
            await line_channel.reply("R-TOKEN-SECRET", "顧客說的話", "access")
        joined = "\n".join(captured.output)
        self.assertNotIn("顧客說的話", joined)
        self.assertNotIn("R-TOKEN-SECRET", joined)


class TheResultIsNotThrownAwayAgainTests(unittest.TestCase):
    """`reply()` 的回傳值不准再被宣告成 None。

    這條擋的是復發。回傳型別如果被改回 `-> None`，19 個呼叫端不會有任何
    一個報錯——它們本來就都沒接住——而「送失敗會被知道」這件事會安靜地消失，
    跟 2026-09-06 之前一模一樣。
    """

    def _returns(self, name: str):
        for node in ast.walk(ast.parse(SOURCE)):
            if (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and node.name == name):
                return node.returns
        return None

    def test_both_reply_helpers_still_report_delivery(self):
        for name in ("reply", "reply_messages"):
            with self.subTest(name=name):
                returns = self._returns(name)
                self.assertIsNotNone(returns, f"{name} 找不到，護欄失去對象")
                self.assertEqual(
                    getattr(returns, "id", None), "bool",
                    f"{name} 不再回報送達與否——送失敗會像 2026-09-06 之前那樣消失")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
