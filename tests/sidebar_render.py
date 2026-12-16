"""後台側欄的**渲染結果**，給那些原本比對 `app/admin.py` 原始碼字串的測試用。

2026-09-08：側欄從一段寫死的 HTML 樣板改成由 `_nav_html()` 依資料結構產生。
於是十條「在原始碼裡找得到 `href="/admin/reports"`」的斷言同時變紅，
**而側欄本身好好的**——渲染出來仍是六個群組、二十四條連結。

那十條問的都是同一件事：**這個頁面在後台找得到嗎。**
它們用原始碼字串去問，是因為當時側欄就是一段字串；現在那個前提沒了，
問法要跟著換，否則它們鎖住的變成「側欄要用哪種寫法」——**那不是任何人想保護的東西**，
而且它會讓每一次重構都付出十條假紅的代價。

**為什麼取整頁而不是只呼叫 `_nav_html()`**：
「總覽」那條連結在 `<aside>` 的固定部分，不在那個函式裡。只取函式輸出會漏掉它
——第一版就是這樣做的，`/admin` 一條變成「入口消失」的假警報。

代價：用這支的測試從此要 import `app.admin`（原本純讀檔，快很多）。
換到的是**它們問的變成「瀏覽器實際收到什麼」**，而那正是它們一直想問的。
"""
from __future__ import annotations

import functools
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@functools.lru_cache(maxsize=1)
def sidebar_html() -> str:
    """整頁渲染後切出來的 `<aside class="sidebar">` 區塊。

    快取的理由是同一次執行裡會被問很多次，而每次都要組一整頁。
    側欄的內容在一次執行裡不會變（它不吃 actor、不吃請求），所以快取是安全的——
    **哪天它開始吃參數（例如依角色隱藏項目），這個快取就要拿掉**，
    否則第二個呼叫者會拿到第一個呼叫者的角色所看到的側欄。
    """
    from app import admin

    html = admin._page("測試", "").body.decode("utf-8")
    start = html.index('<aside class="sidebar"')
    return html[start:html.index("</aside>", start)]
