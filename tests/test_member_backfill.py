"""回填的測試：重點不是「補得進去」，是「重跑不會補第二次」。

事件表沒有唯一鍵，所以冪等完全靠程式自己。而回填這種事一定會被重跑——
跑到一半斷線、不確定上次有沒有成功、之後又匯了一批舊資料。
重跑會不會製造重複，是它敢不敢對正式資料執行的唯一問題。

第二重點是時間。回填若把 occurred_at 寫成現在，這些老顧客會全部變成
「剛剛才互動過」，喚回旅程一個都撈不到——時間軸有東西看了，判斷卻全錯，
那比不回填更糟。
"""
import pathlib
import sys
import unittest
import uuid
from datetime import datetime, timedelta, timezone

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from db_isolated_schema import IsolatedSchemaTestCase  # noqa: E402
from app import member_backfill, members  # noqa: E402


class MemberBackfillTests(IsolatedSchemaTestCase):
    WHAT = "既有對話回填成會員事件"
    PREFIX = "backfill"
    EXTRA_MIGRATIONS = ("033-backfill-source-index.sql",)

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        self.uid = f"U{uuid.uuid4().hex}"
        self.spoke_at = datetime.now(timezone.utc) - timedelta(days=40)
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"bf-{stamp}", f"回填測試服務 {stamp}")
            self.tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"bf-{stamp}", "回填測試品牌", sid)
            self.conversation_id = await conn.fetchval(
                """INSERT INTO conversations (tenant_id, channel, external_user_id)
                   VALUES ($1,'line',$2) RETURNING id""", self.tenant_id, self.uid)
            for i in range(3):
                await conn.execute(
                    """INSERT INTO messages (conversation_id, role, content, created_at)
                       VALUES ($1,'user',$2,$3)""",
                    self.conversation_id, f"第 {i} 句", self.spoke_at + timedelta(minutes=i))
            # 機器人自己說的話不是「這個人做了什麼」，不該進他的時間軸。
            await conn.execute(
                """INSERT INTO messages (conversation_id, role, content, created_at)
                   VALUES ($1,'assistant','您好',$2)""", self.conversation_id, self.spoke_at)

        self.member_id = await members.ensure_member(
            self.pool, tenant_id=self.tenant_id, channel="line", external_user_id=self.uid)

    async def _events(self) -> list[dict]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """SELECT event_type, source, occurred_at FROM member_events
                    WHERE member_id=$1 ORDER BY occurred_at""", self.member_id)
        return [dict(r) for r in rows]

    # ------------------------------------------------------ 預設不寫
    async def test_planning_writes_nothing(self):
        """事件會餵給旅程與貼標規則，也就是「誰會收到下一則訊息」。
        所以預設必須是只看不寫，跟群發那一側同一個理由。"""
        report = await member_backfill.run(self.pool, self.tenant_id)
        self.assertFalse(report["applied"])
        self.assertEqual(report["written"], 0)
        self.assertEqual(await self._events(), [], "預演竟然寫進去了")

    async def test_the_plan_counts_only_what_a_customer_said(self):
        report = await member_backfill.plan(self.pool, self.tenant_id)
        self.assertEqual(report["pending"], 3, "機器人講的話也被算進去了")
        self.assertEqual(report["people"], 1)

    # ------------------------------------------------------ 真的回填
    async def test_applying_creates_one_event_per_customer_message(self):
        report = await member_backfill.run(self.pool, self.tenant_id, apply=True)
        self.assertEqual(report["written"], 3)
        events = await self._events()
        self.assertEqual(len(events), 3)
        self.assertTrue(all(e["event_type"] == members.MESSAGE for e in events))

    async def test_the_event_keeps_the_time_the_customer_actually_spoke(self):
        """寫成現在的話，這些老顧客會全部變成「剛剛才互動過」，
        喚回旅程一個都撈不到——時間軸有東西看了，判斷卻全錯。"""
        await member_backfill.run(self.pool, self.tenant_id, apply=True)
        first = (await self._events())[0]["occurred_at"]
        self.assertLess(first, datetime.now(timezone.utc) - timedelta(days=30),
                        f"回填的時間是 {first}，不是顧客當初講話的時間")

    async def test_backfilled_events_are_labelled_so_they_can_be_undone(self):
        # 時間軸上回填與真實事件長得一樣。哪天發現算錯了，
        # 分得出來才刪得掉。
        await member_backfill.run(self.pool, self.tenant_id, apply=True)
        for event in await self._events():
            self.assertTrue(event["source"].startswith(member_backfill.SOURCE_PREFIX))

    # ------------------------------------------------ 冪等（這一組是重點）
    async def test_running_twice_short_circuits_before_touching_the_table(self):
        """注意這條**只**證明了短路：第二次預演算出 0 筆就直接返回。

        它看起來像在證明冪等，其實沒有——INSERT 那一句根本沒被執行到。
        真正的冪等要由下面那條負責。這個區別是 2026-09-04 做突變測試時
        才發現的：把 INSERT 的防重複拿掉，這條依然全綠。
        一條紅不起來的測試就是沒有測試，只是看起來有。
        """
        await member_backfill.run(self.pool, self.tenant_id, apply=True)
        second = await member_backfill.run(self.pool, self.tenant_id, apply=True)
        self.assertEqual(second["pending"], 0)
        self.assertEqual(second["written"], 0)
        self.assertEqual(len(await self._events()), 3)

    async def test_the_insert_itself_refuses_rows_it_already_wrote(self):
        """這條才是真的在測 INSERT 的冪等。

        做法是製造「確實有事情要做、但大部分已經做過了」的狀態：回填完
        再多一則新訊息，於是預演算出 1 筆、短路不會發生、INSERT 一定會跑。
        少了防重複的話，它會把先前那 3 筆連同新的一起再寫一次。

        這也是實務上唯一會出事的形狀——沒有人會在完全沒有新資料時重跑，
        會出事的都是「又匯了一批舊資料，順手再跑一次」。
        """
        await member_backfill.run(self.pool, self.tenant_id, apply=True)
        async with self.pool.acquire() as conn:
            await conn.execute(
                """INSERT INTO messages (conversation_id, role, content, created_at)
                   VALUES ($1,'user','後來又說了一句',$2)""",
                self.conversation_id, self.spoke_at + timedelta(days=1))

        report = await member_backfill.run(self.pool, self.tenant_id, apply=True)
        self.assertEqual(report["written"], 1,
                         "寫進去的筆數超過新增的那一筆，代表舊的被重寫了")
        self.assertEqual(len(await self._events()), 4, "同一句話被記了兩次")
        # 逐筆看 source：重複最明顯的形狀就是同一個 source 出現兩次。
        sources = [e["source"] for e in await self._events()]
        self.assertEqual(len(sources), len(set(sources)), f"有重複的事件來源：{sources}")

    # ---------------------------------------------------------- 品牌牆
    async def test_another_brands_conversations_are_not_touched(self):
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"bf2-{stamp}", f"隔壁服務 {stamp}")
            other_tenant = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"bf2-{stamp}", "隔壁品牌", sid)
            other_uid = f"U{uuid.uuid4().hex}"
            conv = await conn.fetchval(
                """INSERT INTO conversations (tenant_id, channel, external_user_id)
                   VALUES ($1,'line',$2) RETURNING id""", other_tenant, other_uid)
            await conn.execute(
                """INSERT INTO messages (conversation_id, role, content, created_at)
                   VALUES ($1,'user','隔壁的話',$2)""", conv, self.spoke_at)
        other_member = await members.ensure_member(
            self.pool, tenant_id=other_tenant, channel="line", external_user_id=other_uid)

        await member_backfill.run(self.pool, self.tenant_id, apply=True)
        async with self.pool.acquire() as conn:
            leaked = await conn.fetchval(
                "SELECT count(*) FROM member_events WHERE member_id=$1", other_member)
        self.assertEqual(leaked, 0, "指定了品牌，隔壁品牌的紀錄卻也被回填了")

    async def test_a_conversation_with_nobody_on_file_is_skipped_quietly(self):
        """有對話但沒有對應會員（例如網頁訪客尚未成為會員）不是錯誤，
        只是還沒有人可以掛。硬要建一個會員才是製造髒資料。"""
        async with self.pool.acquire() as conn:
            conv = await conn.fetchval(
                """INSERT INTO conversations (tenant_id, channel, external_user_id)
                   VALUES ($1,'web',$2) RETURNING id""", self.tenant_id, f"S{uuid.uuid4().hex}")
            await conn.execute(
                """INSERT INTO messages (conversation_id, role, content, created_at)
                   VALUES ($1,'user','路過問一句',$2)""", conv, self.spoke_at)
        report = await member_backfill.run(self.pool, self.tenant_id, apply=True)
        self.assertEqual(report["written"], 3, "沒有會員的對話也被硬掛上去了")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
