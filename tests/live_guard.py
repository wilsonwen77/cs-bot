# -*- coding: utf-8 -*-
"""上線實證腳本的前置檢查：東西不在的時候，講清楚缺什麼、怎麼補。

`tests/` 底下有兩種東西長得一模一樣：

    單元／整合測試      直接 `python tests/xxx.py` 就會跑，本機環境就夠
    上線實證腳本        要先起一台隔離伺服器、指到測試庫、載入 fixture

第二種目前有三支，而且**埠號不一樣**：
    test_admin_preview_live.py         8013
    test_admin_observability_live.py   8013
    test_service_hours_admin_live.py   8014   ← 說明訊息裡的埠號因此不能寫死
2026-09-09 我把整個 `tests/` 掃過去跑迴歸時，它們吐的是

    httpx.ConnectError: All connection attempts failed
    asyncpg.exceptions.UndefinedTableError: relation "conversations" does not exist

兩句都**只說了哪裡爆炸，沒說要做什麼**。我因此把它們歸類成「環境問題」報給
團隊——那個歸類方向對、細節錯（一支缺伺服器、一支缺已套遷移的 schema），
而我當時是用猜的，沒有查證。這個檔案就是為了讓下一個人不必猜。

設計取捨：**這裡不 skip，照 `db_guard` 的規矩硬失敗。** skip 的退出碼是 0，
而 0 讀起來像「跑過了、沒問題」——一組從來沒有跑到的上線保護，
最不該長成那個樣子。
"""
from __future__ import annotations

import os
import socket
import sys
from urllib.parse import urlsplit

# 8013 那兩支的預設位置。跟腳本內的預設值一致；改一邊沒改另一邊的話，
# `tests/test_live_guard.py` 會紅。（8014 那一支在自己檔內宣告 PORT。）
DEFAULT_BASE = "http://127.0.0.1:8013"


def _how_to_start(port: int) -> str:
    """`port` 用呼叫端實際要連的那個，不要寫死。

    2026-09-09 第一版把 8013 寫進說明，但 `test_service_hours_admin_live.py`
    用的是 8014——照著訊息做會起在錯的埠，然後再紅一次。
    **一句指路只要有一個數字是錯的，整句就是錯的。**
    """
    return f"""\
這是一支**上線實證腳本**，不是單元測試——它要對著一台真的跑起來的伺服器驗證。
把整個 tests/ 掃過去跑的時候，它會失敗，那是正常的。

要真的跑它，三步：

  1. 起一台隔離伺服器，並且把 DATABASE_URL 指到**測試庫**（庫名以 _test 結尾）：
         DATABASE_URL=<你的測試庫> ./.venv/Scripts/python.exe -m uvicorn app.main:app \\
             --host 127.0.0.1 --port {port}
  2. 那個測試庫的 public schema 要已經套過 sql/ 底下的遷移，並且有 fixture 資料
     （這些腳本會去查 conversations、answer_cache、admin_audit_logs 等表）。
  3. 回來再跑一次這支腳本。伺服器不在預設埠時用環境變數指過去（見下）。
"""


def _fail(what: str, reason: str, extra: str = "", port: int = 8013) -> None:
    """統一出口。訊息要回答三件事：哪一項保護沒跑到、為什麼、現在該做什麼。"""
    sys.stderr.write(
        f"\n這一組上線保護沒有跑到：{what}\n"
        f"原因：{reason}\n\n"
        f"{_how_to_start(port)}"
        + (f"\n{extra}\n" if extra else "")
    )
    raise SystemExit(2)


def require_env(name: str, what: str, port: int = 8013) -> str:
    """這支腳本要的環境變數。沒有就講清楚，而不是丟一句 KeyError。

    2026-09-09：`test_service_hours_admin_live.py` 直接跑會是
    `KeyError: 'ADMIN_TOKEN'`——五個字，不會告訴人那必須是**跟伺服器同一組**的權杖。
    """
    value = os.environ.get(name, "").strip()
    if not value:
        _fail(what, f"環境變數 {name} 沒有設",
              f"這個值必須跟你起伺服器時用的那一組**完全相同**，否則會被擋在 401。\n"
              f"例：{name}=<與伺服器相同的值> ./.venv/Scripts/python.exe <這支腳本>",
              port)
    return value


def require_live_server(base: str, what: str, env_name: str) -> None:
    """連得到才往下走。連不到就講清楚，而不是丟一句 ConnectError。

    只做 TCP 連線測試，不發 HTTP 請求：這裡要回答的問題是「有沒有人在那個埠上」，
    發請求會把「伺服器沒起來」跟「伺服器起來了但那條路由壞了」混成同一種失敗，
    而後者正是這支腳本要驗的東西——不能在前置檢查就先把它吃掉。
    """
    parts = urlsplit(base)
    host = parts.hostname or "127.0.0.1"
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        with socket.create_connection((host, port), timeout=3):
            return
    except OSError as exc:
        _fail(what, f"{host}:{port} 沒有人在聽（{exc.__class__.__name__}）",
              f"伺服器不在這個位置時，用環境變數指過去：{env_name}=http://主機:埠",
              port)


async def require_tables(conn, tables: tuple[str, ...], what: str) -> None:
    """要查的表都在才往下走。

    `csbot_test` 的 public schema 目前是**空的**（2026-09-09 實查：0 張表）——
    專案裡需要寫入的測試走 `db_isolated_schema.py`，用完即丟的 schema，
    所以沒有人去把 public 套起來。這兩支腳本卻是直接查 public。
    少了這道檢查，錯誤訊息會是「relation "conversations" does not exist」，
    讀的人得自己一路推回「喔，測試庫沒套遷移」。
    """
    missing = [t for t in tables if not await conn.fetchval(
        "SELECT to_regclass($1) IS NOT NULL", f"public.{t}")]
    if missing:
        _fail(what, f"測試庫的 public schema 少了這些表：{'、'.join(missing)}",
              "套遷移：把 sql/ 底下的檔案依序灌進那個測試庫。")
