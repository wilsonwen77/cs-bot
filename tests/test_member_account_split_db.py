# -*- coding: utf-8 -*-
"""E2：同一個 LINE 顧客不再因 channel_account_id 0／1 被拆成兩列（真 PostgreSQL）。

2026-09-11 正式庫實查：uttec 有 63 列 acct=0、7 列 acct=1，三組同 userId 各兩列——
LINE 進線（line_channel）寫真實的通道 id，customer_profiles 三處卻寫死 0。
姓名、電話、頭像落在 0 那列，會員清單看到的 1 那列是空的。

守的是：
    有 LINE 帳號的品牌：留資、頭像快取、負快取，都寫到 LINE 進線那一列（不多開一列）
    沒有 LINE 帳號的品牌、或 web 通道：仍寫 0（舊行為不變）
    停用的帳號不算（is_active）
"""
from __future__ import annotations

import json
import pathlib
import sys
import unittest
import uuid
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from db_isolated_schema import IsolatedSchemaTestCase  # noqa: E402
from app import customer_profiles, members  # noqa: E402


class MemberAccountSplitTests(IsolatedSchemaTestCase):
    WHAT = "會員不因帳號座標 0／1 拆成兩列"
    PREFIX = "member_split"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.uid = f"U{uuid.uuid4().hex}"
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval("INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                                      f"split-{stamp}", "s")
            self.tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id", f"sp-{stamp}", "有帳號品牌", sid)
            self.bare_tenant = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id", f"bare-{stamp}", "沒帳號品牌", sid)
            self.account_id = await conn.fetchval(
                "INSERT INTO tenant_channels(tenant_id, kind, credentials, is_active) VALUES($1,'line',$2::jsonb,TRUE) RETURNING id",
                self.tenant_id, json.dumps({"destination": f"Ubot{stamp}", "channel_token": "tok"}))
        self.assertNotEqual(0, self.account_id)

    async def _rows(self, tenant_id=None):
        async with self.pool.acquire() as conn:
            return [dict(r) for r in await conn.fetch(
                "SELECT id, channel_account_id, display_name, contact_phone FROM members"
                " WHERE tenant_id=$1 AND external_user_id=$2 ORDER BY id", tenant_id or self.tenant_id, self.uid)]

    async def test_population(self):
        """前提：LINE 進線寫的是真實帳號 id，不是 0——量錯對象的話下面全是空綠。"""
        await members.ensure_member(self.pool, tenant_id=self.tenant_id, channel="line",
                                    external_user_id=self.uid, channel_account_id=self.account_id)
        rows = await self._rows()
        self.assertEqual([self.account_id], [r["channel_account_id"] for r in rows])

    async def test_contact_lands_on_the_same_row_as_the_line_member(self):
        await members.ensure_member(self.pool, tenant_id=self.tenant_id, channel="line",
                                    external_user_id=self.uid, channel_account_id=self.account_id)
        saved = await customer_profiles.save_contact(self.pool, self.tenant_id, "line", self.uid,
                                                     "我的電話 0912345678")
        self.assertTrue(saved)
        rows = await self._rows()
        self.assertEqual(1, len(rows), f"留資另開了一列：{rows}")
        self.assertEqual(self.account_id, rows[0]["channel_account_id"])
        self.assertEqual("0912345678", rows[0]["contact_phone"])

    async def test_profile_cache_lands_on_the_same_row(self):
        await members.ensure_member(self.pool, tenant_id=self.tenant_id, channel="line",
                                    external_user_id=self.uid, channel_account_id=self.account_id)
        fake = json.dumps({"displayName": "王小明", "pictureUrl": "https://img.example/x.jpg"}).encode()
        conv = [{"tenant_id": self.tenant_id, "channel": "line", "external_user_id": self.uid}]
        with mock.patch.object(customer_profiles, "_fetch_sync", return_value=fake):
            profiles = await customer_profiles.for_conversations(self.pool, conv)
        self.assertEqual("王小明", profiles[(self.tenant_id, "line", self.uid)]["display_name"])
        rows = await self._rows()
        self.assertEqual(1, len(rows), f"頭像快取另開了一列：{rows}")
        self.assertEqual((self.account_id, "王小明"), (rows[0]["channel_account_id"], rows[0]["display_name"]))

    async def test_negative_cache_without_token_lands_on_the_same_row(self):
        async with self.pool.acquire() as conn:
            await conn.execute("UPDATE tenant_channels SET credentials='{}'::jsonb WHERE id=$1", self.account_id)
        await members.ensure_member(self.pool, tenant_id=self.tenant_id, channel="line",
                                    external_user_id=self.uid, channel_account_id=self.account_id)
        conv = [{"tenant_id": self.tenant_id, "channel": "line", "external_user_id": self.uid}]
        await customer_profiles.for_conversations(self.pool, conv)
        rows = await self._rows()
        self.assertEqual([self.account_id], [r["channel_account_id"] for r in rows])

    async def test_a_plain_text_message_does_not_reopen_the_zero_row(self):
        """Codex r2 Major：一般文字訊息走 get_or_create_conversation，它順手確保會員存在——
        沒帶帳號就會另開一列 acct=0，合併完隔天又拆（正式庫 368／370 就是這樣 24 秒內拆開的）。"""
        from app.store import Store
        store = Store(self.pool)
        await members.ensure_member(self.pool, tenant_id=self.tenant_id, channel="line",
                                    external_user_id=self.uid, channel_account_id=self.account_id)
        # 呼叫端照舊只給三個參數（line_channel 三個呼叫點都是這樣，測試的假 store 也只吃三個）：
        # Store 要自己補上啟用中的 LINE 帳號 id。
        conv = await store.get_or_create_conversation(self.tenant_id, "line", self.uid)
        self.assertIsNotNone(conv)
        rows = await self._rows()
        self.assertEqual([self.account_id], [r["channel_account_id"] for r in rows], f"文字訊息另開了一列：{rows}")
        # 先有對話、後有事件（新顧客第一則訊息）也要落在同一列
        uid2 = f"U{uuid.uuid4().hex}"
        await store.get_or_create_conversation(self.tenant_id, "line", uid2)
        await members.record_event(self.pool, tenant_id=self.tenant_id, channel="line", external_user_id=uid2,
                                   event_type=members.MESSAGE, channel_account_id=self.account_id)
        async with self.pool.acquire() as conn:
            accts = [r["channel_account_id"] for r in await conn.fetch(
                "SELECT channel_account_id FROM members WHERE tenant_id=$1 AND external_user_id=$2", self.tenant_id, uid2)]
        self.assertEqual([self.account_id], accts, f"先對話後事件的新顧客被拆成：{accts}")
        # web 沒有帳號座標，維持 0
        await store.get_or_create_conversation(self.tenant_id, "web", "web-session-1")
        async with self.pool.acquire() as conn:
            self.assertEqual(0, await conn.fetchval(
                "SELECT channel_account_id FROM members WHERE tenant_id=$1 AND channel='web'", self.tenant_id))

    async def test_the_events_own_account_wins_over_the_currently_active_one(self):
        """Codex r3 M3：帳號切換時在途的事件要記到它驗簽時的帳號，不是「現在啟用的」那個。
        line_channel 在派發前把 (帳號, 品牌, userId) 放進 members.CURRENT_LINE_EVENT，底下所有寫會員的地方都拿它。"""
        from app.store import Store
        token = members.CURRENT_LINE_EVENT.set((self.account_id + 500, self.tenant_id, self.uid))
        try:
            await Store(self.pool).get_or_create_conversation(self.tenant_id, "line", self.uid)
            await customer_profiles.save_contact(self.pool, self.tenant_id, "line", self.uid, "0912345678")
        finally:
            members.CURRENT_LINE_EVENT.reset(token)
        rows = await self._rows()
        self.assertEqual([self.account_id + 500], [r["channel_account_id"] for r in rows], f"沒用事件的帳號：{rows}")
        # 顯式帶的帳號仍然優先於 context
        token = members.CURRENT_LINE_EVENT.set((self.account_id + 500, self.tenant_id, None))
        try:
            await members.ensure_member(self.pool, tenant_id=self.tenant_id, channel="line",
                                        external_user_id=f"U{uuid.uuid4().hex}", channel_account_id=self.account_id)
        finally:
            members.CURRENT_LINE_EVENT.reset(token)
        async with self.pool.acquire() as conn:
            self.assertEqual(1, await conn.fetchval(
                "SELECT count(*) FROM members WHERE tenant_id=$1 AND channel_account_id=$2", self.tenant_id, self.account_id))

    async def test_a_lone_legacy_zero_row_is_adopted_by_the_next_line_event(self):
        """Codex r4 M4：舊資料只剩 acct=0 那列的會員，不批次轉正（沒有逐列證據）；
        顧客下次從 LINE 進來時，那一則事件就是證據——就地接管、id 不變、不另開列。"""
        async with self.pool.acquire() as conn:
            legacy_id = await conn.fetchval(
                "INSERT INTO members(tenant_id, channel, channel_account_id, external_user_id, display_name, contact_phone)"
                " VALUES($1,'line',0,$2,'舊會員','0911222333') RETURNING id", self.tenant_id, self.uid)
        # webhook 驗簽後會把事件帳號放進 context——這才是「顧客本人從這個帳號來」的證據（Codex r5 F1）
        token = members.CURRENT_LINE_EVENT.set((self.account_id, self.tenant_id, self.uid))
        try:
            mid = await members.record_event(self.pool, tenant_id=self.tenant_id, channel="line", external_user_id=self.uid,
                                             event_type=members.MESSAGE, channel_account_id=self.account_id)
        finally:
            members.CURRENT_LINE_EVENT.reset(token)
        self.assertEqual(legacy_id, mid, "應該接管舊列，不是另開一列")
        rows = await self._rows()
        self.assertEqual([(legacy_id, self.account_id, "舊會員", "0911222333")],
                         [(r["id"], r["channel_account_id"], r["display_name"], r["contact_phone"]) for r in rows])
        # 已經有真實帳號列時不動 0 列（那是合併腳本的事）：兩列各自維持
        uid2 = f"U{uuid.uuid4().hex}"
        async with self.pool.acquire() as conn:
            await conn.execute("INSERT INTO members(tenant_id, channel, channel_account_id, external_user_id) VALUES($1,'line',0,$2)",
                               self.tenant_id, uid2)
            await conn.execute("INSERT INTO members(tenant_id, channel, channel_account_id, external_user_id) VALUES($1,'line',$3,$2)",
                               self.tenant_id, uid2, self.account_id)
        await members.ensure_member(self.pool, tenant_id=self.tenant_id, channel="line", external_user_id=uid2,
                                    channel_account_id=self.account_id)
        async with self.pool.acquire() as conn:
            accts = sorted(r["channel_account_id"] for r in await conn.fetch(
                "SELECT channel_account_id FROM members WHERE tenant_id=$1 AND external_user_id=$2", self.tenant_id, uid2))
        self.assertEqual([0, self.account_id], accts)

    async def test_adoption_needs_inbound_evidence_not_just_an_active_account(self):
        """Codex r5 F1：群發／旅程的 PUSH 事件不是顧客本人來，只憑「啟用帳號」不能接管舊列。"""
        async with self.pool.acquire() as conn:
            legacy_id = await conn.fetchval(
                "INSERT INTO members(tenant_id, channel, channel_account_id, external_user_id) VALUES($1,'line',0,$2) RETURNING id",
                self.tenant_id, self.uid)
        self.assertIsNone(members.CURRENT_LINE_EVENT.get(), "前提：不在 webhook 請求裡")
        await members.record_event(self.pool, tenant_id=self.tenant_id, channel="line", external_user_id=self.uid,
                                   event_type=members.PUSH, source="campaign")
        async with self.pool.acquire() as conn:
            self.assertEqual(0, await conn.fetchval("SELECT channel_account_id FROM members WHERE id=$1", legacy_id),
                             "推播把舊列接管走了——那不是顧客本人的證據")
            self.assertEqual(1, await conn.fetchval("SELECT count(*) FROM members WHERE tenant_id=$1 AND external_user_id=$2",
                                                    self.tenant_id, self.uid), "推播替只有舊列的人多開了一列")
            self.assertEqual(legacy_id, await conn.fetchval("SELECT member_id FROM member_events WHERE tenant_id=$1 ORDER BY id DESC LIMIT 1",
                                                            self.tenant_id), "推播事件要記在既有那一列上")
        # 顧客本人從這個帳號進來（webhook 設了 context）才接管
        token = members.CURRENT_LINE_EVENT.set((self.account_id, self.tenant_id, self.uid))
        try:
            await members.record_event(self.pool, tenant_id=self.tenant_id, channel="line", external_user_id=self.uid,
                                       event_type=members.MESSAGE)
        finally:
            members.CURRENT_LINE_EVENT.reset(token)
        async with self.pool.acquire() as conn:
            self.assertEqual(self.account_id, await conn.fetchval("SELECT channel_account_id FROM members WHERE id=$1", legacy_id))
            self.assertEqual(1, await conn.fetchval("SELECT count(*) FROM members WHERE tenant_id=$1 AND external_user_id=$2",
                                                    self.tenant_id, self.uid))

    async def test_the_events_identity_must_match_the_person_being_written(self):
        """Codex r6 F1：同一則 webhook 請求的背景任務對**別的 userId** 寫入，不是那個人的證據——不接管。"""
        other = f"U{uuid.uuid4().hex}"
        async with self.pool.acquire() as conn:
            legacy_other = await conn.fetchval(
                "INSERT INTO members(tenant_id, channel, channel_account_id, external_user_id) VALUES($1,'line',0,$2) RETURNING id",
                self.tenant_id, other)
        token = members.CURRENT_LINE_EVENT.set((self.account_id, self.tenant_id, self.uid))   # 事件是 self.uid 的
        try:
            await members.record_event(self.pool, tenant_id=self.tenant_id, channel="line", external_user_id=other,
                                       event_type=members.PUSH)
        finally:
            members.CURRENT_LINE_EVENT.reset(token)
        async with self.pool.acquire() as conn:
            self.assertEqual(0, await conn.fetchval("SELECT channel_account_id FROM members WHERE id=$1", legacy_other),
                             "別人的事件把這個人的舊列接管走了")
            self.assertEqual(1, await conn.fetchval("SELECT count(*) FROM members WHERE tenant_id=$1 AND external_user_id=$2",
                                                    self.tenant_id, other), "而且不該多開一列")

    async def test_the_events_account_never_leaks_into_another_brand(self):
        """Codex r6 F1（品牌那一格）：A 品牌事件底下對 B 品牌寫會員，不能把 A 的帳號 id 補給 B 的列。
        B 沒有 LINE 帳號 → 座標維持 0（舊行為）；補錯的話會員清單會把 B 的顧客掛到 A 的官方帳號底下。"""
        token = members.CURRENT_LINE_EVENT.set((self.account_id, self.tenant_id, self.uid))
        try:
            await members.ensure_member(self.pool, tenant_id=self.bare_tenant, channel="line", external_user_id=self.uid)
        finally:
            members.CURRENT_LINE_EVENT.reset(token)
        rows = await self._rows(self.bare_tenant)
        self.assertEqual([0], [r["channel_account_id"] for r in rows], f"別的品牌的帳號漏進來了：{rows}")

    async def test_a_failed_fetch_that_loses_the_insert_race_does_not_null_the_winner(self):
        """Codex r7：一列都沒有 → 抓失敗 → UPDATE 0 → 這時別的請求先插了有姓名的列 → 這邊的 INSERT 撞鍵。
        撞鍵的 ON CONFLICT 只能碰時間，不能拿 NULL 把人家剛寫好的姓名蓋掉。"""
        pool, tenant_id, uid, account_id = self.pool, self.tenant_id, self.uid, self.account_id

        class RacingConn:
            """UPDATE 真的回 0 之後，替「另一個請求」把有姓名的列插進去，再把 0 回給呼叫端。"""
            def __init__(self, conn):
                self._conn = conn

            def __getattr__(self, name):
                return getattr(self._conn, name)

            async def execute(self, sql, *args):
                result = await self._conn.execute(sql, *args)
                if sql.lstrip().startswith("UPDATE members SET profile_fetched_at") and result == "UPDATE 0":
                    await self._conn.execute(
                        "INSERT INTO members(tenant_id, channel, channel_account_id, external_user_id, display_name)"
                        " VALUES($1,'line',$2,$3,'王小明')", tenant_id, account_id, uid)
                return result

        class RacingPool:
            def acquire(self_inner):
                class _Ctx:
                    async def __aenter__(_s):
                        _s._real = pool.acquire()
                        return RacingConn(await _s._real.__aenter__())

                    async def __aexit__(_s, *exc):
                        return await _s._real.__aexit__(*exc)
                return _Ctx()

        conv = [{"tenant_id": tenant_id, "channel": "line", "external_user_id": uid}]
        with mock.patch.object(customer_profiles, "_fetch_sync", return_value=None):
            profiles = await customer_profiles.for_conversations(RacingPool(), conv)
        rows = await self._rows()
        self.assertEqual([("王小明", account_id)], [(r["display_name"], r["channel_account_id"]) for r in rows],
                         f"輸掉插入競賽的失敗請求把贏家的姓名清掉了：{rows}")
        # 回傳給頁面的也要是資料庫裡真正存的（贏家的姓名），不是這次抓到的空值（Codex r9 minor）
        self.assertEqual(("王小明", rows[0]["id"]),
                         (profiles[(tenant_id, "line", uid)]["display_name"], profiles[(tenant_id, "line", uid)]["member_id"]))

    async def test_a_failed_profile_fetch_keeps_the_existing_name(self):
        """Codex r6 F2：LINE 回 404／逾時時，不能把既有的姓名頭像清成 NULL。"""
        await members.ensure_member(self.pool, tenant_id=self.tenant_id, channel="line",
                                    external_user_id=self.uid, channel_account_id=self.account_id)
        async with self.pool.acquire() as conn:
            await conn.execute("UPDATE members SET display_name='王小明', picture_url='https://img.example/w.jpg', profile_fetched_at=NULL"
                               " WHERE tenant_id=$1 AND external_user_id=$2", self.tenant_id, self.uid)
        conv = [{"tenant_id": self.tenant_id, "channel": "line", "external_user_id": self.uid}]
        with mock.patch.object(customer_profiles, "_fetch_sync", return_value=None):
            profiles = await customer_profiles.for_conversations(self.pool, conv)
        rows = await self._rows()
        self.assertEqual([("王小明",)], [(r["display_name"],) for r in rows], "抓失敗把姓名清掉了")
        # 回傳給對話頁的那份也不能變成「LINE 顧客」（Codex r7 minor）
        got = profiles[(self.tenant_id, "line", self.uid)]
        self.assertEqual(("王小明", "https://img.example/w.jpg", rows[0]["id"]),
                         (got["display_name"], got["picture_url"], got["member_id"]), got)
        async with self.pool.acquire() as conn:
            self.assertIsNotNone(await conn.fetchval("SELECT profile_fetched_at FROM members WHERE tenant_id=$1 AND external_user_id=$2",
                                                     self.tenant_id, self.uid), "失敗仍要記抓取時間（負快取）")

    async def test_a_missing_token_keeps_the_cached_name_in_the_returned_profiles(self):
        """同一件事的另一個分支：品牌沒有 LINE token（沒帳號品牌）→ 負快取只記時間，回傳仍帶既有姓名。"""
        await members.ensure_member(self.pool, tenant_id=self.bare_tenant, channel="line", external_user_id=self.uid)
        async with self.pool.acquire() as conn:
            await conn.execute("UPDATE members SET display_name='王小明', profile_fetched_at=NULL"
                               " WHERE tenant_id=$1 AND external_user_id=$2", self.bare_tenant, self.uid)
        conv = [{"tenant_id": self.bare_tenant, "channel": "line", "external_user_id": self.uid}]
        with mock.patch.object(customer_profiles, "_fetch_sync", side_effect=AssertionError("沒 token 不該打 LINE")):
            profiles = await customer_profiles.for_conversations(self.pool, conv)
        self.assertEqual("王小明", profiles[(self.bare_tenant, "line", self.uid)]["display_name"])
        self.assertEqual([("王小明", 0)], [(r["display_name"], r["channel_account_id"]) for r in await self._rows(self.bare_tenant)])

    async def test_a_response_with_only_a_picture_keeps_the_name(self):
        """Codex r8 minor：LINE 回應只有 pictureUrl、沒有 displayName → 頭像更新、姓名留著；回傳值也一樣。"""
        await members.ensure_member(self.pool, tenant_id=self.tenant_id, channel="line",
                                    external_user_id=self.uid, channel_account_id=self.account_id)
        async with self.pool.acquire() as conn:
            await conn.execute("UPDATE members SET display_name='王小明', profile_fetched_at=NULL"
                               " WHERE tenant_id=$1 AND external_user_id=$2", self.tenant_id, self.uid)
        conv = [{"tenant_id": self.tenant_id, "channel": "line", "external_user_id": self.uid}]
        with mock.patch.object(customer_profiles, "_fetch_sync", return_value=b'{"pictureUrl": "https://img.example/p.jpg"}'):
            profiles = await customer_profiles.for_conversations(self.pool, conv)
        rows = await self._rows()
        async with self.pool.acquire() as conn:
            pic = await conn.fetchval("SELECT picture_url FROM members WHERE id=$1", rows[0]["id"])
        self.assertEqual([("王小明",)], [(r["display_name"],) for r in rows], "只回頭像的回應把姓名清掉了")
        self.assertEqual("https://img.example/p.jpg", pic)
        got = profiles[(self.tenant_id, "line", self.uid)]
        self.assertEqual(("王小明", "https://img.example/p.jpg"), (got["display_name"], got["picture_url"]))

    async def test_a_strangers_event_does_not_decide_a_new_persons_contact_row(self):
        """Codex r8 minor：同一件事走 customer_profiles.save_contact——helper 也要帶 userId，B 的留資列不掛 A 事件的帳號。"""
        other = f"U{uuid.uuid4().hex}"
        token = members.CURRENT_LINE_EVENT.set((self.account_id + 500, self.tenant_id, self.uid))
        try:
            self.assertTrue(await customer_profiles.save_contact(self.pool, self.tenant_id, "line", other, "0912345678"))
        finally:
            members.CURRENT_LINE_EVENT.reset(token)
        async with self.pool.acquire() as conn:
            accts = [r["channel_account_id"] for r in await conn.fetch(
                "SELECT channel_account_id FROM members WHERE tenant_id=$1 AND external_user_id=$2", self.tenant_id, other)]
        self.assertEqual([self.account_id], accts, f"B 的留資列被掛到 A 事件的帳號下：{accts}")

    async def test_two_rows_side_by_side_return_the_named_row(self):
        """Codex r10 minor：過渡期同一人兩列（舊列有姓名頭像、帳號列空白）——初讀快取、抓失敗回讀、只回頭像回讀，
        回傳的都要是有姓名那列（姓名／頭像／member_id 同列），不能是「LINE 顧客」連到空白列。"""
        async with self.pool.acquire() as conn:
            legacy = await conn.fetchval(
                "INSERT INTO members(tenant_id, channel, channel_account_id, external_user_id, display_name, picture_url, profile_fetched_at)"
                " VALUES($1,'line',0,$2,'王小明','https://img.example/old.jpg',NULL) RETURNING id", self.tenant_id, self.uid)
            await conn.execute(
                "INSERT INTO members(tenant_id, channel, channel_account_id, external_user_id, profile_fetched_at)"
                " VALUES($1,'line',$2,$3,NULL)", self.tenant_id, self.account_id, self.uid)
        conv = [{"tenant_id": self.tenant_id, "channel": "line", "external_user_id": self.uid}]
        key = (self.tenant_id, "line", self.uid)
        # 抓失敗：回讀要挑有姓名的舊列
        with mock.patch.object(customer_profiles, "_fetch_sync", return_value=None):
            got = (await customer_profiles.for_conversations(self.pool, conv))[key]
        self.assertEqual(("王小明", "https://img.example/old.jpg", legacy), (got["display_name"], got["picture_url"], got["member_id"]),
                         f"抓失敗後回傳了空白的帳號列：{got}")
        # 快取還新鮮（兩列都剛記過時間）：初讀也要挑有姓名的列
        got = (await customer_profiles.for_conversations(self.pool, conv))[key]
        self.assertEqual(("王小明", legacy), (got["display_name"], got["member_id"]), f"初讀快取挑到空白列：{got}")
        # 只回頭像：姓名仍來自有姓名的列
        async with self.pool.acquire() as conn:
            await conn.execute("UPDATE members SET profile_fetched_at=NULL WHERE tenant_id=$1 AND external_user_id=$2",
                               self.tenant_id, self.uid)
        with mock.patch.object(customer_profiles, "_fetch_sync", return_value=b'{"pictureUrl": "https://img.example/p2.jpg"}'):
            got = (await customer_profiles.for_conversations(self.pool, conv))[key]
        self.assertEqual(("王小明", "https://img.example/p2.jpg", legacy), (got["display_name"], got["picture_url"], got["member_id"]), got)

    async def test_consent_is_walled_by_tenant_when_the_caller_says_which_brand(self):
        """規格 v3 R-3：同意條款的 UPDATE 帶 tenant_id 時，別的品牌拿著同一個流水號寫不進去。"""
        mid = await members.ensure_member(self.pool, tenant_id=self.tenant_id, channel="line",
                                          external_user_id=self.uid, channel_account_id=self.account_id)
        self.assertFalse(await members.record_consent(self.pool, member_id=mid, version="v9", tenant_id=self.bare_tenant),
                         "別的品牌不該寫得進這一列")
        async with self.pool.acquire() as conn:
            self.assertIsNone(await conn.fetchval("SELECT consent_version FROM members WHERE id=$1", mid))
        self.assertTrue(await members.record_consent(self.pool, member_id=mid, version="v9", tenant_id=self.tenant_id))
        async with self.pool.acquire() as conn:
            self.assertEqual("v9", await conn.fetchval("SELECT consent_version FROM members WHERE id=$1", mid))
        # 沒帶 tenant_id 維持舊行為（既有呼叫端）
        self.assertTrue(await members.record_consent(self.pool, member_id=mid, version="v10"))

    async def test_a_strangers_event_does_not_decide_a_new_persons_account(self):
        """Codex r7 F1 殘留：context 是 A 的事件（帳號已換成舊的那個），對**一列都沒有**的 B 寫入、沒明確帶帳號——
        B 的新列不能掛在 A 事件的帳號下；退回這個品牌目前啟用的帳號（跟推播／旅程一樣的補法）。"""
        other = f"U{uuid.uuid4().hex}"
        token = members.CURRENT_LINE_EVENT.set((self.account_id + 500, self.tenant_id, self.uid))
        try:
            await members.record_event(self.pool, tenant_id=self.tenant_id, channel="line", external_user_id=other,
                                       event_type=members.PUSH)
        finally:
            members.CURRENT_LINE_EVENT.reset(token)
        async with self.pool.acquire() as conn:
            accts = [r["channel_account_id"] for r in await conn.fetch(
                "SELECT channel_account_id FROM members WHERE tenant_id=$1 AND external_user_id=$2", self.tenant_id, other)]
        self.assertEqual([self.account_id], accts, f"B 被掛到 A 事件的帳號下：{accts}")

    async def test_profile_cache_writes_onto_the_existing_legacy_row(self):
        """Codex r5 F2：只有舊 acct=0 列時，後台抓頭像／負快取要寫進那一列，不能多開一列真實帳號列（開了就不會再被接管）。"""
        async with self.pool.acquire() as conn:
            legacy_id = await conn.fetchval(
                "INSERT INTO members(tenant_id, channel, channel_account_id, external_user_id) VALUES($1,'line',0,$2) RETURNING id",
                self.tenant_id, self.uid)
        fake = json.dumps({"displayName": "舊列的人", "pictureUrl": "https://img.example/old.jpg"}).encode()
        conv = [{"tenant_id": self.tenant_id, "channel": "line", "external_user_id": self.uid}]
        with mock.patch.object(customer_profiles, "_fetch_sync", return_value=fake):
            await customer_profiles.for_conversations(self.pool, conv)
        rows = await self._rows()
        self.assertEqual([(legacy_id, 0, "舊列的人")], [(r["id"], r["channel_account_id"], r["display_name"]) for r in rows])
        async with self.pool.acquire() as conn:
            await conn.execute("UPDATE tenant_channels SET credentials='{}'::jsonb WHERE id=$1", self.account_id)
            await conn.execute("UPDATE members SET profile_fetched_at=NULL WHERE id=$1", legacy_id)
        await customer_profiles.for_conversations(self.pool, conv)
        rows = await self._rows()
        self.assertEqual([legacy_id], [r["id"] for r in rows], "負快取多開了一列")

    async def test_first_negative_cache_row_carries_a_fetch_time(self):
        """Codex r3 m1：沒 token 時第一次建立的負快取列也要有 profile_fetched_at，不然每開一頁都重選。"""
        async with self.pool.acquire() as conn:
            await conn.execute("UPDATE tenant_channels SET credentials='{}'::jsonb WHERE id=$1", self.account_id)
        conv = [{"tenant_id": self.tenant_id, "channel": "line", "external_user_id": self.uid}]
        await customer_profiles.for_conversations(self.pool, conv)
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow("SELECT channel_account_id, profile_fetched_at FROM members WHERE tenant_id=$1 AND external_user_id=$2",
                                      self.tenant_id, self.uid)
        self.assertIsNotNone(row, "負快取沒建列")
        self.assertEqual(self.account_id, row["channel_account_id"])
        self.assertIsNotNone(row["profile_fetched_at"], "第一次建立的負快取列沒有抓取時間")

    async def test_without_a_line_account_it_still_writes_zero(self):
        await customer_profiles.save_contact(self.pool, self.bare_tenant, "line", self.uid, "0912345678")
        self.assertEqual([0], [r["channel_account_id"] for r in await self._rows(self.bare_tenant)])
        await customer_profiles.save_contact(self.pool, self.tenant_id, "web", self.uid, "0912345678")
        async with self.pool.acquire() as conn:
            web = await conn.fetchval("SELECT channel_account_id FROM members WHERE tenant_id=$1 AND channel='web' AND external_user_id=$2",
                                      self.tenant_id, self.uid)
        self.assertEqual(0, web, "web 通道沒有帳號座標，維持 0")

    async def test_a_disabled_account_does_not_count(self):
        async with self.pool.acquire() as conn:
            await conn.execute("UPDATE tenant_channels SET is_active=FALSE WHERE id=$1", self.account_id)
            self.assertEqual(0, await customer_profiles.account_id_for(conn, self.tenant_id, "line"))
            await conn.execute("UPDATE tenant_channels SET is_active=TRUE WHERE id=$1", self.account_id)
            self.assertEqual(self.account_id, await customer_profiles.account_id_for(conn, self.tenant_id, "line"))


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
