"""短網址轉址端點。

只有一條路由：`GET /r/{code}`。它是整個系統唯一對「不特定公眾」開放、
而且會把人送去別的網站的端點，所以規矩比別的通道嚴。

三條硬規則，順序就是重要性：

1. **轉址目標只能來自資料庫。**
   這條路由不讀任何 query 參數、不讀任何標頭來決定要去哪裡。
   少了這條，「在短網址後面多加一個參數就把人送去別的網站」就成立——
   那是 open redirect，
   釣魚信最愛的東西：連結長得像我們的網域（顧客與郵件過濾器都會信任），
   點下去卻到了攻擊者家。而且我們的網域會因此被列進黑名單。
   `code` 是唯一的輸入，它只能是資料表的鍵，不能是目標。

2. **記點擊絕不能擋住轉址。**
   顧客正在等一個頁面。統計失敗是我們的損失，點了沒反應是顧客的損失。
   `short_links.record_click()` 契約上不拋例外，這裡也就不必再包一層。

3. **失敗要對顧客講人話。**
   這條路由是真人用瀏覽器打開的，不是前端程式呼叫的 API。
   吐 `{"detail": "Not Found"}` 給一位點了 DM 連結的顧客，等於告訴他
   「你做錯了什麼」而不是「這個活動結束了」。所以自己回一頁 HTML，
   不用 HTTPException（FastAPI 會把它變成 JSON）。

「這次是誰點的」也在同一段路徑裡，形狀是 `/r/{短碼}~{會員 id}~{簽章}`。
放路徑而不是 query 參數，為的正是規則 1：這個端點一旦開始讀請求參數，
離「順手支援一個轉跳參數」就只差一步。識別碼的簽章與驗證全在
`app/short_links.py`，本檔只把整段路徑原封不動交出去——
於是規則 1 在這一刀之後仍然是「這個檔案一個請求參數都不讀」。

驗不過的識別碼不擋、不提示，當匿名點擊照樣轉址（理由同規則 2）。

掛載由 app/main.py 負責（不在本檔範圍）。
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .. import member_activity, short_links

logger = logging.getLogger(__name__)
router = APIRouter()


# 短碼長度是固定的（short_links.CODE_LENGTH），但這一段路徑現在還可能
# 帶著「誰點的」識別碼（short_links.personal_url 組的 短碼~會員id~簽章，
# 最長約 7+1+19+1+8 = 36）。放寬到 96 是給那一段再加上未來的自訂短碼，
# 但不接受無上限——不然任何人都能拿一段 100KB 的字串逼我們去資料庫查一次。
# 長度先擋掉，這一刀不花錢。
_MAX_CODE_LENGTH = 96


# 給顧客看的頁面，不是給工程師看的錯誤。
# 刻意不寫「連結不存在」——顧客分不出「不存在」與「已過期」，
# 而且我們也故意不告訴外面的人哪些短碼曾經存在（見 short_links.resolve）。
_GONE_PAGE = """<!doctype html>
<html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>這個連結目前無法使用</title>
<style>
  body { margin:0; min-height:100vh; display:flex; align-items:center;
         justify-content:center; background:#f6f7f9; color:#22262b;
         font-family:system-ui,"Noto Sans TC","PingFang TC","Microsoft JhengHei",sans-serif; }
  main { max-width:22rem; padding:2rem 1.5rem; text-align:center; line-height:1.8; }
  h1 { font-size:1.15rem; margin:0 0 .75rem; }
  p { margin:0; font-size:.95rem; color:#5a6069; }
</style></head>
<body><main>
  <h1>這個連結目前無法使用</h1>
  <p>活動可能已經結束，或連結沒有複製完整。<br>
     如果需要協助，歡迎直接在對話中告訴我們，我們會幫您找到正確的頁面。</p>
</main></body></html>
"""


@router.get("/r/{code}")
async def follow_short_link(code: str, request: Request):
    """把短碼換成目的地並轉過去，順手記一次點擊（認得出人就記在他頭上）。"""
    if len(code) > _MAX_CODE_LENGTH:
        return HTMLResponse(_GONE_PAGE, status_code=404)

    pool = request.app.state.pool
    # 目的地**只**從這裡來。這一行是規則 1 的全部實作，
    # 也是這個檔案裡唯一決定「要去哪」的地方。
    # 識別碼夾在同一段路徑裡，一起在這裡拆開與驗章，所以這個端點
    # 在加了歸戶之後仍然一個請求參數都沒有讀。
    found = await short_links.resolve_click(pool, code)
    target = found.target
    if not target:
        return HTMLResponse(_GONE_PAGE, status_code=404)

    # 認得出人就把這次點擊算在他頭上，認不出就留空——包含「簽章對不上」。
    # 對不上多半就是有人想把點擊算到別人頭上，而我們的處置是不算給任何人，
    # 然後照樣把他送到目的地：目的地本來就是一個對外公開的行銷頁面，
    # 擋下他毫無收穫，回一句「識別碼不對」還等於幫他縮小猜測範圍。
    #
    # 記的是 found.code（純短碼），不是路徑原文——識別碼不進點擊紀錄。
    await short_links.record_click(
        pool, found.code, found.member_id,
        user_agent=request.headers.get("user-agent"),
        referer=request.headers.get("referer"),
    )

    # 認得出人時，這次點擊也要進**會員時間軸**（member_events）。
    #
    # 為什麼上面那一句不夠：`short_links.record_click` 寫的是 short_link_clicks，
    # 它回答的是「這條連結被點了幾次」。而「這個人做過什麼」是另一張表，
    # 有三個地方在讀它、卻一直沒有人在寫：
    #
    #   journeys.INBOUND_EVENTS  把 link_click 算成「他有來互動」。少了這一筆，
    #                            上週才點過連結的人會被當成 30 天沒動靜，
    #                            然後收到一封喚回訊息——那正是「我們沒在看」的證據。
    #   segments 的 did_event    「點過這檔活動的人」永遠撈到空的。
    #   後台會員頁              有「點了連結」這個標籤，但時間軸上永遠不會出現。
    #
    # 品牌牆帶的是**連結的** tenant_id，不是會員自己的（見 ClickTarget 的註解）。
    #
    # 放在轉址之前而不是之後，不違反本檔規則 2：record_link_click 認不出人時
    # 直接回傳、連線都不拿（多數點擊走這條），而它契約上不拋例外——
    # 寫入失敗只留 log 回 not_written，顧客照樣被送到目的地。
    await member_activity.record_link_click(
        pool, code=found.code, member_id=found.member_id,
        tenant_id=found.tenant_id,
    )

    # 302 而不是 301：301 會被瀏覽器永久快取，之後同一個人再點就不會
    # 經過我們，點擊數從此少算，而且連結想停用也停不掉（他那台機器記住了）。
    # no-store 是同一個理由的補強——中間的代理不該替我們回答這個請求。
    return RedirectResponse(target, status_code=302,
                            headers={"Cache-Control": "no-store"})
