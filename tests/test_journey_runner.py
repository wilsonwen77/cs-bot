"""旅程排程器的測試：這裡測的重點不是「排得出來」，是「不會自己發出去」。

`app/journeys.py` 的鎖已經有自己的測試（tests/test_journeys.py）。這一份要證明的是
**排程器沒有把那些鎖繞過去**——而排程器正是最有機會繞過去的那一層：
它沒有人看著、每五分鐘跑一次，同一個錯會連發三週。

所以三條主線都在 deny 面：

    預設跑一輪，一則都不送（假送出函式被呼叫 0 次）
    開了送出但沒給名單，還是一則都不送（空名單不是「發給全部」）
    排程只碰啟用中的旅程，草稿與暫停中的連排入都不做

「沒送」一律用「假的送出函式被呼叫幾次是 0」來證明，不靠讀註解——
`journeys.run_journey` 之所以把 push 做成注入參數，就是為了讓這件事證明得了。

時間全部用注入的 `now`，不吃系統時鐘：`message_personalize.should_skip` 內建
21:00–08:00 不打擾，用真實時鐘的話這一整份測試會在晚上九點之後由綠變紅，
而那種紅看起來像程式壞了（同 tests/test_journeys.py）。
"""
import ast
import asyncio
import contextlib
import inspect
import pathlib
import sys
import types
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from db_isolated_schema import IsolatedSchemaTestCase  # noqa: E402
from app import journey_runner, journeys, line_messages, members  # noqa: E402
from app import message_personalize  # noqa: E402
from app.channels import line_channel  # noqa: E402
from app.service_hours import TAIPEI  # noqa: E402


class FakePush:
    """記下每一次呼叫。「這一輪沒送」的證明就靠它的 calls 是空的——
    而不是相信註解說它沒送。"""

    def __init__(self, succeed=True):
        self.calls: list[tuple[str, list]] = []
        self.succeed = succeed

    async def __call__(self, user_id: str, messages: list, token: str) -> bool:
        self.calls.append((user_id, messages))
        return self.succeed


class FakeTenant:
    def __init__(self, tenant_id: int):
        self.id = tenant_id


def fake_app(pool, tenant_ids):
    """`scheduled_pass` 只用到 app.state.pool 與 app.state.tenants.all()。

    刻意不去建一個真的 FastAPI app：那會把整個啟動流程（連線池、索引、模型）
    拖進來，而這裡要驗的是「排程那一輪送不送」，不是應用啟動得起來。
    """
    registry = types.SimpleNamespace(all=lambda: [FakeTenant(i) for i in tenant_ids])
    return types.SimpleNamespace(state=types.SimpleNamespace(pool=pool, tenants=registry))


