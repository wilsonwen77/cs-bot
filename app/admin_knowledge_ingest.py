"""Admin API：文件匯入待審區的預覽／核可／退回 (ut-doc-ingest-docling-20261209).

Docling worker 把 PDF/Word/Excel 解析後寫進 kb_ingest_candidates（待審表）。
本頁讓 admin 預覽切塊、核可（搬進正式知識庫並重建 BM25）或退回。

獨立 router、不碰 app/admin.py。契約：
- GET  /admin/knowledge-ingest                      HTML 頁
- GET  /admin/knowledge-ingest/batches              列待審批次（依帳號品牌權限過濾）
- GET  /admin/knowledge-ingest/batches/{batch_id}   某批次切塊預覽
- POST /admin/knowledge-ingest/batches/{batch_id}/approve  核可上線
- POST /admin/knowledge-ingest/batches/{batch_id}/reject   退回

權限：匯入知識＝決定機器人對顧客說什麼，限 admin（與 knowledge-import 同）。
"""
from __future__ import annotations

import logging
from uuid import UUID

from fastapi import APIRouter, Cookie, Request
from fastapi.responses import HTMLResponse, JSONResponse

from . import kb_ingest_publish
from .admin import _allowed, _authed, _forbidden, _login_page, actor_from_token

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/knowledge-ingest")


def _guard(token: str | None):
    if not _authed(token):
        return None, _login_page()
    actor = actor_from_token(token)
    if actor is None or actor.role != "admin":
        return None, _forbidden()
    return actor, None


def _parse_batch(batch_id: str) -> UUID | None:
    try:
        return UUID(batch_id)
    except (ValueError, AttributeError):
        return None


async def _batch_tenant(request: Request, batch_id: UUID) -> int | None:
    return await request.app.state.pool.fetchval(
        "SELECT MAX(tenant_id) FROM kb_ingest_candidates WHERE batch_id = $1",
        batch_id,
    )


@router.get("/batches")
async def list_pending(request: Request, csbot_admin: str | None = Cookie(default=None)):
    actor, denied = _guard(csbot_admin)
    if actor is None:
        return JSONResponse({"detail": "unauthorized"}, status_code=401)
    batches = await kb_ingest_publish.list_batches(request.app.state.pool)
    tenants = {t.id: t for t in request.app.state.tenants.all()}
    out = []
    for b in batches:
        tid = b["tenant_id"]
        if not _allowed(actor, tid):
            continue
        t = tenants.get(tid)
        out.append({
            "batch_id": str(b["batch_id"]),
            "tenant_id": tid,
            "tenant_name": getattr(t, "name", None) or getattr(t, "slug", str(tid)),
            "source_file": b["source_file"],
            "title": b["title"],
            "category": b["category"],
            "chunks": b["chunks"],
            "missing_embedding": b["missing_embedding"],
            "status": b["status"],
            "created_at": b["created_at"].isoformat() if b["created_at"] else None,
        })
    return {"batches": out}


@router.get("/batches/{batch_id}")
async def preview_batch(batch_id: str, request: Request,
                        csbot_admin: str | None = Cookie(default=None)):
    actor, denied = _guard(csbot_admin)
    if actor is None:
        return JSONResponse({"detail": "unauthorized"}, status_code=401)
    bid = _parse_batch(batch_id)
    if bid is None:
        return JSONResponse({"detail": "bad batch_id"}, status_code=400)
    tid = await _batch_tenant(request, bid)
    if tid is None or not _allowed(actor, tid):
        return JSONResponse({"detail": "not found"}, status_code=404)
    try:
        chunks = await kb_ingest_publish.batch_chunks(
            request.app.state.pool, tenant_id=tid, batch_id=bid)
    except kb_ingest_publish.IngestPublishError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=404)
    return {"batch_id": batch_id, "tenant_id": tid, "chunks": chunks}


