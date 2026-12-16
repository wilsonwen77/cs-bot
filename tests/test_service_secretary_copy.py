import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from app import chat_core, smalltalk
from app.line_menu import REPLIES, VOICE_LIKE_VARIANTS
from app.handoff_flow import USER_REQUEST_OFFER_VARIANTS, offer


class ServiceSecretaryCopyTests(unittest.TestCase):
    """Runtime canned copy should feel like a service secretary, not a cold router."""

    COLD_PHRASES = (
        "抓您的語氣",
        "標準問法",
        "罐頭答案",
        "對到尋易服務",
        "猜系統想聽什麼",
        "再多說一點，我就能跟上",
        "再多給我一點線索",
        "給我一個線索",
        "這句可以有很多解讀",
        "這句有一點留白",
        "我先不急著把它變成客服問題",
        "不急著把您推進流程",
        "請問您要先看",
        "請問您想先",
        "請問您想問",
        "您希望我",
    )

    def test_runtime_copy_pools_do_not_contain_cold_router_phrases(self):
        texts = []
        texts.extend(chat_core.CASUAL_FALLBACKS_ZH_TW)
        texts.extend(chat_core.CORPORATE_SERVICE_REDIRECTS_ZH_TW)
        for item in smalltalk._REPLIES.values():
            texts.extend(item.values())
        for replies in smalltalk.ZH_SCENARIO_VARIANTS.values():
            texts.extend(replies)
        for text, _options in REPLIES.values():
            texts.append(text)
        for replies in VOICE_LIKE_VARIANTS.values():
            texts.extend(replies)
        texts.extend(USER_REQUEST_OFFER_VARIANTS)
        # 2026-09-09：明確要求真人的人改成跳過 confirm，第一屏換成一段新的短文案。
        # 那段話**不在上面任何一個池子裡**，所以它原本完全逃過這份掃描——
        # 而它正好是最常被看到的文案之一（近 14 天 86/135 通走這條）。
        # 直接取 `offer()` 的輸出，不另抄一份常數：抄一份的話兩邊會分岔，
        # 而分岔之後這裡掃的是抄本、顧客看到的是正本。
        for reason in ("user_request", "contact_start"):
            texts.append(offer(reason).text)

        offenders = [
            (phrase, text)
            for text in texts
            for phrase in self.COLD_PHRASES
            if phrase in text
        ]
        self.assertEqual(offenders, [])

    def test_service_redirects_keep_navigation_or_service_anchor(self):
        for text in chat_core.CORPORATE_SERVICE_REDIRECTS_ZH_TW:
            self.assertRegex(text, r"(尋易|鞋墊|App|照護|方案|導入|物流|家人|長輩|產品|使用|客服|安全|費用)")
            self.assertNotIn("選單", text)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
