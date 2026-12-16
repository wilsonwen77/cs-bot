"""群發鏈路的真資料庫測試。

這一層的價值全在「擋得住」：群發送出去收不回來，而輕用量方案每月 200 則
且不可加購——一次手滑就是整個月。所以 deny 面遠比 allow 面重要。

特別要測的是狀態機的競態：兩個人同時按送出、排程與人工同時觸發，
「先讀再寫」會兩邊都通過檢查然後各送一次。那種錯誤在測試環境幾乎不會出現，
只在正式環境發生一次——而那一次顧客會收到兩則一樣的訊息。
"""
import pathlib
import sys
import unittest
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from db_isolated_schema import IsolatedSchemaTestCase  # noqa: E402
from app import broadcast, line_messages, members, segments  # noqa: E402


class BroadcastTests(IsolatedSchemaTestCase):
    WHAT = "群發鏈路（分眾 → 訊息 → 預估 → 審核 → 送出）"
    PREFIX = "broadcast"
    # 標籤條件的往返測試要用 member_tags／member_tag_links。
    EXTRA_MIGRATIONS = ("024-member-tags.sql", "030-broadcast-campaigns.sql")

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"bc-{stamp}", f"群發測試服務 {stamp}")
            self.tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"bc-{stamp}", "群發測試品牌", sid)
        self.criteria = segments.Criteria(tenant_id=self.tenant_id)
        self.messages = line_messages.as_request(
            line_messages.image_with_text("https://x.tw/a.jpg", "秋季保養提醒"))

    async def _people(self, count: int) -> None:
        for _ in range(count):
            await members.ensure_member(
                self.pool, tenant_id=self.tenant_id, channel="line",
                external_user_id=f"U{uuid.uuid4().hex}")

    async def _campaign(self, **overrides) -> int:
        kwargs = dict(tenant_id=self.tenant_id, name="秋季保養", criteria=self.criteria,
                      messages=self.messages, created_by="tester")
        kwargs.update(overrides)
        return await broadcast.create_campaign(self.pool, **kwargs)

    # ------------------------------------------------------- 成本要先算
    def test_multiple_objects_in_one_request_cost_the_same_as_one(self):
        """直覺會以為三個 object 要三倍錢，然後有人為了省錢拆成三次發——
        那才是真的三倍。官方明文：同一 request 的多個 object 不加價。"""
        one = broadcast.estimate_cost(100, message_objects=1)
        three = broadcast.estimate_cost(100, message_objects=3)
        self.assertEqual(one.quota_cost, three.quota_cost)
        self.assertEqual(one.quota_cost, 100, "成本是人數，不是訊息則數")

    def test_a_group_below_the_narrowcast_floor_is_flagged_not_blocked(self):
        """低於 50 人不是錯誤，是要改用逐一推播——這件事要講清楚而不是擋下來。"""
        estimate = broadcast.estimate_cost(10, message_objects=1)
        self.assertFalse(estimate.narrowcast_ready)
        self.assertTrue(any("50" in w for w in estimate.warnings))

    def test_an_oversized_batch_is_warned_about(self):
        """沒有上限時，一個寫錯的分眾條件可以在三秒內燒光整個月的額度。"""
        estimate = broadcast.estimate_cost(
            broadcast.MAX_RECIPIENTS_PER_RUN + 1, message_objects=1)
        self.assertTrue(any("分批" in w for w in estimate.warnings))

    # --------------------------------------------------------- 建立草稿
    async def test_a_draft_touches_nobody(self):
        await self._people(3)
        campaign_id = await self._campaign()
        preview = await broadcast.preview_campaign(self.pool, campaign_id)
        self.assertEqual(preview["status"], broadcast.DRAFT)
        self.assertEqual(preview["estimate"]["recipients"], 3)
        self.assertEqual(preview["estimate"]["quota_cost"], 3)

    async def test_a_campaign_without_a_name_is_refused(self):
        with self.assertRaises(broadcast.BroadcastError):
            await self._campaign(name="   ")

    async def test_a_campaign_without_content_is_refused(self):
        with self.assertRaises(broadcast.BroadcastError):
            await self._campaign(messages=[])

    async def test_a_criteria_from_another_brand_is_refused(self):
        """分眾條件裡的 tenant 才是真正決定發給誰的那個——
        這不是防呆，是防越權。"""
        with self.assertRaises(broadcast.BroadcastError):
            await self._campaign(criteria=segments.Criteria(tenant_id=self.tenant_id + 9999))

    # ----------------------------------------------------------- 審核閘
    async def test_sending_requires_approval_first(self):
        campaign_id = await self._campaign()
        claimed = await broadcast.claim_for_sending(self.pool, campaign_id)
        self.assertFalse(claimed, "還沒審核就搶到送出權——審核閘沒作用")

    async def test_an_approved_campaign_can_be_claimed_once_only(self):
        """兩個人同時按送出、或排程與人工同時觸發時，
        先讀再寫會兩邊都通過檢查然後各送一次。"""
        await self._people(2)
        campaign_id = await self._campaign()
        await broadcast.approve(self.pool, campaign_id, "wilson")
        first = await broadcast.claim_for_sending(self.pool, campaign_id)
        second = await broadcast.claim_for_sending(self.pool, campaign_id)
        self.assertTrue(first)
        self.assertFalse(second, "同一檔被搶走兩次——顧客會收到兩則一樣的訊息")

    async def _finish_with(self, campaign_id: int, *, delivered: int, stuck: int) -> dict:
        """讓一檔活動走完「搶鎖 → 有人成功有人失敗 → 結案」，回傳結案後的那一列。

        直接寫 broadcast_deliveries 而不是跑整個送出流程：這裡要測的是
        finish() 怎麼判狀態，而不是送出層怎麼跑。
        """
        await broadcast.approve(self.pool, campaign_id, "wilson")
        self.assertTrue(await broadcast.claim_for_sending(self.pool, campaign_id))
        async with self.pool.acquire() as conn:
            ids = [r["id"] for r in await conn.fetch(
                "SELECT id FROM members WHERE tenant_id=$1 ORDER BY id", self.tenant_id)]
            for member_id, status in zip(
                    ids, ["ok"] * delivered + ["failed"] * stuck):
                await conn.execute(
                    "INSERT INTO broadcast_deliveries (campaign_id, member_id, status)"
                    " VALUES ($1,$2,$3)", campaign_id, member_id, status)
        await broadcast.finish(self.pool, campaign_id)
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT status, sent_count, failed_count, last_error"
                " FROM broadcast_campaigns WHERE id=$1", campaign_id)
        return dict(row)

    async def test_a_campaign_with_nobody_left_behind_is_finished_and_locked(self):
        """全部送達才是「完成」，而完成的活動不能再被搶去送一次。"""
        await self._people(2)
        campaign_id = await self._campaign()
        row = await self._finish_with(campaign_id, delivered=2, stuck=0)
        self.assertEqual(row["status"], broadcast.SENT)
        self.assertEqual((row["sent_count"], row["failed_count"]), (2, 0))
        self.assertFalse(await broadcast.claim_for_sending(self.pool, campaign_id),
                         "已完成的活動被搶去再送一次——顧客會收到兩則")

    async def test_a_campaign_that_still_has_people_stuck_is_not_called_sent(self):
        """狀態要說實話：還有人沒收到就不是「完成」。

        寫成完成的代價不只是難看——sent 搶不到送出權，於是這一檔變成
        「看起來已送出、實際沒送到、而且不能重送」，只能整檔重建。
        """
        await self._people(3)
        campaign_id = await self._campaign()
        row = await self._finish_with(campaign_id, delivered=0, stuck=3)
        self.assertEqual(row["status"], broadcast.FAILED)
        self.assertEqual((row["sent_count"], row["failed_count"]), (0, 3))
        self.assertTrue(row["last_error"], "沒送到卻沒留下任何痕跡")
        self.assertTrue(await broadcast.claim_for_sending(self.pool, campaign_id),
                        "沒送完的活動搶不到送出權，等於整檔作廢")

    async def test_a_partly_delivered_campaign_can_be_claimed_again(self):
        """部分成功也要能重送——重送只補沒收到的人，這一層由送出層負責。"""
        await self._people(3)
        campaign_id = await self._campaign()
        row = await self._finish_with(campaign_id, delivered=2, stuck=1)
        self.assertEqual(row["status"], broadcast.FAILED)
        self.assertEqual((row["sent_count"], row["failed_count"]), (2, 1))
        self.assertTrue(await broadcast.claim_for_sending(self.pool, campaign_id))

    async def test_a_cancelled_campaign_cannot_be_claimed(self):
        """取消是人做的決定，不是送壞——不能被重送這條路繞過去。"""
        campaign_id = await self._campaign()
        await broadcast.cancel(self.pool, campaign_id, "文案要重寫")
        self.assertFalse(await broadcast.claim_for_sending(self.pool, campaign_id))

    async def test_giving_up_on_a_failed_campaign_closes_it_for_good(self):
        """人有權決定不補送。沒有這條路的話，送壞的活動會永遠停在
        「可重送」，清單上永遠有一筆待辦——然後大家學會忽略它。"""
        await self._people(2)
        campaign_id = await self._campaign()
        await self._finish_with(campaign_id, delivered=1, stuck=1)
        await broadcast.cancel(self.pool, campaign_id, "那批文案已經過時了")
        preview = await broadcast.preview_campaign(self.pool, campaign_id)
        self.assertEqual(preview["status"], broadcast.CANCELLED)
        self.assertFalse(await broadcast.claim_for_sending(self.pool, campaign_id),
                         "放棄之後還能被搶去補送")

    async def test_approving_twice_is_refused(self):
        campaign_id = await self._campaign()
        await broadcast.approve(self.pool, campaign_id, "wilson")
        with self.assertRaises(broadcast.BroadcastError):
            await broadcast.approve(self.pool, campaign_id, "wilson")

    # ------------------------------------------------------------- 取消
    async def test_a_draft_can_be_cancelled(self):
        campaign_id = await self._campaign()
        await broadcast.cancel(self.pool, campaign_id, "文案要重寫")
        preview = await broadcast.preview_campaign(self.pool, campaign_id)
        self.assertEqual(preview["status"], broadcast.CANCELLED)

    async def test_a_campaign_already_sending_cannot_be_cancelled(self):
        """送出去的訊息收不回來——這時候假裝可以取消比不能取消更糟。"""
        campaign_id = await self._campaign()
        await broadcast.approve(self.pool, campaign_id, "wilson")
        await broadcast.claim_for_sending(self.pool, campaign_id)
        with self.assertRaises(broadcast.BroadcastError) as caught:
            await broadcast.cancel(self.pool, campaign_id, "反悔了")
        self.assertIn("收不回來", str(caught.exception))

    # --------------------------------------------- 名單在送出當下才解析
    async def test_the_recipient_list_is_resolved_at_send_time(self):
        """存條件不是存名單：從建立到送出中間有人封鎖了，
        存名單的話會發給「上週符合的人」，而其中有人已經明確說不想再收到。
        """
        await self._people(3)
        campaign_id = await self._campaign()
        # 建立之後才封鎖一位
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE members SET is_blocked=TRUE WHERE tenant_id=$1"
                " AND id=(SELECT min(id) FROM members WHERE tenant_id=$1)", self.tenant_id)
        recipients = await broadcast.recipients_for(self.pool, campaign_id)
        self.assertEqual(len(recipients), 2, "封鎖的人仍然在名單裡——名單被凍結了")

    # ------------------------------------------------------- 重送保護
    async def test_the_same_person_cannot_be_delivered_twice_in_one_campaign(self):
        """狀態機若有漏洞，資料庫這一層要擋住——這是最後一道。"""
        await self._people(1)
        campaign_id = await self._campaign()
        async with self.pool.acquire() as conn:
            member_id = await conn.fetchval(
                "SELECT id FROM members WHERE tenant_id=$1 LIMIT 1", self.tenant_id)
            await conn.execute(
                "INSERT INTO broadcast_deliveries (campaign_id, member_id, status)"
                " VALUES ($1,$2,'ok')", campaign_id, member_id)
            with self.assertRaises(Exception):
                await conn.execute(
                    "INSERT INTO broadcast_deliveries (campaign_id, member_id, status)"
                    " VALUES ($1,$2,'ok')", campaign_id, member_id)

    # ------------------------------------------- 條件存檔再讀回的往返
    async def test_tag_conditions_survive_the_round_trip(self):
        """條件存成 JSON 再讀回來時，tuple 會變成 list。

        分眾代理（2026-09-05）指出的殘留：`_criteria_as_dict` 用 vars() 全欄位
        序列化，新加的標籤條件自動被存進去，但沒有人驗過「存檔→讀回→再查詢」
        這一趟。型別悄悄從 tuple 變 list，而查詢若對型別敏感就會安靜地少發或多發人。
        少發沒人會發現，多發則是打擾了不該打擾的人。
        """
        async with self.pool.acquire() as conn:
            tag_id = await conn.fetchval(
                "INSERT INTO member_tags (tenant_id, slug, name, category)"
                " VALUES ($1,'vip','大戶','manual') RETURNING id", self.tenant_id)
        vip = await members.ensure_member(
            self.pool, tenant_id=self.tenant_id, channel="line",
            external_user_id=f"U{uuid.uuid4().hex}")
        await members.ensure_member(
            self.pool, tenant_id=self.tenant_id, channel="line",
            external_user_id=f"U{uuid.uuid4().hex}")
        async with self.pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO member_tag_links (member_id, tag_id, source)"
                " VALUES ($1,$2,'test')", vip, tag_id)

        campaign_id = await broadcast.create_campaign(
            self.pool, tenant_id=self.tenant_id, name="VIP 專屬",
            criteria=segments.Criteria(tenant_id=self.tenant_id, any_tags=("vip",)),
            messages=self.messages, created_by="tester")

        preview = await broadcast.preview_campaign(self.pool, campaign_id)
        self.assertEqual(preview["estimate"]["recipients"], 1,
                         "讀回來的標籤條件沒生效——存檔往返把條件弄丟了")
        recipients = await broadcast.recipients_for(self.pool, campaign_id)
        self.assertEqual([r["id"] for r in recipients], [vip])

    async def test_a_missing_campaign_says_so(self):
        with self.assertRaises(broadcast.BroadcastError):
            await broadcast.preview_campaign(self.pool, 999999)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