@router.post("/batches/{batch_id}/approve")
async def approve_batch(batch_id: str, request: Request,
                        csbot_admin: str | None = Cookie(default=None)):
    actor, denied = _guard(csbot_admin)
    if actor is None:
        return JSONResponse({"detail": "unauthorized"}, status_code=401)
    bid = _parse_batch(batch_id)
    if bid is None:
        return JSONResponse({"detail": "bad batch_id"}, status_code=400)
    tid = await _batch_tenant(request, bid)
    if tid is None or not _allowed(actor, tid):
        return JSONResponse({"detail": "not found"}, status_code=404)
    try:
        result = await kb_ingest_publish.publish_batch(
            request.app.state.pool, tenant_id=tid, batch_id=bid)
    except kb_ingest_publish.IngestPublishError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=400)

    # 關鍵字索引要重建，否則新知識只有語意檢索找得到（同 knowledge-import）。
    reindex_ok = True
    try:
        await request.app.state.retriever.build_bm25_index()
    except Exception:
        reindex_ok = False
        logger.exception("核可後重建 BM25 失敗 tenant=%s batch=%s", tid, batch_id)

    logger.info("文件匯入核可 by=%s tenant=%s batch=%s document=%s 段=%s",
                actor.username, tid, batch_id, result["document_id"], result["chunks"])
    return {
        "ok": True,
        "document_id": result["document_id"],
        "chunks": result["chunks"],
        "reindexed": reindex_ok,
        "message": (f"已核可上線，共 {result['chunks']} 段。"
                    + ("機器人現在就會用它回答顧客。" if reindex_ok else
                       "但關鍵字索引重建失敗，用專有名詞可能暫時問不到，重啟即恢復。")),
    }


@router.post("/batches/{batch_id}/reject")
async def reject_batch_route(batch_id: str, request: Request,
                             csbot_admin: str | None = Cookie(default=None)):
    actor, denied = _guard(csbot_admin)
    if actor is None:
        return JSONResponse({"detail": "unauthorized"}, status_code=401)
    bid = _parse_batch(batch_id)
    if bid is None:
        return JSONResponse({"detail": "bad batch_id"}, status_code=400)
    tid = await _batch_tenant(request, bid)
    if tid is None or not _allowed(actor, tid):
        return JSONResponse({"detail": "not found"}, status_code=404)
    try:
        result = await kb_ingest_publish.reject_batch(
            request.app.state.pool, tenant_id=tid, batch_id=bid)
    except kb_ingest_publish.IngestPublishError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=400)
    logger.info("文件匯入退回 by=%s tenant=%s batch=%s 段=%s",
                actor.username, tid, batch_id, result["rejected"])
    return {"ok": True, "rejected": result["rejected"], "message": "已退回，不會進知識庫。"}


@router.get("", response_class=HTMLResponse)
async def ingest_page(request: Request, csbot_admin: str | None = Cookie(default=None)):
    actor, denied = _guard(csbot_admin)
    if actor is None:
        return denied
    return HTMLResponse(_PAGE_HTML)


