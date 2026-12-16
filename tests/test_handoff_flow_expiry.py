"""handoff_flow 到期：沒答完的留言不能卡住兩週後的對話。"""
from __future__ import annotations

import datetime as dt
import json
import pathlib
import sys
import unittest
import asyncio
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parents[1]
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, str(ROOT))

from app.handoff_flow import (  # noqa: E402
    FLOW_TTL_SECONDS,
    advance,
    is_expired,
    offer,
    with_started_at,
)
from app.service_hours import TAIPEI  # noqa: E402
from app import handoff_abandon  # noqa: E402
import uuid  # noqa: E402
from db_isolated_schema import IsolatedSchemaTestCase  # noqa: E402
from app.store import Store  # noqa: E402
from app.channels.web_channel import ChatRequest, web_chat  # noqa: E402
from app.channels import line_channel  # noqa: E402
from app.chat_core import Reply  # noqa: E402

NOW = dt.datetime(2026, 9, 8, 12, 0, tzinfo=TAIPEI)


class ExpiryUnitTests(unittest.TestCase):
    def test_a_fresh_flow_is_not_expired(self):
        """正面對照：剛開始的流程不過期——缺這條的話「全部過期」也會全綠。"""
        state = offer("user_request", now=NOW).state
        self.assertIn("started_at", state)
        self.assertFalse(is_expired(state, NOW))
        self.assertFalse(is_expired(state, NOW + dt.timedelta(hours=1)))
        self.assertFalse(is_expired(state, NOW + dt.timedelta(seconds=FLOW_TTL_SECONDS)))

    def test_b_a_flow_past_ttl_is_expired(self):
        """⚠️ 突變要打的那條：把時限比較反過來或拿掉，這裡必須紅。"""
        state = offer("user_request", now=NOW).state
        self.assertTrue(is_expired(state, NOW + dt.timedelta(seconds=FLOW_TTL_SECONDS + 1)))
        self.assertTrue(is_expired(state, NOW + dt.timedelta(hours=25)))

    def test_c_legacy_state_without_started_at_is_expired_and_does_not_raise(self):
        """舊 handoff_flow 列沒有 started_at：當成已過期，且不丟 KeyError。"""
        legacy = {"step": "contact_bundle", "reason": "user_request"}
        self.assertTrue(is_expired(legacy, NOW))
        broken = {"step": "contact_bundle", "reason": "user_request", "started_at": "??"}
        self.assertTrue(is_expired(broken, NOW))
        nullish = {"step": "confirm", "reason": "user_request", "started_at": None}
        self.assertTrue(is_expired(nullish, NOW))

    def test_d_idle_complete_and_none_never_expire(self):
        self.assertFalse(is_expired(None, NOW))
        self.assertFalse(is_expired({"step": "idle"}, NOW))
        self.assertFalse(is_expired({"step": "complete", "reason": "user_request"}, NOW))

    def test_e_offer_stamps_started_at_and_advance_keeps_it(self):
        state = offer("user_request", now=NOW).state
        self.assertEqual(state["started_at"], NOW.isoformat())
        next_state = advance(state, "確認聯絡客服").state
        self.assertEqual(next_state["step"], "contact_bundle")
        self.assertEqual(next_state["started_at"], state["started_at"])

    def test_f_with_started_at_fills_once_and_does_not_reset(self):
        stamped = with_started_at({"step": "contact_bundle", "reason": "x"}, now=NOW)
        self.assertEqual(stamped["started_at"], NOW.isoformat())
        later = NOW + dt.timedelta(hours=3)
        kept = with_started_at(stamped, now=later)
        self.assertEqual(kept["started_at"], NOW.isoformat())
        idle = with_started_at({"step": "idle"}, now=NOW)
        self.assertNotIn("started_at", idle)


class FakeStore:
    def __init__(self, flow=None):
        self.flow = flow
        self.created = 0
        self.messages = []

    async def get_or_create_conversation(self, *_):
        return {"id": 7, "status": "bot", "preferred_lang": "zh-TW"}

    async def get_handoff_flow(self, _):
        return self.flow

    async def set_handoff_flow(self, _, state):
        # 與正式 Store 對齊：進行中缺 started_at 就補；測試也能驗「存 started_at」。
        self.flow = with_started_at(state)

    async def save_message(self, *args, **kwargs):
        self.messages.append((args, kwargs))

    async def create_handoff(self, *args, **kwargs):
        self.created += 1

    async def append_handoff_contact(self, *args, **kwargs):
        return True

    async def get_history(self, *_, **__):
        return []

    async def get_context_history(self, *_, **__):
        return []

    async def count_recent_low_score(self, *_):
        return 0

    async def count_recent_casual_replies(self, *_):
        return 0

    async def set_lang(self, *_):
        return None


