"""A 工單超時提醒（handoff_sla）＋B 每月額度提醒（quota_reminder）的邏輯測試。

用 FakeStore，不碰真 DB／不對外寄信（send_fn 注入假的）。含負向對照：
- A：寄信關閉時只標記不寄（移除 email gate 會紅）。
- B：未達門檻不提醒、本月已提醒不重複（移除門檻或冪等會紅）；且 check_once 從不呼叫任何送出攔截＝不擋送。
"""
from __future__ import annotations

import datetime as dt
import pathlib
import sys
import unittest
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import handoff_sla, quota_reminder  # noqa: E402
from app.service_hours import TAIPEI  # noqa: E402
import uuid  # noqa: E402
from db_isolated_schema import IsolatedSchemaTestCase  # noqa: E402
from app.store import Store, SLA_REMINDER_MARK  # noqa: E402


class FakeSlaStore:
    def __init__(self, overdue, fail_mark=False):
        self._overdue = overdue
        self.events = []  # (handoff_id, kind, detail)
        self._fail_mark = fail_mark

    async def find_overdue_unreminded_handoffs(self, hours):
        return [dict(h) for h in self._overdue]

    async def mark_sla_reminded(self, handoff_id, detail):
        # 真 store 的 mark_sla_reminded 失敗會丟例外（冪等前提）；用旗標模擬 DB 寫入失敗。
        if self._fail_mark:
            raise RuntimeError("模擬 DB 寫入失敗")
        self.events.append((handoff_id, "note", detail))


def _overdue(handoff_id=1, age=80.0, tenant_email=None, question="怎麼退貨"):
    return {"handoff_id": handoff_id, "conversation_id": handoff_id * 10, "tenant_id": 1,
            "preferred_lang": "zh-TW", "age_hours": age, "tenant_email": tenant_email, "question": question}


class SlaReminderTests(unittest.IsolatedAsyncioTestCase):
    async def test_allow_marks_and_emails_when_enabled(self):
        store = FakeSlaStore([_overdue(1, tenant_email="cs@brand.test")])
        sent = []
        n = await handoff_sla.sweep_once(store, hours=72, email_enabled=True,
                                         send_fn=lambda to, h: sent.append((to, h["handoff_id"])))
        self.assertEqual(n, 1)
        self.assertEqual(len(store.events), 1)
        hid, kind, detail = store.events[0]
        self.assertEqual((hid, kind), (1, "note"), "用合法的 note kind、會顯示在工作台")
        self.assertTrue(detail.startswith(SLA_REMINDER_MARK), "detail 帶冪等標記前綴")
        self.assertEqual(sent, [("cs@brand.test", 1)], "開啟寄信＝寄給品牌 notify_email")

    async def test_deny_no_email_when_disabled_but_still_marks(self):
        """⚠️ 負向對照：寄信關閉時只標記、不寄。移除 email gate 這裡會紅。"""
        store = FakeSlaStore([_overdue(2)])
        sent = []
        n = await handoff_sla.sweep_once(store, hours=72, email_enabled=False,
                                         send_fn=lambda to, h: sent.append(to))
        self.assertEqual(n, 1)
        self.assertEqual([e[1] for e in store.events], ["note"], "仍要標記（工作台可見）")
        self.assertEqual(sent, [], "寄信關閉＝一封都不寄")

    async def test_dependency_nothing_overdue_does_nothing(self):
        store = FakeSlaStore([])  # 查詢已排除已提醒/未超時者
        n = await handoff_sla.sweep_once(store, hours=72, email_enabled=True, send_fn=lambda *a: None)
        self.assertEqual(n, 0)
        self.assertEqual(store.events, [])

    async def test_deny_mark_failure_skips_email_and_count(self):
        """⚠️ 負向對照（Minor 1）：標記落庫失敗時本輪跳過——不寄信、不計數。
        下一輪該張仍會被 find_overdue 撈到（沒標記成功）＝自然重試，不會因「標記沒寫卻寄了」而重寄。
        移除 mark 的 try/except+continue（改回吞例外 add_handoff_event）這裡會紅。"""
        store = FakeSlaStore([_overdue(9, tenant_email="cs@brand.test")], fail_mark=True)
        sent = []
        n = await handoff_sla.sweep_once(store, hours=72, email_enabled=True,
                                         send_fn=lambda to, h: sent.append(to))
        self.assertEqual(n, 0, "標記失敗不計數")
        self.assertEqual(sent, [], "標記沒落庫就不寄信（杜絕重寄）")
        self.assertEqual(store.events, [], "沒有成功標記")

    async def test_mark_ok_but_send_fails_still_counts_and_marks(self):
        """⚠️ 負向對照（Minor 1 核心情境）：標記落庫成功、但寄信丟例外——仍計數、已標記、
        掃描不被弄掛；下輪靠 find_overdue 的 NOT EXISTS 排除＝不重寄。寄信失敗若未被吞會紅。"""
        store = FakeSlaStore([_overdue(7, tenant_email="cs@brand.test")])

        def boom(to, h):
            raise RuntimeError("SMTP 掛了")

        n = await handoff_sla.sweep_once(store, hours=72, email_enabled=True, send_fn=boom)
        self.assertEqual(n, 1, "寄信失敗不影響計數（標記已落庫）")
        self.assertEqual(len(store.events), 1, "標記已落庫＝下輪 NOT EXISTS 排除、不重寄")


