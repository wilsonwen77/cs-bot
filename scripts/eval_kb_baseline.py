"""知識庫回答力評測基線（切片1）。

對一組真實顧客題跑「向量召回 → reranker」完整檢索，量每題最高 rerank 分數是否過門檻
（答得出 vs 答不出），分品牌統計答得出率。這是升級前後的對照基準：補內容、換 reranker、
導入任何工具後重跑本腳本，就知道答得出率有沒有真的上升（Codex 2026-12-01 審查：先能量、
才知道改好沒）。

唯讀：只查 DB 與呼叫 embed/rerank 服務，不寫入、不改檢索。
用法：
    python scripts/eval_kb_baseline.py
    python scripts/eval_kb_baseline.py --questions scripts/eval/kb_baseline_questions.csv
題庫 CSV 欄位：tenant_id, question（第一列為欄名）。
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import pathlib
import sys
import urllib.request

# 報告含中文；Windows 非 utf-8 主控台 print 會丟 UnicodeEncodeError 讓整支崩（exit 120）。
try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = pathlib.Path(__file__).resolve().parents[1]
DEFAULT_QUESTIONS = ROOT / "scripts" / "eval" / "kb_baseline_questions.csv"


def _load_env() -> None:
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    for cand in (ROOT / ".env", pathlib.Path("D:/cs-bot-runtime/.env")):
        if cand.exists():
            load_dotenv(cand)
            return


def _post(url: str, payload: dict) -> object:
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers={"content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def main() -> int:
    _load_env()
    ap = argparse.ArgumentParser()
    ap.add_argument("--questions", default=str(DEFAULT_QUESTIONS))
    ap.add_argument("--min-score", type=float,
                    default=float(os.environ.get("MIN_RELEVANCE_SCORE", "0.5")))
    ap.add_argument("--self-check", action="store_true",
                    help="只驗證題庫可讀、環境可用，不連服務")
    args = ap.parse_args()

    qpath = pathlib.Path(args.questions)
    if not qpath.exists():
        print(f"[ERROR] 題庫不存在：{qpath}", file=sys.stderr)
        return 2
    rows = []
    with open(qpath, encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            tid = (row.get("tenant_id") or "").strip()
            q = (row.get("question") or "").strip()
            if tid and q:
                rows.append((int(tid), q))
    if not rows:
        print(f"[ERROR] 題庫沒有有效題：{qpath}", file=sys.stderr)
        return 2
    if args.self_check:
        print(f"self-check OK：題庫 {qpath} 共 {len(rows)} 題、{len(set(t for t,_ in rows))} 個品牌")
        return 0

    import asyncio
    import asyncpg

    embed_url = os.environ.get("EMBEDDING_URL", "http://127.0.0.1:18080/embed")
    rerank_url = os.environ.get("RERANKER_URL", "http://127.0.0.1:18081/rerank")
    dsn = os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")

    async def run() -> int:
        c = await asyncpg.connect(dsn)
        import datetime
        print(f"評測基線 {datetime.date.today()}｜門檻={args.min_score}｜pipeline=向量 top8→rerank\n")
        by_tenant: dict[int, list] = {}
        for tid, q in rows:
            by_tenant.setdefault(tid, []).append(q)
        gp = gt = 0
        for tid, qs in sorted(by_tenant.items()):
            passed, fails = 0, []
            for q in qs:
                vec = _post(embed_url, {"inputs": q})[0]
                cand = await c.fetch(
                    "select left(ch.content,50) s, (ch.embedding<=>$1::vector) d "
                    "from kb_chunks ch where ch.tenant_id=$2 and ch.embedding is not null "
                    "order by ch.embedding<=>$1::vector limit 8",
                    "[" + ",".join(map(str, vec)) + "]", tid)
                if not cand:
                    fails.append((q, 0.0)); continue
                rr = _post(rerank_url, {"query": q, "texts": [r["s"] for r in cand]})
                top = max(x["score"] for x in rr)
                if top >= args.min_score:
                    passed += 1
                else:
                    fails.append((q, top))
            gp += passed; gt += len(qs)
            print(f"== tenant {tid}：{passed}/{len(qs)} 答得出（{100*passed//max(len(qs),1)}%）")
            for q, s in fails:
                print(f"   ❌ rerank={s:.3f}：{q}")
            print()
        print(f"=== 總基準：{gp}/{gt}（{100*gp//max(gt,1)}%）===")
        await c.close()
        return 0

    return asyncio.run(run())


if __name__ == "__main__":
    raise SystemExit(main())
