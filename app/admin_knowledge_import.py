"""知識匯入頁：讓不會下指令的人也餵得了知識。

在這之前，把一份 FAQ 加進機器人的唯一辦法是
`python scripts/ingest.py data/faq.md`。也就是說，這個系統最核心的一件事
——決定機器人懂什麼——只有工程師做得到。新品牌上線的第一步就卡在這裡。

## 這一頁的三段

    1. 格式說明：一個標題一個問題。就這一條規則。
    2. 範本下載：說明再清楚，也不如一個可以另存新檔的檔案。
    3. 上傳 → 先看切成什麼樣 → 確認後才寫進去。

第三段的兩步是刻意的。切塊的結果決定顧客會拿到什麼答案，而它常常
跟寫的人以為的不一樣（最常見的是忘了加標題，整份變成一大段）。
匯入之後才發現要刪掉重來，而刪除是另一個危險動作；先看一眼便宜得多。

## 為什麼不做「同名覆蓋」

同一份檔案上傳兩次會產生兩份文件。看起來很蠢，但自動覆蓋更糟：
「覆蓋」意味著刪掉舊的那些段落，而顧客的對話紀錄裡引用著它們的 id。
重複的文件可以在知識頁刪掉，被誤刪的知識與斷掉的引用救不回來。
這個取捨與表單那邊「有回覆就不准改題目」是同一個理由。
"""
from __future__ import annotations

import csv
import html
import io
import logging

from fastapi import APIRouter, Cookie, File, Form, Query, Request, UploadFile
from fastapi.responses import (HTMLResponse, JSONResponse, PlainTextResponse,
                               RedirectResponse, Response)

from . import knowledge_import
from .admin import (_allowed, _authed, _forbidden, _login_page, _page,
                    actor_from_token, no_brand_empty_state)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/knowledge-import")

# 預覽最多列幾段。整份列出來的話，一份 300 段的文件會讓這一頁變成一面文字牆，
# 而使用者要確認的是「切得對不對」——看前幾段就知道了。
PREVIEW_ROWS = 12

# 一列一段。embedding 不准進檔——1024 個浮點數會把檔案撐爛，人也看不懂。
# 品牌牆跟 reports.csv 同一句：admin 傳 None＝全部；其他人只帶自己的 tenant_ids。
EXPORT_SQL = """
SELECT d.title AS document_title,
       c.chunk_index,
       c.content,
       t.slug AS tenant_slug,
       d.id AS document_id,
       c.id AS chunk_id
  FROM kb_chunks c
  JOIN kb_documents d ON d.id = c.document_id AND d.tenant_id = c.tenant_id
  JOIN tenants t ON t.id = c.tenant_id
 WHERE ($1::int[] IS NULL OR c.tenant_id = ANY($1::int[]))
 ORDER BY t.slug, d.id, c.chunk_index
"""

EXPORT_HEADER = (
    "document_title", "chunk_index", "content",
    "tenant_slug", "document_id", "chunk_id",
)


def _e(value) -> str:
    return html.escape("" if value is None else str(value))


def _guard(token: str | None):
    """登入關卡。

    匯入知識＝決定機器人會對顧客說什麼，所以這是 admin 的事。
    客服可以修訂個別答案（那有審核流程），但不能整批灌新內容進去。
    """
    if not _authed(token):
        return None, _login_page()
    actor = actor_from_token(token)
    if actor is None or actor.role != "admin":
        return None, _forbidden()
    return actor, None


def _brand_options(request: Request, actor) -> str:
    return "".join(
        f"<option value='{t.id}'>{_e(t.name)}（{_e(t.slug)}）</option>"
        for t in request.app.state.tenants.all() if _allowed(actor, t.id))