class JourneyRunnerTests(IsolatedSchemaTestCase):
    WHAT = "旅程排程器（自動排入 ＋ 預設不送）"
    PREFIX = "jrunner"
    EXTRA_MIGRATIONS = ("024-member-tags.sql", "030-broadcast-campaigns.sql",
                        "031-journeys.sql")

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"jr-{stamp}", f"旅程排程測試服務 {stamp}")
            self.tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"jr-{stamp}", "旅程排程測試品牌", sid)
            # 品牌牆要驗，就一定要有第二個品牌可以被跨過去。
            self.other_tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"jr2-{stamp}", "隔壁品牌", sid)
        self.messages = line_messages.as_request(
            line_messages.text_message("歡迎加入，這裡可以查保養提醒"))
        # 今天中午（台北）：避開 21:00–08:00 的不打擾時段，
        # 又跟資料庫的 NOW() 在同一天，底下用相對時間造的資料才對得上。
        self.now = datetime.now(TAIPEI).replace(hour=12, minute=0, second=0, microsecond=0)

    # ------------------------------------------------------------ 造資料

    async def _follower(self, *, hours_ago: int = 48) -> tuple[int, str]:
        """一位在 N 小時前加入好友、之後什麼都沒做的人。"""
        uid = f"U{uuid.uuid4().hex}"
        member_id = await members.record_event(
            self.pool, tenant_id=self.tenant_id, channel="line", external_user_id=uid,
            event_type=members.FOLLOW,
            occurred_at=datetime.now(timezone.utc) - timedelta(hours=hours_ago))
        self.assertIsNotNone(member_id, "follow 事件沒寫進去，後面的斷言全都是假的")
        return member_id, uid

    async def _silent_member(self, *, tenant_id=None, days: int = 40) -> int:
        uid = f"U{uuid.uuid4().hex}"
        member_id = await members.ensure_member(
            self.pool, tenant_id=tenant_id or self.tenant_id, channel="line",
            external_user_id=uid)
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE members SET last_seen_at = NOW() - ($2 * INTERVAL '1 day')"
                " WHERE id=$1", member_id, days)
        return member_id

    async def _journey(self, kind=journeys.WELCOME, *, delay_hours=24, status="active",
                       tenant_id=None, **overrides) -> int:
        kwargs = dict(tenant_id=tenant_id or self.tenant_id,
                      slug=f"{kind}-{uuid.uuid4().hex[:6]}", name=f"{kind} 測試",
                      kind=kind, messages=self.messages, delay_hours=delay_hours,
                      created_by="tester")
        kwargs.update(overrides)
        journey_id = await journeys.create_journey(self.pool, **kwargs)
        if status in (journeys.ACTIVE, journeys.PAUSED):
            await journeys.activate(self.pool, journey_id)
        if status == journeys.PAUSED:
            await journeys.pause(self.pool, journey_id)
        return journey_id

    async def _enrollments(self, journey_id: int) -> list[dict]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT member_id, status, reason, due_at FROM journey_enrollments"
                " WHERE journey_id=$1 ORDER BY id", journey_id)
        return [dict(r) for r in rows]

    # --------------------------------------------- 預設：排得進來，但不送

    async def test_a_default_tick_enrols_people_and_sends_absolutely_nothing(self):
        """排程器存在的理由（排入自動化）與它的天花板（不送）在同一條測試裡。

        分成兩條測的話，有一天會有人只改其中一邊，然後「排得進來」還是綠的、
        「不會送」卻已經沒有人在驗了。
        """
        _member_id, uid = await self._follower(hours_ago=48)
        journey_id = await self._journey(delay_hours=24)

        push = FakePush()
        report = await journey_runner.tick(
            self.pool, tenant_id=self.tenant_id, push=push, now=self.now)

        self.assertEqual(push.calls, [], "排程器預設跑一輪竟然真的把訊息送出去了")
        self.assertFalse(report.applied)
        self.assertEqual(report.enrolled, 1, "符合條件的人沒有被自動排進來")
        self.assertEqual(report.planned, 1, "到期的人沒有被算進預演")
        self.assertEqual(report.sent, 0)
        self.assertEqual(report.quota_used, 0)
        self.assertEqual([r["status"] for r in await self._enrollments(journey_id)],
                         [journeys.PENDING], "預演不該改動任何一列")
        self.assertTrue(uid, "測試資料沒建起來，上面的斷言全都是假的")

    async def test_the_same_person_is_not_enrolled_again_on_the_next_tick(self):
        """排程每五分鐘跑一次。第二輪再排一次的話，這個人會被同一句話連續打招呼。"""
        await self._follower(hours_ago=48)
        journey_id = await self._journey(delay_hours=24)

        first = await journey_runner.tick(self.pool, tenant_id=self.tenant_id,
                                          push=FakePush(), now=self.now)
        second = await journey_runner.tick(self.pool, tenant_id=self.tenant_id,
                                           push=FakePush(), now=self.now)
        self.assertEqual(first.enrolled, 1)
        self.assertEqual(second.enrolled, 0, "同一個人被排進同一條旅程第二次")
        self.assertEqual(len(await self._enrollments(journey_id)), 1)

    async def test_someone_not_due_yet_is_enrolled_but_is_not_a_recipient(self):
        """剛加好友的人要先排進來（不然延遲一過就沒有人記得他），
        但他現在還不該出現在「會發給誰」裡。"""
        await self._follower(hours_ago=0)
        journey_id = await self._journey(delay_hours=24)

        report = await journey_runner.tick(self.pool, tenant_id=self.tenant_id,
                                           push=FakePush(), now=self.now)
        self.assertEqual(report.enrolled, 1)
        self.assertEqual(report.planned, 0, "延遲還沒過就被算成到期，延遲設定形同虛設")
        self.assertEqual(len(await self._enrollments(journey_id)), 1)

    # ------------------------------------------- 開了送出，但沒有給名單

    async def test_turning_on_sending_without_a_list_still_sends_nothing(self):
        """「忘記填名單」與「故意要發給全部」在程式裡長得一模一樣，
        而猜錯的代價不可逆。所以空名單的結果必須是不送，不是發給全部。"""
        _member_id, _uid = await self._follower(hours_ago=48)
        journey_id = await self._journey(delay_hours=24)

        push = FakePush()
        report = await journey_runner.tick(
            self.pool, tenant_id=self.tenant_id, apply=True, allow_list=[],
            push=push, now=self.now)

        self.assertEqual(push.calls, [], "沒有給名單，排程器竟然發出去了")
        self.assertFalse(report.applied, "沒有名單卻宣稱這一輪真的送了")
        self.assertEqual(report.sent, 0)
        self.assertTrue(report.refusals, "退回預演卻沒有留下任何一句原因")
        # 被拒絕的是送出，不是排入——排入是可逆的，停掉它只會讓下一輪從頭補。
        self.assertEqual(report.enrolled, 1, "送出被拒絕時連排入也一起停掉了")
        self.assertEqual([r["status"] for r in await self._enrollments(journey_id)],
                         [journeys.PENDING])

    async def test_a_list_of_blanks_does_not_count_as_a_list(self):
        """名單多半來自環境變數：`"".split(",")` 會得到 `['']`，
        那是一個長度為 1 的串列，會讓「忘記填」偽裝成「填好了」。"""
        _member_id, _uid = await self._follower(hours_ago=48)
        await self._journey(delay_hours=24)

        push = FakePush()
        report = await journey_runner.tick(
            self.pool, tenant_id=self.tenant_id, apply=True, allow_list=["", "   "],
            push=push, now=self.now)

        self.assertEqual(push.calls, [], "一份全是空字串的名單被當成有效名單了")
        self.assertFalse(report.applied)
        self.assertTrue(report.refusals)

    # ----------------------------------------- 兩個條件都給了才真的送

    async def test_an_explicit_switch_and_an_explicit_list_really_sends(self):
        """allow 面也要驗：兩道鎖都開了卻還是送不出去的話，
        這個排程器就只是一個很安全的裝飾品。"""
        member_id, uid = await self._follower(hours_ago=48)
        journey_id = await self._journey(delay_hours=24)
        await journey_runner.tick(self.pool, tenant_id=self.tenant_id,
                                  push=FakePush(), now=self.now)

        push = FakePush()
        report = await journey_runner.tick(
            self.pool, tenant_id=self.tenant_id, apply=True, allow_list=[uid],
            push=push, now=self.now)

        self.assertEqual(len(push.calls), 1, "兩道鎖都開了，訊息卻沒有送出去")
        self.assertEqual(push.calls[0][0], uid)
        self.assertTrue(report.applied)
        self.assertEqual(report.sent, 1)
        rows = await self._enrollments(journey_id)
        self.assertEqual([r["status"] for r in rows], [journeys.SENT])
        self.assertEqual([r["member_id"] for r in rows], [member_id])

    async def test_only_the_named_person_is_reached(self):
        """名單是白名單不是提示：名單外的人即使到期了也不能收到。"""
        await self._follower(hours_ago=48)
        _member_id, invited = await self._follower(hours_ago=48)
        await self._journey(delay_hours=24)
        await journey_runner.tick(self.pool, tenant_id=self.tenant_id,
                                  push=FakePush(), now=self.now)

        push = FakePush()
        report = await journey_runner.tick(
            self.pool, tenant_id=self.tenant_id, apply=True, allow_list=[invited],
            push=push, now=self.now)

        self.assertEqual([call[0] for call in push.calls], [invited],
                         "名單外的人也收到了訊息")
        self.assertEqual(report.sent, 1)

    # --------------------------------------- 排程只碰啟用中的旅程

    async def test_a_draft_journey_is_not_enrolled_by_the_scheduler(self):
        """草稿被啟用的那一刻，先前排進去的人會一起到期，
        而「所有人同時到期」是最糟的一種開場。"""
        await self._follower(hours_ago=48)
        journey_id = await self._journey(delay_hours=24, status=journeys.DRAFT)

        report = await journey_runner.tick(self.pool, tenant_id=self.tenant_id,
                                           push=FakePush(), now=self.now)
        self.assertEqual(report.enrolled, 0)
        self.assertEqual(await self._enrollments(journey_id), [],
                         "還在寫的草稿旅程已經開始排人了")

    async def test_a_paused_journey_is_not_enrolled_either(self):
        """暫停是「先停下來再想」。一邊想一邊讓待送名單長大，等於沒有停。"""
        await self._follower(hours_ago=48)
        journey_id = await self._journey(delay_hours=24, status=journeys.PAUSED)

        report = await journey_runner.tick(self.pool, tenant_id=self.tenant_id,
                                           push=FakePush(), now=self.now)
        self.assertEqual(report.enrolled, 0)
        self.assertEqual(await self._enrollments(journey_id), [])

    # ------------------------------------------------------------ 品牌牆

    async def test_the_scheduler_stays_inside_one_brand(self):
        """跨品牌發一次就收不回來，而排程是每輪自動跑的。"""
        mine = await self._silent_member(days=40)
        theirs = await self._silent_member(tenant_id=self.other_tenant_id, days=40)
        journey_id = await self._journey(journeys.WINBACK, delay_hours=24 * 30)

        await journey_runner.tick(self.pool, tenant_id=self.tenant_id,
                                  push=FakePush(), now=self.now)
        enrolled = [r["member_id"] for r in await self._enrollments(journey_id)]
        self.assertEqual(enrolled, [mine])
        self.assertNotIn(theirs, enrolled, "隔壁品牌的會員被排進我們的旅程")

        # 反方向也要驗：用隔壁品牌的身分跑一輪，不能碰到我們的旅程。
        report = await journey_runner.tick(self.pool, tenant_id=self.other_tenant_id,
                                           push=FakePush(), now=self.now)
        self.assertEqual(report.enrolled, 0)
        self.assertEqual(report.planned, 0, "用隔壁品牌的身分跑，竟然算到我們的到期名單")

    # ------------------------------------------------------------ 預演

    async def test_a_preview_covers_everyone_due_and_still_sends_nothing(self):
        """後台那顆「預演」按鈕走的就是這一支。草稿也要預演得動——
        「先看看它會發給誰」正是決定要不要啟用時最需要的那一眼。"""
        await self._follower(hours_ago=48)
        await self._follower(hours_ago=48)
        journey_id = await self._journey(delay_hours=24, status=journeys.DRAFT)
        # 草稿排程不會排人，所以這裡直接排一次，模擬「先啟用過再暫停回草稿」的資料。
        self.assertEqual(await journeys.enroll_eligible(self.pool, journey_id, self.now), 2)

        push = FakePush()
        report = await journey_runner.preview_journey(
            self.pool, journey_id, now=self.now, push=push)

        self.assertEqual(push.calls, [], "預演竟然真的送出去了")
        self.assertFalse(report.applied)
        self.assertEqual(report.planned, 2, "預演沒有涵蓋所有到期的人")
        self.assertEqual(report.quota_used, 0)
        self.assertEqual({r["status"] for r in await self._enrollments(journey_id)},
                         {journeys.PENDING}, "預演不該改動任何一列")

    async def test_a_preview_with_nobody_due_is_an_empty_report_not_an_error(self):
        """「今天沒有人到期」是常態，不是例外——後台每開一次頁都會遇到。"""
        journey_id = await self._journey(delay_hours=24)
        report = await journey_runner.preview_journey(self.pool, journey_id, now=self.now)
        self.assertEqual(report.planned, 0)
        self.assertFalse(report.applied)

    # ------------------------------------------------------ 後台那幾句 SQL

    async def test_the_admin_queries_really_run_and_stay_inside_the_brand(self):
        """後台頁那四句 SQL 沒有被任何測試跑過的話，一個打錯的欄位名要等到
        有人開那一頁才會發現——而那一頁正是出事時第一個要開的頁。

        順便驗品牌牆：那幾句都是靠 `JOIN journeys j ON ... AND j.tenant_id = $2`
        擋住別家品牌的，用隔壁品牌的身分問同一個旅程編號必須一列都問不到。
        """
        from app import admin_journeys

        await self._follower(hours_ago=48)
        journey_id = await self._journey(delay_hours=24)
        await journey_runner.tick(self.pool, tenant_id=self.tenant_id,
                                  push=FakePush(), now=self.now)
        # 造一筆「沒送出」的紀錄，原因那一張表才有東西可以驗。
        rows = await self._enrollments(journey_id)
        async with self.pool.acquire() as conn:
            enrollment_id = await conn.fetchval(
                "SELECT id FROM journey_enrollments WHERE journey_id=$1", journey_id)
        await journeys.mark_skipped(self.pool, enrollment_id, "今天已經主動聯絡過他了")

        async with self.pool.acquire() as conn:
            listed = [dict(r) for r in await conn.fetch(
                admin_journeys._LIST, [self.tenant_id])]
            self.assertEqual([r["id"] for r in listed], [journey_id])
            self.assertEqual(listed[0]["skipped"], 1)
            self.assertEqual(listed[0]["pending"], 0)

            counts = {r["status"]: r["n"] for r in await conn.fetch(
                admin_journeys._COUNTS, journey_id, self.tenant_id)}
            self.assertEqual(counts, {journeys.SKIPPED: 1})

            reasons = await conn.fetch(admin_journeys._REASONS, journey_id,
                                       self.tenant_id, admin_journeys.REASON_LIMIT)
            self.assertEqual([(r["status"], r["n"]) for r in reasons],
                             [(journeys.SKIPPED, 1)])
            self.assertIn("聯絡過", reasons[0]["reason"], "沒送出的原因沒有被顯示出來")

            queue = await conn.fetch(admin_journeys._QUEUE, journey_id,
                                     self.tenant_id, admin_journeys.QUEUE_LIMIT)
            self.assertEqual(list(queue), [], "已經跳過的人還留在排隊名單裡")

            # 隔壁品牌拿著同一個編號來問，什麼都問不到。
            self.assertEqual(
                list(await conn.fetch(admin_journeys._LIST, [self.other_tenant_id])), [])
            self.assertEqual(
                list(await conn.fetch(admin_journeys._COUNTS, journey_id,
                                      self.other_tenant_id)), [])
            self.assertEqual(
                list(await conn.fetch(admin_journeys._REASONS, journey_id,
                                      self.other_tenant_id, 20)), [])
        self.assertEqual(len(rows), 1, "測試資料沒建起來，上面的斷言全都是假的")

    # ------------------------------------------------- 排程那一輪本身

    async def test_the_scheduled_pass_over_every_brand_sends_nothing(self):
        """這是唯一一支「沒有人在旁邊看」的進入點。它能被說服送出訊息的話，
        前面兩道鎖就等於只剩下設定檔的一行。"""
        _member_id, _uid = await self._follower(hours_ago=48)
        journey_id = await self._journey(delay_hours=24)

        push = FakePush()
        reports = await journey_runner.scheduled_pass(
            fake_app(self.pool, [self.tenant_id, self.other_tenant_id]),
            now=self.now, push=push)

        self.assertEqual(push.calls, [], "排程那一輪把訊息送出去了")
        self.assertEqual(len(reports), 2)
        self.assertEqual(sum(r.enrolled for r in reports), 1, "排程那一輪沒有把人排進來")
        self.assertFalse(any(r.applied for r in reports))
        self.assertEqual([r["status"] for r in await self._enrollments(journey_id)],
                         [journeys.PENDING])


    async def test_the_background_loop_itself_never_reaches_line(self):
        """真的跑那支背景迴圈（不是替身）一輪：LINE 的送出端點必須一次都沒被碰到。

        上面那條測的是 `scheduled_pass`，而迴圈是它的呼叫端。Grok 2026-09-18 指出
        AST 看不見 `getattr(...)`／`functools.partial` 這種包在旁邊的呼叫，所以迴圈
        需要一條**行為層**的墊背，不能只靠原始碼層的護欄。

        迴圈沒有 push 注入點——那正是它的設計（沒有旋鈕）。所以這裡攔的是最後一哩：
        `app/channels/line_channel.py` 的 `_post`。真的要送，就一定會經過它。

        先等到「`scheduled_pass` 真的跑完一輪」才做斷言：不等的話，「什麼都還沒發生」
        會長得跟「什麼都沒送」一模一樣。等的**不是**「排入的那一列出現」——那一刻預演
        還沒跑完，實測會讓下面那發突變變成綠的。

        `should_skip` 一定要拿掉。迴圈不收 `now`，走的是真實時鐘，而 21:00–08:00
        是不打擾時段：**半夜跑這條測試，「沒送」是時鐘給的，不是防線給的**。實測過：
        不拿掉的話，把 `preview_journey` 改成 `apply=True` 這一發突變在 05:1x 仍然是綠的
        （疲勞／不打擾先把人跳過了），於是這條測試會變成一個永遠綠的假護欄。
        拿掉之後，擋在送出前面的就只剩 apply 這道鎖——那正是要測的東西。
        """
        await self._follower(hours_ago=48)
        journey_id = await self._journey(delay_hours=24)

        posted: list[tuple] = []

        async def recording_post(path, payload, token):
            posted.append((path, payload))
            return True

        # 等的是「一輪真的跑完」，不是「排入的列出現了」。第一版等後者，實測會在
        # 預演還沒跑完時就把迴圈砍掉——於是把 preview 改成 apply=True 的突變仍然是綠的
        # （競態造成的假綠）。這個替身把真的 scheduled_pass 原封不動跑完才記一筆，
        # 測到的還是真程式。
        passes: list = []
        real_pass = journey_runner.scheduled_pass

        async def recording_pass(app, **kwargs):
            reports = await real_pass(app, **kwargs)
            passes.append(reports)
            return reports

        rows: list[dict] = []
        with mock.patch.object(line_channel, "_post", recording_post), \
                mock.patch.object(journey_runner, "scheduled_pass", recording_pass), \
                mock.patch.object(message_personalize, "should_skip",
                                  lambda *_a, **_k: (False, "")):
            task = asyncio.create_task(journey_runner.journey_runner_loop(
                fake_app(self.pool, [self.tenant_id]), sleep_seconds=3600))
            try:
                for _ in range(200):  # 最多等 10 秒
                    await asyncio.sleep(0.05)
                    if passes:
                        break
            finally:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        rows = await self._enrollments(journey_id)

        self.assertTrue(passes, "迴圈一輪都沒跑完就被取消了："
                                "這條斷言會變成「什麼都沒發生所以很安全」")
        self.assertTrue(rows, "迴圈跑完一輪卻沒有把人排進來：那這一條沒有測到送出路徑")
        # 「這一輪真的有人到期」要自己斷言。沒有人到期的話，就算把送出打開也不會碰到
        # LINE，底下那句 posted==[] 會變成一句廢話（Grok 2026-09-18 第 2 輪指出）。
        self.assertGreaterEqual(
            sum(report.planned for report in passes[0]), 1,
            "這一輪沒有任何人到期：送出路徑根本沒有被走到，posted 是空的不代表它不會送")
        # 先斷言「有沒有碰到 LINE」：那是這一條的主張。反過來排的話，突變會先紅在
        # 「列的狀態變了」，看起來像資料問題，而不是「它真的送出去了」。
        self.assertEqual(posted, [], f"背景迴圈碰到了 LINE 的送出端點：{posted}")
        self.assertEqual([r["status"] for r in rows], [journeys.PENDING],
                         "迴圈改了列的狀態：它只該排入與預演")


