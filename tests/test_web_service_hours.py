# -*- coding: utf-8 -*-
"""網頁聊天視窗的服務時間，要跟後端同一個來源。

2026-09-09：widget 的留言卡片把服務時間**寫死**成
「週一至週五 09:00–18:00（台北時間）」，而 `resolve_service_hours().describe()`
回的是「週一至週五 09:00–18:00（**12:00–13:00 午休**）」。

午休那一段整個不見了。中午 12:30 來的網頁顧客照著那句話會以為有人在，
留完資料等回覆——而那一小時沒有人。
更廣的問題是班表**逐品牌可設定**，所以寫死的那一句對任何一個改過班表的品牌都是錯的。

這一份守兩件事：
    後端  `/api/chat/service-hours` 回的是權威來源，不是另一份手抄
    前端  widget 不准再把班表寫死，而且拿到之後真的要用上
"""
from __future__ import annotations

import pathlib
import re
import sys
import unittest
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.channels import web_channel  # noqa: E402
from app.service_hours import resolve_service_hours  # noqa: E402

_RAW_WIDGET = (ROOT / "web" / "widget.html").read_text(encoding="utf-8")


def _without_comments(source: str) -> str:
    """去掉 JS 行註解與 HTML 註解再比對。

    2026-09-09 實犯：這一份的第一版直接掃整個檔，於是**我自己寫來解釋這次修正的
    註解**（裡面引用了那句寫死的班表）讓測試永遠紅——被測的東西明明已經修好。
    這是專案裡記過的老坑：註解會把比對原始碼的護欄騙成永遠綠或永遠紅，
    這次是後者。要看的是**送到顧客眼前的字**，不是解釋它的字。
    """
    no_line = re.sub(r"^\s*//.*$", "", source, flags=re.M)
    return re.sub(r"<!--.*?-->", "", no_line, flags=re.S)


WIDGET = _without_comments(_RAW_WIDGET)


class TheEndpointAnswersFromTheRealScheduleTests(unittest.IsolatedAsyncioTestCase):
    def _request(self):
        tenant = SimpleNamespace(id=21, slug="uttec", name="UTTEC")
        return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
            tenants=SimpleNamespace(by_slug=lambda s: tenant if s == "uttec" else None))))

    async def test_it_returns_the_authoritative_description(self):
        """不可以是另一份手抄——這一條就是這次缺陷的直接反面。"""
        result = await web_channel.web_service_hours(self._request(), tenant="uttec")
        self.assertEqual(resolve_service_hours().describe(), result["hours"])

    async def test_the_answer_includes_the_lunch_break(self):
        """午休是這次真正漏掉的東西，單獨釘一條。

        只驗「等於 describe()」不夠：describe() 哪天不再講午休，
        上面那條照樣綠，而顧客又會被騙一次。
        """
        result = await web_channel.web_service_hours(self._request(), tenant="uttec")
        self.assertIn("午休", result["hours"])

    async def test_it_says_whether_someone_is_on_duty_right_now(self):
        result = await web_channel.web_service_hours(self._request(), tenant="uttec")
        self.assertIn("open", result)
        self.assertIsInstance(result["open"], bool)
        self.assertIn("next_open", result)

    async def test_an_unknown_brand_is_404_not_a_wrong_schedule(self):
        """查無品牌時不可以回預設班表——那會讓錯的品牌拿到別人的時間。"""
        from fastapi import HTTPException
        with self.assertRaises(HTTPException) as caught:
            await web_channel.web_service_hours(self._request(), tenant="不存在的品牌")
        self.assertEqual(404, caught.exception.status_code)

    async def test_it_does_not_leak_internal_agent_counts(self):
        """顧客要知道的是班表，不是這一秒有幾個 session 在線。"""
        result = await web_channel.web_service_hours(self._request(), tenant="uttec")
        self.assertEqual({"hours", "open", "next_open"}, set(result))


class TheWidgetStopsHardcodingItTests(unittest.TestCase):
    def test_the_widget_no_longer_hardcodes_the_schedule(self):
        self.assertNotIn("週一至週五 09:00–18:00（台北時間）", WIDGET,
                         "又把班表寫死回去了——改班表的品牌會拿到錯的時間")

    def test_the_widget_asks_the_backend(self):
        self.assertIn("/api/chat/service-hours", WIDGET)

    def test_the_fetched_value_is_actually_used(self):
        """定義了函式卻沒人呼叫，是這次差點犯的錯。

        我第一版寫了 `loadServiceHours()` 卻沒有接上任何呼叫點，
        結果會是卡片**永遠**落到後備文字——比原本寫死還糟。
        所以這裡數呼叫點：定義 1 次、開場預抓 1 次、卡片出現後補寫 1 次。
        """
        self.assertGreaterEqual(WIDGET.count("loadServiceHours"), 3,
                                "loadServiceHours 沒有被真的呼叫")
        self.assertIn("hours-line", WIDGET, "沒有可以就地補寫的錨點")

    def test_there_is_a_fallback_when_the_fetch_fails(self):
        """網路不通不該讓整張留言卡片開不出來。"""
        self.assertIn("服務時間請見官網公告", WIDGET)
        self.assertIn("catch", WIDGET)

    def test_the_fallback_does_not_invent_a_schedule(self):
        """拿不到就別編一個時間出來——寧可說「請見官網」。"""
        fallback = re.search(r"服務時間請見官網公告", WIDGET)
        self.assertTrue(fallback)
        window = WIDGET[max(0, fallback.start() - 200):fallback.end() + 200]
        self.assertNotIn("09:00", window, "後備文字裡又寫了一個時間")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