class GreetingCore:
    async def handle(self, *_args, **_kwargs):
        return Reply(text="您好，我是智能客服，想問產品、App 或照護都可以。", handoff=False)


class ChannelExpiryTests(unittest.IsolatedAsyncioTestCase):
    async def test_g_expired_flow_is_treated_as_new_conversation_with_no_expiry_copy(self):
        """過期後下一句當新對話；回覆裡不准出現任何「過期／失效」解釋。"""
        # 相對牆鐘過期：通道層 is_expired() 用 datetime.now，不能綁死在固定 NOW，
        # 否則在「測試日當天上午」跑會未滿 24h、清 idle 路徑根本走不到。
        stale = {
            "step": "contact_bundle",
            "reason": "user_request",
            "started_at": (dt.datetime.now(TAIPEI) - dt.timedelta(hours=25)).isoformat(),
        }
        store = FakeStore(flow=stale)
        tenant = SimpleNamespace(id=21, slug="uttec", relevance_threshold=0.5)
        tenants = SimpleNamespace(by_slug=lambda slug: tenant if slug == "uttec" else None)
        request = SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(
                store=store, core=GreetingCore(), tenants=tenants, pool=None)),
            client=SimpleNamespace(host="127.0.0.1"),
            headers={},
            cookies={},
        )
        response = await web_chat(
            ChatRequest(session_id="expiry-test", message="你好", tenant="uttec"),
            request,
        )
        body = ""
        async for chunk in response.body_iterator:
            body += chunk.decode() if isinstance(chunk, bytes) else chunk
        await asyncio.sleep(0)

        self.assertEqual(store.flow.get("step"), "idle", "過期要靜默清成 idle")
        blocks = [b for b in body.split("\n\n") if b.startswith("event: answer\n")]
        self.assertTrue(blocks, body)
        answer = json.loads(blocks[-1].split("data: ", 1)[1])
        self.assertIn("智能客服", answer["text"])
        self.assertNotIn("電話或 Email", answer["text"], "不該還在問留言流程的下一格")
        self.assertNotIn("過期", answer["text"])
        self.assertNotIn("失效", answer["text"])
        self.assertNotIn("已逾時", answer["text"])

    async def test_h_legacy_flow_without_started_at_is_cleared_silently(self):
        store = FakeStore(flow={"step": "contact_bundle", "reason": "user_request"})
        cleared = await line_channel._active_handoff_flow(store, 7)
        self.assertIsNone(cleared)
        self.assertEqual(store.flow.get("step"), "idle")
        joined = " ".join(
            str(args[2]) if len(args) > 2 else ""
            for args, _ in store.messages
        )
        self.assertNotIn("過期", joined)
        self.assertNotIn("失效", joined)

    async def test_i_fresh_active_flow_is_kept(self):
        # 這一條走通道層，而通道層的 is_expired() 看的是**牆上時鐘**，
        # 所以 started_at 要相對現在算，不能用固定的 NOW。
        # 用 NOW（2026-09-08 12:00）今天會過，但過了 2026-09-09 12:00 之後
        # 那個時戳就滿 24 小時，這一條會在某一天自己變紅——而紅的原因跟程式無關。
        # 同一檔第 127 行的註解講的是同一件事的另一半。
        fresh = offer("user_request", now=dt.datetime.now(TAIPEI)).state
        fresh = advance(fresh, "確認聯絡客服").state
        store = FakeStore(flow=fresh)
        kept = await line_channel._active_handoff_flow(store, 7)
        self.assertIsNotNone(kept)
        self.assertEqual(kept["step"], "contact_bundle")
        self.assertEqual(kept["started_at"], fresh["started_at"])


class FakeAbandonStore:
    """只實作 sweep_once 會用到的三個方法，記下被怎麼呼叫。"""

    def __init__(self, candidates):
        self._candidates = candidates
        self.created = []  # (conversation_id, reason, lang, tenant, send_notification)
        self.flows = {}    # conversation_id -> 終結後的 state

    async def find_abandoned_offer_flows(self, not_before, not_after):
        return [dict(c) for c in self._candidates]

    async def create_handoff(self, conversation_id, reason, lang, tenant=None,
                             send_notification=True):
        self.created.append((conversation_id, reason, lang, tenant, send_notification))

    async def set_handoff_flow(self, conversation_id, state):
        self.flows[conversation_id] = state


def _expired_offer(reason="high_risk", hours=25):
    return {"step": "confirm", "reason": reason,
            "started_at": (dt.datetime.now(TAIPEI) - dt.timedelta(hours=hours)).isoformat()}


