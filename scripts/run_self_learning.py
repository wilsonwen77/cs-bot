"""Run the Phase 1 read-only self-learning analyzer.

Default use is JSON dry-run:

    python scripts/run_self_learning.py --input-json sample.json --output-json report.json

Database mode is read-only and only collects conversation telemetry.  Phase 1
does not write active aliases, knowledge content, customer records, DB schema,
or production runtime state.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import pathlib
import sys
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.config import settings  # noqa: E402
from scripts.script_db_guard import guard_script_database
from app.self_learning import (  # noqa: E402
    DRAFT_SYSTEM_PROMPT,
    LATEST_REPORT_PATH,
    LATEST_DRAFTS_PATH,
    ConversationTurn,
    analyze_turns,
    analyze_legacy_qa,
    build_provider_payload,
    build_draft_prompt_payload,
    candidate_report,
    load_legacy_qa_from_json,
    draft_suggestion_report,
    load_turns_from_json,
    parse_draft_suggestions,
)


READ_ONLY_SQL = """
WITH assistant_messages AS (
    SELECT a.id, a.conversation_id, a.content AS assistant_text,
           a.model_used, a.top_score, a.latency_ms, a.created_at,
           c.status AS conversation_status, t.slug AS tenant
      FROM messages a
      JOIN conversations c ON c.id = a.conversation_id
      JOIN tenants t ON t.id = c.tenant_id
     WHERE a.role = 'assistant'
       AND t.slug = $1
       AND a.created_at >= NOW() - ($3::int * INTERVAL '1 hour')
     ORDER BY a.created_at DESC
     LIMIT $2
)
SELECT s.*, u.content AS customer_text,
       p.content AS previous_customer_text
  FROM assistant_messages s
  JOIN LATERAL (
      SELECT content FROM messages u
       WHERE u.conversation_id = s.conversation_id
         AND u.role = 'user'
         AND u.created_at <= s.created_at
       ORDER BY u.created_at DESC, u.id DESC
       LIMIT 1
  ) u ON TRUE
  LEFT JOIN LATERAL (
      SELECT content FROM messages p
       WHERE p.conversation_id = s.conversation_id
         AND p.role = 'user'
         AND p.created_at < s.created_at
       ORDER BY p.created_at DESC, p.id DESC
       OFFSET 1 LIMIT 1
  ) p ON TRUE
 ORDER BY s.created_at DESC
