"""預生成問答庫：把常見問題跑一遍真實對話核心，把成功的答案寫進語意快取。

用法：
    python scripts/warm_cache.py fit-notes
    python scripts/warm_cache.py fit-notes data/my-questions.txt
    python scripts/warm_cache.py fit-notes --from-history
    python scripts/warm_cache.py fit-notes --from-history --limit 30
    python scripts/warm_cache.py fit-notes --dry-run

題目來源有兩種：
    清單檔   預設讀 data/faq-questions-<品牌代稱>.txt（一行一題，# 為註解）。
    歷史     `--from-history` 改用 answer_cache 裡實際被問過、被命中過的問題，
             照命中次數排序。沒有清單檔的品牌用這個——命中次數是真實流量投票的
             結果，比手寫清單更接近顧客會問的話。預設清單檔不存在時會自動改走歷史。

為什麼要跑「真實的 ChatCore.handle()」而不是直接寫答案：
    直接寫答案等於繞過六道防幻覺閘門，快取就變成一個沒人審過的答案庫。
    走真實流程的意思是：**進得了快取的，都是已經通過全部閘門的答案**。
    閘門攔下來的（轉真人、引用造假、未接地、信心不足）一律略過不收，
    這是 app/cache.py 紅線一的實作面。

    實際的暖機迴圈住在 `app.cache.warm_questions()`，這裡只負責「挑品牌、
    備妥檢索器、印進度」。共用同一份實作是刻意的：手動暖機與 `bump_version()`
    之後的自動暖機如果各寫一份，總有一邊會漏掉收錄判準或版本核對。

    另外要知道：知識庫更新後**不必手動跑這支**，`cache.bump_version()` 已經會
    自動排一次背景暖機（見 app/cache.py 開頭「暖機」段）。這支留給
    「想指定題目」「想立刻暖不想等」「自動暖機被關掉」這幾種情況。

--dry-run 只列題目，不呼叫 LLM、不寫資料庫，也不需要 embedding / reranker 服務。
用來確認清單檔讀得對、題數對，再決定要不要花錢跑真的。
"""
from __future__ import annotations

import asyncio
import pathlib
import sys

import asyncpg

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from app import cache                       # noqa: E402
from app.chat_core import ChatCore          # noqa: E402
from app.config import settings             # noqa: E402
from scripts.script_db_guard import guard_script_database
from app.retrieval import HybridRetriever   # noqa: E402
from app.tenants import TenantRegistry      # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[1]

# 手動暖機的預設題數上限。與自動暖機共用同一個環境變數，
# 免得兩邊的「一次最多花多少錢」各有一套說法。
DEFAULT_LIMIT = cache.warm_limit()


def load_questions(path: pathlib.Path) -> list[str]:
    """一行一題，# 開頭是註解，空行略過。重複的題目只留第一次出現。"""
    if not path.exists():
        raise SystemExit(
            f"找不到問題清單：{path}\n"
            f"請建立該檔案（一行一題），或用第二個參數指定其他檔案，\n"
            f"或加上 --from-history 改用快取裡的歷史問題。"
        )
    seen: set[str] = set()
    questions: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        q = line.strip()
        if not q or q.startswith("#"):
            continue
        if q in seen:
            continue
        seen.add(q)
        questions.append(q)
    return questions


def _printer(total: int):
    """做一個 report 回呼，把 warm_questions 的逐題結果印成進度。"""
    seen = {"n": 0}
    icons = {"hit": "✅ 命中", "created": "🆕 新建", "skipped": "⏭️  略過",
             "failed": "❌ 失敗", "aborted": "🛑 中止"}

    def report(kind: str, question: str, detail: str = "") -> None:
        seen["n"] += 1
        label = icons.get(kind, kind)
        suffix = f"（{detail}）" if detail else ""
        print(f"[{seen['n']:>3}/{total}] {question}\n      {label}{suffix}")
    return report


