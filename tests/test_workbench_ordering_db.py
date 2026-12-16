"""工作台排序：把程式裡那段 ORDER BY 抽出來，交給真正的 PostgreSQL 排一次。

為什麼不能用字串比對：2026-09-01 獨立審查給了一個變異——
把主鍵換回 `h.created_at DESC`，再把新加的 CASE 降成永遠不生效的平手鍵：

    ORDER BY h.resolved_at NULLS FIRST,
             h.created_at DESC,                                  ← 主鍵
             CASE WHEN h.resolved_at IS NULL THEN h.created_at END ASC

這段 SQL 的每一個字都還在，`assertIn` 全數通過，但等最久的顧客又沉回最後一張。
我自己重跑證實了：11 passed，完全沒抓到。

所以這裡改成：從 `app/admin.py` 抓出實際的 ORDER BY 文字，套在一組刻意打散的
已知資料上，讓資料庫真的排一次，再檢查順序。誰改寫了語意，這裡就會紅。

需要能連上 DATABASE_URL。連不上時**預設是失敗不是 skip**——
2026-09-02 審查證實：原本連不上就 skip，於是把 .env 搬走再把排序改壞，
退出碼還是 0，這組保護在 CI 和新 clone 上等於不存在。
處置細節與逃生門寫在 tests/db_guard.py。
"""
from __future__ import annotations

import asyncio
import pathlib
import re
import sys
import unittest
from datetime import datetime, timedelta, timezone

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # 直接執行本檔時也找得到 db_guard

import db_guard

ADMIN = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")

WHAT = "工作台的等候排序（等最久的顧客要排第一），"


def extract_order_by() -> str:
    """抓工作台那段查詢的 ORDER BY。錨點後找 LIMIT $2 確認沒抓到別的查詢。

    原本是從錨點切固定 1600 字元。2026-09-04 替工單卡加了 members 的 LEFT JOIN
    與說明註解之後，LIMIT $2 就被推出視窗外，四條測試同時紅在
    「錨點抓錯段落了」——查詢明明沒動，排序也沒動。
    改成切到第一個 LIMIT $2 為止：錨點檢查一樣嚴（找不到就是抓錯段），
    但不會因為同一段查詢變長就誤判。
    """
    # 2026-09-09：LIMIT 的佔位符編號不再是固定的 $2。工作台加了搜尋條件之後，
    # 參數位置會隨條件浮動（沒條件時是 $2，有關鍵字時是 $3），所以查詢裡寫的是
    # `LIMIT ${limit_at}`。錨點跟著換成那個字面——找不到就是抓錯段落，照樣硬失敗。
    anchor = "LIMIT ${limit_at}"
    start = ADMIN.index("h.assigned_session_id, h.assigned_agent_name")
    end = ADMIN.find(anchor, start)
    assert end != -1, "錨點抓錯段落了"
    # 取**最後一個** ORDER BY，不是第一個：查詢裡還有一段抓顧客圖片的子查詢，
    # 它自己也有 `ORDER BY created_at DESC LIMIT 4`。從第一個 ORDER BY 開始切，
    # 抓到的會是那段子查詢加上一路到底的 JOIN 與 WHERE——組出來的 SQL 語法就是壞的。
    # （2026-09-09：子查詢是今天才加的，這條錨點在那之後就一直抓錯段落。）
    order_at = ADMIN.rfind("ORDER BY", start, end)
    assert order_at != -1, "找不到 ORDER BY"
    clause = re.match(r"(ORDER BY .*)", ADMIN[order_at:end].rstrip(), re.S)
    assert clause, "找不到 ORDER BY"
    # 把註解行拿掉——它們在 SQL 裡合法，但混進 VALUES 查詢會難讀。
    lines = [ln for ln in clause.group(1).splitlines()
             if not ln.strip().startswith("--")]
    return "\n".join(lines)