# ------------------------------------------------------- 原始碼層的護欄

SOURCES = {
    name: (ROOT / "app" / f"{name}.py").read_text(encoding="utf-8")
    for name in ("journey_runner", "admin_journeys")
}

# 用 AST 切函式而不是 regex：regex 的結尾錨點會被無關的改寫弄斷，然後測試
# 「找不到 handler」而綠掉——那是最糟的失敗方式（防護沒了，燈是綠的）。
_BODIES = {
    name: {node.name: ast.get_source_segment(source, node)
           for node in ast.parse(source).body
           if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    for name, source in SOURCES.items()
}


def _calls(source: str) -> set[str]:
    """這份原始碼真正呼叫了哪些函式名。

    看 AST 而不是搜字串：文字搜尋會被說明文字騙——這幾個檔的註解本來就在
    解釋「為什麼不呼叫 run_journey」，用字串搜尋的話那句解釋本身會讓測試變紅，
    然後有人會為了讓燈變綠而把解釋刪掉。
    """
    names = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute):
                names.add(node.func.attr)
            elif isinstance(node.func, ast.Name):
                names.add(node.func.id)
    return names


def _keywords(source: str) -> set[str]:
    return {kw.arg for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.Call) for kw in node.keywords if kw.arg}


def _apply_values(source: str, func_name: str) -> list:
    """這支函式往外呼叫時，`apply=` 傳的是什麼。

    第一版寫成「原始碼裡有沒有 `apply=False` 這串字」，結果實測被自己的說明
    文字騙過去了：docstring 裡解釋「run_journey 在 apply=False 時不送訊息」
    也含有那串字，於是把程式改成 apply=True 之後這條測試照樣是綠的。
    改看 AST，量的就是真正傳出去的那個值。
    """
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                and node.name == func_name:
            return [kw.value.value if isinstance(kw.value, ast.Constant) else "不是常數"
                    for call in ast.walk(node) if isinstance(call, ast.Call)
                    for kw in call.keywords if kw.arg == "apply"]
    raise AssertionError(f"找不到函式 {func_name}——端點被改名時，護欄不該安靜失效")


