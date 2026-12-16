"""測試用的假 embedding / reranker 服務。

讓你在還沒架 GPU、還沒買 API 之前，就能把資料庫、切塊、檢索、
對話流程整條管線跑通。正式環境請換成真的 BGE-M3 / BGE-reranker。

啟動：python tests/stub_services.py
"""
from __future__ import annotations

import hashlib
import math
import re

from fastapi import FastAPI
from pydantic import BaseModel

app = FastAPI()

DIM = 1024
_CJK = re.compile(r"[一-鿿]")


def _tokens(text: str) -> list[str]:
    """極簡斷詞：中文取 bigram，英文取單字。夠用來驗證管線通不通。"""
    out = []
    for m in re.finditer(r"[一-鿿]+|[A-Za-z]+", text):
        s = m.group()
        if _CJK.match(s):
            out.extend(s[i:i + 2] for i in range(max(len(s) - 1, 1)))
        else:
            out.append(s.lower())
    return out


def _hash_embed(text: str) -> list[float]:
    """雜湊式詞袋向量。不是語意模型，但相同詞彙會落在相同維度，
    足以驗證 pgvector 的寫入、索引與相似度排序是否正確運作。"""
    vec = [0.0] * DIM
    for tok in _tokens(text):
        h = int(hashlib.md5(tok.encode()).hexdigest(), 16)
        vec[h % DIM] += 1.0
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


class EmbedReq(BaseModel):
    inputs: str


@app.post("/embed")
def embed(req: EmbedReq):
    return [_hash_embed(req.inputs)]


class RerankReq(BaseModel):
    query: str
    texts: list[str]
    raw_scores: bool = False


@app.post("/rerank")
def rerank(req: RerankReq):
    """用詞彙重疊率當作相關度分數，落在 0–1，與真 reranker 的輸出範圍一致。"""
    q = set(_tokens(req.query))
    results = []
    for i, text in enumerate(req.texts):
        d = set(_tokens(text))
        overlap = len(q & d) / (len(q) or 1)
        results.append({"index": i, "score": round(min(overlap, 1.0), 4)})
    return sorted(results, key=lambda x: x["score"], reverse=True)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8080, log_level="warning")
