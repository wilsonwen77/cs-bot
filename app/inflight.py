"""進行中的顧客訊息帳本——讓「部署時被砍掉的那幾則」查得到。

## 為什麼要有這一檔

LINE webhook 必須立刻回 200（見 `channels/line_channel.py` 開頭第 1 點），
真正的處理丟到背景 task。這個安排本身是對的，但它留下一個缺口：

    顧客送出訊息 → 我們回 LINE 200（LINE 從此認定送達，不會重送）
                 → 背景 task 跑到一半，行程被砍
                 → 顧客永遠等不到回覆，而我們這邊什麼紀錄都沒有

最後那一句才是真正的問題。**這種失敗長得跟「那個時段剛好沒人來訊」一模一樣**：
對話紀錄裡沒有那一則、缺口報表裡沒有那一則、log 裡也沒有那一則。
一件事沒發生，跟一件事發生了但我們不知道，在資料上完全無法區分。

所以這一檔做兩件事，而且第二件比第一件重要：

    收得完就收完   關機時等背景 task 跑完（`drain`），給一個上限。
    收不完要留痕   等不到的、以及行程被硬砍來不及等的，都要在磁碟上留下紀錄。

## 為什麼用檔案而不是資料庫

痕跡要能在「最糟的時刻」寫得出來。關機時連線池正在收，資料庫本身也可能
正是掛掉的那一個；而部署腳本用 `Stop-Process -Force` 時（TerminateProcess），
根本沒有任何 Python 程式碼有機會執行——那一刻連 log handler 都不會被叫到。

所以帳本改成「先寫、後刪」：事件**進來的當下**就在 `data/inflight/` 落一個
小檔，處理完成才刪掉。行程用什麼方式死掉都無所謂，重點是**沒被刪掉的檔案
就是沒處理完的事件**。下次啟動時 `report_leftovers()` 把它們撿起來喊出來，
再移到 `data/inflight/dropped/` 留著給人查。

反過來說，這一檔**不會**幫顧客把訊息補回覆。它只保證那幾則不會無聲無息——
要不要補、怎麼補，是人看到紀錄之後的決定。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import pathlib
import time
from datetime import datetime, timezone
from uuid import uuid4

logger = logging.getLogger(__name__)

# 關機時最多等多久。20 秒的來源：實測一輪 RAG＋LLM 是 3–8 秒，留兩倍餘裕；
# 再長下去部署腳本那邊的等待也會跟著變長，而超時的那些本來就會留下紀錄。
DRAIN_TIMEOUT_SECONDS = float(os.environ.get("SHUTDOWN_DRAIN_SECONDS", "20"))

_LEDGER_DIR = pathlib.Path(__file__).resolve().parent.parent / "data" / "inflight"

# log 用的代碼刻意固定不變：出事的人是用 grep 找它，不是用讀的。
CODE_DRAIN_TIMEOUT = "INFLIGHT_DRAIN_TIMEOUT"
CODE_LEFTOVER = "INFLIGHT_LEFTOVER_FROM_PREVIOUS_RUN"


def ledger_dir() -> pathlib.Path:
    """帳本位置。一律經由這裡取用，不要直接讀 `_LEDGER_DIR`——
    測試是用 `mock.patch.object` 換掉那個模組變數的，繞過去就會寫到真的 data/。
    """
    return _LEDGER_DIR


def dropped_dir() -> pathlib.Path:
    """未完成訊息的存證區。從帳本位置推導而不是各自存一份，
    否則改了一個忘了另一個，證據會落在沒有人會去看的地方。
    """
    return ledger_dir() / "dropped"


def _registry(app) -> dict:
    """每個 app 一本帳。用 lazy 建立是為了不強迫既有測試的假 app 先準備欄位——
    忘了準備的下場會是「靜靜地沒追蹤」，那正是這一檔要消滅的東西。
    """
    registry = getattr(app.state, "inflight", None)
    if registry is None:
        registry = {}
        app.state.inflight = registry
    return registry


def _write_marker(marker_id: str, detail: dict) -> pathlib.Path | None:
    path = ledger_dir() / f"{marker_id}.json"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(detail, ensure_ascii=False), encoding="utf-8")
        return path
    except OSError:
        # 落不了痕也不能讓顧客的訊息因此不被處理——這裡的失敗要吵，但不要擋路。
        logger.exception("進行中帳本寫入失敗，這一則若中斷將查不到：%s", marker_id)
        return None


def _clear_marker(path: pathlib.Path | None) -> None:
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.exception("進行中帳本清除失敗，下次啟動會誤報成未處理：%s", path)


def track(app, coro, *, kind: str, tenant: str = "?", event_id: str = "",
          user_id: str = "") -> asyncio.Task:
    """把一則顧客訊息的背景處理登記進帳本，回傳建立好的 task。

    呼叫端用它取代 `asyncio.create_task(...)`。除了關機時等得到之外，
    持有 task 參考本身也修掉一個獨立的坑：`create_task` 的回傳值沒人留著時，
    task 可能在跑到一半被回收掉（CPython 只保留弱參考）。
    """
    marker_id = f"{int(time.time() * 1000)}-{uuid4().hex[:8]}"
    detail = {
        "id": marker_id,
        "kind": kind,
        "tenant": tenant,
        "event_id": event_id,
        "user_id": user_id,
        "received_at": datetime.now(timezone.utc).isoformat(),
        "pid": os.getpid(),
    }
    marker = _write_marker(marker_id, detail)

    task = asyncio.ensure_future(coro)
    _registry(app)[task] = detail | {"_marker": marker}

    def _done(finished: asyncio.Task) -> None:
        _registry(app).pop(finished, None)
        _clear_marker(marker)
        try:
            finished.result()
        except asyncio.CancelledError:
            # 取消由 drain() 負責記錄；這裡再喊一次只會讓同一件事出現兩遍。
            pass
        except Exception:
            logger.exception("顧客訊息背景處理未預期失敗 kind=%s tenant=%s", kind, tenant)

    task.add_done_callback(_done)
    return task


async def drain(app, timeout: float | None = None) -> list[dict]:
    """關機時等背景處理跑完，回傳「等不到、被放棄」的那些。

    等不到的一律做三件事：取消 task、把帳本檔案標成 abandoned 移進 dropped/、
    用固定代碼喊一行 warning。**安靜放棄是不允許的**——那等於回到病灶本身。
    """
    limit = DRAIN_TIMEOUT_SECONDS if timeout is None else timeout
    registry = _registry(app)
    abandoned: list[dict] = []

    if registry:
        pending = set(registry)
        logger.info("關機：等待 %d 則進行中的顧客訊息，上限 %.0f 秒", len(pending), limit)
        _, still_pending = await asyncio.wait(pending, timeout=limit)
        for task in still_pending:
            detail = registry.get(task) or {}
            marker = detail.pop("_marker", None)
            record = detail | {
                "outcome": "abandoned_at_shutdown",
                "abandoned_at": datetime.now(timezone.utc).isoformat(),
            }
            abandoned.append(record)
            logger.warning(
                "%s 顧客訊息在關機時未處理完，顧客不會收到回覆："
                "kind=%s tenant=%s event_id=%s user_id=%s 收到於=%s",
                CODE_DRAIN_TIMEOUT, record.get("kind"), record.get("tenant"),
                record.get("event_id"), record.get("user_id"), record.get("received_at"),
            )
            _clear_marker(marker)
            _archive(record)
            task.cancel()
        if still_pending:
            await asyncio.gather(*still_pending, return_exceptions=True)

    return abandoned


def _archive(record: dict) -> None:
    """把一筆未完成的紀錄留在 dropped/ 給事後查。"""
    try:
        folder = dropped_dir()
        folder.mkdir(parents=True, exist_ok=True)
        name = f"{record.get('id') or uuid4().hex}.json"
        (folder / name).write_text(
            json.dumps(record, ensure_ascii=False), encoding="utf-8")
    except OSError:
        logger.exception("未完成訊息的存證寫入失敗：%s", record.get("id"))


def report_leftovers(app=None) -> list[dict]:
    """啟動時把上一輪剩下的帳本檔撿起來喊出來，並移進 dropped/。

    這是硬砍（`Stop-Process -Force`）唯一查得到的路徑：那一刻沒有任何程式碼
    跑得到，所以事後只能靠「該被刪掉卻還在」的檔案來還原現場。
    """
    leftovers: list[dict] = []
    directory = ledger_dir()
    if not directory.is_dir():
        return leftovers
    for path in sorted(directory.glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.exception("讀不懂的進行中帳本檔，直接留著不動：%s", path)
            continue
        record["outcome"] = "lost_to_hard_kill"
        record["found_at"] = datetime.now(timezone.utc).isoformat()
        leftovers.append(record)
        logger.warning(
            "%s 上次關機時有顧客訊息沒處理完（多半是被強制中止）："
            "kind=%s tenant=%s event_id=%s user_id=%s 收到於=%s",
            CODE_LEFTOVER, record.get("kind"), record.get("tenant"),
            record.get("event_id"), record.get("user_id"), record.get("received_at"),
        )
        _archive(record)
        _clear_marker(path)
    if leftovers:
        logger.warning("%s 共 %d 則，明細在 %s", CODE_LEFTOVER, len(leftovers), dropped_dir())
    return leftovers
