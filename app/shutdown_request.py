"""部署要求收工時，讓服務自己走正常關機——不經過 Windows 的主控台。

## 為什麼需要這一檔

原本「先禮」是 `scripts/stop-ut-cs-bot-graceful.ps1` 送 CTRL_BREAK：附掛到目標
行程的主控台，再對整個主控台發事件。那條路在**這台機器的正式拓撲上根本走不通**：

    LIVE  pid=30840  session=0   排程工作 UT-CS-Bot-Autostart，以 SYSTEM 身分跑
    部署   任何人的 shell  session=1

2026-09-07 用替身實測（SYSTEM 排程工作起一支同形狀的探針、確認落在 session 0，
再從 session 1 跑同一支腳本）：

    session 1 -> session 1   AttachConsole 成功，探針收到 SIGBREAK=21，自行收尾
    session 1 -> session 0   AttachConsole 失敗，Win32 error 5（存取被拒），退出碼 3

主控台是 session 內的物件，跨不過 session 邊界。也就是說「先禮」那一半從來沒有
在正式環境生效過，每次部署還白等 30 秒逾時，最後仍然 `Stop-Process -Force`。

## 為什麼是一個檔案，不是別的

檔案系統沒有 session 的概念，寫的人是誰、在哪個 session，服務都讀得到。
這比「再想辦法把訊號送進 session 0」可靠：那條路要嘛要臨時建一個 SYSTEM 排程
工作（多一整組建立／觸發／刪除的失敗面，而且失敗時看不出是哪一步），
要嘛要把服務改成真正的 Windows Service（動到部署基礎設施本身）。

而且部署腳本的判準本來就不是「訊號送出去了沒」，而是「行程有沒有真的結束」
（見 `bin/deploy-ut-cs-bot.ps1`）。多一個哨兵檔完全不改變那個判準。

## 兩個競態，兩道各自獨立的防線

哨兵檔最危險的失敗長相是**服務一啟動就自殺**——上一輪部署留下的檔案還躺在那裡。
這裡用兩個彼此不依賴的機制擋掉，任何一個單獨都成立：

    指名收件人   哨兵檔裡寫著「我要停的是 pid N」。不是自己就不動手。
    開機先清場   `discard_pending()` 在 watcher 起跑前把既有的檔案清掉：
                 在我出生以前就存在的請求，不可能是要給我的。

寫入端則用「先寫暫存檔再原子換入」（`Move-Item -Force`），所以這邊不會讀到
只寫了一半的內容。

## 這一檔不做的事

不負責「等背景 task 收尾」——那是 `app/inflight.py` 的 `drain()`，由 lifespan
的收尾呼叫。這裡只負責讓 uvicorn 開始走那條正常關機流程。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import pathlib
import signal

logger = logging.getLogger(__name__)

_DATA_DIR = pathlib.Path(__file__).resolve().parent.parent / "data"

REQUEST_FILENAME = "shutdown.request"

# log 代碼固定不變：出事的人是用 grep 找它，不是用讀的。
CODE_ACCEPTED = "SHUTDOWN_REQUEST_ACCEPTED"
CODE_STALE = "SHUTDOWN_REQUEST_STALE_IGNORED"
CODE_PURGED = "SHUTDOWN_REQUEST_PURGED_AT_STARTUP"
CODE_NO_HANDLER = "SHUTDOWN_REQUEST_NO_GRACEFUL_PATH"

# 輪詢間隔。部署腳本給 30 秒逾時，0.5 秒的延遲在那個尺度上看不見，
# 而每兩秒才看一次會讓「先禮」平白慢半拍。
POLL_SECONDS = 0.5


def request_path() -> pathlib.Path:
    """哨兵檔位置。一律經由這裡取用，不要直接讀 `_DATA_DIR`——
    測試是用 `mock.patch.object` 換掉那個模組變數的，繞過去就會寫到真的 data/。
    """
    return _DATA_DIR / REQUEST_FILENAME


def _remove(path: pathlib.Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        # 刪不掉不能讓關機因此卡住；下一輪開機的清場會再處理一次。
        logger.exception("收工請求檔刪不掉，可能會重複觸發：%s", path)


def discard_pending() -> bool:
    """開機清場：把啟動前就存在的收工請求丟掉，回傳有沒有丟掉東西。

    必須在 `watch_loop` 起跑**之前**呼叫。少了這一步，上一輪部署留下的檔案
    會讓新行程一啟動就把自己關掉——那是這個做法最糟的失敗長相。
    """
    path = request_path()
    if not path.exists():
        return False
    logger.warning(
        "%s 啟動前就存在收工請求，視為上一輪部署的殘留並清除：%s", CODE_PURGED, path)
    _remove(path)
    return True


def _read_request(path: pathlib.Path) -> dict | None:
    try:
        raw = path.read_text(encoding="utf-8-sig").strip()
    except FileNotFoundError:
        return None
    except OSError:
        logger.exception("收工請求檔讀不到，這一輪先跳過：%s", path)
        return None
    if not raw:
        # 有人手動 `New-Item shutdown.request` 也算數：空檔案唯一合理的解讀
        # 就是「請收工」，沒有收件人就代表給正在跑的這一個。
        return {}
    try:
        record = json.loads(raw)
    except ValueError:
        logger.warning("收工請求檔內容看不懂，當成沒有指名收件人處理：%s", path)
        return {}
    return record if isinstance(record, dict) else {}


def trigger_graceful_exit() -> bool:
    """要求 uvicorn 走正常關機，回傳有沒有成功要求到。

    做法是拿回 uvicorn 自己掛在 SIGBREAK 上的 handler——它是 bound method，
    所以 `__self__` 就是那個 `uvicorn.Server`——直接把 `should_exit` 立起來。

    為什麼不是呼叫 handler 本身：`handle_exit()` 會把訊號記進 `_captured_signals`，
    uvicorn 收尾時會對每一個補送一次 `signal.raise_signal()`，而那時原本的預設
    handler 已經還原了。實測預設 handler 收到 SIGBREAK 會直接終止行程
    （退出碼 3 / STATUS_CONTROL_C_EXIT）。收尾已經跑完所以不影響顧客，
    但它會讓每次正常部署都留下一個看起來像當掉的退出碼——沒必要。
    """
    sig = getattr(signal, "SIGBREAK", None) or signal.SIGINT
    handler = signal.getsignal(sig)
    server = getattr(handler, "__self__", None)
    if server is not None and hasattr(server, "should_exit"):
        server.should_exit = True
        return True
    if callable(handler):
        # 不是我們認得的 uvicorn Server（例如換了版本或包了一層），
        # 那就退回「就當作訊號真的到了」——比放著不動好。
        handler(sig, None)
        return True
    return False


async def watch_loop(app=None, interval: float = POLL_SECONDS) -> bool:
    """盯著哨兵檔。看到指名給自己的收工請求就觸發正常關機並結束這個迴圈。

    回傳 True 代表真的觸發了關機；被 `cancel()` 掉的話這裡不會回傳。
    """
    path = request_path()
    my_pid = os.getpid()
    while True:
        await asyncio.sleep(interval)
        record = _read_request(path)
        if record is None:
            continue

        target = record.get("pid")
        if target is not None and int(target) != my_pid:
            # 指名別人＝上一輪部署要停的是我的前任。清掉，免得它一直躺在那裡，
            # 也免得下一次有人看到這個檔以為服務沒收到請求。
            logger.warning(
                "%s 收工請求指名 pid=%s，我是 %s，不動手（已清除）",
                CODE_STALE, target, my_pid)
            _remove(path)
            continue

        # 先刪再關機：關機途中行程還活著，檔案留著只會讓下一輪開機多喊一次殘留。
        _remove(path)
        if trigger_graceful_exit():
            logger.warning(
                "%s 收到收工請求（來自 %s），開始正常關機，"
                "進行中的顧客訊息由 inflight.drain() 接手",
                CODE_ACCEPTED, record.get("requested_by") or "?")
            return True

        # 走到這裡代表沒有人掛 SIGBREAK handler（例如不是用 uvicorn 跑的）。
        # 誠實喊出來，讓部署腳本的逾時＋強制停止接手，而不是假裝收到了。
        logger.error(
            "%s 收到收工請求但找不到可以觸發正常關機的路徑，"
            "這一輪只能等部署腳本逾時後強制停止", CODE_NO_HANDLER)
        return False
