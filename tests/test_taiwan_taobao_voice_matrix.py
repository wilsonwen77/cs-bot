import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from app.line_menu import REPLIES, VOICE_LIKE_VARIANTS, response


class TaiwanTaobaoVoiceMatrixTests(unittest.TestCase):
    """High-frequency canned replies should sound like Taiwan service staff."""

    HIGH_TOUCH_KINDS = (
        "product_features",
        "sales_reputation",
        "plan_discovery",
        "family_plan",
        "product",
        "daycare_module",
        "logistics_module",
        "app_help",
        "commerce",
        "family_shared",
        "daycare_outdoor",
        "institution_service_ready",
        "daycare_devices",
        "daycare_records",
        "partner_institution",
    )

    ROBOTIC_FRAGMENTS = (
        "標準問法",
        "罐頭答案",
        "抓您的語氣",
        "對到尋易服務",
        "請先提供",
        "請告訴我",
        "您回一個方向",
        "您可以先告訴我",
    )

    TAIWAN_SERVICE_MARKERS = (
        "我先",
        "可以",
        "了解",
        "收到",
        "不用",
        "不會",
        "我會",
        "方便",
        "請問",
        "您可以",
    )

    PROGRESS_MARKERS = (
        "請問",
        "留下電話或 Email",
        "整理",
        "接著",
        "接下來",
        "我先問",
        "想了解",
        "比較想看",
        "往下帶",
        "需求",
        "這次比較像",
        "確認",
        "判斷",
        "評估",
        "交給客服",
        "給專人",
    )

    def test_high_touch_replies_are_taiwan_service_completion_style(self):
        for kind in self.HIGH_TOUCH_KINDS:
            with self.subTest(kind=kind):
                text, _options = REPLIES[kind]
                self.assertLessEqual(len(text), 360, text)
                self.assertTrue(any(marker in text for marker in self.TAIWAN_SERVICE_MARKERS), text)
                self.assertTrue(any(marker in text for marker in self.PROGRESS_MARKERS), text)
                self.assertFalse(any(fragment in text for fragment in self.ROBOTIC_FRAGMENTS), text)

    def test_voice_variants_keep_same_quality_not_only_static_replies(self):
        required = (
            "product",
            "family_plan",
            "care_fit",
            "family_wandering",
            "daycare_module",
            "institution_detail",
            "institution_service_ready",
            "quote",
            "quote_institution",
            "care_professional",
        )
        for kind in required:
            with self.subTest(kind=kind):
                variants = VOICE_LIKE_VARIANTS[kind]
                self.assertGreaterEqual(len(variants), 3)
                for text in variants:
                    self.assertLessEqual(len(text), 380, text)
                    self.assertFalse(any(fragment in text for fragment in self.ROBOTIC_FRAGMENTS), text)
                    self.assertTrue(any(marker in text for marker in self.PROGRESS_MARKERS), text)

    def test_response_rotation_still_returns_valid_taiwan_copy(self):
        for kind in ("product", "daycare_module", "institution_service_ready", "quote"):
            samples = [response(kind)[0] for _ in range(3)]
            with self.subTest(kind=kind):
                self.assertEqual(len(samples), len(set(samples)))
                for text in samples:
                    self.assertFalse(any(fragment in text for fragment in self.ROBOTIC_FRAGMENTS), text)
                    self.assertTrue(any(marker in text for marker in self.PROGRESS_MARKERS), text)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
