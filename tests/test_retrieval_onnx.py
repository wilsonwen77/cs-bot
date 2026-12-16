import pytest

import pathlib
import sys
import unittest
from unittest.mock import AsyncMock, patch

# ONNX 模型載入吃數百 MB 記憶體。xdist 把兩個 ONNX 測試檔拆到不同 worker
# 同時載入時，onnxruntime 會在記憶體吃緊下以「Fail」例外拒載（2026-09-02
# 提交閘門實案，單獨跑全綠）。同組序列跑，同一時刻最多一份模型在載入。
pytestmark = pytest.mark.xdist_group("onnx_model_load")


if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from app.retrieval import Chunk, HybridRetriever


class FakeOnnxEngine:
    enabled = True

    def __init__(self):
        self.calls = []

    def recall(self, query, chunks, *, top_k):
        self.calls.append((query, [c.id for c in chunks], top_k))
        return [
            type("Recall", (), {"chunk_id": 2, "score": 0.91})(),
            type("Recall", (), {"chunk_id": 1, "score": 0.40})(),
        ]

    def recall_indexed(self, tenant_id, query, chunks, *, top_k):
        self.calls.append((tenant_id, query, [c.id for c in chunks], top_k))
        return self.recall(query, chunks, top_k=top_k)

    def index_chunks(self, tenant_id, chunks):
        return len(chunks)


class RetrievalOnnxFusionTests(unittest.IsolatedAsyncioTestCase):
    async def test_onnx_recall_contributes_when_bm25_and_vector_miss(self):
        onnx = FakeOnnxEngine()
        retriever = HybridRetriever(pool=None, onnx_engine=onnx)
        retriever._chunks = {
            21: [
                Chunk(id=1, title="付款", content="發票與付款"),
                Chunk(id=2, title="照護", content="定位鞋墊協助家屬照護"),
            ]
        }
        with patch.object(retriever, "_vector_recall", new=AsyncMock(return_value=[])), \
             patch("app.retrieval.rerank", new=AsyncMock(return_value=[0.93, 0.12])):
            results = await retriever.search("家屬想問照護", 21)
        self.assertEqual(results[0].chunk.id, 2)
        self.assertEqual(onnx.calls[0][2], [1, 2])

    async def test_onnx_failure_degrades_to_existing_bm25_vector_path(self):
        class FailingOnnx:
            enabled = True

            def recall(self, *_args, **_kwargs):
                raise RuntimeError("boom")

            def recall_indexed(self, *_args, **_kwargs):
                raise RuntimeError("boom")

        retriever = HybridRetriever(pool=None, onnx_engine=FailingOnnx())
        retriever._chunks = {
            21: [
                Chunk(id=1, title="付款", content="發票與付款"),
                Chunk(id=2, title="照護", content="定位鞋墊協助家屬照護"),
            ]
        }
        with patch.object(retriever, "_vector_recall", new=AsyncMock(return_value=[1])), \
             patch("app.retrieval.rerank", new=AsyncMock(return_value=[0.8])):
            results = await retriever.search("付款", 21)
        self.assertEqual(results[0].chunk.id, 1)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