# 沒有人在旁邊看的進入點：排程的兩支，加上真正跑命令列的 `_run_cli`
# （`_build_parser` 只擋得住 `--apply` 這個旗標，擋不住有人直接在 `_run_cli` 裡傳參數）。
_UNATTENDED_ENTRY_POINTS = ("scheduled_pass", "journey_runner_loop", "_run_cli")

# 這幾支進入點往下游呼叫時，只會呼叫到這三支裡的某一支。
_UNATTENDED_DOWNSTREAM = ("tick", "scheduled_pass", "run_journey")


def _downstream_send_kwargs(source: str, func_name: str):
    """這支函式往下游傳了哪些關鍵字；以及到底找到幾個下游呼叫。

    `_apply_values` 問的是「有沒有傳 True」，這一支問的是**有沒有這個參數**。
    差別在手滑的形狀：`apply=False` 今天不送，但旋鈕已經接好了，下一個人只要
    改一個字母就會送——那正是 `preview_journey` 與群發都已經拒絕過的形狀。

    下游名單含 `scheduled_pass` 是因為 `journey_runner_loop` 呼叫的是它、不是
    `tick`；只看 `tick` 的話，迴圈那一條會永遠綠（空虛斷言，見 devloop 的 L-028）。
    回傳一併帶「找到的下游呼叫」，讓斷言可以先確認自己不是在對空氣說話。
    """
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                and node.name == func_name:
            seen, keywords = [], set()
            for call in ast.walk(node):
                if not isinstance(call, ast.Call):
                    continue
                callee = (call.func.attr if isinstance(call.func, ast.Attribute)
                          else getattr(call.func, "id", None))
                if callee in _UNATTENDED_DOWNSTREAM:
                    seen.append(callee)
                    # `kw.arg is None` 是 `**something` 展開。它一定要算成旋鈕：
                    # Grok 2026-09-18 實測 `tick(..., **{"apply": False})` 會讓這條測試
                    # 保持綠——旋鈕接好了、只差一個字，而護欄說「連 False 都不行」。
                    # 看不懂的呼叫要當成有問題，不是當成沒問題（fail-closed）。
                    keywords |= {kw.arg if kw.arg else "**" for kw in call.keywords}
            return seen, keywords
    raise AssertionError(f"找不到函式 {func_name}——進入點被改名時，護欄不該安靜失效")


