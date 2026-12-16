"""Analyze slow customer phrases and propose/apply safe local aliases.

Default mode is dry-run.  Use `--apply` only after reviewing output quality.
The active mutation is deliberately limited to:

    short customer phrase -> existing allowlisted local intent

Free-form new answers are written to pending review only.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import pathlib
import sys
import time
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.adaptive_phrases import (  # noqa: E402
    ACTIVE_ALIASES_PATH,
    ALLOWLIST,
    PENDING_SUGGESTIONS_PATH,
    append_pending_suggestions,
    merge_active_aliases,
    redact_customer_text,
    rejected_pending_answers,
    split_provider_candidates,
    validate_alias,
)
from app.config import settings  # noqa: E402
from scripts.script_db_guard import guard_script_database


SYSTEM_PROMPT = """你是台灣繁體中文客服系統的慢題優化器。
任務：把慢回覆的顧客問句，轉成既有本地意圖的同義詞候選。

硬性規則：
1. 只能輸出 JSON object。
2. aliases 只能使用提供的 allowlist target_type/target_kind。
3. 不可輸出簡體中文。
4. 不要把電話、Email、訂單號、個資當成 alias。
5. 不確定就不要放 aliases，改放 pending_answers。
6. pending_answers 只是審核候選，不會自動上線。
7. pending_answers 必須像「尋易」真人客服口吻：繁體中文、台灣口語、溫暖、具體、有品牌脈絡。
8. pending_answers 不可寫成泛用公司介紹，例如「本公司主要提供智慧健康相關產品與服務」。
9. 建議回答通常不超過 300 字；每次最多一個表情符號；多用「您」，不要冷冰冰。

輸出格式：
{
  "aliases": [
    {"phrase": "顧客短句", "target_type": "menu|smalltalk", "target_kind": "allowlisted_kind", "reason": "為何可映射"}
  ],
  "pending_answers": [
    {"phrase": "顧客短句", "suggested_answer": "建議回答", "reason": "為何需要人工審核"}
  ]
}
"""


SLOW_PHRASE_SQL = """
WITH slow_answers AS (
    SELECT a.id,a.conversation_id,a.content AS answer,a.model_used,a.latency_ms,a.created_at,
           c.tenant_id,t.slug
      FROM messages a
      JOIN conversations c ON c.id=a.conversation_id
      JOIN tenants t ON t.id=c.tenant_id
     WHERE a.role='assistant'
       AND a.latency_ms IS NOT NULL
       AND a.latency_ms >= $2
       AND t.slug = $1
       AND a.created_at >= NOW() - ($4::int * INTERVAL '1 hour')
     ORDER BY a.created_at DESC
     LIMIT $3
)
SELECT s.slug,s.model_used,s.latency_ms,s.created_at,
       u.content AS question
  FROM slow_answers s
  JOIN LATERAL (
      SELECT content FROM messages u
       WHERE u.conversation_id=s.conversation_id AND u.role='user'
         AND u.created_at <= s.created_at
       ORDER BY u.created_at DESC,u.id DESC LIMIT 1
  ) u ON TRUE
 ORDER BY s.created_at DESC