def _empty_no_brands(actor) -> HTMLResponse:
    """一個品牌都沒有——跟「有品牌但知識庫是空的」要分開說。

    2026-09-09 異質審查（F2）：原本不分角色一律說「你的帳號還沒有被授權」。
    **這一頁是 admin 專屬的**（見 `ADMIN_FEATURES`），所以看到那句話的人
    自己就是管理員——那句話對它的每一個讀者都是錯的。
    """
    return _page("匯出知識", '<div class="card">' + no_brand_empty_state(
        actor, "知識一定屬於某一個品牌，沒有品牌就沒有東西可以匯出。") + "</div>")


def _empty_no_knowledge() -> HTMLResponse:
    """有品牌、知識庫卻是空的——指路去匯入，不能跟零授權混成同一句。"""
    return _page("匯出知識", """<div class="card"><div class="empty">
<b>這個品牌還沒有知識</b>
<span>先匯入一份——到<a href="/admin/knowledge-import">匯入知識</a>上傳 Markdown，
或用 <code>scripts/ingest.py</code> 從命令列餵進去。</span>
</div></div>""")


# 2026-09-11 團隊：「這一頁佔得更大，這些說明都可以塞到下拉選單或是彈出視窗。」
# 說明整段收進 <details>（help-fold，全後台共用的收合樣式），上傳表單排到最上面。
# 內容一個字都沒刪：第一次用的人點開就看得到，第二次以後不必每次捲過它。
_FORMAT_HELP = """<details class="card help-fold">
<summary><b>檔案要長什麼樣？</b><span class="muted">　兩種格式、範例與四個常見的坑</span></summary>
<h2>知識檔案要長什麼樣</h2>
<p class="muted">兩種都行：</p>
<ul class="muted">
<li><b>Markdown／純文字</b>：一條規則——<b>一個標題就是一個問題</b>。
存成 <code>.md</code>（或 <code>.txt</code>）、UTF-8 編碼。</li>
<li><b>Excel／CSV 問答表</b>：第一列是欄名，一列一則。
問題欄可以叫「使用者問題／問題／question／客戶問題」，
回答欄可以叫「標準回答／回答／答案／answer／標準答案」；類別欄選填。
<b>不要上傳從「匯出」下來的回填檔</b>（含 chunk_id）——那要走回答修訂的審核，這一頁只做新增。</li>
</ul>
<pre>## 運費怎麼算
本店標準運費 60 元，單筆滿 1000 元免運。
離島（澎湖、金門、馬祖）150 元，且不適用免運優惠。

## 保固範圍
所有商品享有一年保固，涵蓋非人為因素的功能故障，
不含外觀刮傷、進水以及自行拆機造成的損壞。</pre>
<p class="muted">Markdown 會用標題把檔案切成一段一段；試算表則是一列一段，不切塊。
標題／問題欄越接近顧客實際會怎麼問，命中率越高——寫「運費怎麼算」比寫「物流政策」好。</p>
<h2 style="margin-top:18px">四個常見的坑</h2>
<table>
<tr><th>情況</th><th>會發生什麼</th></tr>
<tr><td>整份沒有任何 <code>##</code> 標題（Markdown）</td>
    <td>會被當成一大段。顧客問任何問題都撈到同一坨，答案又長又不準。</td></tr>
<tr><td>一個標題塞兩件事（「運費與退貨」）</td>
    <td>問退貨時會連運費一起被撈出來。拆成兩個標題。</td></tr>
<tr><td>答案寫成關鍵字條列</td>
    <td>顧客會直接看到這段文字。把它當成「客服會怎麼回這一句」來寫。</td></tr>
<tr><td>寫了會過期的數字卻沒人維護</td>
    <td>機器人會把它當成事實回答。不確定的寧可寫「請洽客服確認」。</td></tr>
</table>
<div class="actions" style="margin-top:12px">
<a class="ghost" href="/admin/knowledge-import/template">下載範本檔（.md）</a>
</div>
<p class="muted">範本下載回去改比照著說明從頭寫快得多。另存新檔、把內容換掉、上傳就好。</p>
</details>"""

