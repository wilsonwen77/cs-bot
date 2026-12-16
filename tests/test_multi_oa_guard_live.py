"""一個品牌掛第二個 LINE 官方帳號時，資料庫要當場擋下來並說清楚原因。

守的是一種**不會報錯的錯**：sql/026 拿掉了 tenant_channels 的
UNIQUE (tenant_id, kind)，多帳號從此在資料庫層面是合法的；但 conversations
的唯一鍵仍是 (tenant_id, channel, external_user_id)，不含帳號座標，
而人工回覆取憑證的 JOIN（app/admin.py 的 _handoff_delivery_row）也沒有帳號條件。
於是第二個帳號掛上去的那一刻起，客服的每一則回覆都可能從另一個官方帳號寄出——
畫面顯示成功、顧客也收到了、沒有任何一行紅字。

這個檔案刻意跑真的 PostgreSQL，不用假 pool：要驗的是觸發器與唯一索引
**在資料庫裡真的擋不擋得住**，而假 pool 對 SQL 合不合法沒有任何意見
（2026-09-02 的教訓：sql/026 刪掉唯一約束讓後台憑證表單一次都存不進去，
1782 條全綠的測試沒有一條抓到）。
"""
import pathlib
import sys
import unittest
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import asyncpg  # noqa: E402

from db_isolated_schema import IsolatedSchemaTestCase  # noqa: E402

GUARD_MIGRATION = "040-single-line-account-guard.sql"
GUARD_TRIGGER = "tenant_channels_block_second_line_account_trg"
GUARD_INDEX = "tenant_channels_one_active_line_idx"