async def warm(tenant_slug: str, questions: list[str] | None,
               limit: int, from_history: bool) -> None:
    guard_script_database(settings.database_url, script=__file__, writes=True)
    pool = await asyncpg.create_pool(settings.database_url, min_size=1, max_size=4)
    try:
        registry = TenantRegistry(pool)
        await registry.load()
        tenant = registry.by_slug(tenant_slug)
        if tenant is None:
            raise SystemExit(
                f"找不到品牌「{tenant_slug}」。已註冊的品牌："
                + "、".join(t.slug for t in registry.all())
            )

        if from_history or questions is None:
            questions = await cache.top_questions(pool, tenant.id, limit)
            source = f"快取歷史（最常命中的 {len(questions)} 題）"
            if not questions:
                raise SystemExit(
                    f"品牌「{tenant_slug}」的 answer_cache 是空的，沒有歷史問題可暖。\n"
                    f"請改用清單檔：python scripts/warm_cache.py {tenant_slug} <清單路徑>"
                )
        else:
            source = "清單檔"
            if len(questions) > limit:
                # 上限是花錢的煞車，不是清單讀錯。講清楚被截掉幾題，
                # 免得有人以為剩下的題目自己會被暖到。
                print(f"清單有 {len(questions)} 題，本次只跑前 {limit} 題"
                      f"（要全跑請加 --limit {len(questions)}）")
                questions = questions[:limit]

        info = await cache.stats(pool, tenant.id)
        print(f"品牌：{tenant.slug}（{tenant.name}）")
        print(f"知識庫版本：{info['kb_version']}　既有快取：{info['total']} 筆"
              f"（有效 {info['valid']} 筆）")
        print(f"相關度門檻：{tenant.relevance_threshold}　"
              f"題目：{len(questions)} 題（來源：{source}）\n")

        retriever = HybridRetriever(pool)
        await retriever.build_bm25_index()
        # 給 usage_pool 但不給 pool，兩個理由：
        #   1. 一定要給 usage_pool。ChatCore 的 LLM 路徑會寫用量台帳，
        #      沒有可用的 pool 就必定 USAGE_LEDGER_BEGIN_FAILED——
        #      2026-09-02 實測，舊版這裡寫 ChatCore(retriever)，
        #      於是每一題只要走到 LLM 就失敗，這支腳本其實早就暖不了東西。
        #   2. 不給 pool，ChatCore 就完全不碰快取，這一輪唯一的快取寫入者
        #      就是下面的 warm_questions，而它每一筆都帶 expect_version。
        #      少一個沒有版本核對的寫入路徑。
        core = ChatCore(retriever, usage_pool=pool)

        # 帶 expect_version：暖到一半有人改了知識庫就中止，
        # 而不是把用舊知識產生的答案蓋上新版本號。
        result = await cache.warm_questions(
            pool, core, tenant, questions,
            expect_version=info["kb_version"],
            report=_printer(len(questions)),
        )

        after = await cache.stats(pool, tenant.id)
        print("\n" + "=" * 64)
        print(f"命中 {result['hit']}　新建 {result['created']}　"
              f"略過（轉真人）{result['skipped']}　失敗 {result['failed']}")
        if result["aborted"]:
            print(f"⚠️  本輪提前中止：{result['aborted']}")
        print(f"快取現況：{after['total']} 筆（有效 {after['valid']} 筆，"
              f"版本 {after['kb_version']}）")
        if result["skipped"]:
            print("\n略過的題目就是知識庫的缺口——補內容比調門檻正確（見 docs/CORE.md 地雷二）。")
        print("=" * 64)
    finally:
        await pool.close()


async def _history_preview(tenant_slug: str, limit: int) -> list[str]:
    """dry-run 用：只讀出「會暖哪些題目」，不生成也不寫入。"""
    guard_script_database(settings.database_url, script=__file__, writes=False)
    pool = await asyncpg.create_pool(settings.database_url, min_size=1, max_size=2)
    try:
        registry = TenantRegistry(pool)
        await registry.load()
        tenant = registry.by_slug(tenant_slug)
        if tenant is None:
            raise SystemExit(f"找不到品牌「{tenant_slug}」")
        info = await cache.stats(pool, tenant.id)
        print(f"　　　　　 知識庫版本：{info['kb_version']}　"
              f"既有快取：{info['total']} 筆（有效 {info['valid']} 筆）")
        return await cache.top_questions(pool, tenant.id, limit)
    finally:
        await pool.close()


def _limit_from(flags: set[str]) -> int:
    for flag in flags:
        if flag.startswith("--limit="):
            try:
                return max(1, int(flag.split("=", 1)[1]))
            except ValueError:
                raise SystemExit(f"--limit 要接數字，收到 {flag!r}")
    return DEFAULT_LIMIT


def main() -> None:
    argv = sys.argv[1:]
    args = [a for a in argv if not a.startswith("--")]
    flags = {a for a in argv if a.startswith("--")}

    # 支援 `--limit 30` 這種分開寫的形式
    if "--limit" in flags and len(args) > 1 and args[-1].isdigit():
        flags.discard("--limit")
        flags.add(f"--limit={args.pop()}")

    if not args:
        print(__doc__)
        sys.exit(1)

    tenant_slug = args[0]
    limit = _limit_from(flags)
    from_history = "--from-history" in flags

    explicit_path = pathlib.Path(args[1]) if len(args) > 1 else None
    default_path = ROOT / "data" / f"faq-questions-{tenant_slug}.txt"

    questions: list[str] | None = None
    if not from_history:
        if explicit_path is not None:
            questions = load_questions(explicit_path)
        elif default_path.exists():
            questions = load_questions(default_path)
        else:
            # 沒有清單檔就改走歷史，而不是直接失敗——大部分品牌沒有人手寫清單，
            # 但每個跑過一陣子的品牌都有歷史問題。
            print(f"（找不到 {default_path}，改用快取歷史問題）")
            from_history = True

    if "--dry-run" in flags:
        print(f"【dry-run】品牌：{tenant_slug}")
        if from_history:
            # 題目在資料庫裡，所以這裡會連線——但只做 SELECT。
            # dry-run 的承諾是「不花錢、不改東西」，不是「不連線」。
            questions = asyncio.run(_history_preview(tenant_slug, limit))
            print("　　　　　 來源：快取歷史（唯讀查詢）")
        else:
            print(f"　　　　　 清單：{explicit_path or default_path}")
        total = len(questions or [])
        note = f"，本次只跑前 {limit} 題，要全跑請加 --limit {total}" if total > limit else ""
        print(f"　　　　　 題數：{total}（上限 {limit}{note}）\n")
        for i, q in enumerate((questions or [])[:limit], 1):
            print(f"  {i:>3}. {q}")
        print("\n未呼叫任何模型、未寫入資料庫。拿掉 --dry-run 才會真的跑。")
        return

    asyncio.run(warm(tenant_slug, questions, limit, from_history))


if __name__ == "__main__":
    main()
