"""官網機器人設定：自稱、歡迎詞與嵌入碼。

團隊 2026-09-10：「在後台『品牌管理』把官網版客服圖示設成每 30 秒晃動、問候語改中英雙語」
——那一頁**本來就沒有這兩個欄位**，後來都是靠腳本改資料、改嵌入參數完成的。
2026-09-11「上面全要修」：做一個查得到、改得了的地方。

設計（Codex 異質討論 2026-09-11）：
    - 獨立一頁，不塞進 /admin/tenants：那一頁有 LINE 憑證，只開給總管理者；
      歡迎詞是品牌自己的話，被授權的主管應該改得了自己的品牌。
    - 只動 `tenants.settings.bots.web` 的 name／greeting；`bots.line`（團隊：LINE 那支
      「設定值不變，保留就好」）與其他設定一個字都不碰。
    - 寫入與稽核在同一個交易：稽核寫不進去就不存（中介層那筆稽核失敗只會記 log）。
    - 兩個分頁同時改：送出時比對版本，別人剛改過就擋下，不讓後送出的蓋掉前一個。
    - 晃動、語言、左右位置是**嵌入碼的參數**，不是資料庫設定——這一頁產生那一行給人複製。

資料形狀與語言挑選規則在 app/tenants.py（bot_persona／bot_name／bot_greeting／_pick_lang）。
"""
from __future__ import annotations

import hashlib
import html
import json
import logging
import pathlib
import re
from dataclasses import replace
from urllib.parse import urlsplit

from fastapi import APIRouter, Cookie, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from .admin import (_allowed, _authed, _forbidden, _login_page, _page, actor_from_token,
                    no_brand_empty_state)
from .config import settings

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/web-bots")

# 國旗取消（團隊 2026-09-12）：09-11 加過國旗 emoji，但 Windows 的瀏覽器不畫國旗、
# 顯示成 TW／US 兩個字母，比沒有更礙眼。語言名稱本身已經足夠辨識。
LANGS = (("zh-TW", "繁體中文"), ("en", "English"), ("ja", "日本語"))
MAX_NAME = 40
MAX_GREETING = 300
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

_EMBED_JS = pathlib.Path(__file__).resolve().parent.parent / "web" / "embed.js"

# 寫入與稽核在同一個交易。action 用專屬代碼，查稽核時一眼分得出「改了官網機器人」。
_AUDIT_SQL = """INSERT INTO admin_audit_logs(user_id, username, role, action, path, status_code, ip_address)
                VALUES($1, $2, $3, 'WEB_BOT_UPDATE', $4, 200, $5)"""


def _guard(token: str | None):
    """總管理者與被授權的主管。客服看不到這一頁（歡迎詞是對顧客說的第一句話）。"""
    if not _authed(token):
        return None, _login_page()
    actor = actor_from_token(token)
    if actor is None or actor.role not in {"admin", "supervisor"}:
        return None, _forbidden()
    return actor, None


def _settings_dict(raw) -> dict:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    return dict(raw) if isinstance(raw, dict) else {}


def _web_persona(settings_value: dict) -> dict:
    bots = settings_value.get("bots")
    web = bots.get("web") if isinstance(bots, dict) else None
    return dict(web) if isinstance(web, dict) else {}


