"""檢索評測：這是整個專案最重要、也最常被跳過的一支程式。

沒有這份測試集，你所有的參數調整都是憑感覺。

測試集格式（tests/testset.jsonl，一行一題）：
    {"question": "運費怎麼算？", "expected_chunk_ids": [12, 13], "should_answer": true}
    {"question": "你們老闆是誰？",  "expected_chunk_ids": [],       "should_answer": false}

第二種（should_answer=false）比第一種更重要——那是在測「該拒答時會不會拒答」。
建議至少放三成這類題目，故意問知識庫裡沒有的東西。
"""
from __future__ import annotations

import asyncio
import json
import pathlib
import sys

import asyncpg

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from app.chat_core import ChatCore          # noqa: E402
from app.config import settings             # noqa: E402
from scripts.script_db_guard import guard_script_database
from app.retrieval import HybridRetriever   # noqa: E402
from app.tenants import TenantRegistry      # noqa: E402

async def main() -> None:
    # 每個品牌各自校準——分數尺度與知識庫內容都不同，共用一個門檻沒有意義。
    tenant_slug = sys.argv[1] if len(sys.argv) > 1 else "default"
    testset = pathlib.Path(sys.argv[2]) if len(sys.argv) > 2 else \
        pathlib.Path(f"tests/testset-{tenant_slug}.jsonl")

    if not testset.exists():
        print(f"找不到測試集：{testset}")
        print("用法：python scripts/evaluate.py <品牌代稱> [測試集路徑]")
        print("請先建立 50–100 題真實客戶問過的問題，格式見本檔開頭說明。")
        sys.exit(1)

    cases = [json.loads(line) for line in testset.read_text(encoding="utf-8").splitlines()
             if line.strip() and not line.lstrip().startswith("//")]

    guard_script_database(settings.database_url, script=__file__, writes=False)
    pool = await asyncpg.create_pool(settings.database_url)
    tenants = TenantRegistry(pool)
    await tenants.load()
    tenant = tenants.by_slug(tenant_slug)
    if tenant is None:
        print(f"找不到品牌：{tenant_slug}")
        sys.exit(1)

    retriever = HybridRetriever(pool)
    await retriever.build_bm25_index()
    # 2026-09-14 E-5：`ChatCore(retriever)` 沒帶 pool，第一題走到雲端生成就撞用量帳
    # （USAGE_LEDGER_BEGIN_FAILED）——這支「最重要也最常被跳過」的程式從用量帳上線後就跑不動。
    # 帶 pool 才有用量帳；評測的呼叫掛在 subject_kind="evaluation" 底下，不冒充顧客對話。
    # `--retrieval-only`：只算檢索命中率、不叫雲端——換嵌入模型（e5-small→base）要比的就是這一段。
    retrieval_only = "--retrieval-only" in sys.argv
    if not retrieval_only:
        # Codex E-5 r1：完整模式目前**做不到誠實地跑**——用量帳的 SUBJECT_KINDS 沒有「評測」這一種（要加是 migration，
        # 冒用 admin_preview 等於在正式帳上作假），而且帶 pool 進 ChatCore 會把可快取的答案寫進正式 answer_cache。
        # 在「evaluation 種類進 migration＋隔離庫」之前，只提供 --retrieval-only；這裡明確拒絕，不靜默退化。
        print("完整評測（含雲端生成、拒答率）暫不提供：用量帳沒有「評測」這種 subject_kind（要 migration），"
              "且會把答案寫進正式 answer_cache。請用 --retrieval-only；換嵌入模型要比的就是檢索命中率。")
        await pool.close()
        sys.exit(3)
    core = None
    print(f"品牌：{tenant.slug}（{tenant.name}）｜測試集：{testset}｜"
          f"門檻：{tenant.relevance_threshold}｜嵌入模型目錄：{settings.onnx_model_dir}｜只算檢索\n")

    hit_at_k = 0
    answerable_cases = 0
    correct_refusals = 0
    refusal_cases = 0
    false_answers = []      # 該拒答卻硬答——最嚴重的失誤
    false_refusals = []     # 該答卻拒答——門檻訂太高的症狀
    missed = []             # 該答卻連檢索都沒撈到（與門檻無關，是內容或切塊問題）

    for case in cases:
        q = case["question"]
        expected = set(case.get("expected_chunk_ids") or [])
        should_answer = case.get("should_answer", True)

        chunks = await retriever.search(q, tenant.id)
        got = {c.chunk.id for c in chunks}
        top_score = chunks[0].score if chunks else 0.0

        if should_answer:
            answerable_cases += 1
            if expected & got:
                hit_at_k += 1
            else:
                missed.append((q, top_score))
        else:
            refusal_cases += 1

        if retrieval_only:
            continue
        reply = await core.handle(q, tenant, lang=case.get("lang", "zh-TW"),
                                  subject_kind="evaluation", subject_id=tenant.slug)
        if not should_answer and reply.handoff:
            correct_refusals += 1
        elif not should_answer and not reply.handoff:
            false_answers.append((q, top_score, reply.text[:80]))
        elif should_answer and reply.handoff:
            # 這半邊原本沒量：門檻訂太高時，客戶問得到答案的問題也會被轉真人。
            # 只看「該拒答卻硬答」會誤以為門檻越高越好，其實是把成本轉嫁給真人客服。
            false_refusals.append((q, top_score, reply.handoff_reason or ""))

    await pool.close()

    print("=" * 60)
    print("檢索評測結果")
    print("=" * 60)
    if answerable_cases:
        print(f"檢索命中率 Hit@{settings.context_top_k}："
              f"{hit_at_k}/{answerable_cases} = {hit_at_k / answerable_cases:.1%}")
    if retrieval_only:
        print(f"（只算檢索：拒答率與該答有答率沒有量，{refusal_cases} 題拒答題只跑了檢索）")
    elif refusal_cases:
        print(f"正確拒答率：{correct_refusals}/{refusal_cases} = {correct_refusals / refusal_cases:.1%}")
    print(f"目前門檻 = {tenant.relevance_threshold}（品牌 {tenant.slug}）")

    if answerable_cases and not retrieval_only:
        answered = answerable_cases - len(false_refusals)
        print(f"該答有答率：{answered}/{answerable_cases} = {answered / answerable_cases:.1%}"
              f"（轉真人 {len(false_refusals)} 題）")

    if false_answers:
        print(f"\n[嚴重] 該拒答卻硬答了 {len(false_answers)} 題：")
        for q, s, a in false_answers:
            print(f"  - {q}（分數 {s:.3f}）→ {a}")
        print("  → 建議調高 min_relevance_score")

    if false_refusals:
        print(f"\n[成本] 該答卻轉真人了 {len(false_refusals)} 題：")
        for q, s, reason in false_refusals:
            print(f"  - {q}（分數 {s:.3f}，原因 {reason}）")
        print("  → 門檻可能訂太高，或該題內容寫得不夠明確")

    if missed:
        print(f"\n[待改善] 該答卻沒檢索到 {len(missed)} 題：")
        for q, s in missed:
            print(f"  - {q}（最高分 {s:.3f}）")
        print("  → 知識庫可能缺這些內容，或需調低門檻／改善切塊")


if __name__ == "__main__":
    asyncio.run(main())
