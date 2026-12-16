"""會員核心：真資料庫測試。

為什麼一定要真 DB：這一刀的價值全在 SQL 語意——ON CONFLICT 不要覆蓋既有值、
join_source 只記第一次、unfollow 要設旗標、follow 要解旗標、客服存的電話要
出現在會員表。這些用假物件測會變成「測我自己寫的假物件」，
而 2026-09-03 的 fake-pool 假綠燈就是這樣來的。

為什麼用隔離 schema 而不是共用測試庫：第一版在 setUpClass 對共用的 public
schema 跑 ALTER TABLE，多個 xdist worker 同時搶 AccessExclusiveLock 而死鎖。
每個測試自己一份 schema，用完即丟——併發安全，也不會被上一版留下的殘欄影響。
"""
import pathlib
import sys
import unittest
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from db_isolated_schema import IsolatedSchemaTestCase  # noqa: E402
from app import customer_profiles, members  # noqa: E402
from app.store import Store  # noqa: E402


class MemberCoreTests(IsolatedSchemaTestCase):
    WHAT = "會員核心（members／member_events）"
    PREFIX = "member_core"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.uid = f"U{uuid.uuid4().hex}"
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"member-test-{stamp}", f"會員測試服務 {stamp}")
            self.tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"mt-{stamp}", "會員測試品牌", sid)

    # ---------------------------------------------------------- allow 面
    async def test_a_follow_creates_the_member_and_the_event(self):
        mid = await members.record_event(
            self.pool, tenant_id=self.tenant_id, channel="line", external_user_id=self.uid,
            event_type=members.FOLLOW, source="qr-pharmacy-01")
        self.assertIsNotNone(mid)
        member = await members.get_member(
            self.pool, tenant_id=self.tenant_id, channel="line", external_user_id=self.uid)
        self.assertEqual(member["join_source"], "qr-pharmacy-01")
        self.assertFalse(member["is_blocked"])

    # ----------------------------------------------------------- deny 面
    async def test_a_second_follow_does_not_create_a_second_member(self):
        first = await members.record_event(
            self.pool, tenant_id=self.tenant_id, channel="line", external_user_id=self.uid,
            event_type=members.FOLLOW)
        second = await members.record_event(
            self.pool, tenant_id=self.tenant_id, channel="line", external_user_id=self.uid,
            event_type=members.MESSAGE)
        self.assertEqual(first, second, "同一人重複互動不該產生第二筆會員")

    async def test_ensuring_a_member_many_times_records_no_events(self):
        """Codex 2026-09-04 審查 Major 1 的護欄。

        web 的 quick 路徑會先呼叫 get_or_create_conversation 一次、miss 之後
        完整流程再呼叫一次。會員存在與否是冪等的，事件不是——所以
        ensure_member 呼叫幾次都不該長出事件。
        """
        for _ in range(3):
            mid = await members.ensure_member(
                self.pool, tenant_id=self.tenant_id, channel="web",
                external_user_id=self.uid)
        self.assertIsNotNone(mid)
        self.assertEqual(await members.count_events(self.pool, member_id=mid), 0,
                         "確保會員存在不該記事件——那會讓一則訊息記成好幾筆")

    async def test_the_join_source_records_only_the_first_entrance(self):
        """他當初怎麼來的是歷史事實，後來點過什麼別的 QR 都不會改變它。"""
        await members.record_event(
            self.pool, tenant_id=self.tenant_id, channel="line", external_user_id=self.uid,
            event_type=members.FOLLOW, source="qr-pharmacy-01")
        await members.record_event(
            self.pool, tenant_id=self.tenant_id, channel="line", external_user_id=self.uid,
            event_type=members.MESSAGE, source="qr-expo-02")
        member = await members.get_member(
            self.pool, tenant_id=self.tenant_id, channel="line", external_user_id=self.uid)
        self.assertEqual(member["join_source"], "qr-pharmacy-01")

    # ------------------------------------------- 一個顧客只能有一個真相
    async def test_members_is_the_only_writable_profile_table(self):
        """Codex 審查 Major 3，團隊 2026-09-04 採納收斂方案。

        customer_profiles.py 的函式對外介面不變，但內部必須讀寫 members——
        兩張可寫的個資主表會在客服存下第一支電話的那一刻開始對不起來。
        這條釘住「相容層真的指向 members」，而不是只有註解說它指向。
        """
        adapter = (ROOT / "app" / "customer_profiles.py").read_text(encoding="utf-8")
        for legacy_sql in ("FROM customer_profiles", "INSERT INTO customer_profiles",
                           "JOIN customer_profiles"):
            self.assertNotIn(legacy_sql, adapter,
                             f"相容層還在對舊表下 SQL：{legacy_sql}")
        self.assertIn("FROM members", adapter, "相容層沒有指向 members")
        self.assertIn("INSERT INTO members", adapter, "相容層的寫入沒有指向 members")

    async def test_contact_details_saved_by_the_agent_console_land_on_the_member(self):
        """客服留資流程存下的電話，會員表要看得到——split-brain 的實測面。"""
        await members.ensure_member(
            self.pool, tenant_id=self.tenant_id, channel="line", external_user_id=self.uid)
        saved = await customer_profiles.save_contact(
            self.pool, self.tenant_id, "line", self.uid, "我的電話是 0912345678")
        self.assertTrue(saved, "留資流程沒有存下聯絡方式")
        member = await members.get_member(
            self.pool, tenant_id=self.tenant_id, channel="line", external_user_id=self.uid)
        self.assertEqual(member["contact_phone"], "0912345678",
                         "客服存的電話沒有出現在會員表——兩張表又分家了")

    # -------------------------------------------------- 封鎖／解封的來回
    async def test_unfollow_sets_the_block_flag_and_keeps_the_event(self):
        await members.record_event(
            self.pool, tenant_id=self.tenant_id, channel="line", external_user_id=self.uid,
            event_type=members.FOLLOW)
        await members.record_event(
            self.pool, tenant_id=self.tenant_id, channel="line", external_user_id=self.uid,
            event_type=members.UNFOLLOW)
        member = await members.get_member(
            self.pool, tenant_id=self.tenant_id, channel="line", external_user_id=self.uid)
        self.assertTrue(member["is_blocked"])
        self.assertIsNotNone(member["blocked_at"])

    async def test_coming_back_clears_the_block_flag(self):
        """封鎖後又加回來的人，不解旗標就會被永遠排除在分眾之外。"""
        for event in (members.FOLLOW, members.UNFOLLOW, members.FOLLOW):
            await members.record_event(
                self.pool, tenant_id=self.tenant_id, channel="line",
                external_user_id=self.uid, event_type=event)
        member = await members.get_member(
            self.pool, tenant_id=self.tenant_id, channel="line", external_user_id=self.uid)
        self.assertFalse(member["is_blocked"])
        self.assertIsNone(member["blocked_at"])

    async def test_a_late_unfollow_does_not_reblock_someone_who_came_back(self):
        """Codex 審查 Major 4：背景任務完成順序不等於事件發生順序。

        封鎖旗標只接受比目前狀態更新的事件，否則遲到的 unfollow 會把
        已經回來的人再標成封鎖，而他從此被排除在所有分眾之外。
        """
        from datetime import datetime, timedelta, timezone
        now = datetime.now(timezone.utc)
        await members.record_event(
            self.pool, tenant_id=self.tenant_id, channel="line", external_user_id=self.uid,
            event_type=members.FOLLOW, occurred_at=now)
        # 這筆 unfollow 「發生」在更早，只是比較晚才寫進來
        await members.record_event(
            self.pool, tenant_id=self.tenant_id, channel="line", external_user_id=self.uid,
            event_type=members.UNFOLLOW, occurred_at=now - timedelta(minutes=5))
        member = await members.get_member(
            self.pool, tenant_id=self.tenant_id, channel="line", external_user_id=self.uid)
        self.assertFalse(member["is_blocked"],
                         "遲到的 unfollow 不該把已經回來的人再標成封鎖")

    # --------------------------------------------- 多 OA（帳號座標）
    async def test_the_same_person_on_two_official_accounts_stays_separate(self):
        """同一 Provider 底下兩個官方帳號，LINE 給的是同一個 userId。

        沒有帳號座標的話，他在 A 帳號的互動會被寫進 B 帳號那一列——
        兩個帳號的會員資料互相污染，而且事後分不開
        （sql/026-multi-oa.sql；Codex 2026-09-04 審查 A1 的但書）。
        """
        first = await members.record_event(
            self.pool, tenant_id=self.tenant_id, channel="line",
            external_user_id=self.uid, event_type=members.FOLLOW,
            channel_account_id=1, source="oa-main")
        second = await members.record_event(
            self.pool, tenant_id=self.tenant_id, channel="line",
            external_user_id=self.uid, event_type=members.FOLLOW,
            channel_account_id=2, source="oa-care")
        self.assertNotEqual(first, second, "兩個官方帳號的同一人應該是兩筆會員")

        main = await members.get_member(
            self.pool, tenant_id=self.tenant_id, channel="line",
            external_user_id=self.uid, channel_account_id=1)
        care = await members.get_member(
            self.pool, tenant_id=self.tenant_id, channel="line",
            external_user_id=self.uid, channel_account_id=2)
        self.assertEqual(main["join_source"], "oa-main")
        self.assertEqual(care["join_source"], "oa-care",
                         "第二個帳號的來源被第一個蓋掉了——帳號座標沒生效")

    async def test_blocking_one_account_does_not_block_the_other(self):
        """在 A 帳號封鎖不代表在 B 帳號也封鎖——分眾時不該連坐。"""
        for account in (1, 2):
            await members.record_event(
                self.pool, tenant_id=self.tenant_id, channel="line",
                external_user_id=self.uid, event_type=members.FOLLOW,
                channel_account_id=account)
        await members.record_event(
            self.pool, tenant_id=self.tenant_id, channel="line",
            external_user_id=self.uid, event_type=members.UNFOLLOW,
            channel_account_id=1)
        blocked = await members.get_member(
            self.pool, tenant_id=self.tenant_id, channel="line",
            external_user_id=self.uid, channel_account_id=1)
        still_here = await members.get_member(
            self.pool, tenant_id=self.tenant_id, channel="line",
            external_user_id=self.uid, channel_account_id=2)
        self.assertTrue(blocked["is_blocked"])
        self.assertFalse(still_here["is_blocked"], "封鎖 A 帳號不該連帶封鎖 B 帳號")

    # ------------------------------------------------------- dependency
    async def test_every_event_hangs_off_a_real_member(self):
        await members.record_event(
            self.pool, tenant_id=self.tenant_id, channel="line", external_user_id=self.uid,
            event_type=members.FOLLOW, source="qr-pharmacy-01", payload={"note": "測試"})
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """SELECT e.event_type, e.source, m.external_user_id
                     FROM member_events e JOIN members m ON m.id = e.member_id
                    WHERE m.external_user_id = $1""", self.uid)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["event_type"], members.FOLLOW)
        self.assertEqual(rows[0]["source"], "qr-pharmacy-01")

    # ----------------------------------------------------- 接上（插電）實證
    async def test_the_conversation_store_actually_records_the_member(self):
        """程式存在 ≠ 產線會呼叫它。

        走 store.get_or_create_conversation 這條真實入口，會員要自己出現。
        """
        store = Store(self.pool)
        await store.get_or_create_conversation(self.tenant_id, "web", self.uid)
        member = await members.get_member(
            self.pool, tenant_id=self.tenant_id, channel="web", external_user_id=self.uid)
        self.assertIsNotNone(member, "走真實入口卻沒有留下會員——鉤子沒接上")
        self.assertEqual(member["channel"], "web")

    async def test_a_web_user_message_records_exactly_one_event(self):
        """一則訊息一筆事件——不多也不少（Codex 審查 Major 1 的另一半）。"""
        store = Store(self.pool)
        conv = await store.get_or_create_conversation(self.tenant_id, "web", self.uid)
        # 模擬 quick miss：同一次顧客訊息裡對話被拿了兩次
        await store.get_or_create_conversation(self.tenant_id, "web", self.uid)
        await store.save_message(conv["id"], "user", "請問怎麼換電池")
        await store.save_message(conv["id"], "assistant", "我來說明。")
        member = await members.get_member(
            self.pool, tenant_id=self.tenant_id, channel="web", external_user_id=self.uid)
        count = await members.count_events(
            self.pool, member_id=member["id"], event_type=members.MESSAGE)
        self.assertEqual(count, 1, "一則顧客訊息應該只留一筆 message 事件（助理回覆不算）")

    async def test_recording_never_raises_even_when_the_write_fails(self):
        """記錄是掛在顧客訊息流程上的旁路：記不起來是我們的損失，
        但不該讓顧客收不到回覆。"""
        class BrokenPool:
            def acquire(self):
                class Ctx:
                    async def __aenter__(inner):
                        raise RuntimeError("資料庫掛了")

                    async def __aexit__(inner, *exc):
                        return False
                return Ctx()

        result = await members.record_event(
            BrokenPool(), tenant_id=self.tenant_id, channel="line",
            external_user_id=self.uid, event_type=members.MESSAGE)
        self.assertIsNone(result)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