class NoAccidentalSendTests(unittest.TestCase):
    """這幾條驗的是「這一行防護還在不在」。不需要資料庫就證明得了，
    而它正是最容易在改版時被順手刪掉的東西（同 tests/test_admin_campaigns.py）。"""

    def test_the_admin_page_cannot_reach_the_sending_function_at_all(self):
        # 後台不呼叫 run_journey，就沒有一個 apply 參數可以被加上去。
        # 這比「檢查有沒有寫 apply=True」強一級：那種檢查擋不住有人先接參數、
        # 下一次改版才把它打開。
        self.assertNotIn("run_journey", _calls(SOURCES["admin_journeys"]),
                         "後台開始呼叫送出函式了——那等於把 allow_list 這道鎖從介面繞過去")
        self.assertNotIn("apply", _keywords(SOURCES["admin_journeys"]),
                         "後台出現了一個叫 apply 的參數；這一頁的天花板是預演")

    def test_no_entry_point_turns_sending_on_by_itself(self):
        # `_run_cli` 在名單裡，是因為它才是真正跑命令列的那一支：只把 `--apply`
        # 擋在 parser 外面的話，有人直接在 `_run_cli` 裡傳 apply=True，parser 那條仍然綠。
        #
        # 這條測的是「有沒有傳 True」，所以四支現在都是空清單（實測 `[]`）——它只在
        # 有人寫出 `apply=True` 的那一刻才咬人，**不是**迴圈「不會送」的證明。
        # 迴圈的證明在 test_the_background_loop_itself_never_reaches_line（行為層），
        # 以及上面兩條硬化（旋鈕層）。Grok 2026-09-18 Minor 3。
        for name in ("scheduled_pass", "journey_runner_loop", "_build_parser", "_run_cli"):
            with self.subTest(function=name):
                values = _apply_values(SOURCES["journey_runner"], name)
                self.assertNotIn(True, values,
                                 f"{name} 自己把送出打開了；這幾支都是沒有人看著的進入點")

    def test_the_dry_run_helper_hard_codes_apply_false(self):
        """預演傳出去的 apply 必須是寫死的 False。

        接成參數（`apply=apply`）的話，這支函式就只差一個呼叫端就會變成
        「發給全部到期的人」的送出鈕——而它的名單本來就是所有人。
        """
        self.assertEqual(_apply_values(SOURCES["journey_runner"], "preview_journey"),
                         [False],
                         "預演沒有把 apply 寫死成 False")

    def test_the_unattended_entry_points_have_no_sending_knob_at_all(self):
        """沒有人看著的那兩支，連參數都不准有 apply／allow_list。

        上面那條擋的是「傳 True」，這一條擋的是「先把參數接好」——接好之後就
        只差呼叫端，而這兩支的呼叫端是每五分鐘跑一次的排程，它不會問任何人。
        """
        for name in _UNATTENDED_ENTRY_POINTS:
            with self.subTest(function=name):
                params = set(inspect.signature(getattr(journey_runner, name)).parameters)
                self.assertTrue(params, f"{name} 一個參數都讀不到，這條斷言就是空的")
                for knob in ("apply", "allow_list"):
                    self.assertNotIn(
                        knob, params,
                        f"{name} 多了一個 {knob} 參數。這兩支是沒有人在旁邊看的進入點，"
                        "它們的天花板是排入＋預演；真的要送是人帶著名單呼叫 tick")

    def test_the_unattended_entry_points_do_not_hand_a_knob_downstream(self):
        """它們往下游傳的關鍵字裡不准有 apply／allow_list——連 False 都不行。"""
        for name in _UNATTENDED_ENTRY_POINTS:
            with self.subTest(function=name):
                seen, keywords = _downstream_send_kwargs(SOURCES["journey_runner"], name)
                self.assertTrue(
                    seen,
                    f"{name} 裡找不到任何下游呼叫（{'／'.join(_UNATTENDED_DOWNSTREAM)}）："
                    "不是接線被改名了，就是這條斷言在對空氣說話")
                for knob in ("apply", "allow_list", "**"):
                    self.assertNotIn(
                        knob, keywords,
                        f"{name} 把 {knob} 往下游傳了。傳 False 一樣不行（旋鈕接好之後，"
                        "改成 True 只是一個字母的事）；`**` 展開一樣不行，因為那等於"
                        "把參數藏在這道檢查看不到的地方")

    def test_the_command_line_has_no_switch_that_sends(self):
        """這一行指令會被貼進工作排程器然後兩年沒有人再看一眼。"""
        parser = journey_runner._build_parser()
        with self.assertRaises(SystemExit):
            parser.parse_args(["--tenant", "1", "--apply"])
        args = parser.parse_args(["--tenant", "1"])
        self.assertEqual(args.tenant, [1])

    def test_every_admin_endpoint_checks_who_is_asking(self):
        for name in ("journey_list", "journey_detail", "preview_journey_page"):
            with self.subTest(endpoint=name):
                body = _BODIES["admin_journeys"][name]
                self.assertIn("_guard", body, f"{name} 沒有任何權限關卡")

    def test_the_two_locks_are_decided_in_one_place(self):
        """兩個條件的檢查集中在 `_send_decision`。散開來寫的話，
        日後新增進入點的人只會照抄其中一半，而少抄的永遠是名單那一半。"""
        self.assertFalse(journey_runner._send_decision(False, ("U1",))[0])
        self.assertFalse(journey_runner._send_decision(True, ())[0])
        self.assertTrue(journey_runner._send_decision(True, ("U1",))[0])
        for refused in (journey_runner._send_decision(False, ("U1",)),
                        journey_runner._send_decision(True, ())):
            self.assertTrue(refused[1].strip(), "拒絕送出卻沒有留下一句可以顯示的原因")

    def test_a_blank_only_list_is_cleaned_down_to_nothing(self):
        self.assertEqual(journey_runner._clean_allow_list(["", "  "]), ())
        self.assertEqual(journey_runner._clean_allow_list([" U1 ", "U2"]), ("U1", "U2"))
        self.assertEqual(journey_runner._clean_allow_list(None), ())


