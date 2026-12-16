"""Local ONNX semantic engine for customer-service retrieval.

This engine does not answer customers directly.  Its job is deliberately small:
turn a customer question and internal QA chunks into local semantic vectors, then
rank candidate chunks before DeepSeek receives the grounded context block.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import logging
from pathlib import Path
import time

import numpy as np

logger = logging.getLogger(__name__)


# 後備路徑只准指向**我們自己的**目錄。2026-09-08 的設定預設值已經從星艦專案的
# node_modules 搬回 models/，但這一串後備還留著兩條 D:/starship/dev/node_modules
# 與一條使用者的 huggingface 快取——只要 models/ 有一天不在（換機、磁碟清理），
# discover() 會安靜地改用別人家的檔案，而「星艦跑一次 npm ci」就會讓客服的語意檢索
# 消失、畫面一句話都不會說。後備不是韌性，是把別人的套件目錄變成我們的執行期相依。
#
# 為什麼還留著一條寫死的 D:/cs-bot/models：**正式站現在就是靠它載到模型的**。
# 正式站跑在 D:/cs-bot-runtime，那底下沒有 models/（1.9GB，部署工具不複製、.gitignore
# 也不收），.env 也沒有 ONNX_MODEL_DIR——2026-09-14 12:17 那次啟動的 log 寫著
# 「ONNX 語意引擎啟動：D:\cs-bot\models\multilingual-e5-small」，來源就是這條後備。
# 只留「本檔位置往上一層」會讓正式站當場失去語意檢索——而那正是這一刀要防的事。
# 這條是開發 checkout 的絕對路徑，是我們自己的東西，不構成跨專案耦合；真正要根治的是
# 「模型怎麼進到執行環境」，那是另一刀（見 devloop 殘留）。
DEVELOPMENT_CHECKOUT_MODELS = Path("D:/cs-bot/models")
MODEL_NAMES = ("multilingual-e5-small", "multilingual-e5-base")


def default_candidates(package_root: Path | None = None) -> tuple[Path, ...]:
    """後備清單＝「這份程式碼旁邊的 models/」＋「開發 checkout 的 models/」。

    `package_root` 是這個套件所在的目錄（正常情況由本檔位置推出來），開放參數是為了
    **測得到正式站那個情境**：正式站的程式碼在 D:/cs-bot-runtime，那底下沒有 models/，
    所以清單必須還有一條指得到 D:/cs-bot/models，否則語意檢索會安靜消失。
    在開發機上這兩個 base 會是同一個目錄，所以去重。
    """
    root = package_root if package_root is not None else Path(__file__).resolve().parents[1]
    candidates: list[Path] = []
    for base in (root / "models", DEVELOPMENT_CHECKOUT_MODELS):
        for name in MODEL_NAMES:
            path = base / name
            if path not in candidates:
                candidates.append(path)
    return tuple(candidates)


DEFAULT_MODEL_CANDIDATES = default_candidates()


@dataclass(frozen=True)
class OnnxRecall:
    chunk_id: int
    score: float


class OnnxSemanticEngine:
    def __init__(self, model_dir: str | Path, *, max_length: int = 128,
                 cache_size: int = 512) -> None:
        self.model_dir = Path(model_dir)
        self.max_length = max_length
        self.cache_size = cache_size
        self.enabled = False
        self.dimension = 0
        self.load_error = ""
        self._session = None
        self._tokenizer = None
        self._input_names: set[str] = set()
        self._memo: OrderedDict[str, np.ndarray] = OrderedDict()
        self._chunk_vectors: dict[int, tuple[list[int], np.ndarray]] = {}

    @classmethod
    def discover(cls, preferred: str = "", *, max_length: int = 128,
                 cache_size: int = 512) -> "OnnxSemanticEngine | None":
        candidates = [Path(preferred)] if preferred else []
        candidates.extend(DEFAULT_MODEL_CANDIDATES)
        for root in candidates:
            if not root:
                continue
            model = root / "onnx" / "model_quantized.onnx"
            tokenizer = root / "tokenizer.json"
            if model.exists() and tokenizer.exists():
                return cls(root, max_length=max_length, cache_size=cache_size)
        # 找不到就回 None，呼叫端照樣啟動——所以這裡一定要留一行說「找過哪些、都沒有」。
        # 沒有這一行的話，「語意檢索沒載入」跟「這題沒命中」在畫面上長得一模一樣。
        logger.warning("ONNX 語意引擎找不到模型，語意檢索這一路不會生效。找過：%s",
                       "、".join(str(c) for c in candidates))
        return None

    @classmethod
    def start(cls, preferred: str = "", *, max_length: int = 128) -> "OnnxSemanticEngine | None":
        """找模型、載起來；任何一步沒成就回 None **並且留下一行 warning**。

        這一段本來寫在 app/main.py 裡（`if engine is not None: engine.load()`），
        兩種失敗都沒有輸出：服務照常起、健康檢查照常綠，只有答案品質默默變差。
        搬進來是為了測得到——在 main 裡要證明這個行為就得起一個帶資料庫的 app。
        """
        engine = cls.discover(preferred, max_length=max_length)
        if engine is None:
            logger.warning("語意檢索停用：找不到模型（設定值 %s），只剩 BM25 與向量檢索。",
                           preferred or "（未設定）")
            return None
        if not engine.load():
            logger.warning("語意檢索停用：模型載入失敗（%s），只剩 BM25 與向量檢索。",
                           engine.load_error)
            return None
        return engine

    def load(self) -> bool:
        try:
            import onnxruntime as ort
            from tokenizers import Tokenizer

            model_path = self.model_dir / "onnx" / "model_quantized.onnx"
            tokenizer_path = self.model_dir / "tokenizer.json"
            self._tokenizer = Tokenizer.from_file(str(tokenizer_path))
            self._session = ort.InferenceSession(
                str(model_path),
                providers=["CPUExecutionProvider"],
            )
            self._input_names = {item.name for item in self._session.get_inputs()}
            sample = self.embed_query("健康檢查")
            self.dimension = int(sample.shape[0])
            self.enabled = self.dimension > 0
            logger.info("ONNX 語意引擎啟動：%s（%d 維）", self.model_dir, self.dimension)
            return self.enabled
        except Exception as exc:
            self.enabled = False
            # 類名＋訊息。2026-09-02 實案：只留類名時，onnxruntime 在記憶體吃緊
            # 下拋的例外類就叫「Fail」，log 裡孤零零一個 Fail 字，查不下去。
            detail = str(exc).strip()
            self.load_error = (f"{exc.__class__.__name__}: {detail[:200]}"
                               if detail else exc.__class__.__name__)
            logger.warning("ONNX 語意引擎未啟動：%s", self.load_error)
            return False

    def embed_query(self, text: str) -> np.ndarray:
        return self._embed(f"query: {text.strip()}")

    def embed_passage(self, text: str) -> np.ndarray:
        return self._embed(f"passage: {text.strip()}")

    def recall(self, query: str, chunks, *, top_k: int) -> list[OnnxRecall]:
        if not self.enabled or not chunks:
            return []
        started = time.monotonic()
        try:
            q = self.embed_query(query)
            scored: list[OnnxRecall] = []
            for chunk in chunks:
                body = f"{getattr(chunk, 'title', '')}\n{getattr(chunk, 'content', '')}"
                p = self.embed_passage(body)
                scored.append(OnnxRecall(getattr(chunk, "id"), float(np.dot(q, p))))
            scored.sort(key=lambda item: item.score, reverse=True)
            logger.debug("ONNX 語意召回完成 chunks=%d ms=%d",
                         len(chunks), int((time.monotonic() - started) * 1000))
            return scored[:top_k]
        except Exception:
            logger.exception("ONNX 語意召回失敗，退回既有檢索")
            return []

    def recall_indexed(self, tenant_id: int, query: str, chunks, *, top_k: int) -> list[OnnxRecall]:
        if not self.enabled or not chunks:
            return []
        started = time.monotonic()
        try:
            q = self.embed_query(query)
            indexed = self._recall_from_index(tenant_id, q, chunks, top_k=top_k)
            if indexed is not None:
                logger.debug("ONNX 語意召回完成 indexed chunks=%d ms=%d",
                             len(chunks), int((time.monotonic() - started) * 1000))
                return indexed
            return self.recall(query, chunks, top_k=top_k)
        except Exception:
            logger.exception("ONNX 語意召回失敗，退回既有檢索")
            return []

    def index_chunks(self, tenant_id: int, chunks) -> int:
        """Precompute passage vectors for a tenant.

        Without this, a cold ONNX recall recomputes every passage vector and can
        take seconds on CPU.  The index keeps normalized vectors in memory; query
        time only embeds the customer message and performs a matrix dot product.
        """
        if not self.enabled:
            return 0
        ids: list[int] = []
        vectors: list[np.ndarray] = []
        for chunk in chunks:
            body = f"{getattr(chunk, 'title', '')}\n{getattr(chunk, 'content', '')}"
            ids.append(getattr(chunk, "id"))
            vectors.append(self.embed_passage(body))
        if not vectors:
            self._chunk_vectors.pop(tenant_id, None)
            return 0
        self._chunk_vectors[tenant_id] = (ids, np.vstack(vectors).astype(np.float32))
        return len(ids)

    def _recall_from_index(self, tenant_id: int, query_vec: np.ndarray, chunks, *, top_k: int) -> list[OnnxRecall] | None:
        cached = self._chunk_vectors.get(int(tenant_id))
        if cached is None:
            return None
        ids, matrix = cached
        if len(ids) != len(chunks):
            return None
        requested = [getattr(chunk, "id") for chunk in chunks]
        if requested != ids:
            return None
        scores = matrix @ query_vec.astype(np.float32)
        top_indices = np.argsort(scores)[::-1][:top_k]
        return [OnnxRecall(ids[int(i)], float(scores[int(i)])) for i in top_indices]

    def _embed(self, text: str) -> np.ndarray:
        if self._session is None or self._tokenizer is None:
            raise RuntimeError("ONNX_ENGINE_NOT_LOADED")
        key = text[:4096]
        cached = self._memo.get(key)
        if cached is not None:
            self._memo.move_to_end(key)
            return cached

        encoded = self._tokenizer.encode(key)
        ids = encoded.ids[:self.max_length]
        attention = encoded.attention_mask[:self.max_length]
        type_ids = encoded.type_ids[:self.max_length] or [0] * len(ids)
        if not ids:
            ids, attention, type_ids = [0], [0], [0]

        input_ids = np.asarray([ids], dtype=np.int64)
        attention_mask = np.asarray([attention], dtype=np.int64)
        token_type_ids = np.asarray([type_ids], dtype=np.int64)
        feeds = {
            "input_ids": input_ids,
            "attention_mask": attention_mask,
        }
        if "token_type_ids" in self._input_names:
            feeds["token_type_ids"] = token_type_ids
        outputs = self._session.run(None, feeds)
        hidden = np.asarray(outputs[0][0], dtype=np.float32)
        mask = attention_mask[0].astype(np.float32)[:, None]
        pooled = (hidden * mask).sum(axis=0) / max(float(mask.sum()), 1.0)
        norm = np.linalg.norm(pooled)
        if norm > 0:
            pooled = pooled / norm

        self._memo[key] = pooled
        while len(self._memo) > self.cache_size:
            self._memo.popitem(last=False)
        return pooled
