import pytest

import pathlib
import sys
import unittest
import unittest.mock
from types import SimpleNamespace

# ONNX 模型載入吃數百 MB 記憶體。xdist 把兩個 ONNX 測試檔拆到不同 worker
# 同時載入時，onnxruntime 會在記憶體吃緊下以「Fail」例外拒載（2026-09-02
# 提交閘門實案，單獨跑全綠）。同組序列跑，同一時刻最多一份模型在載入。
pytestmark = pytest.mark.xdist_group("onnx_model_load")


if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from app.onnx_engine import OnnxSemanticEngine
from app.retrieval import Chunk


class OnnxSemanticEngineTests(unittest.TestCase):
    def test_discover_finds_local_multilingual_e5_model(self):
        engine = OnnxSemanticEngine.discover()
        self.assertIsNotNone(engine)
        self.assertIn("multilingual-e5-small", str(engine.model_dir))
        self.assertIn("D:\\cs-bot\\models", str(engine.model_dir))

    def test_load_and_embed_query_returns_normalized_vector(self):
        engine = OnnxSemanticEngine.discover()
        self.assertIsNotNone(engine)
        self.assertTrue(engine.load(), engine.load_error)
        vec = engine.embed_query("定位鞋墊怎麼安裝")
        self.assertEqual(vec.shape[0], 384)
        self.assertAlmostEqual(float((vec * vec).sum()), 1.0, places=3)

    def test_recall_prefers_semantically_related_chunk(self):
        engine = OnnxSemanticEngine.discover()
        self.assertIsNotNone(engine)
        self.assertTrue(engine.load(), engine.load_error)
        chunks = [
            Chunk(id=1, title="付款", content="發票與刷卡付款問題"),
            Chunk(id=2, title="照護", content="AI 智慧定位鞋墊協助家屬掌握長輩位置與走失風險"),
            Chunk(id=3, title="尺寸", content="S M L 尺寸可自行剪裁"),
        ]
        ranked = engine.recall("家裡長輩容易走失，想知道怎麼照護", chunks, top_k=2)
        self.assertEqual(ranked[0].chunk_id, 2)

    def test_indexed_recall_prefers_semantically_related_chunk(self):
        engine = OnnxSemanticEngine.discover()
        self.assertIsNotNone(engine)
        self.assertTrue(engine.load(), engine.load_error)
        chunks = [
            Chunk(id=1, title="付款", content="發票與刷卡付款問題"),
            Chunk(id=2, title="照護", content="AI 智慧定位鞋墊協助家屬掌握長輩位置與走失風險"),
            Chunk(id=3, title="尺寸", content="S M L 尺寸可自行剪裁"),
        ]
        self.assertEqual(engine.index_chunks(21, chunks), 3)
        ranked = engine.recall_indexed(21, "家裡長輩容易走失，想知道怎麼照護", chunks, top_k=2)
        self.assertEqual(ranked[0].chunk_id, 2)

    def test_embed_omits_token_type_ids_when_model_does_not_accept_them(self):
        class FakeEncoded:
            ids = [101, 102]
            attention_mask = [1, 1]
            type_ids = [0, 0]

        class FakeTokenizer:
            def encode(self, text):
                return FakeEncoded()

        class FakeSession:
            def __init__(self):
                self.feeds = None

            def get_inputs(self):
                return [SimpleNamespace(name="input_ids"), SimpleNamespace(name="attention_mask")]

            def run(self, outputs, feeds):
                self.feeds = feeds
                return [[[[1.0, 0.0], [0.0, 1.0]]]]

        engine = OnnxSemanticEngine("unused")
        engine._session = FakeSession()
        engine._tokenizer = FakeTokenizer()
        engine._input_names = {item.name for item in engine._session.get_inputs()}
        vec = engine.embed_query("測試")
        self.assertEqual(vec.shape[0], 2)
        self.assertNotIn("token_type_ids", engine._session.feeds)


