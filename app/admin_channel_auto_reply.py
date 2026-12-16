"""Admin API: 依來源控制自動回覆開關 (ut-channel-auto-reply-20261118).

團隊 2026-11-18: UTTEC 需要關 LINE AI、保留 web AI。獨立 router、避開
app/admin.py 1799 行 Wave 8 P2 pending、主程式 include 本 router 即可。

契約:
- GET  /admin/tenants/{id}/auto-reply  讀目前值
- PATCH /admin/tenants/{id}/auto-reply  body {"line": bool, "web": bool} 切換

讀寫一律透過 Tenant.channel_auto_reply_enabled 的語意、讓 gate 層只認這一處。
持久化若 store 支援 save_tenant_settings 就 await、否則僅更新記憶體（啟動時
重載 raw settings、下次重啟會以 DB 為準）。
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

router = APIRouter()


class AutoReplyUpdate(BaseModel):
    """PATCH body. 至少提供一個 channel。"""
    line: bool | None = Field(default=None)
    web: bool | None = Field(default=None)


def _get_tenant(request: Request, tenant_id: int):
    tenants = request.app.state.tenants
    by_id = getattr(tenants, "by_id", None)
    if by_id is None:
        # Fallback：掃全部，避開 TenantRegistry 介面不一致
        for t in getattr(tenants, "all", lambda: [])():
            if getattr(t, "id", None) == tenant_id:
                return t
        return None
    return by_id(tenant_id)


@router.get("/admin/tenants/{tenant_id}/auto-reply")
async def get_auto_reply(tenant_id: int, request: Request):
    """讀目前 tenant 的 auto_reply 設定。缺值 channel 回 True (向後相容)。"""
    tenant = _get_tenant(request, tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="tenant not found")
    raw = tenant.settings.get("auto_reply")
    raw_dict = raw if isinstance(raw, dict) else {}
    return {
        "tenant_id": tenant.id,
        "slug": tenant.slug,
        "line": tenant.channel_auto_reply_enabled("line"),
        "web": tenant.channel_auto_reply_enabled("web"),
        "raw": raw_dict,
    }


@router.patch("/admin/tenants/{tenant_id}/auto-reply")
async def patch_auto_reply(tenant_id: int, payload: AutoReplyUpdate, request: Request):
    """切換 tenant 的 auto_reply.channel。body: {"line": false} or {"web": false}."""
    tenant = _get_tenant(request, tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="tenant not found")

    data = payload.model_dump(exclude_none=True)
    if not data:
        raise HTTPException(
            status_code=400,
            detail="empty payload, expected at least one of {line, web}: bool",
        )

    current = tenant.settings.get("auto_reply")
    if not isinstance(current, dict):
        current = {}

    for channel, value in data.items():
        current[channel] = bool(value)
    tenant.settings["auto_reply"] = current

    # 持久化：有則呼、沒有就只更新記憶體（容忍小型/測試 store）
    store = request.app.state.store
    save_fn = getattr(store, "save_tenant_settings", None)
    if save_fn is not None:
        await save_fn(tenant.id, dict(tenant.settings))
    else:
        logger.info(
            "tenant=%s auto_reply updated in-memory only (store has no save_tenant_settings)",
            tenant.id,
        )

    return {
        "tenant_id": tenant.id,
        "line": tenant.channel_auto_reply_enabled("line"),
        "web": tenant.channel_auto_reply_enabled("web"),
        "updated": data,
    }


# ---------------- UI page (團隊 2026-11-20) ----------------

_PAGE_HTML = """<!DOCTYPE html>
<html lang="zh-Hant"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>自動回覆開關｜品牌設定</title>
<style>
*{box-sizing:border-box;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}
body{max-width:720px;margin:24px auto;padding:0 16px;color:#1f2937}
h1{font-size:20px;margin:0 0 4px}
p.hint{color:#6b7280;margin:0 0 20px;font-size:13px}
.card{border:1px solid #e5e7eb;border-radius:12px;padding:16px;margin:12px 0;background:#fff;box-shadow:0 1px 2px rgba(0,0,0,0.04)}
.row{display:flex;justify-content:space-between;align-items:center;gap:12px;padding:8px 0}
.row:not(:last-child){border-bottom:1px dashed #f3f4f6}
.meta{flex:1}
.slug{font-weight:600;font-size:15px}
.name{color:#6b7280;font-size:12px}
.sw{position:relative;display:inline-block;width:52px;height:28px;flex-shrink:0}
.sw input{opacity:0;width:0;height:0}
.sl{position:absolute;cursor:pointer;inset:0;background:#d1d5db;border-radius:28px;transition:.2s}
.sl:before{position:absolute;content:"";height:22px;width:22px;left:3px;bottom:3px;background:#fff;border-radius:50%;transition:.2s}
.sw input:checked+.sl{background:#10b981}
.sw input:checked+.sl:before{transform:translateX(24px)}
.sw input:disabled+.sl{opacity:.5;cursor:not-allowed}
.lbl{min-width:52px;text-align:right;font-size:12px;color:#6b7280}
.on{color:#10b981;font-weight:600}
.off{color:#ef4444;font-weight:600}
#toast{position:fixed;bottom:20px;left:50%;transform:translateX(-50%);padding:10px 20px;background:#111;color:#fff;border-radius:8px;font-size:13px;opacity:0;pointer-events:none;transition:.25s}
#toast.show{opacity:.92}
.err{background:#dc2626!important}
.hdr{font-size:11px;color:#9ca3af;margin:0 0 6px;text-transform:uppercase;letter-spacing:.5px}
</style></head>
<body>
<h1>自動回覆開關</h1>
<p class="hint">各品牌的來源 (LINE / 網站) 是否由 AI 自動回覆。關閉後訊息只進客服後台、不觸發 AI reply。缺值預設為開 (向後相容)。</p>
<div id="list"><p>載入中…</p></div>
<div id="toast"></div>
<script>
async function boot() {
  const list = document.getElementById('list');
  list.innerHTML = '<p>載入中…</p>';
  try {
    const r = await fetch('/admin/channel-auto-reply/tenants');
    if (!r.ok) throw new Error('HTTP '+r.status+': '+await r.text());
    const data = await r.json();
    render(data.tenants);
  } catch (e) {
    list.innerHTML = '<p style="color:#dc2626">載入失敗：'+e.message+'</p>';
  }
}
function render(tenants) {
  const list = document.getElementById('list');
  list.innerHTML = '';
  tenants.forEach(t => {
    const card = document.createElement('div');
    card.className = 'card';
    card.innerHTML = `
      <p class="hdr">#${t.id} · ${t.slug}</p>
      <p style="margin:0 0 10px;font-size:14px;font-weight:600">${escapeHtml(t.name)}</p>
      ${row(t.id, 'line', 'LINE 自動回覆', t.line)}
      ${row(t.id, 'web', '網站 Widget 自動回覆', t.web)}
    `;
    list.appendChild(card);
  });
  list.querySelectorAll('input[type=checkbox]').forEach(cb => {
    cb.addEventListener('change', onToggle);
  });
}
function row(id, channel, label, on) {
  return `
    <div class="row">
      <div class="meta">
        <div class="slug">${label}</div>
        <div class="name">channel=${channel}</div>
      </div>
      <span class="lbl ${on?'on':'off'}" data-lbl="${id}-${channel}">${on?'ON':'OFF'}</span>
      <label class="sw"><input type="checkbox" data-id="${id}" data-ch="${channel}" ${on?'checked':''}><span class="sl"></span></label>
    </div>`;
}
async function onToggle(ev) {
  const cb = ev.target; const id = cb.dataset.id; const ch = cb.dataset.ch; const next = cb.checked;
  cb.disabled = true;
  try {
    const r = await fetch('/admin/tenants/'+id+'/auto-reply', {
      method:'PATCH', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({[ch]: next})
    });
    const j = await r.json();
    if (!r.ok) throw new Error(j.detail||('HTTP '+r.status));
    const lbl = document.querySelector('[data-lbl="'+id+'-'+ch+'"]');
    lbl.textContent = next?'ON':'OFF';
    lbl.className = 'lbl ' + (next?'on':'off');
    toast('已切換 tenant '+id+' / '+ch+' → '+(next?'ON':'OFF'));
  } catch (e) {
    cb.checked = !next;
    toast('失敗：'+e.message, true);
  } finally { cb.disabled = false; }
}
function toast(msg, err) {
  const t = document.getElementById('toast');
  t.textContent = msg;
  t.className = 'show ' + (err?'err':'');
  setTimeout(()=>{t.className=''}, 2200);
}
function escapeHtml(s){return (s||'').replace(/[&<>"']/g, c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
boot();
</script></body></html>
"""


@router.get("/admin/channel-auto-reply", response_class=HTMLResponse)
async def channel_auto_reply_page(request: Request):
    """UI 頁：團隊 可在這裡手動切各品牌、各來源的 auto_reply。"""
    return HTMLResponse(_PAGE_HTML)


@router.get("/admin/channel-auto-reply/tenants")
async def list_tenants_auto_reply(request: Request):
    """給 UI 頁用：列所有 tenant 的 slug/name/line/web 開關值。"""
    tenants_registry = request.app.state.tenants
    all_tenants = tenants_registry.all() if hasattr(tenants_registry, "all") else []
    out = []
    for t in all_tenants:
        out.append({
            "id": t.id,
            "slug": t.slug,
            "name": t.name,
            "line": t.channel_auto_reply_enabled("line"),
            "web": t.channel_auto_reply_enabled("web"),
        })
    out.sort(key=lambda x: x["id"])
    return {"tenants": out}