# 匯出與範本縮成一列小按鈕；說明放在 title，滑過去看得到，不佔版面。
_EXPORT_CARD = """<div class="card compact-actions">
<a class="ghost" href="/admin/knowledge-import/template">下載範本檔（.md）</a>
<a class="ghost" href="/admin/knowledge-import/export.csv"
   title="把你有權限的品牌知識倒成一份 CSV（一列一段）。台灣的 Excel 開得起來；人或別的 AI 可以直接在上面改，改完再送回來。">下載知識庫 CSV</a>
<span class="muted">匯出知識庫：一列一段，Excel 開得起來</span>
</div>"""


@router.get("/template", response_class=PlainTextResponse)
async def download_template(csbot_admin: str | None = Cookie(default=None)):
    """範本檔。

    用 PlainTextResponse 而不是產生一個暫存檔：這份範本是寫死的常數，
    存到磁碟再讀回來只是多一個會不同步的東西。
    """
    actor, denied = _guard(csbot_admin)
    if actor is None:
        return denied
    return PlainTextResponse(
        knowledge_import.TEMPLATE,
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition":
                 'attachment; filename="knowledge-template.md"'})


@router.get("/export.csv")
async def export_knowledge_csv(request: Request,
                               csbot_admin: str | None = Cookie(default=None)):
    """把有權限的品牌知識倒成 CSV。骨架照抄 reports.csv，品牌牆同一行。

    匯出是純讀，所以 auth 跟報表一樣：任何登入者都能倒自己的品牌，
    不走匯入頁那個「只有 admin」的 `_guard`。
    """
    if not _authed(csbot_admin):
        return JSONResponse({"code": "ADMIN_UNAUTHORIZED"}, status_code=401)
    actor = actor_from_token(csbot_admin)
    if actor is None:
        return _forbidden()
    # 品牌牆：admin 看全部；其他人只看自己被授權的。照抄 reports.csv，不要另寫一套。
    tenant_ids = None if actor.role == "admin" else sorted(actor.tenant_ids)
    if tenant_ids is not None and not tenant_ids:
        # 這裡的守衛只有非 admin 會走到（admin 的 tenant_ids 是 None），
        # 但還是把 actor 傳進去：讓文案自己看角色決定，比讓它**依賴呼叫端
        # 剛好只在某種情況下呼叫**可靠——後者哪天多一個呼叫點就悄悄說錯話。
        return _empty_no_brands(actor)

    async with request.app.state.pool.acquire() as conn:
        rows = await conn.fetch(EXPORT_SQL, tenant_ids)
    if not rows:
        return _empty_no_knowledge()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(EXPORT_HEADER)
    for row in rows:
        writer.writerow([
            row["document_title"],
            row["chunk_index"],
            row["content"],
            row["tenant_slug"],
            row["document_id"],
            row["chunk_id"],
        ])
    return Response(
        # BOM 不可省：沒有它，中文欄名在台灣的 Excel 開起來是亂碼。
        "\ufeff" + output.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition":
                 'attachment; filename="knowledge-export.csv"'},
    )


