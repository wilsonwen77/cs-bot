"""後台知識匯入：Excel／CSV 一列一段，以及回填檔的明白拒絕。

命令列 `scripts/ingest_qa.py` 早就會讀試算表；這一組測的是後台同一條能力
有沒有接上——欄位辨識、上限、以及「匯出的回填檔不准當新知識灌進去」。
"""
from __future__ import annotations

import csv
import io
import pathlib
import sys
import unittest

import openpyxl

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import knowledge_import  # noqa: E402


def _xlsx_bytes(headers: list[str], rows: list[list[object]]) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(headers)
    for row in rows:
        ws.append(list(row))
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _csv_bytes(headers: list[str], rows: list[list[object]],
               *, encoding: str = "utf-8") -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(headers)
    for row in rows:
        writer.writerow(row)
    return buf.getvalue().encode(encoding)


class SpreadsheetHappyPathTests(unittest.TestCase):
    def test_xlsx_one_row_becomes_one_chunk(self):
        raw = _xlsx_bytes(
            ["使用者問題", "標準回答"],
            [["運費怎麼算", "滿千免運。"]],
        )
        text = knowledge_import.check_upload("faq.xlsx", raw)
        chunks = knowledge_import.preview(text)
        self.assertEqual(len(chunks), 1)
        section, content = chunks[0]
        self.assertEqual(section, "運費怎麼算")
        self.assertEqual(content, "問：運費怎麼算\n答：滿千免運。")

    def test_csv_one_row_becomes_one_chunk(self):
        raw = _csv_bytes(
            ["問題", "回答"],
            [["保固多久", "一年保固。"]],
        )
        text = knowledge_import.check_upload("faq.csv", raw)
        chunks = knowledge_import.preview(text)
        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0][0], "保固多久")
        self.assertIn("答：一年保固。", chunks[0][1])

    def test_category_column_is_kept_in_chunk_text(self):
        raw = _csv_bytes(
            ["類別", "問題", "答案"],
            [["物流", "多久到貨", "三到五天。"]],
        )
        chunks = knowledge_import.preview(
            knowledge_import.check_upload("qa.csv", raw))
        self.assertEqual(chunks[0][1], "物流\n問：多久到貨\n答：三到五天。")


class ColumnAliasTests(unittest.TestCase):
    def test_question_aliases_are_recognized(self):
        for q_name in ("問題", "question", "使用者問題", "客戶問題"):
            raw = _csv_bytes(
                [q_name, "標準回答"],
                [["Q", "A"]],
            )
            chunks = knowledge_import.preview(
                knowledge_import.check_upload("a.csv", raw))
            self.assertEqual(chunks[0][0], "Q", msg=q_name)

    def test_problem_type_does_not_steal_user_question(self):
        """完全相等優先於包含——「問題類型」不可搶走「使用者問題」。"""
        raw = _xlsx_bytes(
            ["問題類型", "使用者問題", "標準回答"],
            [["售前", "有現貨嗎", "有現貨。"]],
        )
        chunks = knowledge_import.preview(
            knowledge_import.check_upload("a.xlsx", raw))
        self.assertEqual(chunks[0][0], "有現貨嗎")
        self.assertIn("問：有現貨嗎", chunks[0][1])
        self.assertNotIn("售前", chunks[0][0])


class ColumnErrorMessageTests(unittest.TestCase):
    def test_missing_header_row(self):
        raw = _xlsx_bytes([""], [])
        with self.assertRaises(knowledge_import.ImportError_) as caught:
            knowledge_import.check_upload("empty.xlsx", raw)
        self.assertIn("第一列要是欄位名稱", str(caught.exception))

    def test_completely_empty_sheet(self):
        wb = openpyxl.Workbook()
        buf = io.BytesIO()
        wb.save(buf)
        # 預設 sheet 第一格是空的
        with self.assertRaises(knowledge_import.ImportError_) as caught:
            knowledge_import.check_upload("blank.xlsx", buf.getvalue())
        self.assertIn("第一列要是欄位名稱", str(caught.exception))

    def test_missing_question_column(self):
        raw = _csv_bytes(["備註", "標準回答"], [["x", "y"]])
        with self.assertRaises(knowledge_import.ImportError_) as caught:
            knowledge_import.check_upload("no-q.csv", raw)
        msg = str(caught.exception)
        self.assertIn("找不到問題欄", msg)
        self.assertIn("使用者問題", msg)
        self.assertIn("question", msg)

    def test_missing_answer_column(self):
        raw = _csv_bytes(["使用者問題", "備註"], [["有現貨嗎", "x"]])
        with self.assertRaises(knowledge_import.ImportError_) as caught:
            knowledge_import.check_upload("no-a.csv", raw)
        msg = str(caught.exception)
        self.assertIn("找不到回答欄", msg)
        self.assertIn("標準回答", msg)
        self.assertIn("answer", msg)


class LimitsAndReimportTests(unittest.TestCase):
    def test_five_hundred_rows_hit_chunk_cap(self):
        rows = [[f"問題{i}", f"回答{i}"] for i in range(500)]
        raw = _csv_bytes(["問題", "回答"], rows)
        text = knowledge_import.check_upload("big.csv", raw)
        with self.assertRaises(knowledge_import.ImportError_) as caught:
            knowledge_import.preview(text)
        msg = str(caught.exception)
        self.assertIn("400", msg)
        self.assertIn("拆成幾個檔案", msg)

    def test_reimport_export_file_is_refused_with_where_to_go(self):
        raw = _csv_bytes(
            ["document_title", "chunk_index", "content",
             "tenant_slug", "document_id", "chunk_id"],
            [["運費", 0, "問：運費\n答：免運", "ut", 1, 99]],
        )
        with self.assertRaises(knowledge_import.ImportError_) as caught:
            knowledge_import.check_upload("reimport.csv", raw)
        msg = str(caught.exception)
        self.assertIn("回填檔", msg)
        self.assertIn("回答修訂", msg)
        self.assertIn("只能新增", msg)

    def test_max_bytes_not_relaxed(self):
        self.assertEqual(knowledge_import.MAX_BYTES, 512 * 1024)
        self.assertEqual(knowledge_import.MAX_CHUNKS, 400)

    def test_preview_shows_what_will_be_stored(self):
        """預覽內容＝會進庫的形狀，不是 CSV 原樣列。"""
        raw = _csv_bytes(
            ["問題", "回答"],
            [["運費怎麼算", "滿千免運。"]],
        )
        chunks = knowledge_import.preview(
            knowledge_import.check_upload("faq.csv", raw))
        self.assertEqual(chunks[0][1], "問：運費怎麼算\n答：滿千免運。")
        self.assertNotIn("問題,回答", chunks[0][1])


class AdminPageWiringTests(unittest.TestCase):
    def test_upload_accept_lists_spreadsheet_suffixes(self):
        page = (ROOT / "app" / "admin_knowledge_import.py").read_text(
            encoding="utf-8")
        self.assertIn(".xlsx", page)
        self.assertIn(".csv", page)
        self.assertIn("列會變成", page)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
