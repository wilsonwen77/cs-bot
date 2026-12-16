"""匯入之後，新知識真的兩路都找得到嗎。

匯入頁把內容寫進 kb_chunks 就算完成了嗎？不算。檢索是兩路並行的
（`app/retrieval.py` 檔頭）：向量那一路直接讀資料庫，而 **BM25 那一路是
啟動時載入記憶體的**——中文斷詞不能靠 PostgreSQL 內建全文檢索，所以
關鍵字索引是 Python 端用 jieba 建的一份快取。

不重建那份快取，剛匯入的知識只有語意檢索找得到。症狀很難聯想：
「用專有名詞問問不到，換句話說反而問得到」，而且重啟一次就自己好了——
最難查的那一種。

其他每一條寫知識庫的路徑（importer、knowledge_changes、admin 的重建鈕）
都會重建索引。這個檔案要確定新的匯入頁沒有變成唯一的例外。
"""
import ast
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import knowledge_import  # noqa: E402

PAGE = (ROOT / "app" / "admin_knowledge_import.py").read_text(encoding="utf-8")


def _calls(source: str) -> set[str]:
    """實際被呼叫的名字。用 AST 不用字串比對——檔案裡有一整段註解在解釋
    「為什麼要重建索引」，字串比對會被那段話騙（這個 repo 今天已經中六次）。"""
    return {
        node.func.attr
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }


class IndexRebuildTests(unittest.TestCase):
    def test_the_import_page_rebuilds_the_keyword_index(self):
        self.assertIn("build_bm25_index", _calls(PAGE),
                      "匯入之後沒有重建關鍵字索引，新知識只有語意搜尋找得到")

    def test_every_other_write_path_does_it_too(self):
        """釘住「這是所有路徑的共同約定」，而不是這一頁的特例。

        哪天有人新增第五條寫入路徑而忘了重建，這條測試不會紅——
        它擋不住未來。但它至少讓「原來大家都要做這件事」寫在一個地方，
        而不是散在四個檔案的行為裡。
        """
        for name in ("app/importer.py", "app/knowledge_changes.py"):
            source = (ROOT / name).read_text(encoding="utf-8")
            self.assertIn("build_bm25_index", source, f"{name} 沒有重建索引")

    def test_a_rebuild_failure_still_reports_the_import_as_done(self):
        """內容確實寫進去了，只是關鍵字那一路要等重啟。

        把它報成「匯入失敗」會讓人再匯一次，於是知識庫多一份重複文件——
        而重複的知識會讓同一個問題撈到兩段幾乎一樣的內容，答案變得囉嗦。
        """
        index = PAGE.index("build_bm25_index")
        tail = PAGE[index:index + 900]
        self.assertIn("except Exception", tail, "重建失敗會把整個匯入變成錯誤")
        self.assertIn("已匯入", tail, "重建失敗時沒有告訴使用者內容其實進去了")


class ChunkingIsSharedTests(unittest.TestCase):
    """切塊邏輯只能有一份。

    後台匯進去的與命令列匯進去的若被切成不一樣的形狀，同一份檔案會得到
    兩種檢索結果，而沒有人查得出來為什麼。
    """

    def test_the_import_module_reuses_the_script_splitter(self):
        source = (ROOT / "app" / "knowledge_import.py").read_text(encoding="utf-8")
        imported = {
            alias.name
            for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.ImportFrom)
            for alias in node.names
        }
        self.assertIn("split_markdown", imported,
                      "自己複製了一份切塊邏輯，兩邊遲早會分岔")

    def test_the_preview_and_the_real_import_split_identically(self):
        """預覽與實際不一致的預覽，比沒有預覽更危險。"""
        text = "## 一\n第一段內容\n\n## 二\n第二段內容"
        self.assertEqual(
            knowledge_import.preview(text),
            knowledge_import.split_markdown(text))


class UploadChecksTests(unittest.TestCase):
    def test_a_non_utf8_file_gets_an_actionable_message(self):
        """記事本存的 Big5 檔是最常見的一種失敗，而預設錯誤完全看不懂。"""
        with self.assertRaises(knowledge_import.ImportError_) as caught:
            knowledge_import.check_upload("faq.md", "運費".encode("big5"))
        self.assertIn("UTF-8", str(caught.exception))

    def test_a_word_document_is_refused_with_the_reason(self):
        with self.assertRaises(knowledge_import.ImportError_) as caught:
            knowledge_import.check_upload("說明.docx", b"PK\x03\x04...")
        self.assertIn("純文字", str(caught.exception))

    def test_a_file_with_no_headings_is_still_accepted_but_becomes_one_chunk(self):
        """沒有標題不是錯誤，但預覽會顯示「只有一段」——
        使用者在那一步就看得出自己漏了什麼。"""
        chunks = knowledge_import.preview("運費 60 元，滿千免運。")
        self.assertEqual(len(chunks), 1)

    def test_an_empty_file_is_refused(self):
        with self.assertRaises(knowledge_import.ImportError_):
            knowledge_import.check_upload("faq.md", b"")

    def test_the_size_limit_explains_what_to_do(self):
        oversized = ("# 標題\n" + "內容" * 200_000).encode("utf-8")
        with self.assertRaises(knowledge_import.ImportError_) as caught:
            knowledge_import.check_upload("faq.md", oversized)
        self.assertIn("拆成", str(caught.exception))


class TemplateTests(unittest.TestCase):
    def test_the_template_is_itself_valid_input(self):
        """範本要能被自己的切塊器切開。

        給一份自己都匯不進去的範本，是最難堪的那種錯——而且要等到
        第一個照著做的人回報才會發現。
        """
        chunks = knowledge_import.preview(knowledge_import.TEMPLATE)
        self.assertGreater(len(chunks), 3, "範本切不出幾段，示範不了「一個標題一個問題」")

    def test_the_template_teaches_the_one_rule(self):
        self.assertIn("##", knowledge_import.TEMPLATE)
        self.assertIn("一個標題", knowledge_import.TEMPLATE)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
