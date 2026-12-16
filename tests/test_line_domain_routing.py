import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.config import HUMAN_REQUEST_KEYWORDS
from app.line_menu import detect, response


class LineDomainRoutingTests(unittest.TestCase):
    def test_image_send_and_receive_wording_stays_local(self):
        for question in (
            "我傳圖片給你看", "可以收圖片嗎", "照片看得到嗎", "我上傳截圖了",
        ):
            kind = detect(question)
            self.assertEqual(kind, "image_notice", question)
            text, options = response(kind)
            self.assertIn("不能辨識圖片內容", text, question)
            self.assertEqual(options, [])

    def test_professional_and_enterprise_phrasing(self):
        cases = {
            "藥局想問進貨價格": "partner_retail_detail",
            "藥師需要產品教育訓練": "partner_retail_detail",
            "藥師如何向失智家屬介紹": "partner_retail_detail",
            "醫師想確認臨床試驗與認證": "medical_professional",
            "病患活動軌跡可以給醫師嗎": "medical_professional",
            "個管師如何做個案適用評估": "care_professional",
            "輔具商想談區域保護": "partner_retail_detail",
            "物流系統可以串接API嗎": "logistics_detail",
            "物流系統有API嗎": "logistics_detail",
            "可以管理一千個標籤嗎": "logistics_detail",
            "失智長輩常把鞋脫掉怎麼辦": "care_practical_limit",
            "我們日照機構想導入多人管理": "institution_detail",
            "住民外出會即時警示嗎": "institution_detail",
            "機構可同時看幾位長輩": "institution_detail",
            "樣品與展示架怎麼申請": "partner_retail_detail",
            "代理價格與最低進貨量": "partner_agent_detail",
            "代理商有教育訓練嗎": "partner_agent_detail",
            "海外代理可以談嗎": "partner_agent_detail",
        }
        for question, expected in cases.items():
            kind = detect(question)
            self.assertEqual(kind, expected, question)
            text, options = response(kind)
            self.assertTrue(text, question)
            self.assertLessEqual(len(text), 300, question)
            for option in options:
                routed = detect(option) is not None or any(word in option for word in HUMAN_REQUEST_KEYWORDS)
                self.assertTrue(routed, f"{question} -> {option}")

    def test_unknown_commercial_details_are_not_promised(self):
        for question in ("藥局想問進貨價格", "輔具商想談區域保護", "物流系統可以串接API嗎"):
            text, _ = response(detect(question))
            self.assertNotIn("保證", text)
            self.assertNotRegex(text, r"\d+\s*%")

    def test_wilson_confirmed_priority_verticals_are_humanized(self):
        medical, _ = response("medical_professional")
        self.assertIn("本人或家屬同意", medical)
        self.assertIn("照護參考", medical)
        self.assertIn("不是診斷資料", medical)

        institution, options = response("institution_detail")
        self.assertIn("日照／長照", institution)
        self.assertIn("外出安全", institution)
        self.assertIn("留下電話或 Email", institution)
        self.assertEqual(options, ["外出安全", "設備管理", "聯絡客服人員"])

        agent, _ = response("partner_agent_detail")
        self.assertIn("服務地區", agent)
        self.assertIn("主要客群", agent)
        self.assertIn("預估數量", agent)

        logistics, options = response("logistics_detail")
        self.assertIn("倉儲／物流", logistics)
        self.assertIn("API 整合", logistics)
        self.assertIn("載具／籠車", options)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
