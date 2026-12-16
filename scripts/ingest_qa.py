"""從 Q&A 試算表匯入知識庫（Excel / CSV）。

為什麼要跟 `ingest.py` 分開：
    `ingest.py` 是「把長文切塊」——文章沒有天然邊界，只能靠標題與字數硬切，
    切出來的段落有時語意不完整（Fit-Notes 就吃過這個虧：產品頁切完只剩品牌文案）。

    Q&A 試算表完全不同：**每一列本來就是一個完整的問答單元**，不需要切、也不該切。
    一列一段，檢索命中率會遠高於切塊出來的長文。

    更重要的是「問題」本身要一起存進段落——客戶的問法通常更接近原始問句，
    而不是接近答案的內容。只存答案會讓檢索找不到。

用法：
    python scripts/ingest_qa.py <檔案> <品牌代稱> [工作表名稱]
    python scripts/ingest_qa.py data/uttec.xlsx uttec "虛擬Q&A_264則"

欄位自動辨識：找標題列裡含「問題/question/Q」與「回答/答案/answer/A」的欄。
"""
from __future__ import annotations

import asyncio
import pathlib
import sys

import asyncpg

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from app.config import settings                       # noqa: E402
from scripts.script_db_guard import guard_script_database
from app.retrieval import embed, _to_pgvector         # noqa: E402
from scripts.ingest import resolve_tenant             # noqa: E402

_Q_HINTS = ("使用者問題", "問題", "question", "客戶問題")
_A_HINTS = ("標準回答", "回答", "答案", "answer", "標準答案")
_CAT_HINTS = ("類別", "分類", "category", "章節")


def _pick(headers: list[str], hints: tuple[str, ...]) -> int | None:
    """挑出最符合的欄位索引。完全相等優先於包含，避免「問題類型」搶走「使用者問題」。"""
    lowered = [(h or "").strip() for h in headers]
    for hint in hints:
        for i, h in enumerate(lowered):
            if h == hint:
                return i
    for hint in hints:
        for i, h in enumerate(lowered):
            if hint in h:
                return i
    return None


def read_rows(path: pathlib.Path, sheet: str | None) -> list[tuple[str, str, str]]:
    """回傳 [(類別, 問題, 回答), ...]"""
    if path.suffix.lower() in (".xlsx", ".xlsm"):
        import openpyxl
        wb = openpyxl.load_workbook(path, data_only=True)
        ws = wb[sheet] if sheet else wb[wb.sheetnames[0]]
        rows = [[("" if c is None else str(c).strip()) for c in r]
                for r in ws.iter_rows(values_only=True)]
    else:
        import csv
        with path.open(encoding="utf-8-sig", newline="") as f:
            rows = [[c.strip() for c in r] for r in csv.reader(f)]

    if not rows:
        return []
    headers = rows[0]
    qi = _pick(headers, _Q_HINTS)
    ai = _pick(headers, _A_HINTS)
    ci = _pick(headers, _CAT_HINTS)
    if qi is None or ai is None:
        raise SystemExit(
            f"找不到問題／回答欄位。標題列是：{headers}\n"
            f"需要有含「問題」與「回答」字樣的欄。"
        )
    print(f"  問題欄＝「{headers[qi]}」｜回答欄＝「{headers[ai]}」"
          f"｜類別欄＝「{headers[ci] if ci is not None else '（無）'}」")

    out = []
    for r in rows[1:]:
        if len(r) <= max(qi, ai):
            continue
        q, a = r[qi], r[ai]
        cat = r[ci] if ci is not None and len(r) > ci else ""
        if q and a:
            out.append((cat, q, a))
    return out


async def main() -> None:
    if len(sys.argv) < 3:
        print("用法：python scripts/ingest_qa.py <檔案> <品牌代稱> [工作表名稱]")
        sys.exit(1)
    path = pathlib.Path(sys.argv[1])
    slug = sys.argv[2]
    sheet = sys.argv[3] if len(sys.argv) > 3 else None
    if not path.exists():
        raise SystemExit(f"找不到檔案：{path}")

    pairs = read_rows(path, sheet)
    if not pairs:
        raise SystemExit("試算表裡沒有可匯入的問答。")
    print(f"  讀到 {len(pairs)} 組問答")

    guard_script_database(settings.database_url, script=__file__, writes=True)
    pool = await asyncpg.create_pool(settings.database_url)
    try:
        async with pool.acquire() as conn:
            tenant_id = await resolve_tenant(conn, slug)
            print(f"  匯入至品牌：{slug}")

            # 410 筆必須全成或全敗；embedding 中途失敗時不可留下半套知識庫。
            async with conn.transaction():
                deleted = await conn.fetchval(
                    "DELETE FROM kb_documents WHERE tenant_id=$1 AND source_url=$2 RETURNING 1",
                    tenant_id, f"qa://{path.name}",
                )
                if deleted:
                    print("  已清除本檔案的舊資料（交易尚未提交）")

                doc_id = await conn.fetchval(
                    """
                    INSERT INTO kb_documents (tenant_id, title, source_url, category)
                    VALUES ($1, $2, $3, 'qa') RETURNING id
                    """,
                    tenant_id, path.stem, f"qa://{path.name}",
                )

                done = 0
                for i, (cat, q, a) in enumerate(pairs):
                    content = f"{cat}\n問：{q}\n答：{a}" if cat else f"問：{q}\n答：{a}"
                    vec = await embed(content)
                    await conn.execute(
                        """
                        INSERT INTO kb_chunks
                            (tenant_id, document_id, chunk_index, content, embedding, token_count)
                        VALUES ($1, $2, $3, $4, $5::vector, $6)
                        """,
                        tenant_id, doc_id, i, content, _to_pgvector(vec), len(content),
                    )
                    done += 1
                    if done % 50 == 0:
                        print(f"    …已匯入 {done}/{len(pairs)}")
    finally:
        await pool.close()

    print(f"\n完成，共匯入 {done} 組問答。")
    print('記得重建索引：curl -X POST -H "X-Admin-Token: <密碼>" '
          'http://127.0.0.1:8000/admin/reindex')


if __name__ == "__main__":
    asyncio.run(main())