@router.get("", response_class=HTMLResponse)
async def import_page(request: Request,
                      csbot_admin: str | None = Cookie(default=None),
                      notice: str = Query(default=""),
                      error: str = Query(default="")):
    actor, denied = _guard(csbot_admin)
    if actor is None:
        return denied

    options = _brand_options(request, actor)
    if not options:
        return _page("匯入知識", '<div class="card">'
                     + no_brand_empty_state(
                         actor, "知識一定屬於某一個品牌，沒有品牌就沒有地方可以匯入。")
                     + "</div>" + _EXPORT_CARD + _FORMAT_HELP)

    flash = ""
    if notice:
        flash = f"<div class='card'><b>{_e(notice)}</b></div>"
    elif error:
        flash = f"<div class='card'><b>匯入沒有成功：</b>{_e(error)}</div>"

    upload = f"""<div class="card"><h2>上傳檔案</h2>
<form method="post" action="/admin/knowledge-import/preview" enctype="multipart/form-data">
<div class="actions">
<label><span>要匯進哪個品牌</span><select name="tenant_id">{options}</select></label>
<label><span>分類（選填）</span>
<input name="category" placeholder="例如 物流、保固；留空也可以"></label>
<label><span>檔案</span><input type="file" name="upload"
accept=".md,.markdown,.txt,.xlsx,.xlsm,.csv"></label>
<button>先看看會切成什麼樣</button>
</div></form>
<p class="muted">上傳之後會先讓你看會變成幾段、第一段長什麼樣，確認沒問題再按匯入——
切錯了在這一步發現，比匯進去之後再刪省事得多。</p></div>"""

    # 要做的事（上傳）排第一，工具列其次，說明收在最後、預設收合。
    return _page("匯入知識", flash + upload + _EXPORT_CARD + _FORMAT_HELP)


@router.post("/preview", response_class=HTMLResponse)
async def preview_upload(request: Request,
                         csbot_admin: str | None = Cookie(default=None),
                         tenant_id: str = Form(default=""),
                         category: str = Form(default=""),
                         upload: UploadFile = File(default=None)):
    """切好給人看，但不寫入。

    切塊結果與真正匯入走同一支函式，所以看到的就是會存進去的。
    """
    actor, denied = _guard(csbot_admin)
    if actor is None:
        return denied
    if not tenant_id.isdigit() or not _allowed(actor, int(tenant_id)):
        return _back(error="你的帳號沒有這個品牌的權限。")
    if upload is None or not upload.filename:
        return _back(error="沒有選檔案。")

    raw = await upload.read()
    sheet = knowledge_import.is_spreadsheet(upload.filename)
    try:
        text = knowledge_import.check_upload(upload.filename, raw)
        chunks = knowledge_import.preview(text)
    except knowledge_import.ImportError_ as exc:
        return _back(error=str(exc))

    shown = chunks[:PREVIEW_ROWS]
    col_title = "問題" if sheet else "標題"
    rows = "".join(
        f"<tr><td>{i + 1}</td><td><b>{_e(section)}</b></td>"
        f"<td>{_e(content[:180])}{'…' if len(content) > 180 else ''}</td>"
        f"<td class='muted'>{len(content)} 字</td></tr>"
        for i, (section, content) in enumerate(shown))
    more = (f"<p class='muted'>還有 {len(chunks) - len(shown)} 段沒有列出來。</p>"
            if len(chunks) > len(shown) else "")

    title = upload.filename.rsplit(".", 1)[0]
    # 內容藏在隱藏欄位裡帶到下一步，而不是先存到磁碟或 session：
    # 存起來就要有人負責清掉，而「暫存的知識檔案」是最容易被忘掉的那種垃圾。
    # 試算表這裡帶的是解析後的段落（不是 xlsx 二進位），確認時看到的＝會寫進去的。
    confirm = f"""<div class="card"><h2>確認匯入</h2>
<form method="post" action="/admin/knowledge-import/commit">
<input type="hidden" name="tenant_id" value="{_e(tenant_id)}">
<input type="hidden" name="category" value="{_e(category)}">
<input type="hidden" name="title" value="{_e(title)}">
<textarea name="text" hidden>{_e(text)}</textarea>
<div class="actions">
<span class="pill">文件名稱 {_e(title)}</span>
<span class="pill">共 {len(chunks)} 段</span>
<button>確認匯入</button>
<a class="ghost" href="/admin/knowledge-import">重新選檔案</a>
</div></form>
<p class="muted">匯入之後這些內容就會被機器人拿去回答顧客。
要移除的話到<a href="/admin/knowledge">回答修訂</a>頁處理。</p></div>"""

    if sheet:
        shape = (f"這 {len(chunks)} 列會變成 {len(chunks)} 段，每一段是一則完整問答（不切塊）。"
                 f"下面是會寫進去的內容——不是檔案原樣。")
        heading = "會變成這樣"
    else:
        shape = ("每一段各自去對顧客的問題。"
                 "如果整份只切出一段，通常是忘了加 <code>##</code> 標題。")
        heading = "會切成這樣"
    table = (f"<div class='card'><h2>{heading}</h2>"
             f"<p class='muted'>{shape}</p>"
             f"<table><tr><th>#</th><th>{col_title}</th><th>內容開頭</th><th>長度</th></tr>"
             f"{rows}</table>{more}</div>")
    return _page("確認匯入", confirm + table)