"""


async def collect_from_database(tenant: str, limit: int, hours: int) -> list[ConversationTurn]:
    import asyncpg

    guard_script_database(settings.database_url, script=__file__, writes=False)
    pool = await asyncpg.create_pool(settings.database_url, min_size=1, max_size=2)
    try:
        async with pool.acquire() as conn:
            # 參數編號必須連號。這裡原本傳的是 (tenant, limit, 0, hours)，
            # 而 SQL 只用到 $1、$2、$4——$3 是某次拿掉 OFFSET 後留下的空號。
            # Postgres 推不出一個沒被引用的參數是什麼型別，於是每次呼叫都炸
            # IndeterminateDatatypeError，整支分析死在第一個查詢，
            # 智慧學習審核台也就永遠沒有資料可看（2026-09-04 巡查時才發現）。
            rows = await conn.fetch(READ_ONLY_SQL, tenant, limit, hours)
    finally:
        await pool.close()

    turns: list[ConversationTurn] = []
    for row in rows:
        data: dict[str, Any] = dict(row)
        turns.append(ConversationTurn(
            conversation_id=str(data.get("conversation_id", "")),
            tenant=str(data.get("tenant", tenant)),
            customer_text=str(data.get("customer_text") or ""),
            assistant_text=str(data.get("assistant_text") or ""),
            latency_ms=int(data["latency_ms"]) if data.get("latency_ms") is not None else None,
            model_used=str(data.get("model_used") or ""),
            top_score=float(data["top_score"]) if data.get("top_score") is not None else None,
            conversation_status=str(data.get("conversation_status") or "bot"),
            created_at=str(data.get("created_at") or ""),
            previous_customer_text=str(data.get("previous_customer_text") or ""),
        ))
    return turns


async def ask_provider_for_drafts(payload: dict[str, Any], *, model: str) -> dict[str, Any]:
    from openai import AsyncOpenAI

    client = AsyncOpenAI(
        api_key=settings.llm_api_key or "unset",
        base_url=settings.llm_base_url,
        max_retries=0,
        timeout=30.0,
    )
    response = await client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": DRAFT_SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps(payload["input"], ensure_ascii=False)},
        ],
        temperature=0.2,
        max_tokens=2400,
        response_format={"type": "json_object"},
    )
    raw = response.choices[0].message.content or "{}"
    return json.loads(raw)


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tenant", default="uttec")
    parser.add_argument("--input-json", default="")
    parser.add_argument("--input-qa-json", default="")
    parser.add_argument("--output-json", default="")
    parser.add_argument("--provider-payload-json", default="")
    parser.add_argument("--mock-draft-provider-json", default="")
    parser.add_argument("--draft-output-json", default="")
    parser.add_argument("--draft-with-provider", action="store_true")
    parser.add_argument("--engine-provider", default="deepseek",
                        help="recognition/draft engine label: deepseek, gemini, gpt, grok, or custom")
    parser.add_argument("--model", default=settings.model_flash)
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--hours", type=int, default=24)
    parser.add_argument("--slow-threshold-ms", type=int, default=8000)
    args = parser.parse_args()

    if args.limit < 1 or args.limit > 500:
        raise SystemExit("--limit must be 1..500")
    if args.slow_threshold_ms < 500:
        raise SystemExit("--slow-threshold-ms must be >= 500")

    if args.input_json and args.input_qa_json:
        raise SystemExit("--input-json and --input-qa-json cannot be used together")

    if args.input_qa_json:
        qa_items = load_legacy_qa_from_json(pathlib.Path(args.input_qa_json), default_tenant=args.tenant)
        candidates = analyze_legacy_qa(qa_items)
    elif args.input_json:
        turns = load_turns_from_json(pathlib.Path(args.input_json))
        candidates = analyze_turns(turns, slow_threshold_ms=args.slow_threshold_ms)
    else:
        turns = await collect_from_database(args.tenant, args.limit, args.hours)
        candidates = analyze_turns(turns, slow_threshold_ms=args.slow_threshold_ms)
    report = candidate_report(candidates)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    print(text)

    output_target = args.output_json or str(LATEST_REPORT_PATH)
    if output_target:
        output_path = pathlib.Path(output_target)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(text, encoding="utf-8")

    if args.provider_payload_json:
        payload = build_provider_payload(candidates, engine_provider=args.engine_provider)
        payload_path = pathlib.Path(args.provider_payload_json)
        payload_path.parent.mkdir(parents=True, exist_ok=True)
        payload_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    if args.mock_draft_provider_json or args.draft_with_provider:
        draft_payload = build_draft_prompt_payload(candidates, engine_provider=args.engine_provider)
        if args.mock_draft_provider_json:
            provider_result = json.loads(pathlib.Path(args.mock_draft_provider_json).read_text(encoding="utf-8"))
        else:
            provider_result = await ask_provider_for_drafts(draft_payload, model=args.model)
        suggestions = parse_draft_suggestions(provider_result, candidates)
        draft_report = draft_suggestion_report(suggestions)
        draft_text = json.dumps(draft_report, ensure_ascii=False, indent=2)
        draft_target = args.draft_output_json or str(LATEST_DRAFTS_PATH)
        draft_path = pathlib.Path(draft_target)
        draft_path.parent.mkdir(parents=True, exist_ok=True)
        draft_path.write_text(draft_text, encoding="utf-8")

    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