# ------------------------------------------------------------ 心跳（2026-09-18）
#
# 旅程每五分鐘一輪，這幾天四個品牌都是 0 人。「迴圈在跑但沒人符合」與「迴圈卡住／死掉」
# 在後台原本一模一樣。這一段驗的是：心跳真的由迴圈寫、寫的順序對、狀態判得出差別。
#
# 每一條都打在「狀態不是 ok」或「時間沒有前進」，不打在「有這些欄位」——
# 只驗欄位存在的話，把寫入那一行刪掉，欄位照樣在、值是 None，燈照樣綠。
# 用的都是真的 asyncio task，不用假 task：替身只會回答被問到的那幾個問題。

UTC = timezone.utc
T0 = datetime(2026, 9, 18, 4, 30, tzinfo=UTC)      # 台北 12:30，正式站第一輪那一刻


def _heartbeat(**kw):
    return journey_runner.Heartbeat(**kw)


class HeartbeatStatusTests(unittest.TestCase):
    """純函式 `loop_status`：門檻、時區、優先順序。時間全部注入，不讀牆上的時鐘。"""

    def _done(self, **kw):
        base = dict(interval_seconds=300, loop_started_at=T0 - timedelta(hours=1),
                    last_pass_started_at=T0 - timedelta(seconds=5), last_pass_ok_at=T0,
                    last_summary={"tenants": 4, "enrolled": 0, "planned": 0, "sent": 0,
                                  "applied": False})
        base.update(kw)
        return _heartbeat(**base)

    def test_the_gap_threshold_is_three_intervals_and_bites_both_ways(self):
        """M5：門檻改成非常大的數，16 分鐘那條要紅；14 分鐘那條是正對照。"""
        hb = self._done()
        self.assertEqual(journey_runner.loop_status(hb, None, now=T0 + timedelta(minutes=14)).state,
                         "ok")
        self.assertEqual(journey_runner.loop_status(hb, None, now=T0 + timedelta(minutes=16)).state,
                         "stale", "上一輪 16 分鐘前完成、5 分鐘一輪，已經漏了三輪")

    def test_the_gap_threshold_follows_the_interval(self):
        """M14：interval 改短，門檻要跟著變短。寫死 900 秒的話，一分鐘一輪的迴圈停四分鐘還是綠。"""
        hb = self._done(interval_seconds=60)
        self.assertEqual(journey_runner.loop_status(hb, None, now=T0 + timedelta(minutes=4)).state,
                         "stale")

    def test_a_naive_now_is_refused(self):
        """M13 的一半：沒有時區的時間跟 UTC 差八小時，足以把十五分鐘的門檻翻過去。"""
        with self.assertRaises(ValueError):
            journey_runner.loop_status(self._done(), None, now=datetime(2026, 9, 18, 12, 30))

    def test_a_retry_after_a_failure_is_not_shown_as_healthy(self):
        """Grok r1 Minor 1：上一輪失敗、這一輪正在重試——不能是綠字「正常（這一輪進行中）」。"""
        hb = _heartbeat(interval_seconds=300, last_error="RuntimeError", last_error_at=T0,
                        last_pass_ok_at=T0 - timedelta(minutes=5),
                        last_pass_started_at=T0 + timedelta(seconds=1))
        status = journey_runner.loop_status(hb, None, now=T0 + timedelta(seconds=2))
        self.assertEqual(status.state, "failing", status)
        self.assertIn("重試", status.headline)

    def test_a_retry_that_hangs_is_stuck_not_still_retrying(self):
        """Grok r2 I1：stuck 必須優先於 failing。

        兩個 if 對調的話，重試卡了 31 分鐘會寫「正在重試、還在跑」——兩者都是警示色，
        但文字會讓值班的人以為它還在前進。只測其中一種狀態的測試抓不到這個順序。
        """
        hb = _heartbeat(interval_seconds=300, last_error="RuntimeError", last_error_at=T0,
                        last_pass_ok_at=T0 - timedelta(minutes=5),
                        last_pass_started_at=T0 + timedelta(seconds=1))
        status = journey_runner.loop_status(hb, None, now=T0 + timedelta(minutes=32))
        self.assertEqual(status.state, "stuck", status)

    def test_no_task_and_no_heartbeat_is_missing_not_ok(self):
        self.assertEqual(journey_runner.loop_status(None, None, now=T0).state, "missing")

    def test_a_pass_where_nobody_qualifies_is_healthy(self):
        """M15（正對照）：四個品牌都 0 人是正式站今天的真實樣子，那必須是 ok。"""
        status = journey_runner.loop_status(self._done(), None, now=T0 + timedelta(minutes=1))
        self.assertEqual(status.state, "ok")
        self.assertIn("排入 0 人", status.detail)
        self.assertIn("不是故障", status.detail)