NOW = datetime.now(timezone.utc)
# 刻意打散：等最久的未結案排在輸入的中間，已結案的夾在前後，
# 這樣「照輸入順序輸出」或「照 id 輸出」都不會意外通過。
FIXTURE = [
    (1, NOW - timedelta(hours=10), None),                    # 未結案，等 10 小時
    (2, NOW - timedelta(hours=600), NOW),                    # 已結案，最近才結
    (3, NOW - timedelta(hours=500), None),                   # 未結案，等最久 ★
    (4, NOW - timedelta(hours=1), None),                     # 未結案，剛進來
    # 已結案的第二筆刻意讓 created_at 與 resolved_at **反向**：
    # 它比 id=2 晚進線（100h vs 600h），但比 id=2 早結案（3 天前 vs 現在）。
    # 2026-09-01 審查指出原本這筆是 (created 700h, resolved 1d)，
    # 兩個欄位跟 id=2 的排序方向一致，於是第三鍵寫 resolved_at 或 created_at
    # 產生的順序都是 [2,5]，測不出「用錯欄位」——而用錯欄位正是原始 bug 的形狀。
    (5, NOW - timedelta(hours=100), NOW - timedelta(days=3)),
    (6, NOW - timedelta(hours=100), None),                   # 未結案，等 100 小時
]


class OrderingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # 三個關卡都走同一個閘門：沒宣告就紅，宣告過才 skip 並留下紀錄。
        url = db_guard.require_database(self, WHAT)
        try:
            import asyncpg
        except ImportError as exc:
            db_guard.database_unavailable(
                self, f"裝不到 asyncpg：{exc}（pip install -r requirements.txt）", WHAT)
        try:
            self.conn = await asyncio.wait_for(asyncpg.connect(url), timeout=10)
        except Exception as exc:
            db_guard.database_unavailable(self, f"連不上資料庫：{exc}", WHAT)

    async def asyncTearDown(self):
        conn = getattr(self, "connect", None) or getattr(self, "conn", None)
        if conn:
            await conn.close()

    async def _ordered_ids(self):
        rows_sql = ",".join(
            f"({i}, ${n * 2 + 1}::timestamptz, ${n * 2 + 2}::timestamptz)"
            for n, (i, _, _) in enumerate(FIXTURE))
        params = [value for _, created, resolved in FIXTURE
                  for value in (created, resolved)]
        sql = (f"WITH h(id, created_at, resolved_at) AS (VALUES {rows_sql})\n"
               f"SELECT id FROM h\n{extract_order_by()}")
        return [r["id"] for r in await self.conn.fetch(sql, *params)]

    async def test_the_longest_waiting_unresolved_ticket_is_first(self):
        ids = await self._ordered_ids()
        self.assertEqual(
            ids[0], 3,
            f"第一張應該是等最久（500 小時）且還沒結案的那張，實際順序 {ids}")

    async def test_unresolved_tickets_come_before_resolved_ones(self):
        ids = await self._ordered_ids()
        unresolved = {i for i, _, resolved in FIXTURE if resolved is None}
        first_resolved = next(n for n, i in enumerate(ids) if i not in unresolved)
        last_unresolved = max(n for n, i in enumerate(ids) if i in unresolved)
        self.assertLess(last_unresolved, first_resolved,
                        f"未結案要全部排在已結案前面，實際順序 {ids}")

    async def test_unresolved_are_oldest_first(self):
        ids = await self._ordered_ids()
        unresolved = {i for i, _, resolved in FIXTURE if resolved is None}
        got = [i for i in ids if i in unresolved]
        self.assertEqual(got, [3, 6, 1, 4],
                         f"未結案應該由等最久排到最短，實際 {got}")

    async def test_resolved_are_newest_first(self):
        # 已結案是查紀錄不是待辦，最近處理的放前面才好找。
        ids = await self._ordered_ids()
        resolved = {i for i, _, r in FIXTURE if r is not None}
        got = [i for i in ids if i in resolved]
        self.assertEqual(got, [2, 5], f"已結案應該最新在前，實際 {got}")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