def _version(web: dict) -> str:
    """設定內容的指紋。表單帶著它送回來，跟資料庫當下的比對，不一樣就是有人剛改過。"""
    return hashlib.sha256(json.dumps(web, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]


def _embed_build() -> str:
    """嵌入碼版本號跟著 web/embed.js 的 BUILD 走——那是部署出去的東西，不要在這裡另記一份。"""
    try:
        m = re.search(r"var BUILD = '([^']+)'", _EMBED_JS.read_text(encoding="utf-8"))
    except OSError:
        return ""
    return m.group(1) if m else ""


def _clean(value: str, *, multiline: bool, limit: int) -> str | None:
    """整理一格輸入。超過長度回 None（退件並說明，不靜靜截斷——截斷後畫面與實際說的不一樣）。"""
    text = (value or "").replace("\r\n", "\n").replace("\r", "\n")
    text = _CONTROL.sub("", text).strip()
    if not multiline:
        text = " ".join(text.split())
    else:
        text = "\n".join(line.rstrip() for line in text.split("\n"))
    return text if len(text) <= limit else None


def _same_origin(request: Request) -> bool:
    """寫入要來自後台自己的頁面。規則與「試問客服」一致（admin.preview_answer）。

    Codex 異質審查 2026-09-11：cookie 的 SameSite=Strict 擋不了「同站、不同源」的請求，
    版本指紋也能從設定推算出來，不能拿來當 CSRF 權杖。瀏覽器送表單一定帶 Origin；
    沒帶、帶 null、或跟本站不同，一律不收。

    2026-09-13（Codex C1 r2）：改共用 admin.same_origin——可信來源除了 request.url 也含設定的
    PUBLIC_BASE_URL（隧道可能改寫 Host），三處嚴格檢查才不會各自漂。
    """
    from .admin import same_origin
    return same_origin(request)


async def _fresh_tenants(request: Request, tenants: list) -> list:
    """表單與版本指紋一律用資料庫當下的設定，不用記憶體快取。

    Codex 異質審查：存完之後快取重載若失敗，快取裡是舊的；用快取畫表單的話，
    重新整理拿到的還是舊版本、再存必定 409，而且沒有出路。直接讀資料庫就沒有這個洞。
    """
    if not tenants:
        return []
    async with request.app.state.pool.acquire() as conn:
        rows = await conn.fetch("SELECT id, settings FROM tenants WHERE id = ANY($1::int[])",
                                [t.id for t in tenants])
    fresh = {r["id"]: _settings_dict(r["settings"]) for r in rows}
    return [replace(t, settings=fresh.get(t.id, t.settings)) for t in tenants]


def _base_url(request: Request) -> str:
    return (settings.public_base_url.rstrip("/") if settings.public_base_url
            else str(request.base_url).rstrip("/"))


def _card(request: Request, tenant, notice: str = "") -> str:
    web = _web_persona(tenant.settings or {})
    names = web.get("name") if isinstance(web.get("name"), dict) else {}
    greetings = web.get("greeting") if isinstance(web.get("greeting"), dict) else {}
    tid = tenant.id
    fields = "".join(
        f"<fieldset><legend>{label}</legend>"
        f"<label><span>自稱</span><input name='name_{code}' maxlength='{MAX_NAME}' "
        f"value='{html.escape(names.get(code, ''), quote=True)}' "
        f"placeholder='{html.escape(tenant.bot_name('web', code), quote=True)}'></label>"
        f"<label><span>歡迎詞</span><textarea name='greeting_{code}' rows='3' maxlength='{MAX_GREETING}' "
        f"placeholder='{html.escape(tenant.bot_greeting('web', code), quote=True)}'>"
        f"{html.escape(greetings.get(code, ''))}</textarea></label></fieldset>"
        for code, label in LANGS)
    preview = "".join(
        f"<tr><th>{label}</th><td><b>{html.escape(tenant.bot_name('web', code))}</b>"
        f"<div class='muted' style='white-space:pre-wrap'>{html.escape(tenant.bot_greeting('web', code))}</div></td></tr>"
        for code, label in LANGS)
    base = _base_url(request)
    build = _embed_build()
    slug = html.escape(tenant.slug, quote=True)
    return f"""<div class="card" id="brand-{tid}"><h2>{html.escape(tenant.name)} <span class="muted">{html.escape(tenant.slug)}</span></h2>
{notice}
<h3>訪客現在看到的</h3>
<table>{preview}</table>
<p class="muted">其他語言的訪客看到英文版；欄位留空就用上面灰色的預設說法。</p>
<form method="post" action="/admin/web-bots/{tid}/save">
<input type="hidden" name="version" value="{_version(web)}">
{fields}
<button type="submit">儲存這個品牌的官網機器人</button>
</form>
<h3>嵌入碼（貼到官網）</h3>
<div class="grid" data-embed="{tid}" data-base="{html.escape(base, quote=True)}" data-slug="{slug}" data-build="{html.escape(build, quote=True)}">
<label><span>語言</span><select data-k="lang"><option value="">跟著訪客的瀏覽器</option>
<option value="zh-TW">固定繁體中文</option><option value="en">固定英文</option><option value="ja">固定日文</option></select></label>
<label><span>圖示晃動</span><select data-k="wobble"><option value="10-30">每 10～30 秒隨機小晃一下</option>
<option value="30">每 30 秒一次</option><option value="">不晃</option></select></label>
<label><span>氣泡位置</span><select data-k="side"><option value="">右下</option><option value="left">左下</option></select></label>
</div>
<pre id="embed-{tid}" style="white-space:pre-wrap;word-break:break-all"></pre>
<button type="button" onclick="csbotCopy('embed-{tid}', this)">複製嵌入碼</button>
<p class="muted">改了晃動、語言或位置，要把新的這一行重新貼到官網；只改歡迎詞不用重貼，儲存後下一位訪客就看得到。</p>
</div>"""


_EMBED_SCRIPT = """<script>
(function () {
  function build(box) {
    var q = ['tenant=' + encodeURIComponent(box.dataset.slug)];
    box.querySelectorAll('select').forEach(function (s) {
      if (s.value) q.push(s.dataset.k + '=' + encodeURIComponent(s.value));
    });
    if (box.dataset.build) q.push('v=' + encodeURIComponent(box.dataset.build));
    var line = '<script src="' + box.dataset.base + '/embed.js?' + q.join('&') + '" async><\\/script>';
    document.getElementById('embed-' + box.dataset.embed).textContent = line;
  }
  document.querySelectorAll('[data-embed]').forEach(function (box) {
    box.addEventListener('change', function () { build(box); });
    build(box);
  });
})();
</script>"""


@router.get("", response_class=HTMLResponse)
async def web_bots_page(request: Request, saved: int = 0, stale: int = 0,
                        csbot_admin: str | None = Cookie(default=None)):
    actor, denied = _guard(csbot_admin)
    if denied is not None:
        return denied
    tenants = [t for t in request.app.state.tenants.all() if _allowed(actor, t.id)]
    if not tenants:
        return _page("官網機器人", f"<h1>官網機器人</h1>{no_brand_empty_state(actor, '官網機器人的設定綁在品牌上，沒有品牌就沒有東西可設。')}")
    tenants = await _fresh_tenants(request, tenants)
    if stale:
        # 存檔後快取重整失敗：開這一頁（存檔導回來的那一下）就再試一次。
        # 原本只說「稍後會自動生效」，但沒有任何東西會自動重試——
        # 要等下一次別人存檔或重啟（Codex 異質審查 2026-09-11 Minor）。
        try:
            await request.app.state.tenants.load()
            stale = 0
        except Exception:
            logger.exception("web bot settings: registry reload retry failed")
    saved_note = ("<p class='pill wait'>已儲存到資料庫，但機器人還在用舊的說法（快取重整又失敗了，已記錄）。"
                  "重新整理這一頁會再試一次；一直不行請通知工程人員重啟服務。</p>" if stale else
                  "<p class='pill ok'>已儲存，下一位訪客就會看到新的說法。</p>")
    cards = "".join(_card(request, t, saved_note if t.id == saved else "") for t in tenants)
    body = ("<h1>官網機器人</h1>"
            "<p class='muted'>官網聊天視窗的自稱、歡迎詞與嵌入碼。LINE 那支機器人的設定不在這裡，也不會被改到。</p>"
            f"{cards}{_EMBED_SCRIPT}")
    return _page("官網機器人", body)


async def _error_page_after(request: Request, tenant) -> HTMLResponse:
    return await _error_page(request, tenant,
                             "剛剛有人改過這個品牌的設定。下面已經換成最新內容，看過再改一次。", 409)


async def _error_page(request: Request, tenant, message: str, status: int) -> HTMLResponse:
    # 表單用資料庫當下的內容重畫：版本衝突後按「重新整理」就能拿到最新版本繼續改。
    (tenant,) = await _fresh_tenants(request, [tenant])
    response = _page("官網機器人", "<h1>官網機器人</h1>" + _card(
        request, tenant, f"<div class='empty'><b>沒有儲存</b><span>{html.escape(message)}</span></div>"))
    response.status_code = status
    return response


@router.post("/{tenant_id}/save")
async def save_web_bot(request: Request, tenant_id: int,
                       version: str = Form(""),
                       name_zh_TW: str = Form("", alias="name_zh-TW"),
                       name_en: str = Form(""), name_ja: str = Form(""),
                       greeting_zh_TW: str = Form("", alias="greeting_zh-TW"),
                       greeting_en: str = Form(""), greeting_ja: str = Form(""),
                       csbot_admin: str | None = Cookie(default=None)):
    actor, denied = _guard(csbot_admin)
    if denied is not None:
        return denied
    registry = request.app.state.tenants
    tenant = registry.by_id(tenant_id)
    # 權限外與不存在回同一種拒絕：分得出來的話，這個端點就能拿流水號掃出有哪些品牌。
    if tenant is None or not _allowed(actor, tenant_id):
        return _forbidden()
    if not _same_origin(request):
        return JSONResponse({"code": "ADMIN_ORIGIN_FORBIDDEN"}, status_code=403)

    raw_names = {"zh-TW": name_zh_TW, "en": name_en, "ja": name_ja}
    raw_greetings = {"zh-TW": greeting_zh_TW, "en": greeting_en, "ja": greeting_ja}
    names, greetings = {}, {}
    for code, value in raw_names.items():
        cleaned = _clean(value, multiline=False, limit=MAX_NAME)
        if cleaned is None:
            return await _error_page(request, tenant, f"{code} 的自稱超過 {MAX_NAME} 個字。", 422)
        if cleaned:
            names[code] = cleaned
    for code, value in raw_greetings.items():
        cleaned = _clean(value, multiline=True, limit=MAX_GREETING)
        if cleaned is None:
            return await _error_page(request, tenant, f"{code} 的歡迎詞超過 {MAX_GREETING} 個字。", 422)
        if cleaned:
            greetings[code] = cleaned

    pool = request.app.state.pool
    ip = request.client.host if request.client else "?"
    conflict = False
    async with pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow("SELECT settings FROM tenants WHERE id=$1 FOR UPDATE", tenant_id)
            if row is None:
                return _forbidden()
            current = _settings_dict(row["settings"])
            old_web = _web_persona(current)
            conflict = version != _version(old_web)
            if not conflict:
                new_web = {k: v for k, v in old_web.items() if k not in ("name", "greeting")}
                if names:
                    new_web["name"] = names
                if greetings:
                    new_web["greeting"] = greetings
                bots = dict(current.get("bots")) if isinstance(current.get("bots"), dict) else {}
                bots["web"] = new_web
                updated = {**current, "bots": bots}
                await conn.execute("UPDATE tenants SET settings=$2::jsonb WHERE id=$1",
                                   tenant_id, json.dumps(updated, ensure_ascii=False))
                await conn.execute(_AUDIT_SQL, actor.user_id, actor.username, actor.role,
                                   request.url.path, ip[:80])
    if conflict:
        # 交易結束、列鎖放掉之後才畫錯誤頁（它要另開一條連線讀最新內容）。
        return await _error_page_after(request, tenant)
    logger.info("官網機器人設定已更新 tenant=%s by=%s", tenant.slug, actor.username)
    # 品牌設定有記憶體快取；不重載的話，訪客要等到下次重啟才看得到新說法。
    # 資料庫與稽核此時已經提交——重載失敗不能讓使用者以為沒存（他再存一次只會撞版本衝突），
    # 所以照樣導回頁面、說清楚是「已存、訪客端慢一步」，並留 log。
    stale = 0
    try:
        await registry.load()
    except Exception:
        logger.exception("官網機器人已儲存，但品牌快取重載失敗 tenant=%s", tenant.slug)
        stale = 1
    suffix = "&stale=1" if stale else ""
    return RedirectResponse(f"/admin/web-bots?saved={tenant_id}{suffix}#brand-{tenant_id}", status_code=303)