class SecondLineAccountGuardTests(IsolatedSchemaTestCase):
    WHAT = "多官方帳號擋板（sql/040）對真資料庫"
    PREFIX = "multioa"
    EXTRA_MIGRATIONS = (GUARD_MIGRATION,)

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            service_id = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"oa-{stamp}", f"多帳號服務 {stamp}")
            self.tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"oa-{stamp}", "多帳號品牌", service_id)
            self.other_tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"oa2-{stamp}", "另一個品牌", service_id)
        self.stamp = stamp

    # ------------------------------------------------------------ 造資料
    async def _add_line(self, tenant_id: int, suffix: str, *, active: bool = True) -> int:
        """掛一個 LINE 官方帳號。destination 各自不同，避免撞到 026 建的唯一索引——
        要證明的是「第二個帳號被擋」，不是「destination 重複被擋」。"""
        async with self.pool.acquire() as conn:
            return await conn.fetchval(
                "INSERT INTO tenant_channels(tenant_id, kind, credentials, is_active)"
                " VALUES($1,'line',jsonb_build_object("
                "   'destination', $2::text,"
                "   'channel_secret','s-'||$2::text,"
                "   'channel_token','t-'||$2::text), $3) RETURNING id",
                tenant_id, f"U{self.stamp}{suffix}", active)

    async def _active_line_count(self, tenant_id: int) -> int:
        async with self.pool.acquire() as conn:
            return await conn.fetchval(
                "SELECT count(*) FROM tenant_channels"
                " WHERE tenant_id=$1 AND kind='line' AND is_active", tenant_id)

    # -------------------------------------------------------------- allow
    async def test_the_first_line_account_goes_on_normally(self):
        """擋板不能擋到正常的第一個帳號——那是每個品牌都要做的事。"""
        await self._add_line(self.tenant_id, "a")
        self.assertEqual(await self._active_line_count(self.tenant_id), 1)

    async def test_rotating_credentials_on_the_only_account_still_works(self):
        """換 token、改 destination 都是同一列的 UPDATE，不該被自己擋住。

        觸發器裡那句 `id IS DISTINCT FROM NEW.id` 就是為了這條；
        少了它，唯一那個帳號從此改不動，等於把後台鎖死。
        """
        channel_id = await self._add_line(self.tenant_id, "a")
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE tenant_channels SET credentials = credentials"
                " || jsonb_build_object('channel_token','rotated') WHERE id=$1", channel_id)
            token = await conn.fetchval(
                "SELECT credentials->>'channel_token' FROM tenant_channels WHERE id=$1",
                channel_id)
        self.assertEqual(token, "rotated")

    async def test_a_second_account_may_be_staged_while_inactive(self):
        """停用中的第二列放行：先把新帳號的憑證存好、確認無誤再切換，
        比「只能在正式流量上直接換」安全。"""
        await self._add_line(self.tenant_id, "a")
        await self._add_line(self.tenant_id, "b", active=False)
        self.assertEqual(await self._active_line_count(self.tenant_id), 1)

    async def test_switching_accounts_works_when_the_old_one_is_retired_first(self):
        """錯誤訊息裡寫的那條路要真的走得通，否則它只是一句空話。"""
        old_id = await self._add_line(self.tenant_id, "a")
        new_id = await self._add_line(self.tenant_id, "b", active=False)
        async with self.pool.acquire() as conn:
            await conn.execute("UPDATE tenant_channels SET is_active=false WHERE id=$1", old_id)
            await conn.execute("UPDATE tenant_channels SET is_active=true WHERE id=$1", new_id)
        self.assertEqual(await self._active_line_count(self.tenant_id), 1)

    async def test_other_kinds_and_other_brands_are_untouched(self):
        """擋板只管「同一個品牌的 LINE」。網站通道、別的品牌都不受影響——
        擋過頭跟擋不住一樣是壞的。"""
        await self._add_line(self.tenant_id, "a")
        await self._add_line(self.other_tenant_id, "c")
        async with self.pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO tenant_channels(tenant_id, kind, credentials)"
                " VALUES($1,'web','{}'::jsonb)", self.tenant_id)
        self.assertEqual(await self._active_line_count(self.tenant_id), 1)
        self.assertEqual(await self._active_line_count(self.other_tenant_id), 1)

    # --------------------------------------------------------------- deny
    async def _expect_blocked(self, coro):
        with self.assertRaises(asyncpg.PostgresError) as caught:
            await coro
        return caught.exception

    async def test_a_second_active_account_is_refused_on_insert(self):
        """故意違規：品牌已經有一個啟用中的 LINE 帳號，再掛第二個。"""
        await self._add_line(self.tenant_id, "a")
        exc = await self._expect_blocked(self._add_line(self.tenant_id, "b"))
        self.assertEqual(exc.sqlstate, "LN001")
        self.assertIn("LINE_SECOND_ACCOUNT_BLOCKED", exc.message)
        # 擋下來還要真的沒寫進去——BEFORE 觸發器的意義就在這裡。
        self.assertEqual(await self._active_line_count(self.tenant_id), 1)

    async def test_reactivating_a_staged_account_is_refused_too(self):
        """繞路一：先存成停用、再改成啟用。UPDATE 也要擋，否則兩步就穿過去了。"""
        await self._add_line(self.tenant_id, "a")
        staged = await self._add_line(self.tenant_id, "b", active=False)
        async with self.pool.acquire() as conn:
            exc = await self._expect_blocked(
                conn.execute("UPDATE tenant_channels SET is_active=true WHERE id=$1", staged))
        self.assertEqual(exc.sqlstate, "LN001")
        self.assertEqual(await self._active_line_count(self.tenant_id), 1)

    async def test_the_refusal_says_why_and_what_to_do_next(self):
        """訊息要講清楚「為什麼現在不能掛」，不是只說「不允許」。

        看到這則錯誤的人多半是正在幫客戶開第二個官方帳號的營運或工程師。
        只寫「違反約束」的話，下一步通常是把約束拿掉——那正好把顧客推進
        「寄件人是另一個官方帳號而且沒有人會發現」的狀態。
        """
        await self._add_line(self.tenant_id, "a")
        exc = await self._expect_blocked(self._add_line(self.tenant_id, "b"))
        detail = exc.detail or ""
        hint = exc.hint or ""
        # 為什麼會錯：對話的鍵少了帳號座標
        self.assertIn("external_user_id", detail)
        self.assertIn("conversations", hint)
        # 錯了會怎樣：顧客收得到，但寄件人是別的帳號，而且不會報錯
        self.assertIn("寄件人是另一個官方帳號", detail)
        self.assertIn("不會有任何錯誤訊息", detail)
        # 下一步能做什麼：換帳號的臨時路 + 真正解開的條件
        self.assertIn("is_active", hint)
        self.assertIn("channel_account_id", hint)

    # -------------------------------------------------- 擋板本身有沒有裝上
    async def test_both_guard_objects_actually_exist(self):
        """索引與觸發器各有各的工作，少了任何一個這支遷移就只做了一半。

        索引：併發下的正確性，以及讓 scripts/preflight.py 看得見這支套了沒有
        （它認得索引，不認得觸發器）。
        觸發器：把原因講給人聽——唯一索引撞上去只會吐 duplicate key。
        """
        async with self.pool.acquire() as conn:
            indexes = {r["indexname"] for r in await conn.fetch(
                "SELECT indexname FROM pg_indexes WHERE schemaname=$1 AND tablename='tenant_channels'",
                self.schema)}
            triggers = {r["tgname"] for r in await conn.fetch(
                "SELECT t.tgname FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid"
                " WHERE c.relnamespace=$1::regnamespace AND NOT t.tgisinternal", self.schema)}
        self.assertIn(GUARD_INDEX, indexes)
        self.assertIn(GUARD_TRIGGER, triggers)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