def _expired_waiting(hours=25):
    # 主動要真人後進入等待、乾等放棄（line_channel 設 step=line_waiting_agent、reason=user_request）
    return {"step": "line_waiting_agent", "reason": "user_request",
            "started_at": (dt.datetime.now(TAIPEI) - dt.timedelta(hours=hours)).isoformat()}


class AbandonSweepTests(unittest.IsolatedAsyncioTestCase):
    """背景掃描把『被勸轉真人後放棄』補成工單（不個別寄信）、且冪等不重複建單。"""

    async def test_allow_expired_offer_becomes_a_ticket_without_email(self):
        store = FakeAbandonStore(
            [{"conversation_id": 7, "state": _expired_offer("high_risk"), "lang": "zh-TW"}])
        n = await handoff_abandon.sweep_once(store)
        self.assertEqual(n, 1)
        self.assertEqual(len(store.created), 1)
        conv, reason, lang, tenant, send = store.created[0]
        self.assertEqual(conv, 7)
        self.assertEqual(reason, handoff_abandon.ABANDON_OFFER_REASON, "軟原因(high_risk)→被勸轉後未回覆")
        self.assertFalse(send, "放棄單只進工作台、不個別寄信")
        self.assertEqual(store.flows[7]["step"], "idle", "建單後終結，避免下一輪重複建單")
        self.assertTrue(store.flows[7].get("abandoned"))
        self.assertEqual(store.flows[7]["reason"], "high_risk", "保留原始原因供追查")

    async def test_requested_human_abandoned_gets_priority_label_not_offer(self):
        """⚠️ Major #2 回歸：主動要真人、乾等放棄者不可被標成『只是沒回應勸轉』而降級。
        拿掉 sweep_once 依原因分標籤的那段，conv 21/22 會退回 abandoned_offer、這裡必紅。"""
        store = FakeAbandonStore([
            {"conversation_id": 21, "state": _expired_waiting(), "lang": "zh-TW"},
            {"conversation_id": 22, "state": _expired_offer("user_request"), "lang": "zh-TW"},
            {"conversation_id": 23, "state": _expired_offer("low_confidence"), "lang": "zh-TW"},
        ])
        self.assertEqual(await handoff_abandon.sweep_once(store), 3)
        by_conv = {c: r for (c, r, *_rest) in store.created}
        self.assertEqual(by_conv[21], handoff_abandon.ABANDON_REQUESTED_REASON,
                         "line_waiting_agent 等待放棄＝要過真人、優先")
        self.assertEqual(by_conv[22], handoff_abandon.ABANDON_REQUESTED_REASON,
                         "user_request 放棄＝要過真人、優先")
        self.assertEqual(by_conv[23], handoff_abandon.ABANDON_OFFER_REASON,
                         "low_confidence 軟勸轉＝被勸轉後未回覆")

    async def test_deny_fresh_offer_is_not_ticketed(self):
        """⚠️ 負向對照／突變要打的那條：沒過期不建單。拿掉 is_expired 複判這裡必紅。"""
        store = FakeAbandonStore(
            [{"conversation_id": 9, "state": _expired_offer("low_confidence", hours=1), "lang": "zh-TW"}])
        n = await handoff_abandon.sweep_once(store)
        self.assertEqual(n, 0)
        self.assertEqual(store.created, [])
        self.assertNotIn(9, store.flows)

    async def test_deny_terminal_flow_is_not_ticketed(self):
        store = FakeAbandonStore(
            [{"conversation_id": 11, "state": {"step": "idle", "reason": "x"}, "lang": "zh-TW"}])
        n = await handoff_abandon.sweep_once(store)
        self.assertEqual(n, 0)
        self.assertEqual(store.created, [])

    async def test_idempotent_second_sweep_creates_nothing(self):
        store = FakeAbandonStore(
            [{"conversation_id": 7, "state": _expired_offer("model_declined"), "lang": "zh-TW"}])
        self.assertEqual(await handoff_abandon.sweep_once(store), 1)
        # 第二輪：候選變成第一輪終結後的 idle state（模擬 SQL 取到最新那列）
        store._candidates = [{"conversation_id": 7, "state": store.flows[7], "lang": "zh-TW"}]
        store.created.clear()
        self.assertEqual(await handoff_abandon.sweep_once(store), 0)
        self.assertEqual(store.created, [])


