import pathlib
import re
import unittest

import openpyxl


ROOT = pathlib.Path(__file__).parents[1]
BOOK = ROOT / "data" / "uttec-qa.xlsx"
SIMPLIFIED = re.compile(r"[这为与个们来时会后发说问让从还对过应开关现实业东书车门间题体网软远进连转医药复务优传统号]")
EMOJI = re.compile("[\U0001F1E6-\U0001F1FF\U0001F300-\U0001FAFF\u2600-\u27BF]")


class QaHumanizationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.wb = openpyxl.load_workbook(BOOK, read_only=False, data_only=False)
        cls.ws = cls.wb[cls.wb.sheetnames[0]]
        headers = [cell.value for cell in next(cls.ws.iter_rows(min_row=1, max_row=1))]
        answer_col = headers.index("標準回答") + 1
        id_col = headers.index("ID") + 1
        cls.answers = [str(row[answer_col - 1].value or "").strip()
                       for row in cls.ws.iter_rows(min_row=2)]
        cls.by_id = {
            str(row[id_col - 1].value): str(row[answer_col - 1].value or "").strip()
            for row in cls.ws.iter_rows(min_row=2)
        }

    def test_exactly_455_nonempty_answers(self):
        self.assertEqual(len(self.answers), 455)
        self.assertTrue(all(self.answers))
        self.assertIn("455 則", self.wb["使用說明"]["B2"].value)

    def test_answers_are_within_300_chars_and_one_emoji(self):
        for row, answer in enumerate(self.answers, 2):
            self.assertLessEqual(len(answer), 300, row)
            self.assertLessEqual(len(EMOJI.findall(answer)), 1, row)

    def test_no_simplified_chinese_or_internal_source(self):
        for row, answer in enumerate(self.answers, 2):
            self.assertIsNone(SIMPLIFIED.search(answer), row)
            self.assertNotIn("qa://", answer, row)

    def test_full_corpus_has_no_cold_canned_fragments(self):
        forbidden = (
            "標準問法", "罐頭答案", "抓您的語氣", "對到尋易服務",
            "如果如果", "請先留下", "請告訴我", "洽詢", "唷", "喔😊",
        )
        for row, answer in enumerate(self.answers, 2):
            for phrase in forbidden:
                self.assertNotIn(phrase, answer, (row, phrase, answer))

    def test_customer_facing_answers_use_polite_you(self):
        for row, answer in enumerate(self.answers, 2):
            self.assertNotIn("你", answer, (row, answer))
            self.assertNotIn("妳", answer, (row, answer))

    def test_price_answers_ask_scenario_before_contact(self):
        for qid in ("Q007", "Q010", "Q011", "Q014"):
            answer = self.by_id[qid]
            self.assertIn("使用情境", answer, qid)
            self.assertIn("我不亂報數字", answer, qid)
            self.assertIn("正式報價", answer, qid)

    def test_medical_device_questions_handoff_but_product_intro_still_answers(self):
        for qid in ("Q115", "V085"):
            answer = self.by_id[qid]
            self.assertIn("醫療器材", answer, qid)
            self.assertIn("專人", answer, qid)
        for qid in ("Q003", "V001", "BASIC003", "AGENT008"):
            answer = self.by_id[qid]
            self.assertNotIn("牽涉醫療器材定位或法規判定", answer, qid)
            self.assertTrue(any(term in answer for term in ("AI 智慧定位鞋墊", "Ultra Tag", "防走失照護輔助")), qid)

    def test_original_source_sheet_is_preserved(self):
        self.assertIn("原始QA_來源", self.wb.sheetnames)
        self.assertEqual(self.wb["原始QA_來源"].max_row, 165)

    def test_active_insole_size_answers_use_correct_half_centimetre_boundaries(self):
        expected = "S（22～24 cm）、M（24.5～26 cm）、L（26.5～28 cm）"
        for row in (80, 219):
            self.assertIn(expected, self.ws.cell(row=row, column=5).value, row)
        active_text = "\n".join(self.answers)
        self.assertNotIn("M 24–26 cm", active_text)
        self.assertNotIn("L 26–28 cm", active_text)

    def test_contact_cta_uses_minimum_fields(self):
        forbidden = re.compile(r"機構名稱、聯絡人|聯絡人、電話|所在縣市.*需求|購買人的姓名|姓名、電話或")
        for row, answer in enumerate(self.answers, 2):
            self.assertIsNone(forbidden.search(answer), row)

    def test_no_strengthened_service_promises(self):
        forbidden = re.compile(r"一定會提前公告|第一優先|保證找到|完全不會")
        for row, answer in enumerate(self.answers, 2):
            if "不能使用" in answer or "禁止" in answer:
                continue
            self.assertIsNone(forbidden.search(answer), row)

    def test_institution_questions_have_distinct_grounded_answers(self):
        answers = self.answers[329:398]
        self.assertEqual(len(answers), 69)
        self.assertGreaterEqual(len(set(answers)), 50)
        for answer in answers:
            self.assertTrue("目前" in answer or "需依" in answer)
        decision_phrases = set()
        for answer in answers:
            match = re.search(r"(?:需核對|會核對)([^，。]+)", answer)
            if match:
                decision_phrases.add(match.group(1))
        self.assertGreaterEqual(len(decision_phrases), 15)

    def test_wilson_friendly_vertical_expansion_is_present(self):
        rows = list(self.ws.iter_rows(min_row=2, values_only=True))
        ids = {row[0]: row for row in rows}
        for expected in ("DAYCARE001", "DAYCARE015", "AGENT001", "AGENT015", "LOGI001", "LOGI015"):
            self.assertIn(expected, ids)
        self.assertIn("日照導入通常會看服務人數", ids["DAYCARE001"][4])
        self.assertIn("本人或家屬同意後可提供醫師參考", ids["DAYCARE005"][4])
        self.assertIn("服務地區、主要客群、通路型態", ids["AGENT001"][4])
        self.assertIn("倉儲資產定位", ids["LOGI001"][4])
        self.assertIn("不承諾固定公尺精度", ids["LOGI005"][4])


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
