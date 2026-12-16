"""旅程自動化的真資料庫測試：這裡測的重點不是「送得出去」，是「不會亂送」。

群發是人按下去的，按錯了當場有人知道；旅程是排程按的，沒有人看著。
同樣一個 bug，群發是「這一檔發錯了」，旅程是「每天發錯，發了三週」。
所以 deny 面遠比 allow 面重要，尤其這三條：

    同一個人同一條旅程只排一次（唯一鍵，不是程式的自律）
    還沒到期的不會被送
    排入之後自己來講話的人不會再被打擾

時間全部用注入的 `now`，不吃系統時鐘：
`message_personalize.should_skip` 內建 21:00–08:00 不打擾，
用真實時鐘的話這一整份測試會在晚上九點之後由綠變紅，
而那種紅看起來像程式壞了。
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
from app import journeys, line_messages, members  # noqa: E402
from app.service_hours import TAIPEI  # noqa: E402


class FakePush:
    """記下每一次呼叫。dry-run 的證明就靠它的 calls 是空的——
    而不是相信註解說它沒送。"""

    def __init__(self, succeed=True):
        self.calls: list[tuple[str, list]] = []
        self.succeed = succeed

    async def __call__(self, user_id: str, messages: list, token: str) -> bool:
        self.calls.append((user_id, messages))
        return self.succeed


class JourneyTests(IsolatedSchemaTestCase):
    WHAT = "顧客旅程自動化（排入 → 到期 → 三道鎖送出）"
    PREFIX = "journey"
    EXTRA_MIGRATIONS = ("024-member-tags.sql", "030-broadcast-campaigns.sql",
                        "031-journeys.sql")

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"jn-{stamp}", f"旅程測試服務 {stamp}")
            self.tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"jn-{stamp}", "旅程測試品牌", sid)
            # 品牌牆要驗，就一定要有第二個品牌可以被跨過去。
            self.other_tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"jn2-{stamp}", "隔壁品牌", sid)
        self.messages = line_messages.as_request(
            line_messages.text_message("歡迎加入，這裡可以查保養提醒"))
        # 今天中午（台北）。避開 21:00–08:00 的不打擾時段，又跟資料庫的 NOW()
        # 在同一天——底下用 `NOW() - INTERVAL 'N days'` 造的沉默資料才對得上。
        self.now = datetime.now(TAIPEI).replace(hour=12, minute=0, second=0, microsecond=0)

    # ------------------------------------------------------------ 造資料

    async def _member(self, *, tenant_id=None, silent_days=None, phone=None) -> tuple[int, str]:
        uid = f"U{uuid.uuid4().hex}"
        member_id = await members.ensure_member(
            self.pool, tenant_id=tenant_id or self.tenant_id, channel="line",
            external_user_id=uid)
        self.assertIsNotNone(member_id, "會員沒建起來，後面的斷言全都是假的")
        if silent_days is not None or phone is not None:
            async with self.pool.acquire() as conn:
                if silent_days is not None:
                    await conn.execute(
                        "UPDATE members SET last_seen_at = NOW() - ($2 * INTERVAL '1 day')"
                        " WHERE id=$1", member_id, silent_days)
                if phone is not None:
                    await conn.execute(
                        "UPDATE members SET contact_phone=$2 WHERE id=$1", member_id, phone)
        return member_id, uid

    async def _follower(self, *, hours_ago: int = 48) -> tuple[int, str]:
        """一位在 N 小時前加入好友、之後什麼都沒做的人。"""
        uid = f"U{uuid.uuid4().hex}"
        when = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
        member_id = await members.record_event(
            self.pool, tenant_id=self.tenant_id, channel="line", external_user_id=uid,
            event_type=members.FOLLOW, occurred_at=when)
        self.assertIsNotNone(member_id, "follow 事件沒寫進去")
        return member_id, uid

    async def _say(self, uid: str, *, hours_ago: int, event=members.MESSAGE) -> None:
        await members.record_event(
            self.pool, tenant_id=self.tenant_id, channel="line", external_user_id=uid,
            event_type=event,
            occurred_at=datetime.now(timezone.utc) - timedelta(hours=hours_ago))

    async def _journey(self, kind=journeys.WELCOME, *, delay_hours=24,
                       active=True, **overrides) -> int:
        kwargs = dict(tenant_id=self.tenant_id, slug=f"{kind}-{uuid.uuid4().hex[:6]}",
                      name=f"{kind} 測試", kind=kind, messages=self.messages,
                      delay_hours=delay_hours, created_by="tester")
        kwargs.update(overrides)
        journey_id = await journeys.create_journey(self.pool, **kwargs)
        if active:
            await journeys.activate(self.pool, journey_id)
        return journey_id

    async def _enrollments(self, journey_id: int) -> list[dict]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT member_id, status, reason, anchor_at, due_at"
                " FROM journey_enrollments WHERE journey_id=$1 ORDER BY id", journey_id)
        return [dict(r) for r in rows]

    # ------------------------------------------------- 三條旅程各自挑對人

    async def test_a_silent_new_friend_is_enrolled_with_the_delay_applied(self):
        """歡迎旅程的錨點是 follow 的時間，不是排入的時間——
        用排入時間算的話，排程晚跑一天，所有人的歡迎訊息就晚一天。"""
        member_id, _uid = await self._follower(hours_ago=48)
        journey_id = await self._journey(delay_hours=24)

        self.assertEqual(await journeys.enroll_eligible(self.pool, journey_id, self.now), 1)
        rows = await self._enrollments(journey_id)
        self.assertEqual([r["member_id"] for r in rows], [member_id])
        gap = rows[0]["due_at"] - rows[0]["anchor_at"]
        self.assertEqual(gap, timedelta(hours=24),
                         "到期時間不是錨點加上延遲——延遲設定沒有真的生效")

    async def test_a_new_friend_who_already_talked_is_never_welcomed(self):
        """歡迎旅程的核心語義：它回答的是「他加了好友卻沒有下文」。
        顧客自己開口的那一刻，這個問題已經被回答了。"""
        _member_id, uid = await self._follower(hours_ago=48)
        await self._say(uid, hours_ago=47)
        journey_id = await self._journey(delay_hours=24)

        self.assertEqual(await journeys.enroll_eligible(self.pool, journey_id, self.now), 0,
                         "已經在聊天的人被排進歡迎旅程了")
        self.assertEqual(await self._enrollments(journey_id), [])

    async def test_followup_only_reaches_people_who_left_their_contact(self):
        """留資跟進與喚回的差別只有一件事：他留過電話或 Email 沒有。
        分不出這件事的話，兩條旅程會發給同一群人，而顧客會收到兩則。"""
        left_contact, _ = await self._member(silent_days=10, phone="0912345678")
        await self._member(silent_days=10)      # 一樣沉默，但沒留過任何聯絡方式
        journey_id = await self._journey(journeys.FOLLOWUP, delay_hours=72)

        self.assertEqual(await journeys.enroll_eligible(self.pool, journey_id, self.now), 1)
        self.assertEqual([r["member_id"] for r in await self._enrollments(journey_id)],
                         [left_contact])

    async def test_winback_reaches_the_long_silent_but_not_the_recently_active(self):
        long_gone, _ = await self._member(silent_days=40)
        await self._member(silent_days=1)
        journey_id = await self._journey(journeys.WINBACK, delay_hours=24 * 30)

        self.assertEqual(await journeys.enroll_eligible(self.pool, journey_id, self.now), 1)
        self.assertEqual([r["member_id"] for r in await self._enrollments(journey_id)],
                         [long_gone], "昨天還在講話的人被當成失聯客喚回了")

    # ------------------------------------------------- 同一人只排一次

    async def test_the_same_person_is_never_enrolled_twice(self):
        """這是整條旅程最重要的一條約束。旅程是自動的，沒有這條
        「排程重跑一次就多排一次」，顧客會被同一句話連續打招呼。"""
        await self._follower(hours_ago=48)
        journey_id = await self._journey(delay_hours=24)

        first = await journeys.enroll_eligible(self.pool, journey_id, self.now)
        second = await journeys.enroll_eligible(self.pool, journey_id, self.now)
        self.assertEqual(first, 1)
        self.assertEqual(second, 0, "同一個人被排進同一條旅程第二次")
        self.assertEqual(len(await self._enrollments(journey_id)), 1)

    async def test_the_database_refuses_a_duplicate_enrolment_outright(self):
        """程式那一層會被改，唯一鍵不會。這一條驗的是資料庫那一層自己擋得住。"""
        member_id, _ = await self._follower(hours_ago=48)
        journey_id = await self._journey(delay_hours=24)
        await journeys.enroll_eligible(self.pool, journey_id, self.now)
        async with self.pool.acquire() as conn:
            with self.assertRaises(Exception):
                await conn.execute(
                    "INSERT INTO journey_enrollments"
                    " (journey_id, member_id, status, anchor_at, due_at)"
                    " VALUES ($1,$2,'pending',NOW(),NOW())", journey_id, member_id)

    # ----------------------------------------------------- 到期時間要對

    async def test_an_enrolment_that_is_not_due_yet_is_not_in_the_due_list(self):
        """剛加好友的人不該立刻收到「歡迎」——那看起來像機器人在門口堵人。"""
        await self._follower(hours_ago=0)
        journey_id = await self._journey(delay_hours=24)
        self.assertEqual(await journeys.enroll_eligible(self.pool, journey_id, self.now), 1)

        self.assertEqual(
            await journeys.due_enrollments(self.pool, journey_id, now=self.now), [],
            "延遲還沒過就被列為到期——旅程的延遲設定形同虛設")
        # 往後推兩天而不是剛好 25 小時：錨點是資料庫的 NOW()（今天的某個時刻），
        # 而 self.now 固定在今天中午，兩者最多差 12 小時。抓剛好一個延遲的邊界
        # 會讓這條測試在中午之後跑就變紅——那種紅看起來像程式壞了。
        later = self.now + timedelta(hours=48)
        self.assertEqual(len(await journeys.due_enrollments(self.pool, journey_id, now=later)), 1)

    async def test_asking_for_due_work_without_any_scope_is_refused(self):
        """排程器沒有人看著，所以它問問題時一定要指名品牌或旅程。"""
        with self.assertRaises(journeys.JourneyError):
            await journeys.due_enrollments(self.pool, now=self.now)

    # ------------------------------------------------------------ 品牌牆

    async def test_a_journey_never_reaches_another_brand(self):
        """跨品牌發一次就收不回來，而旅程是每天自動跑的。"""
        mine, _ = await self._member(silent_days=40)
        theirs, _ = await self._member(tenant_id=self.other_tenant_id, silent_days=40)
        journey_id = await self._journey(journeys.WINBACK, delay_hours=24 * 30)

        await journeys.enroll_eligible(self.pool, journey_id, self.now)
        enrolled = [r["member_id"] for r in await self._enrollments(journey_id)]
        self.assertEqual(enrolled, [mine])
        self.assertNotIn(theirs, enrolled, "隔壁品牌的會員被排進我們的旅程")
        self.assertEqual(
            await journeys.due_enrollments(
                self.pool, tenant_id=self.other_tenant_id, now=self.now), [],
            "用隔壁品牌的身分問，竟然問得出我們的排入紀錄")

    async def test_an_extra_condition_cannot_reopen_the_brand_wall(self):
        with self.assertRaises(journeys.JourneyError):
            await self._journey(criteria={"tenant_id": self.other_tenant_id})

    async def test_a_typo_in_an_extra_condition_is_refused_on_the_spot(self):
        """打錯的條件名不會讓旅程挑不到人然後安靜地什麼都不做——
        「0 個人」看起來跟「真的沒人符合」一模一樣。"""
        with self.assertRaises(journeys.JourneyError):
            await self._journey(criteria={"has_tags": "vip"})

    # ------------------------------------------------ 鎖一：dry-run 預設

    async def test_a_dry_run_sends_absolutely_nothing(self):
        _member_id, uid = await self._follower(hours_ago=48)
        journey_id = await self._journey(delay_hours=24)
        await journeys.enroll_eligible(self.pool, journey_id, self.now)

        push = FakePush()
        report = await journeys.run_journey(
            self.pool, journey_id, allow_list=[uid], push=push, now=self.now)

        self.assertEqual(push.calls, [], "dry-run 竟然真的送出去了")
        self.assertFalse(report.applied)
        self.assertEqual(report.planned, 1)
        self.assertEqual(report.quota_used, 0)
        self.assertEqual([r["status"] for r in await self._enrollments(journey_id)],
                         [journeys.PENDING], "dry-run 不該改動任何一列")

    # ---------------------------------------------- 鎖二：允許名單必填

    async def test_an_empty_allow_list_is_refused_not_treated_as_everyone(self):
        """「忘記填」與「故意要發給全部」在程式裡長得一模一樣，
        而猜錯的代價不可逆。旅程比群發更需要這一層：名單是排程挑的。"""
        _member_id, uid = await self._follower(hours_ago=48)
        journey_id = await self._journey(delay_hours=24)
        await journeys.enroll_eligible(self.pool, journey_id, self.now)

        push = FakePush()
        with self.assertRaises(journeys.JourneyError) as caught:
            await journeys.run_journey(self.pool, journey_id, allow_list=[],
                                       apply=True, push=push, now=self.now)
        self.assertIn("必須明確列出", str(caught.exception))
        self.assertEqual(push.calls, [])
        self.assertEqual([r["status"] for r in await self._enrollments(journey_id)],
                         [journeys.PENDING])
        self.assertNotEqual(uid, "")

    async def test_someone_due_but_off_the_allow_list_is_not_sent(self):
        await self._follower(hours_ago=48)
        _member_id, invited = await self._follower(hours_ago=48)
        journey_id = await self._journey(delay_hours=24)
        await journeys.enroll_eligible(self.pool, journey_id, self.now)

        push = FakePush()
        report = await journeys.run_journey(
            self.pool, journey_id, allow_list=[invited], apply=True, push=push,
            now=self.now)
        self.assertEqual(len(push.calls), 1)
        self.assertEqual(push.calls[0][0], invited)
        self.assertEqual(report.sent, 1)

    # ------------------------------------------------- 鎖三：要啟用中

    async def test_a_draft_journey_cannot_send(self):
        _member_id, uid = await self._follower(hours_ago=48)
        journey_id = await self._journey(delay_hours=24, active=False)
        await journeys.enroll_eligible(self.pool, journey_id, self.now)

        push = FakePush()
        with self.assertRaises(journeys.JourneyError):
            await journeys.run_journey(self.pool, journey_id, allow_list=[uid],
                                       apply=True, push=push, now=self.now)
        self.assertEqual(push.calls, [])

    async def test_a_paused_journey_cannot_send(self):
        """暫停要真的停得下來——不然「先停下來再想」這個按鈕就是裝飾。"""
        _member_id, uid = await self._follower(hours_ago=48)
        journey_id = await self._journey(delay_hours=24)
        await journeys.enroll_eligible(self.pool, journey_id, self.now)
        await journeys.pause(self.pool, journey_id)

        push = FakePush()
        with self.assertRaises(journeys.JourneyError):
            await journeys.run_journey(self.pool, journey_id, allow_list=[uid],
                                       apply=True, push=push, now=self.now)
        self.assertEqual(push.calls, [])
        self.assertEqual([r["status"] for r in await self._enrollments(journey_id)],
                         [journeys.PENDING], "暫停時仍然把排入紀錄改掉了")

    async def test_a_draft_journey_can_still_be_previewed(self):
        """草稿送不出去，但一定要看得到「它會發給誰」——
        那正是決定要不要啟用時最需要的那一眼。"""
        _member_id, uid = await self._follower(hours_ago=48)
        journey_id = await self._journey(delay_hours=24, active=False)
        await journeys.enroll_eligible(self.pool, journey_id, self.now)

        report = await journeys.run_journey(
            self.pool, journey_id, allow_list=[uid], push=FakePush(), now=self.now)
        self.assertEqual(report.planned, 1)

    # ------------------------------------------------------- 疲勞控制

    async def test_someone_already_contacted_today_is_skipped_with_a_reason(self):
        """之後「為什麼他沒收到」一定會被問，reason 欄是唯一答得出來的地方。"""
        _member_id, uid = await self._follower(hours_ago=48)
        journey_id = await self._journey(delay_hours=24)
        await journeys.enroll_eligible(self.pool, journey_id, self.now)
        # 我們今天已經主動推播過他一次了（群發或另一條旅程都會留下這一筆）。
        await members.record_event(
            self.pool, tenant_id=self.tenant_id, channel="line", external_user_id=uid,
            event_type=members.PUSH, source="campaign:1")

        push = FakePush()
        report = await journeys.run_journey(
            self.pool, journey_id, allow_list=[uid], apply=True, push=push, now=self.now)

        self.assertEqual(push.calls, [], "疲勞控制沒擋住，同一天又發了一則")
        self.assertEqual(report.skipped, 1)
        self.assertEqual(report.sent, 0)
        rows = await self._enrollments(journey_id)
        self.assertEqual(rows[0]["status"], journeys.SKIPPED)
        self.assertTrue(rows[0]["reason"], "跳過了卻沒留原因")

    async def test_the_dry_run_reports_the_same_skip_as_the_real_run(self):
        """與實際不一致的預演，比沒有預演更危險。"""
        _member_id, uid = await self._follower(hours_ago=48)
        journey_id = await self._journey(delay_hours=24)
        await journeys.enroll_eligible(self.pool, journey_id, self.now)
        await members.record_event(
            self.pool, tenant_id=self.tenant_id, channel="line", external_user_id=uid,
            event_type=members.PUSH, source="campaign:1")

        report = await journeys.run_journey(
            self.pool, journey_id, allow_list=[uid], push=FakePush(), now=self.now)
        self.assertEqual(report.skipped, 1)
        self.assertFalse(report.applied)

    # ------------------------------------- 排入之後自己來講話的人要取消

    async def test_someone_who_spoke_after_enrolment_is_cancelled_not_messaged(self):
        """一則罐頭歡迎壓在真人對話後面，看起來就是「沒有人在聽」，
        而那正是會被封鎖的形狀。"""
        _member_id, uid = await self._follower(hours_ago=48)
        journey_id = await self._journey(delay_hours=24)
        await journeys.enroll_eligible(self.pool, journey_id, self.now)
        await self._say(uid, hours_ago=1)          # 排進來之後才開口

        push = FakePush()
        report = await journeys.run_journey(
            self.pool, journey_id, allow_list=[uid], apply=True, push=push, now=self.now)

        self.assertEqual(push.calls, [], "顧客正在跟我們講話，卻還是收到罐頭歡迎")
        self.assertEqual(report.cancelled, 1)
        self.assertEqual(report.sent, 0)
        rows = await self._enrollments(journey_id)
        self.assertEqual(rows[0]["status"], journeys.CANCELLED)
        self.assertIn("前提", rows[0]["reason"])

    async def test_a_menu_click_also_counts_as_speaking_up(self):
        """點選單不用打字，但它一樣是「他在用這個帳號」的證據——
        只認文字訊息的話，安靜但有在點的人會被當成失聯。"""
        _member_id, uid = await self._follower(hours_ago=48)
        journey_id = await self._journey(delay_hours=24)
        await journeys.enroll_eligible(self.pool, journey_id, self.now)
        await self._say(uid, hours_ago=1, event=members.MENU_CLICK)

        report = await journeys.run_journey(
            self.pool, journey_id, allow_list=[uid], apply=True, push=FakePush(),
            now=self.now)
        self.assertEqual(report.cancelled, 1)

    # --------------------------------------------------------- 送出之後

    async def test_a_sent_journey_does_not_send_again_on_the_next_run(self):
        """排程每分鐘跑一次。第二輪不能再送一次同一則。"""
        _member_id, uid = await self._follower(hours_ago=48)
        journey_id = await self._journey(delay_hours=24)
        await journeys.enroll_eligible(self.pool, journey_id, self.now)

        first = FakePush()
        await journeys.run_journey(self.pool, journey_id, allow_list=[uid],
                                   apply=True, push=first, now=self.now)
        self.assertEqual(len(first.calls), 1)

        second = FakePush()
        report = await journeys.run_journey(self.pool, journey_id, allow_list=[uid],
                                            apply=True, push=second, now=self.now)
        self.assertEqual(second.calls, [], "同一條旅程對同一個人送了第二次")
        self.assertEqual(report.sent, 0)

    async def test_a_successful_send_counts_towards_the_next_fatigue_check(self):
        """旅程發出去的訊息也要算進「他最近被打擾幾次」——
        不算的話，一個人可以同一天收到群發一則、旅程三則，
        而每一支程式都覺得自己守規矩。"""
        _member_id, uid = await self._follower(hours_ago=48)
        journey_id = await self._journey(delay_hours=24)
        await journeys.enroll_eligible(self.pool, journey_id, self.now)
        await journeys.run_journey(self.pool, journey_id, allow_list=[uid],
                                   apply=True, push=FakePush(), now=self.now)

        pushes = await members.count_events(
            self.pool, member_id=_member_id, event_type=members.PUSH)
        self.assertEqual(pushes, 1, "旅程送出後沒有留下 push 事件，疲勞控制看不到它")

    async def test_a_refused_push_is_recorded_as_failed_and_not_retried(self):
        """失敗不放回 pending：旅程是自動的，放回去等於下一輪再試一次，
        而「一直失敗的那個人」會變成「每小時被試一次的那個人」。"""
        _member_id, uid = await self._follower(hours_ago=48)
        journey_id = await self._journey(delay_hours=24)
        await journeys.enroll_eligible(self.pool, journey_id, self.now)

        report = await journeys.run_journey(
            self.pool, journey_id, allow_list=[uid], apply=True,
            push=FakePush(succeed=False), now=self.now)
        self.assertEqual(report.failed, 1)
        self.assertEqual(report.quota_used, 0, "沒送成功不該算進用掉的額度")
        rows = await self._enrollments(journey_id)
        self.assertEqual(rows[0]["status"], journeys.FAILED)
        self.assertTrue(rows[0]["reason"])

        retry = FakePush()
        await journeys.run_journey(self.pool, journey_id, allow_list=[uid],
                                   apply=True, push=retry, now=self.now)
        self.assertEqual(retry.calls, [], "失敗的那一格被排程自動重試了")

    # ---------------------------------------------------------- 建立閘

    async def test_an_unknown_kind_is_refused(self):
        with self.assertRaises(journeys.JourneyError):
            await self._journey(kind="birthday")

    async def test_a_journey_without_content_is_refused(self):
        with self.assertRaises(journeys.JourneyError):
            await self._journey(messages=[])

    async def test_two_journeys_cannot_share_a_slug_in_one_brand(self):
        slug = f"welcome-{uuid.uuid4().hex[:6]}"
        await self._journey(slug=slug)
        with self.assertRaises(journeys.JourneyError):
            await self._journey(slug=slug)

    async def test_a_missing_journey_says_so(self):
        with self.assertRaises(journeys.JourneyError):
            await journeys.enroll_eligible(self.pool, 999999, self.now)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