class FakeQuotaStore:
    def __init__(self, counts, reminded=None):
        self.counts = counts
        self.reminded = dict(reminded or {})
        self.marked = []

    async def count_monthly_pushes(self, tid):
        return self.counts.get(tid, 0)

    async def get_quota_reminded_month(self, tid):
        return self.reminded.get(tid)

    async def mark_quota_reminded(self, tid, month):
        self.marked.append((tid, month))
        self.reminded[tid] = month


def _tenant(tid=1, name="品牌A", email=None):
    return SimpleNamespace(id=tid, name=name, slug=f"t{tid}", settings={"notify_email": email} if email else {})


NOW = dt.datetime(2026, 10, 2, 12, 0, tzinfo=TAIPEI)  # month=2026-10


class QuotaReminderTests(unittest.IsolatedAsyncioTestCase):
    async def test_allow_reminds_once_over_threshold(self):
        store = FakeQuotaStore({1: 180})  # 180/200 ≥ 80%(160)
        sent = []
        n = await quota_reminder.check_once(store, [_tenant(1, email="cs@brand.test")], now=NOW,
                                            quota=200, percent=80, email_enabled=True,
                                            send_fn=lambda to, name, used, q: sent.append((to, used, q)))
        self.assertEqual(n, 1)
        self.assertEqual(store.marked, [(1, "2026-10")], "標記本月已提醒")
        self.assertEqual(sent, [("cs@brand.test", 180, 200)])

    async def test_deny_under_threshold_no_remind(self):
        """⚠️ 負向對照：未達門檻不提醒。移除門檻判斷這裡會紅。"""
        store = FakeQuotaStore({1: 100})  # 100 < 160
        sent = []
        n = await quota_reminder.check_once(store, [_tenant(1)], now=NOW, quota=200, percent=80,
                                            email_enabled=True, send_fn=lambda *a: sent.append(a))
        self.assertEqual(n, 0)
        self.assertEqual(store.marked, [])
        self.assertEqual(sent, [])

    async def test_deny_already_reminded_this_month(self):
        """⚠️ 負向對照：本月已提醒不重複。移除冪等這裡會紅。"""
        store = FakeQuotaStore({1: 190}, reminded={1: "2026-10"})
        n = await quota_reminder.check_once(store, [_tenant(1)], now=NOW, quota=200, percent=80,
                                            email_enabled=True, send_fn=lambda *a: None)
        self.assertEqual(n, 0)
        self.assertEqual(store.marked, [], "同月不再標記")

    async def test_reminds_next_month_again(self):
        store = FakeQuotaStore({1: 190}, reminded={1: "2026-09"})  # 上月提醒過、本月(10)該再提醒
        n = await quota_reminder.check_once(store, [_tenant(1)], now=NOW, quota=200, percent=80,
                                            email_enabled=False, send_fn=lambda *a: None)
        self.assertEqual(n, 1)
        self.assertEqual(store.marked, [(1, "2026-10")])

    async def test_does_not_block_send_email_off_only_marks(self):
        """不擋送：check_once 只標記/提醒，寄信關時連寄都不寄、更不碰任何送出路徑。"""
        store = FakeQuotaStore({1: 200})
        sent = []
        n = await quota_reminder.check_once(store, [_tenant(1, email="x@y.test")], now=NOW,
                                            quota=200, percent=80, email_enabled=False,
                                            send_fn=lambda *a: sent.append(a))
        self.assertEqual(n, 1)
        self.assertEqual(sent, [], "寄信關＝不寄")
        self.assertEqual(store.marked, [(1, "2026-10")])