class NoForeignFallbackTests(unittest.TestCase):
    """後備路徑不准指到別的專案（2026-09-15，W-onnx）。

    2026-09-08 已經把 `ONNX_MODEL_DIR` 的預設值搬回 repo，但 discover() 的後備清單
    還留著兩條 `D:/starship/dev/node_modules/...` 與一條使用者 huggingface 快取。
    只要 models/ 有一天不在，客服的語意檢索就會安靜地改用別人家的檔案——
    而那個專案跑一次 `npm ci`，這一路就整條消失，畫面一句話都不會說。
    """

    FOREIGN = ("starship", "node_modules", ".cache", "appdata", "program files")

    def test_no_fallback_path_belongs_to_another_project(self):
        from app.onnx_engine import DEFAULT_MODEL_CANDIDATES, DEVELOPMENT_CHECKOUT_MODELS
        allowed = (pathlib.Path(__file__).resolve().parents[1],
                   pathlib.Path(DEVELOPMENT_CHECKOUT_MODELS).resolve())
        for candidate in DEFAULT_MODEL_CANDIDATES:
            resolved = pathlib.Path(candidate).resolve()
            self.assertFalse([bad for bad in self.FOREIGN if bad in str(resolved).lower()],
                             f"後備路徑指到別的專案或使用者快取：{resolved}")
            # 用真正的路徑祖先判斷，不是字串開頭（Codex r1 Minor：`D:\\cs-bot-runtime` 與
            # `D:\\cs-bot-old` 都會通過 `startswith("D:\\cs-bot")`，那是假綠）。
            inside = any(resolved == base or base in resolved.parents for base in allowed)
            self.assertTrue(inside, f"後備路徑既不在這個 repo 底下、也不是開發 checkout：{resolved}")

    def test_the_development_checkout_path_is_kept_because_production_loads_from_it(self):
        """正式站跑在 D:/cs-bot-runtime，那底下沒有 models/、.env 也沒有 ONNX_MODEL_DIR。

        2026-09-14 12:17 的啟動 log 寫著它載的是 D:\\cs-bot\\models——來源就是這條後備。
        把它一起拿掉，正式站會當場失去語意檢索，而畫面一句話都不會說：正是這一刀要防的事。
        """
        from app.onnx_engine import DEVELOPMENT_CHECKOUT_MODELS, default_candidates
        # 直接演一次正式站：程式碼在 D:/cs-bot-runtime，那底下沒有 models/。
        # 不能只檢查「清單裡有 D:\\cs-bot 開頭的路徑」——開發機上 repo 自己就在 D:\\cs-bot，
        # 兩條會長得一模一樣，把保留的那條刪掉測試也不會紅（2026-09-15 突變當場抓到）。
        production = default_candidates(pathlib.Path("D:/cs-bot-runtime"))
        self.assertIn(DEVELOPMENT_CHECKOUT_MODELS / "multilingual-e5-small", production,
                      "正式站的程式碼旁邊沒有 models/，清單又不指得到開發 checkout → 語意檢索會安靜消失")

    def test_missing_model_says_so_instead_of_disappearing_quietly(self):
        """找不到模型時要留一行 warning，而且說得出找過哪裡。"""
        from app import onnx_engine as oe
        with unittest.mock.patch.object(oe, "DEFAULT_MODEL_CANDIDATES", ()):
            with self.assertLogs("app.onnx_engine", level="WARNING") as logs:
                self.assertIsNone(oe.OnnxSemanticEngine.discover("Z:/nope"))
        # Path 會照平台正規化（Windows 上是 Z:\nope），比對用 os.sep 後的字串。
        self.assertIn(str(pathlib.Path("Z:/nope")), "\n".join(logs.output))

    def test_start_reports_both_kinds_of_failure(self):
        """start()：找不到、與找到但載不起來，兩種都要回 None 並**至少**留下一行 warning。

        刻意是兩行（Codex r1 Minor 問過）：`discover()`／`load()` 那一行說「找過哪些、
        錯在哪」，`start()` 那一行說後果「語意檢索停用，只剩 BM25 與向量檢索」。
        查問題的人要的是第一行，看監控的人要的是第二行。

        這一段行為本來住在 app/main.py 裡（`if engine is not None: engine.load()`），
        兩種失敗都沒有輸出。搬進 start() 之後才測得到。
        """
        from app import onnx_engine as oe
        with unittest.mock.patch.object(oe, "DEFAULT_MODEL_CANDIDATES", ()):
            with self.assertLogs("app.onnx_engine", level="WARNING") as logs:
                self.assertIsNone(oe.OnnxSemanticEngine.start(""))
        self.assertIn("語意檢索停用", "\n".join(logs.output))

        broken = oe.OnnxSemanticEngine(pathlib.Path("Z:/definitely/not/a/model"))
        with unittest.mock.patch.object(oe.OnnxSemanticEngine, "discover",
                                        classmethod(lambda cls, *a, **k: broken)):
            with self.assertLogs("app.onnx_engine", level="WARNING") as logs:
                self.assertIsNone(oe.OnnxSemanticEngine.start("whatever"))
        self.assertIn("載入失敗", "\n".join(logs.output))

    def test_start_returns_the_loaded_engine_when_the_model_is_there(self):
        engine = OnnxSemanticEngine.start()
        self.assertIsNotNone(engine, "repo 裡的模型應該找得到也載得起來")
        self.assertTrue(engine.enabled)


class LoadErrorDiagnosticsTests(unittest.TestCase):
    """載入失敗時，load_error 要帶得動診斷，不能只有例外類名。

    2026-09-02 實案：onnxruntime 在記憶體吃緊時拋的例外類就叫 Fail，
    舊寫法只留類名，log 裡孤零零一個「Fail」，查不下去。
    """

    def test_load_error_carries_the_message_not_just_the_class(self):
        from app.onnx_engine import OnnxSemanticEngine
        engine = OnnxSemanticEngine(pathlib.Path("Z:/definitely/not/a/model"))
        self.assertFalse(engine.load())
        self.assertIn(":", engine.load_error, "只有類名的錯誤訊息查不下去")
        self.assertGreater(len(engine.load_error), len("Exception"),
                           "load_error 應包含實際訊息內容")

if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
