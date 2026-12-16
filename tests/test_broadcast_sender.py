"""送出層的測試：這裡測的不是「送得出去」，是「送不出去」。

訊息送出去收不回來，輕用量一個月 200 則不可加購。所以這個模組的價值
全在三道鎖，而測試的工作就是證明那三道鎖真的鎖著——尤其是
「dry-run 一則都沒送」這一條：它必須用「假的送出函式被呼叫了幾次」來證明，
而不是相信註解說它沒送。

團隊 2026-09-05 保留了第一則真實推播的收件人指定權，
`allow_list` 就是那句話的機械化——沒有名單，程式送不出去。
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

# 送出測試一律把「現在」釘在台北白天。
#
# 不打擾時段是 21:00–08:00（app/message_personalize.py，UT 照護場景的真實需求）。
# 這些測試原本讀牆上時鐘，於是每天晚上九點過後，凡是「預期真的送出」的案例
# 全部轉紅——2026-09-05 深夜實測 14 條，理由欄寫著
# 「現在是台北時間 00:18，落在 21:00–08:00 的不打擾時段」。
# 白天跑會全綠，所以它看起來像偶發，其實是準時的。
#
# 06:00 UTC ＝ 台北 14:00，離兩端各六小時，換日光節約或改時段都不會誤傷。
DAYTIME = datetime(2026, 9, 4, 6, 0, tzinfo=timezone.utc)
from app import broadcast, broadcast_sender, line_messages, members, segments  # noqa: E402


class FakePush:
    """記下每一次呼叫。dry-run 的證明就靠它的 calls 是空的。"""

    def __init__(self, succeed=True):
        self.calls: list[tuple[str, list]] = []
        self.succeed = succeed

    async def __call__(self, user_id: str, messages: list, token: str) -> bool:
        self.calls.append((user_id, messages))
        if isinstance(self.succeed, Exception):
            raise self.succeed
        return self.succeed


class SelectivePush(FakePush):
    """指定哪些人會送失敗。

    用 userId 指定而不是靠「第幾次呼叫」：收件人的順序是分眾查詢決定的，
    測試不該假設它，否則哪天索引一換，測到的就是另一個人。
    """

    def __init__(self, failing):
        super().__init__()
        self.failing = set(failing)

    async def __call__(self, user_id: str, messages: list, token: str) -> bool:
        self.calls.append((user_id, messages))
        return user_id not in self.failing


class BroadcastSenderTests(IsolatedSchemaTestCase):
    WHAT = "群發送出（三道鎖）"
    PREFIX = "bc_send"
    EXTRA_MIGRATIONS = ("024-member-tags.sql", "030-broadcast-campaigns.sql")

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"snd-{stamp}", f"送出測試服務 {stamp}")
            self.tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"snd-{stamp}", "送出測試品牌", sid)
        self.messages = line_messages.as_request(line_messages.text_message("秋季保養提醒"))
        self.uids = [f"U{uuid.uuid4().hex}" for _ in range(3)]
        for uid in self.uids:
            await members.ensure_member(
                self.pool, tenant_id=self.tenant_id, channel="line", external_user_id=uid)

    async def _campaign(self, *, approved=True) -> int:
        campaign_id = await broadcast.create_campaign(
            self.pool, tenant_id=self.tenant_id, name="秋季保養",
            criteria=segments.Criteria(tenant_id=self.tenant_id),
            messages=self.messages, created_by="tester")
        if approved:
            await broadcast.approve(self.pool, campaign_id, "wilson")
        return campaign_id

    async def _deliveries(self, campaign_id: int) -> list[dict]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT status, reason FROM broadcast_deliveries WHERE campaign_id=$1",
                campaign_id)
        return [dict(r) for r in rows]

    async def _campaign_row(self, campaign_id: int) -> dict:
        """回傳的 report 說的是「這一輪發生了什麼」，campaign 這一列說的是
        「這一檔現在是什麼狀態」。後台看的、能不能重送看的都是後者，
        所以斷言要查資料庫——只斷言 report 的測試，正是漏掉這個洞的原因。"""
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT status, sent_count, failed_count, last_error"
                " FROM broadcast_campaigns WHERE id=$1", campaign_id)
        return dict(row)

    # ------------------------------------------------ 鎖一：dry-run 預設
    async def test_a_dry_run_sends_absolutely_nothing(self):
        """證明方式是「假的送出函式一次都沒被呼叫」，不是相信註解。"""
        campaign_id = await self._campaign()
        push = FakePush()
        report = await broadcast_sender.send_campaign(
            self.pool, campaign_id, allow_list=self.uids, push=push, now=DAYTIME)
        self.assertEqual(push.calls, [], "dry-run 竟然真的送出去了")
        self.assertFalse(report.applied)
        self.assertEqual(report.planned, 3)
        self.assertEqual(report.quota_used, 0)
        self.assertEqual(await self._deliveries(campaign_id), [],
                         "dry-run 不該寫任何送達紀錄")

    async def test_a_dry_run_leaves_the_campaign_still_approved(self):
        """預演不能把活動推進狀態機——否則預演一次就再也送不出去了。"""
        campaign_id = await self._campaign()
        await broadcast_sender.send_campaign(
            self.pool, campaign_id, allow_list=self.uids, push=FakePush(), now=DAYTIME)
        preview = await broadcast.preview_campaign(self.pool, campaign_id)
        self.assertEqual(preview["status"], broadcast.APPROVED)

    # ---------------------------------------------- 鎖二：允許名單必填
    async def test_an_empty_allow_list_is_refused_not_treated_as_everyone(self):
        """「忘記填」與「故意要發給全部」在程式裡長得一模一樣，
        而猜錯的代價不可逆。"""
        campaign_id = await self._campaign()
        push = FakePush()
        with self.assertRaises(broadcast.BroadcastError) as caught:
            await broadcast_sender.send_campaign(
                self.pool, campaign_id, allow_list=[], apply=True, push=push, now=DAYTIME)
        self.assertIn("必須明確列出", str(caught.exception))
        self.assertEqual(push.calls, [])

    async def test_only_the_intersection_of_segment_and_allow_list_is_sent(self):
        """分眾算出三人、允許名單只有一人，就只發那一人——
        這一層在正常運作時是多餘的，但在條件寫錯那一次會救命。"""
        campaign_id = await self._campaign()
        push = FakePush()
        report = await broadcast_sender.send_campaign(
            self.pool, campaign_id, allow_list=[self.uids[0]], apply=True, push=push, now=DAYTIME)
        self.assertEqual(len(push.calls), 1)
        self.assertEqual(push.calls[0][0], self.uids[0])
        self.assertEqual(report.sent, 1)
        self.assertEqual(report.quota_used, 1)

    async def test_someone_on_the_allow_list_but_not_in_the_segment_is_not_sent(self):
        """允許名單不是繞過分眾的後門——封鎖的人仍然不會收到。"""
        campaign_id = await self._campaign()
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE members SET is_blocked=TRUE WHERE external_user_id=$1", self.uids[0])
        push = FakePush()
        await broadcast_sender.send_campaign(
            self.pool, campaign_id, allow_list=[self.uids[0]], apply=True, push=push, now=DAYTIME)
        self.assertEqual(push.calls, [], "封鎖的人靠允許名單就收到訊息了")

    # ------------------------------------------------ 鎖三：要先被審核
    async def test_an_unapproved_campaign_cannot_be_sent(self):
        campaign_id = await self._campaign(approved=False)
        push = FakePush()
        with self.assertRaises(broadcast.BroadcastError):
            await broadcast_sender.send_campaign(
                self.pool, campaign_id, allow_list=self.uids, apply=True, push=push, now=DAYTIME)
        self.assertEqual(push.calls, [])

    async def test_a_campaign_cannot_be_sent_twice(self):
        """第二次搶不到鎖——顧客不會收到兩則，額度不會被扣兩次。"""
        campaign_id = await self._campaign()
        first = FakePush()
        await broadcast_sender.send_campaign(
            self.pool, campaign_id, allow_list=self.uids, apply=True, push=first, now=DAYTIME)
        second = FakePush()
        with self.assertRaises(broadcast.BroadcastError):
            await broadcast_sender.send_campaign(
                self.pool, campaign_id, allow_list=self.uids, apply=True, push=second, now=DAYTIME)
        self.assertEqual(second.calls, [])

    # --------------------------------------------------------- 疲勞控制
    async def test_someone_contacted_today_is_skipped_with_a_reason(self):
        """之後「為什麼他沒收到」一定會被問，reason 欄是唯一答得出來的地方。"""
        earlier = await self._campaign()
        await broadcast_sender.send_campaign(
            self.pool, earlier, allow_list=[self.uids[0]], apply=True, push=FakePush(), now=DAYTIME)

        later = await self._campaign()
        push = FakePush()
        report = await broadcast_sender.send_campaign(
            self.pool, later, allow_list=self.uids, apply=True, push=push,
            now=DAYTIME)
        self.assertEqual(report.skipped, 1)
        self.assertEqual(len(push.calls), 2, "只有今天已經被打擾過的那位該被跳過")
        skipped = [d for d in await self._deliveries(later) if d["status"] == "skipped"]
        self.assertEqual(len(skipped), 1)
        self.assertTrue(skipped[0]["reason"], "跳過了卻沒留原因")

    async def test_each_person_gets_their_own_name_not_the_placeholder(self):
        """稿子裡的 {{會員姓名}} 必須在送出前被換掉。

        沒有這一步，顧客收到的是「您好，{{會員姓名}}」——那比完全不個人化
        更難看，而且在測試環境不容易發現，因為預覽看的是稿子本身。
        """
        async with self.pool.acquire() as conn:
            await conn.execute("UPDATE members SET display_name=$2 WHERE external_user_id=$1",
                               self.uids[0], "王小明")

        campaign_id = await broadcast.create_campaign(
            self.pool, tenant_id=self.tenant_id, name="點名",
            criteria=segments.Criteria(tenant_id=self.tenant_id),
            messages=line_messages.as_request(
                line_messages.text_message("{{會員姓名}}您好，秋季保養開始了")),
            created_by="tester")
        await broadcast.approve(self.pool, campaign_id, "wilson")

        push = FakePush()
        await broadcast_sender.send_campaign(
            self.pool, campaign_id, allow_list=self.uids[:2], apply=True, push=push, now=DAYTIME)

        sent = {call[0]: call[1][0]["text"] for call in push.calls}
        self.assertIn("王小明您好", sent[self.uids[0]])
        # 沒有名字的人不能收到空白或原樣的變數，要用得通的替代字。
        self.assertNotIn("{{", sent[self.uids[1]])
        self.assertTrue(sent[self.uids[1]].startswith("您好"),
                        f"查無姓名時句子不通順：{sent[self.uids[1]]}")

    async def test_a_message_sent_by_a_journey_also_counts_as_a_disturbance(self):
        """旅程發的訊息不寫送達表，只寫事件流。

        原本疲勞控制只看送達表，於是同一個人可以同一天收到旅程一則加群發一則，
        而兩支程式各自都覺得自己守規矩。這條測試就是那個破口——
        先用旅程的方式（只寫事件）打擾他一次，群發這邊必須看得見。
        """
        await members.record_event(
            self.pool, tenant_id=self.tenant_id, channel="line",
            external_user_id=self.uids[0], event_type=members.PUSH,
            source="journey:welcome")

        campaign_id = await self._campaign()
        push = FakePush()
        report = await broadcast_sender.send_campaign(
            self.pool, campaign_id, allow_list=self.uids, apply=True, push=push,
            now=DAYTIME)
        self.assertEqual(report.skipped, 1, "旅程剛打擾過的人，群發又發了一次")
        sent_to = {call[0] for call in push.calls}
        self.assertNotIn(self.uids[0], sent_to)

    async def test_the_dry_run_reports_who_would_be_skipped(self):
        """預演與實際要算得一樣——不一致的預演比沒有預演更危險。"""
        earlier = await self._campaign()
        await broadcast_sender.send_campaign(
            self.pool, earlier, allow_list=[self.uids[0]], apply=True, push=FakePush(), now=DAYTIME)
        later = await self._campaign()
        report = await broadcast_sender.send_campaign(
            self.pool, later, allow_list=self.uids, push=FakePush(), now=DAYTIME)
        self.assertEqual(report.skipped, 1)
        self.assertFalse(report.applied)

    # ------------------------------------------------------- 失敗處理
    async def test_one_failure_does_not_stop_the_others(self):
        """這是群發不是交易：一個人送不到，其他人照樣要收到。"""
        campaign_id = await self._campaign()

        class FlakyPush(FakePush):
            async def __call__(self, user_id, messages, token):
                self.calls.append((user_id, messages))
                if len(self.calls) == 1:
                    raise RuntimeError("LINE 連線逾時")
                return True

        push = FlakyPush()
        report = await broadcast_sender.send_campaign(
            self.pool, campaign_id, allow_list=self.uids, apply=True, push=push, now=DAYTIME)
        self.assertEqual(report.failed, 1)
        self.assertEqual(report.sent, 2)
        self.assertEqual(len(push.calls), 3, "第一個失敗之後就不試了")
        failed = [d for d in await self._deliveries(campaign_id) if d["status"] == "failed"]
        self.assertEqual(len(failed), 1)
        self.assertIn("逾時", failed[0]["reason"])

    async def test_an_api_refusal_is_recorded_as_failed_not_sent(self):
        campaign_id = await self._campaign()
        report = await broadcast_sender.send_campaign(
            self.pool, campaign_id, allow_list=self.uids, apply=True,
            push=FakePush(succeed=False), now=DAYTIME)
        self.assertEqual(report.sent, 0)
        self.assertEqual(report.failed, 3)
        self.assertEqual(report.quota_used, 0, "沒送成功不該算進用掉的額度")

    # ------------------------------------------- 送壞了：狀態與重送
    #
    # 這一段測的是「回傳的 report 之外」的東西。原本的失敗測試只斷言
    # report.sent／report.failed，於是 campaign 這一列被寫成 sent、
    # 後台顯示「完成」、而 sent 又搶不到送出權——0 人收到、不能重送、
    # 只能整檔重建，一路綠燈開過去。所以底下每一條都查資料庫。

    async def test_a_campaign_that_failed_for_everyone_is_not_marked_sent(self):
        """全部失敗卻寫成「完成」，是後台會照著它做錯決定的那種錯。"""
        campaign_id = await self._campaign()
        report = await broadcast_sender.send_campaign(
            self.pool, campaign_id, allow_list=self.uids, apply=True,
            push=FakePush(succeed=False), now=DAYTIME)
        self.assertEqual((report.sent, report.failed), (0, 3))

        row = await self._campaign_row(campaign_id)
        self.assertEqual(row["status"], broadcast.FAILED,
                         "0 人收到卻被標成已送出")
        self.assertEqual(row["sent_count"], 0)
        self.assertEqual(row["failed_count"], 3)
        self.assertTrue(row["last_error"], "失敗了卻沒在活動上留下任何痕跡")

    async def test_a_campaign_that_failed_for_everyone_can_be_sent_again(self):
        """失敗不能等於作廢：LINE 抽風五分鐘不該讓一檔活動要重建。"""
        campaign_id = await self._campaign()
        await broadcast_sender.send_campaign(
            self.pool, campaign_id, allow_list=self.uids, apply=True,
            push=FakePush(succeed=False), now=DAYTIME)

        retry = FakePush()
        report = await broadcast_sender.send_campaign(
            self.pool, campaign_id, allow_list=self.uids, apply=True, push=retry, now=DAYTIME)
        self.assertEqual(len(retry.calls), 3, "重送搶不到送出權，三個人都沒補到")
        self.assertEqual(report.sent, 3)

        row = await self._campaign_row(campaign_id)
        self.assertEqual(row["status"], broadcast.SENT)
        self.assertEqual(row["sent_count"], 3, "補送成功了，帳面卻沒補回來")
        self.assertEqual(row["failed_count"], 0)
        self.assertTrue(row["last_error"],
                        "重送成功不代表上一次的失敗沒發生過，痕跡不該被清掉")
        self.assertEqual(
            sorted(d["status"] for d in await self._deliveries(campaign_id)),
            ["ok", "ok", "ok"], "送達表停在 failed，第三次重送會再打擾他們一次")

    async def test_a_resend_never_reaches_someone_who_already_got_it(self):
        """重送只補沒收到的人。

        訊息送出去收不回來，而重複打擾會導致封鎖、封鎖不可逆——
        為了補一個沒收到的人而把已經收到的兩個人再敲一次，是穩賠的交易。

        疲勞控制在這條測試裡被刻意放寬到 99：不放寬的話，那兩個人本來就會
        因為「今天已經被打擾過」而被跳過，於是測試會綠得很漂亮，
        但證明的是疲勞控制，不是重送保護。
        """
        campaign_id = await self._campaign()
        unlucky = self.uids[0]
        first = SelectivePush({unlucky})
        loose = {"max_per_day": 99, "max_per_week": 99}
        report = await broadcast_sender.send_campaign(
            self.pool, campaign_id, allow_list=self.uids, apply=True, push=first, **loose, now=DAYTIME)
        self.assertEqual((report.sent, report.failed), (2, 1))
        self.assertEqual((await self._campaign_row(campaign_id))["status"],
                         broadcast.FAILED)

        second = FakePush()
        again = await broadcast_sender.send_campaign(
            self.pool, campaign_id, allow_list=self.uids, apply=True, push=second, **loose, now=DAYTIME)
        self.assertEqual([call[0] for call in second.calls], [unlucky],
                         "已經收到的人在重送時又被推了一次")
        self.assertEqual(again.sent, 1)
        self.assertEqual(again.skipped, 2)

        row = await self._campaign_row(campaign_id)
        self.assertEqual(row["status"], broadcast.SENT)
        self.assertEqual(row["sent_count"], 3, "帳要算整檔的人，不是最後一輪的人")
        self.assertEqual(row["failed_count"], 0)

    async def test_a_dry_run_of_a_resend_says_who_already_got_it(self):
        """預演與實際要算得一樣——不一致的預演比沒有預演更危險。"""
        campaign_id = await self._campaign()
        loose = {"max_per_day": 99, "max_per_week": 99}
        await broadcast_sender.send_campaign(
            self.pool, campaign_id, allow_list=self.uids, apply=True,
            push=SelectivePush({self.uids[0]}), **loose, now=DAYTIME)

        rehearsal = FakePush()
        report = await broadcast_sender.send_campaign(
            self.pool, campaign_id, allow_list=self.uids, push=rehearsal, **loose, now=DAYTIME)
        self.assertEqual(rehearsal.calls, [])
        self.assertEqual(report.skipped, 2)
        would_send = [d for d in report.details if d["status"] == "would_send"]
        self.assertEqual([d["external_user_id"] for d in would_send], [self.uids[0]])
        already = [d for d in report.details
                   if d.get("reason") == broadcast_sender.ALREADY_DELIVERED]
        self.assertEqual(len(already), 2, "預演沒說出「這兩個人已經收到了」")

    async def test_nobody_is_pushed_during_the_quiet_window(self):
        """深夜送出要整批跳過，而且理由要寫得出來。

        這一條是刻意補的。在把上面那些測試釘到白天以前，夜間路徑是被
        「牆上時鐘剛好走到晚上」偶然踩到的——代價是每天九點過後
        14 條測試一起變紅，而且看起來像偶發。

        釘死時間之後，如果沒有這一條，就沒有任何一個送出測試會走過夜間分支：
        有人把 broadcast_sender 裡的時段檢查拿掉，
        test_message_personalize 那兩條照樣綠（它們測的是判斷函式本身），
        於是「送出流程真的有問時段」這件事沒有人在守。
        """
        night = datetime(2026, 9, 4, 16, 0, tzinfo=timezone.utc)  # 台北 00:00
        campaign_id = await self._campaign()
        push = FakePush()
        report = await broadcast_sender.send_campaign(
            self.pool, campaign_id, allow_list=self.uids, apply=True, push=push, now=night)

        self.assertEqual(len(push.calls), 0, "不打擾時段內不該有任何一則真的送出去")
        self.assertEqual(report.sent, 0)
        self.assertEqual(report.skipped, len(self.uids))
        reasons = {d["reason"] for d in report.details}
        self.assertTrue(all("不打擾" in r for r in reasons),
                        f"跳過的理由要說得出是時段問題，實際是：{reasons}")

    async def test_a_fully_delivered_campaign_is_marked_sent_and_locked(self):
        """全部送成功才是「完成」，而完成的活動不能再送一次。"""
        campaign_id = await self._campaign()
        await broadcast_sender.send_campaign(
            self.pool, campaign_id, allow_list=self.uids, apply=True, push=FakePush(), now=DAYTIME)
        row = await self._campaign_row(campaign_id)
        self.assertEqual(row["status"], broadcast.SENT)
        self.assertEqual(row["sent_count"], 3)
        self.assertEqual(row["failed_count"], 0)
        self.assertIsNone(row["last_error"])

        with self.assertRaises(broadcast.BroadcastError):
            await broadcast_sender.send_campaign(
                self.pool, campaign_id, allow_list=self.uids, apply=True, push=FakePush(), now=DAYTIME)

    async def test_someone_skipped_by_fatigue_does_not_make_the_campaign_resendable(self):
        """跳過不是失敗：那是我們主動決定不打擾他。

        若把 skipped 當成失敗，這一檔就會變成可重送，然後下一輪把他再敲一次——
        正好是疲勞控制想避免的事。
        """
        earlier = await self._campaign()
        await broadcast_sender.send_campaign(
            self.pool, earlier, allow_list=[self.uids[0]], apply=True, push=FakePush(), now=DAYTIME)

        later = await self._campaign()
        report = await broadcast_sender.send_campaign(
            self.pool, later, allow_list=self.uids, apply=True, push=FakePush(),
            now=DAYTIME)
        self.assertEqual((report.sent, report.skipped, report.failed), (2, 1, 0))

        row = await self._campaign_row(later)
        self.assertEqual(row["status"], broadcast.SENT, "被跳過的人讓整檔變成失敗")
        self.assertEqual(row["failed_count"], 0)
        with self.assertRaises(broadcast.BroadcastError):
            await broadcast_sender.send_campaign(
                self.pool, later, allow_list=self.uids, apply=True, push=FakePush(), now=DAYTIME)

    async def test_the_database_refuses_to_turn_a_delivered_row_back(self):
        """最後一道：已經送達的那一列不准被改回 failed／skipped。

        因為改得掉的下一步，就是重送時從表上看不出他已經收到，於是再推一次。
        這裡直接呼叫寫入函式來證明，不是讀原始碼猜它有沒有寫對 SQL。
        """
        campaign_id = await self._campaign()
        await broadcast_sender.send_campaign(
            self.pool, campaign_id, allow_list=[self.uids[0]], apply=True, push=FakePush(), now=DAYTIME)
        async with self.pool.acquire() as conn:
            member_id = await conn.fetchval(
                "SELECT id FROM members WHERE external_user_id=$1", self.uids[0])

        await broadcast_sender._record(
            self.pool, campaign_id, member_id, broadcast_sender.FAILED, "亂寫的失敗")

        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT status, reason FROM broadcast_deliveries"
                " WHERE campaign_id=$1 AND member_id=$2", campaign_id, member_id)
        self.assertEqual(row["status"], "ok", "已送達的紀錄被降級了")
        self.assertIsNone(row["reason"])


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