class HeartbeatLoopTests(unittest.IsolatedAsyncioTestCase):
    """跑真的 `journey_runner_loop`，只把 `scheduled_pass` 換成可以控制的一輪。

    這裡換掉 scheduled_pass 是可以的：受測的是迴圈自己寫心跳的順序，不是一輪裡面做了什麼
    （一輪裡面有沒有送，由上面 JourneyRunnerTests 的行為測試守）。
    """

    async def asyncSetUp(self):
        # 時鐘每被問一次就前進 1 毫秒，跟真的時鐘一樣「不會停」。
        # 第一版用凍結的時鐘：「開始」與「完成」拿到同一個時間戳，於是 M2（在開頭就寫
        # 完成）抓不抓得到，只剩產品碼裡 `>` 還是 `>=` 那一個字元——那是巧合，不是證明。
        self.base = T0
        self.ticks = 0

        def fake_now():
            self.ticks += 1
            return self.base + timedelta(milliseconds=self.ticks)
        patcher = mock.patch.object(journey_runner, "_now", fake_now)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.calls = 0

    async def _start(self, fake_pass, *, interval=3600):
        patcher = mock.patch.object(journey_runner, "scheduled_pass", fake_pass)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.app = types.SimpleNamespace(state=types.SimpleNamespace())
        self.task = asyncio.create_task(
            journey_runner.journey_runner_loop(self.app, sleep_seconds=interval))

        async def stop():
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self.task
        self.addAsyncCleanup(stop)

    async def _until(self, predicate, what):
        """等到條件成立才往下（最多 2000 個事件迴圈回合）。

        第一版固定等 10 回合：夠快的機器上會過、慢的時候會在迴圈寫完心跳之前就斷言。
        那種失敗只會假紅不會假綠，但假紅會讓人學會重跑直到綠（Grok r1 Minor 3）。
        """
        for _ in range(2000):
            if predicate():
                return
            await asyncio.sleep(0)
        self.fail(f"等不到：{what}")

    def _hb(self):
        return getattr(self.app.state, "journey_heartbeat", None)

    def _status(self, now):
        return journey_runner.loop_status(self.app.state.journey_heartbeat, self.task, now=now)

    async def test_a_finished_pass_is_recorded_after_it_returns(self):
        """M1：刪掉寫 last_pass_ok_at 那一行，跑完一輪之後狀態就不會是 ok。"""
        async def one_pass(app):
            self.base = T0 + timedelta(seconds=10)      # 這一輪跑了十秒
            return [journey_runner.TickReport(tenant_id=i) for i in (21, 3, 1, 2)]
        await self._start(one_pass)
        await self._until(lambda: self._hb() and self._hb().last_pass_ok_at, "第一輪寫完 ok")
        status = self._status(T0 + timedelta(minutes=1))
        self.assertEqual(status.state, "ok", status)
        self.assertGreaterEqual(self.app.state.journey_heartbeat.last_pass_ok_at,
                                T0 + timedelta(seconds=10), "完成時間不是在這一輪返回之後才寫的")
        self.assertIn("4 個品牌", status.detail)

    async def test_a_pass_that_never_returns_is_stuck_while_the_task_stays_alive(self):
        """M2／M3：卡在 pool.acquire 的那一輪，task 沒死、done() 是 False——跟健康時同形。

        能分出來，靠的是「這一輪何時開始」。在開頭就寫「完成」的話（M2），卡住的這一輪
        第 10 分鐘會顯示 **ok**——病最典型的樣子：迴圈卡住，後台說一切正常。
        （初稿這裡寫「會變成 stale」，是錯的：interval 3600 秒時 stale 門檻是三小時。Grok r1 I2。）
        """
        async def hang(app):
            await asyncio.Event().wait()
        await self._start(hang)
        await self._until(lambda: self._hb() and self._hb().last_pass_started_at, "第一輪開始")
        self.assertFalse(self.task.done(), "fixture wrong：迴圈不該死")
        self.assertEqual(self._status(T0 + timedelta(minutes=10)).state, "starting")
        self.assertEqual(self._status(T0 + timedelta(minutes=31)).state, "stuck")

    async def test_a_failing_pass_keeps_the_loop_alive_and_says_so(self):
        """M4：例外逃出 while True 的話，這裡會變成 dead 而不是 failing。"""
        async def boom(app):
            raise RuntimeError("資料庫連線被拒")
        await self._start(boom)
        await self._until(lambda: self._hb() and self._hb().last_error, "第一輪失敗被記下")
        self.assertFalse(self.task.done(), "一輪失敗就讓整個迴圈死掉了")
        status = self._status(T0 + timedelta(minutes=1))
        self.assertEqual(status.state, "failing", status)
        self.assertIn("RuntimeError", status.detail)
        self.assertNotIn("資料庫連線被拒", status.detail, "例外原文不該進畫面（可能帶連線字串）")

    async def test_a_success_after_a_failure_clears_the_error(self):
        """M10：成功之後不清 last_error，燈會一直黃。"""
        async def flaky(app):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("第一次失敗")
            if self.calls == 2:
                self.base = T0 + timedelta(seconds=30)
                return []
            await asyncio.Event().wait()
        await self._start(flaky, interval=0)
        await self._until(lambda: self.calls >= 3, "第三輪開始")
        self.assertGreaterEqual(self.calls, 2, "fixture wrong：第二輪沒有跑")
        self.assertIsNone(self.app.state.journey_heartbeat.last_error)
        self.assertEqual(self._status(T0 + timedelta(minutes=1)).state, "running",
                         "第三輪進行中、上一輪成功：應該是 running，不是 failing")

    async def test_shutdown_is_not_recorded_as_an_error(self):
        """M12：CancelledError 是關機，不是故障。寫進 last_error 的話，關機會看起來像壞掉。"""
        async def hang(app):
            await asyncio.Event().wait()
        await self._start(hang)
        await self._until(lambda: self._hb() and self._hb().last_pass_started_at, "第一輪開始")
        self.task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self.task
        self.assertIsNone(self.app.state.journey_heartbeat.last_error)
        status = self._status(T0 + timedelta(minutes=1))
        self.assertEqual(status.state, "dead")
        self.assertIn("取消", status.detail)
        self.assertNotIn("CancelledError", status.detail)

    async def test_a_task_that_died_of_an_exception_is_dead(self):
        async def died():
            raise KeyError("x")
        task = asyncio.create_task(died())
        await asyncio.wait([task])
        status = journey_runner.loop_status(_heartbeat(), task, now=T0)
        self.assertEqual(status.state, "dead")
        self.assertIn("KeyError", status.detail)


