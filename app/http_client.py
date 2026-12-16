"""共用一個 HTTP 連線池，不要每次呼叫都重建。

為什麼存在
----------
2026-09-02 實測（打本機 reranker，同一端點、同樣請求，只差有沒有重用連線）：

    每次重建 AsyncClient   p50  307.5ms
    共用同一個             p50   30.1ms

**十倍差距，每次呼叫白等 277ms。** 一個 RAG 回合會打 2～3 次外部服務
（嵌入、重排序、生成），等於每個顧客問題平白多等 0.5～0.8 秒。

那 277ms 是連線建立的成本：TCP 三次握手、TLS 交握（對外部服務）、
以及 httpx 每次建立 client 時的初始化。這些在連線重用時完全消失。

原本 `app/llm.py` 與 `app/retrieval.py` 共五處都寫成
`async with httpx.AsyncClient(...) as client:`——那個 `async with` 用完就把整個
連線池關掉，下一次呼叫從零開始。寫法本身沒錯（httpx 文件的入門範例就長這樣），
錯在把「一次性腳本」的寫法用在「每秒都會呼叫」的服務上。

設計取捨
--------
  - 連線池必須在 event loop 裡建立，所以用延遲建立而不是模組載入時就建。
  - 逾時各處不同（reranker 20 秒、嵌入 15 秒、Ollama 依設定），
    所以逾時留在呼叫端用 `timeout=` 傳，連線池只負責連線重用。
  - 關閉交給 FastAPI 的 lifespan。沒關掉不會壞，只是會在 log 留下未關閉的警告。
  - 測試環境可能沒有 event loop，`get_client()` 因此不做任何 I/O。
"""
from __future__ import annotations

import asyncio
import logging

import httpx

logger = logging.getLogger(__name__)

# 每個 event loop 一個。實務上只有一個，但測試會開開關關，
# 用迴圈當鍵可以避免「拿到已關閉迴圈的 client」這種難查的錯誤。
_clients: dict[object, httpx.AsyncClient] = {}

# 連線池上限。這台機器同時服務的外部端點只有嵌入、重排序、模型三種，
# 20 條保持連線綽綽有餘，設太大只是佔記憶體。
_LIMITS = httpx.Limits(max_keepalive_connections=20, max_connections=40,
                       keepalive_expiry=60.0)


def get_client() -> httpx.AsyncClient:
    """取得這個 event loop 共用的 client。第一次呼叫時建立。"""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        # 沒有執行中的迴圈（例如同步測試），給一個不快取的即可。
        return httpx.AsyncClient(limits=_LIMITS)
    client = _clients.get(loop)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(limits=_LIMITS)
        _clients[loop] = client
    return client


async def close_client() -> None:
    """關掉這個 event loop 的 client。由 lifespan 在收尾時呼叫。"""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    client = _clients.pop(loop, None)
    if client is not None and not client.is_closed:
        try:
            await client.aclose()
        except Exception:
            # 收尾失敗不該讓服務關不掉。
            logger.exception("關閉共用 HTTP 連線池時發生錯誤")


async def close_all() -> None:
    """關掉全部。測試在拆解時用。"""
    for client in list(_clients.values()):
        if not client.is_closed:
            try:
                await client.aclose()
            except Exception:
                logger.exception("關閉共用 HTTP 連線池時發生錯誤")
    _clients.clear()