@router.post("/commit")
async def commit_import(request: Request,
                        csbot_admin: str | None = Cookie(default=None),
                        tenant_id: str = Form(default=""),
                        category: str = Form(default=""),
                        title: str = Form(default=""),
                        text: str = Form(default="")):
    actor, denied = _guard(csbot_admin)
    if actor is None:
        return denied
    # 權限在這一步要再檢查一次：上一步的 tenant_id 是從表單回來的，
    # 而表單的內容是使用者可以改的。預覽時驗過不代表送出的是同一個值。
    if not tenant_id.isdigit() or not _allowed(actor, int(tenant_id)):
        return _back(error="你的帳號沒有這個品牌的權限。")

    try:
        result = await knowledge_import.import_document(
            request.app.state.pool, tenant_id=int(tenant_id),
            title=(title.strip() or "未命名文件"), text=text,
            category=(category.strip() or None))
    except knowledge_import.ImportError_ as exc:
        return _back(error=str(exc))
    except Exception:
        logger.exception("知識匯入失敗 tenant=%s title=%s", tenant_id, title)
        return _back(error="匯入時出錯了，知識庫沒有被改動。請看伺服器記錄。")

    # 關鍵字索引要重建，否則新知識只有語意檢索找得到。
    #
    # BM25 是啟動時載入到記憶體的（見 retrieval 檔頭：中文斷詞用 PostgreSQL
    # 內建全文檢索等於失效，所以走 Python 端 jieba）。不重建的話，剛匯入的
    # 內容要等到下次重啟才進得了關鍵字那一路——而症狀是「用專有名詞問問不到、
    # 換句話說反而問得到」，沒有人會把那個現象聯想到匯入。
    #
    # 其他每一條寫知識庫的路徑（importer、knowledge_changes、admin 的重建）
    # 都做了這件事；這裡漏掉就會變成唯一的例外，而例外正是之後查不出來的那種。
    try:
        await request.app.state.retriever.build_bm25_index()
    except Exception:
        # 重建失敗不該讓「已經寫進去了」變成一個錯誤畫面——內容確實進去了，
        # 只是關鍵字那一路要等下次重啟。這個差別要說出來，不能默默吞掉。
        logger.exception("匯入後重建關鍵字索引失敗 tenant=%s", tenant_id)
        return _back(notice=f"「{title}」已匯入，共 {result['chunks']} 段，"
                            "但關鍵字索引重建失敗——語意搜尋找得到它，"
                            "用專有名詞可能暫時問不到。重啟服務即可恢復。")

    logger.info("後台匯入知識 by=%s tenant=%s document=%s",
                actor.username, tenant_id, result["document_id"])
    return _back(notice=f"「{title}」已匯入，共 {result['chunks']} 段。"
                        "機器人現在就會用它來回答顧客了。")


def _back(notice: str = "", error: str = "") -> RedirectResponse:
    from urllib.parse import urlencode
    query = urlencode({k: v for k, v in (("notice", notice), ("error", error)) if v})
    return RedirectResponse(
        f"/admin/knowledge-import{'?' + query if query else ''}", status_code=303)