class FindAbandonedOfferFlowsDbTests(IsolatedSchemaTestCase):
    """真 SQL：DISTINCT ON 取每個對話**真正最新**那列、近窗過濾、status<>handoff。
    FakeStore 測不到 SQL 合不合法（假 pool 對 SQL 沒有意見），這一條用真資料庫補。"""

    WHAT = "store.find_abandoned_offer_flows 的 SQL（DISTINCT ON 最新列＋近窗＋status 過濾）"
    PREFIX = "abandon"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.store = Store(self.pool)
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            service_id = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"abandonsvc-{stamp}", "放棄測試服務")
            self.tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"abandon-{stamp}", "放棄測試品牌", service_id)

    async def _conv(self, status="bot") -> int:
        async with self.pool.acquire() as conn:
            return await conn.fetchval(
                "INSERT INTO conversations(tenant_id,channel,external_user_id,status)"
                " VALUES($1,'line',$2,$3) RETURNING id",
                self.tenant_id, f"u-{uuid.uuid4().hex[:10]}", status)

    async def _flow(self, conv_id: int, step: str, reason: str, age_hours: int) -> None:
        state = {"step": step, "reason": reason,
                 "started_at": (dt.datetime.now(TAIPEI) - dt.timedelta(hours=age_hours)).isoformat()}
        async with self.pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO messages(conversation_id,role,content,created_at)"
                " VALUES($1,'system',$2, NOW() - make_interval(hours => $3))",
                conv_id, "handoff_flow:" + json.dumps(state, ensure_ascii=False), age_hours)

    async def test_the_query_finds_recently_expired_and_excludes_the_rest(self):
        now = dt.datetime.now(TAIPEI)
        expired = await self._conv()                      # 25h 前的 confirm → 應找到
        await self._flow(expired, "confirm", "high_risk", 25)
        fresh = await self._conv()                        # 1h 前 → 太新、不找
        await self._flow(fresh, "confirm", "low_confidence", 1)
        ancient = await self._conv()                      # 5 天前 → 太舊、不找
        await self._flow(ancient, "confirm", "high_risk", 24 * 5)
        already = await self._conv(status="handoff")      # 已有工單 → 不找
        await self._flow(already, "confirm", "high_risk", 25)
        resolved = await self._conv()                     # 過期後回來被清成 idle(窗外) → 不找
        await self._flow(resolved, "confirm", "high_risk", 25)
        await self._flow(resolved, "idle", "high_risk", 2)

        not_after = now - dt.timedelta(seconds=handoff_abandon.FLOW_TTL_SECONDS)
        not_before = now - dt.timedelta(
            seconds=handoff_abandon.FLOW_TTL_SECONDS + handoff_abandon.DEFAULT_GRACE_SEC)
        rows = await self.store.find_abandoned_offer_flows(not_before, not_after)
        ids = {r["conversation_id"] for r in rows}

        self.assertIn(expired, ids)
        self.assertNotIn(fresh, ids, "太新的還沒過期，不該撈")
        self.assertNotIn(ancient, ids, "太舊的是歷史，不回溯")
        self.assertNotIn(already, ids, "已在 handoff 的已有工單")
        self.assertNotIn(resolved, ids, "過期後已回來清成 idle 的不該再被撈出重複建單")

        got = next(r for r in rows if r["conversation_id"] == expired)
        self.assertEqual(got["state"]["reason"], "high_risk")
        self.assertEqual(got["state"]["step"], "confirm")
        self.assertEqual(got["lang"], "zh-TW")

    async def test_sweep_end_to_end_flips_to_handoff_and_labels_by_reason(self):
        """對真 store 端到端跑 sweep_once：
        - #1 行為釘樁（團隊 A 接受取捨）：放棄建單後 conversation 轉 handoff，回訪者會進
          接手模式（可按『繼續問智能客服』回 bot）。把這個已知顧客端變更寫死，日後有人改建單
          行為就會提醒。
        - #2 回歸：軟勸轉→abandoned_offer、主動要真人(line_waiting_agent/user_request)→
          abandoned_requested，不被降級。"""
        soft = await self._conv()
        await self._flow(soft, "confirm", "high_risk", 25)
        wanted = await self._conv()
        await self._flow(wanted, "line_waiting_agent", "user_request", 25)

        self.assertEqual(await handoff_abandon.sweep_once(self.store), 2)
        async with self.pool.acquire() as conn:
            soft_status = await conn.fetchval("SELECT status FROM conversations WHERE id=$1", soft)
            soft_reason = await conn.fetchval(
                "SELECT reason FROM handoffs WHERE conversation_id=$1 AND resolved_at IS NULL", soft)
            wanted_reason = await conn.fetchval(
                "SELECT reason FROM handoffs WHERE conversation_id=$1 AND resolved_at IS NULL", wanted)
        self.assertEqual(soft_status, "handoff",
                         "放棄建單會把對話翻成 handoff（顧客端變更，團隊 A 已接受）")
        self.assertEqual(soft_reason, handoff_abandon.ABANDON_OFFER_REASON)
        self.assertEqual(wanted_reason, handoff_abandon.ABANDON_REQUESTED_REASON,
                         "主動要真人放棄者＝優先標籤，不被降級")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