"""


def build_provider_payload(rows: list[dict[str, Any]]) -> dict[str, Any]:
    examples = []
    for row in rows:
        question = redact_customer_text(str(row.get("question", ""))).strip()
        if not question:
            continue
        examples.append({
            "question": question[:120],
            "latency_ms": int(row.get("latency_ms") or 0),
            "model_used": str(row.get("model_used") or ""),
        })
    return {
        "allowlist": {key: sorted(value) for key, value in ALLOWLIST.items()},
        "slow_examples": examples,
    }


async def collect_slow_phrases(pool, tenant_slug: str, threshold_ms: int,
                               limit: int, hours: int) -> list[dict[str, Any]]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(SLOW_PHRASE_SQL, tenant_slug, threshold_ms, limit, hours)
    return [dict(row) for row in rows]


async def ask_provider(payload: dict[str, Any], *, model: str) -> dict[str, Any]:
    from openai import AsyncOpenAI

    client = AsyncOpenAI(
        api_key=settings.llm_api_key or "unset",
        base_url=settings.llm_base_url,
        max_retries=0,
        timeout=20.0,
    )
    response = await client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
        ],
        temperature=0.1,
        max_tokens=1600,
        response_format={"type": "json_object"},
    )
    raw = response.choices[0].message.content or "{}"
    return json.loads(raw)


def summarize_candidates(provider_payload: dict[str, Any], provider_result: dict[str, Any],
                         *, apply: bool) -> dict[str, Any]:
    aliases, pending = split_provider_candidates(provider_result)
    pending_rejected = rejected_pending_answers(provider_result)
    accepted_preview = []
    rejected_preview = []
    for candidate in aliases:
        ok, reason, alias = validate_alias(candidate)
        if ok and alias is not None:
            accepted_preview.append({
                "phrase": alias.phrase,
                "target_type": alias.target_type,
                "target_kind": alias.target_kind,
                "reason": alias.reason,
            })
        else:
            rejected_preview.append({
                "phrase": str(candidate.get("phrase", ""))[:80],
                "reason": reason,
            })

    write_result = {"accepted": 0, "rejected": rejected_preview}
    if apply:
        write_result = merge_active_aliases(aliases)
        if pending:
            append_pending_suggestions([{
                "created_at": int(time.time()),
                "source": "deepseek-slow-phrase",
                **item,
            } for item in pending])

    return {
        "apply": apply,
        "slow_examples": len(provider_payload.get("slow_examples", [])),
        "accepted_preview": accepted_preview,
        "pending_answers": pending,
        "pending_rejected": pending_rejected,
        "write_result": write_result,
        "active_aliases_path": str(ACTIVE_ALIASES_PATH),
        "pending_suggestions_path": str(PENDING_SUGGESTIONS_PATH),
    }


def load_mock_provider(path: str) -> dict[str, Any]:
    return json.loads(pathlib.Path(path).read_text(encoding="utf-8"))


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tenant", default="uttec")
    parser.add_argument("--threshold-ms", type=int, default=3000)
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--hours", type=int, default=72)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--model", default=settings.model_flash)
    parser.add_argument("--mock-provider-json", default="")
    parser.add_argument("--output-json", default="")
    args = parser.parse_args()

    if args.limit < 1 or args.limit > 100:
        raise SystemExit("--limit must be 1..100")
    if args.threshold_ms < 500:
        raise SystemExit("--threshold-ms must be >= 500")

    if args.mock_provider_json:
        rows = []
        payload = {"allowlist": {key: sorted(value) for key, value in ALLOWLIST.items()}, "slow_examples": []}
        result = load_mock_provider(args.mock_provider_json)
    else:
        import asyncpg

        guard_script_database(settings.database_url, script=__file__, writes=False)
        pool = await asyncpg.create_pool(settings.database_url, min_size=1, max_size=2)
        try:
            rows = await collect_slow_phrases(pool, args.tenant, args.threshold_ms, args.limit, args.hours)
        finally:
            await pool.close()
        payload = build_provider_payload(rows)
        if not payload["slow_examples"]:
            summary = {
                "apply": args.apply,
                "slow_examples": 0,
                "accepted_preview": [],
                "pending_answers": [],
                "pending_rejected": [],
                "write_result": {"accepted": 0, "rejected": []},
                "active_aliases_path": str(ACTIVE_ALIASES_PATH),
                "pending_suggestions_path": str(PENDING_SUGGESTIONS_PATH),
            }
            text = json.dumps(summary, ensure_ascii=False, indent=2)
            print(text)
            if args.output_json:
                pathlib.Path(args.output_json).write_text(text, encoding="utf-8")
            return 0
        result = await ask_provider(payload, model=args.model)

    summary = summarize_candidates(payload, result, apply=args.apply)
    text = json.dumps(summary, ensure_ascii=False, indent=2)
    print(text)
    if args.output_json:
        pathlib.Path(args.output_json).parent.mkdir(parents=True, exist_ok=True)
        pathlib.Path(args.output_json).write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