class HeartbeatRealClockTests(unittest.IsolatedAsyncioTestCase):
    """M13 的另一半：這一條**刻意不換掉 `_now`**。

    上面的測試都凍結了時間，所以「`_now` 改回沒有時區的 datetime.now()」這發突變打不到它們。
    這一條用真的時鐘跑一輪，再用帶時區的 now 去判——時間混用時會直接炸。
    """

    async def test_the_loop_records_timezone_aware_times(self):
        async def quick(app):
            return []
        with mock.patch.object(journey_runner, "scheduled_pass", quick):
            app = types.SimpleNamespace(state=types.SimpleNamespace())
            task = asyncio.create_task(journey_runner.journey_runner_loop(app, sleep_seconds=3600))
            try:
                for _ in range(2000):
                    hb = getattr(app.state, "journey_heartbeat", None)
                    if hb is not None and hb.last_pass_ok_at is not None:
                        break
                    await asyncio.sleep(0)
                hb = app.state.journey_heartbeat
                self.assertIsNotNone(hb.last_pass_ok_at.tzinfo, "心跳寫了沒有時區的時間")
                status = journey_runner.loop_status(hb, task, now=datetime.now(timezone.utc))
                self.assertEqual(status.state, "ok")
            finally:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task


class HeartbeatWithRealBrandsTests(IsolatedSchemaTestCase):
    """M15 走真的 scheduled_pass：四個品牌、沒有啟用中的旅程——正式站今天的樣子。"""

    WHAT = "旅程心跳（四品牌 0 人必須是 ok）"
    PREFIX = "jrheart"
    EXTRA_MIGRATIONS = ("024-member-tags.sql", "030-broadcast-campaigns.sql",
                        "031-journeys.sql")

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"hb-{stamp}", f"心跳測試服務 {stamp}")
            self.tenant_ids = [await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"hb{n}-{stamp}", f"心跳品牌{n}", sid) for n in range(4)]

    async def test_four_brands_with_nobody_eligible_is_ok(self):
        app = fake_app(self.pool, self.tenant_ids)
        task = asyncio.create_task(journey_runner.journey_runner_loop(app, sleep_seconds=3600))
        try:
            hb = None
            for _ in range(200):                      # 最多等 10 秒，一輪跑完就走
                await asyncio.sleep(0.05)
                hb = getattr(app.state, "journey_heartbeat", None)
                if hb is not None and hb.last_pass_ok_at is not None:
                    break
            self.assertIsNotNone(hb and hb.last_pass_ok_at, "一輪都沒有跑完")
            status = journey_runner.loop_status(hb, task, now=datetime.now(timezone.utc))
            self.assertEqual(status.state, "ok", status)
            self.assertEqual(hb.last_summary["tenants"], 4)
            self.assertEqual(hb.last_summary["enrolled"], 0)
            self.assertEqual(hb.last_summary["sent"], 0)
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