class ReminderSqlDbTests(IsolatedSchemaTestCase):
    """真 DB 驗三段 SQL：A 的 find_overdue（NOT EXISTS＋join）、B 的 count_monthly_pushes、
    quota 月標記（jsonb_set roundtrip）。FakeStore 測不到 SQL 合不合法。"""

    WHAT = "find_overdue_unreminded_handoffs / count_monthly_pushes / quota 月標記 的 SQL"
    PREFIX = "csrem"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.store = Store(self.pool)
        st = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as c:
            sid = await c.fetchval("INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                                   f"csrem-{st}", "svc")
            self.tid = await c.fetchval(
                "INSERT INTO tenants(slug,name,service_id,settings) VALUES($1,$2,$3,$4::jsonb) RETURNING id",
                f"csrem-{st}", "品牌A", sid, '{"notify_email":"cs@brand.test"}')

    async def _handoff(self, age_hours: int) -> int:
        async with self.pool.acquire() as c:
            conv = await c.fetchval(
                "INSERT INTO conversations(tenant_id,channel,external_user_id,status)"
                " VALUES($1,'line',$2,'handoff') RETURNING id", self.tid, f"u-{uuid.uuid4().hex[:8]}")
            await c.execute("INSERT INTO messages(conversation_id,role,content) VALUES($1,'user',$2)",
                            conv, "怎麼退貨")
            return await c.fetchval(
                "INSERT INTO handoffs(conversation_id,reason,transcript,lang,created_at)"
                " VALUES($1,'user_request','t','zh-TW', NOW()-make_interval(hours=>$2)) RETURNING id",
                conv, age_hours)

    async def test_find_overdue_excludes_fresh_and_reminded(self):
        old = await self._handoff(80)
        fresh = await self._handoff(1)
        rows = await self.store.find_overdue_unreminded_handoffs(72)
        ids = {r["handoff_id"] for r in rows}
        self.assertIn(old, ids)
        self.assertNotIn(fresh, ids, "未超時不撈")
        got = next(r for r in rows if r["handoff_id"] == old)
        self.assertEqual(got["tenant_email"], "cs@brand.test")
        self.assertGreaterEqual(got["age_hours"], 72)
        self.assertEqual(got["question"], "怎麼退貨")
        # 標記 sla_reminded 後不再撈＝per-ticket 冪等。
        # 直接以核心欄位 INSERT（不走 add_handoff_event 的 actor_user_id/sql041，隔離 schema 無該欄）；
        # add_handoff_event 本身由 FakeStore 測＋正式站覆蓋。
        async with self.pool.acquire() as c:
            await c.execute("INSERT INTO handoff_events(handoff_id,actor,kind,detail) VALUES($1,'system','note',$2)",
                            old, SLA_REMINDER_MARK + "：超時")
        ids2 = {r["handoff_id"] for r in await self.store.find_overdue_unreminded_handoffs(72)}
        self.assertNotIn(old, ids2, "標記後不再撈（NOT EXISTS 生效）")

    async def test_count_monthly_and_quota_marker_sql(self):
        # count SQL 合法、無 push 時回 0
        self.assertEqual(await self.store.count_monthly_pushes(self.tid), 0)
        # jsonb_set 月標記 roundtrip
        self.assertIsNone(await self.store.get_quota_reminded_month(self.tid))
        await self.store.mark_quota_reminded(self.tid, "2026-10")
        self.assertEqual(await self.store.get_quota_reminded_month(self.tid), "2026-10")

    async def _member(self) -> int:
        async with self.pool.acquire() as c:
            return await c.fetchval(
                "INSERT INTO members(tenant_id,channel,external_user_id) VALUES($1,'line',$2) RETURNING id",
                self.tid, f"m-{uuid.uuid4().hex[:8]}")

    async def _push(self, member_id: int, *, tenant_id: int | None = None,
                    event_type: str = "push", months_ago: int = 0) -> None:
        async with self.pool.acquire() as c:
            await c.execute(
                "INSERT INTO member_events(member_id,tenant_id,channel,event_type,occurred_at)"
                " VALUES($1,$2,'line',$3, (NOW() AT TIME ZONE 'Asia/Taipei'"
                "   - make_interval(months=>$4)) AT TIME ZONE 'Asia/Taipei')",
                member_id, tenant_id or self.tid, event_type, months_ago)

    async def test_count_monthly_pushes_counts_push_and_excludes_others(self):
        """⚠️ Minor 3 正負對照：空母體回 0 不夠——要證明本月 push 真的被數到，
        且上月 push／他租戶 push／非 push 事件都不計入。"""
        mem = await self._member()
        # 本月兩筆 push → 計入
        await self._push(mem)
        await self._push(mem)
        # 上月 push → 不計入（月界以台北時區切）
        await self._push(mem, months_ago=1)
        # 非 push 事件（本月）→ 不計入
        await self._push(mem, event_type="message")
        # 他租戶本月 push → 不計入
        async with self.pool.acquire() as c:
            st = uuid.uuid4().hex[:8]
            sid = await c.fetchval("INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                                   f"csrem2-{st}", "svc")
            other_tid = await c.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"csrem2-{st}", "品牌B", sid)
            other_mem = await c.fetchval(
                "INSERT INTO members(tenant_id,channel,external_user_id) VALUES($1,'line',$2) RETURNING id",
                other_tid, f"m-{uuid.uuid4().hex[:8]}")
        await self._push(other_mem, tenant_id=other_tid)
        self.assertEqual(await self.store.count_monthly_pushes(self.tid), 2,
                         "只數本租戶本月 push：上月/非push/他租戶都排除")

    async def test_count_monthly_pushes_includes_taipei_month_start_dawn(self):
        """⚠️ Minor A（鎖 Minor2 時區修）：台北當月 1 日 02:00 的 push（= 前月末 18:00Z）必須算進本月。
        舊式 date_trunc('month', NOW()) 在 UTC session 下月起點＝1 日 00:00Z（台北 08:00），
        會把這筆排到上月＝漏算；新式以台北切月才算進。這是真正會分歧的那個窗。"""
        mem = await self._member()
        async with self.pool.acquire() as c:
            await c.execute(
                "INSERT INTO member_events(member_id,tenant_id,channel,event_type,occurred_at) "
                "VALUES($1,$2,'line','push', "
                "(date_trunc('month', NOW() AT TIME ZONE 'Asia/Taipei') + interval '2 hours') "
                "AT TIME ZONE 'Asia/Taipei')",
                mem, self.tid)
        self.assertEqual(await self.store.count_monthly_pushes(self.tid), 1,
                         "台北月初凌晨的 push 要算進本月（舊式 UTC 切月會漏算）")

    async def test_find_overdue_not_excluded_by_plain_human_note(self):
        """⚠️ Minor 4 負向對照：不帶 SLA 前綴的一般人工 note 不該排除工單。
        防未來 LIKE 誤放寬成「有 note 就排除」而靜音 SLA 提醒。"""
        h = await self._handoff(80)
        async with self.pool.acquire() as c:
            await c.execute(
                "INSERT INTO handoff_events(handoff_id,actor,kind,detail) VALUES($1,'agent','note',$2)",
                h, "客服內部備註：已電話聯繫，等客戶回覆")
        ids = {r["handoff_id"] for r in await self.store.find_overdue_unreminded_handoffs(72)}
        self.assertIn(h, ids, "一般人工 note（無 SLA 前綴）不影響撈取")


if __name__ == "__main__":
    import venv_guard
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