_PAGE_HTML = """<!DOCTYPE html>
<html lang="zh-Hant"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>文件匯入待審｜知識庫</title>
<style>
*{box-sizing:border-box;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}
body{max-width:860px;margin:24px auto;padding:0 16px;color:#1f2937}
h1{font-size:20px;margin:0 0 4px}
p.hint{color:#6b7280;margin:0 0 20px;font-size:13px}
.card{border:1px solid #e5e7eb;border-radius:12px;padding:16px;margin:12px 0;background:#fff;box-shadow:0 1px 2px rgba(0,0,0,.04)}
.top{display:flex;justify-content:space-between;align-items:flex-start;gap:12px}
.title{font-weight:600;font-size:15px}
.meta{color:#6b7280;font-size:12px;margin-top:2px}
.badge{display:inline-block;padding:2px 8px;border-radius:999px;font-size:11px;background:#fef3c7;color:#92400e}
.btns{display:flex;gap:8px;flex-shrink:0}
button{border:0;border-radius:8px;padding:8px 14px;font-size:13px;cursor:pointer}
.approve{background:#10b981;color:#fff}
.reject{background:#fff;color:#ef4444;border:1px solid #fecaca}
.preview{background:#f3f4f6;color:#374151}
.chunks{margin-top:12px;border-top:1px dashed #e5e7eb;padding-top:10px;display:none}
.chunk{background:#f9fafb;border-radius:8px;padding:8px 10px;margin:6px 0;font-size:13px;white-space:pre-wrap}
.ci{color:#9ca3af;font-size:11px}
#toast{position:fixed;bottom:20px;left:50%;transform:translateX(-50%);padding:10px 20px;background:#111;color:#fff;border-radius:8px;font-size:13px;opacity:0;pointer-events:none;transition:.25s}
#toast.show{opacity:.92}.err{background:#dc2626!important}
.empty{color:#6b7280;text-align:center;padding:40px 0}
</style></head>
<body>
<h1>文件匯入待審</h1>
<p class="hint">用 Docling worker 丟進來的 PDF／Word／Excel 會先到這裡。預覽切塊、核可後才會寫進知識庫、機器人才會用它回答顧客。退回則永不進庫。</p>
<div id="list"><p>載入中…</p></div>
<div id="toast"></div>
<script>
async function boot(){
  const list=document.getElementById('list'); list.innerHTML='<p>載入中…</p>';
  try{
    const r=await fetch('/admin/knowledge-ingest/batches');
    if(!r.ok) throw new Error('HTTP '+r.status);
    const data=await r.json(); render(data.batches);
  }catch(e){ list.innerHTML='<p style="color:#dc2626">載入失敗：'+e.message+'</p>'; }
}
function render(batches){
  const list=document.getElementById('list'); list.innerHTML='';
  if(!batches.length){ list.innerHTML='<div class="card"><div class="empty">目前沒有待審文件。<br>用 worker 丟一份 PDF／Word／Excel 進來就會出現在這裡。</div></div>'; return; }
  batches.forEach(b=>{
    const c=document.createElement('div'); c.className='card';
    c.innerHTML=`<div class="top">
      <div><div class="title">${esc(b.title)} <span class="badge">${esc(b.status)}</span></div>
      <div class="meta">${esc(b.tenant_name)} · ${b.chunks} 段${b.missing_embedding?(' · ⚠ '+b.missing_embedding+' 段缺向量'):''}<br>${esc(b.source_file)}</div></div>
      <div class="btns">
        <button class="preview" data-id="${b.batch_id}">預覽</button>
        <button class="approve" data-id="${b.batch_id}" ${b.missing_embedding?'disabled title=有段落缺向量':''}>核可上線</button>
        <button class="reject" data-id="${b.batch_id}">退回</button>
      </div></div><div class="chunks" id="ch-${b.batch_id}"></div>`;
    list.appendChild(c);
  });
  list.querySelectorAll('.preview').forEach(x=>x.onclick=()=>togglePreview(x.dataset.id));
  list.querySelectorAll('.approve').forEach(x=>x.onclick=()=>act(x.dataset.id,'approve'));
  list.querySelectorAll('.reject').forEach(x=>x.onclick=()=>act(x.dataset.id,'reject'));
}
async function togglePreview(id){
  const box=document.getElementById('ch-'+id);
  if(box.style.display==='block'){ box.style.display='none'; return; }
  box.style.display='block'; box.innerHTML='載入中…';
  try{
    const r=await fetch('/admin/knowledge-ingest/batches/'+id);
    const j=await r.json(); if(!r.ok) throw new Error(j.detail||r.status);
    box.innerHTML=j.chunks.map(c=>`<div class="chunk"><div class="ci">#${c.chunk_index} · token≈${c.token_count} · ${c.has_embedding?'有向量':'⚠ 缺向量'}</div>${esc(c.content)}</div>`).join('');
  }catch(e){ box.innerHTML='<span style="color:#dc2626">預覽失敗：'+e.message+'</span>'; }
}
async function act(id,kind){
  if(kind==='reject' && !confirm('確定退回？這批不會進知識庫。')) return;
  try{
    const r=await fetch('/admin/knowledge-ingest/batches/'+id+'/'+kind,{method:'POST'});
    const j=await r.json(); if(!r.ok) throw new Error(j.detail||r.status);
    toast(j.message||'完成'); boot();
  }catch(e){ toast('失敗：'+e.message,true); }
}
function toast(m,err){ const t=document.getElementById('toast'); t.textContent=m; t.className='show '+(err?'err':''); setTimeout(()=>t.className='',2600); }
function esc(s){ return (s||'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
boot();
</script></body></html>
"""
