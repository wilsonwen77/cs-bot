"""顧客行為事件的接線：真資料庫測試。

這一檔驗的是「零件有沒有插電」，不是「零件長得對不對」。
app/members.py 早就定義了 MENU_CLICK／FORM_SUBMIT／LINK_CLICK 三個常數，
但常數不會自己變成資料——在 app/member_activity.py 出現以前，
整個專案沒有任何一行程式碼會產生這三種事件。而事件沒記就永遠補不回來，
所以這裡每一個 allow 面的測試問的都是同一句話：**跑完之後，時間軸上真的有那一筆嗎。**

為什麼要真 DB：三個寫入路徑的價值有一半在 SQL 語義——
品牌牆是不是真的寫在 WHERE 裡、channel_account_id 是不是真的從會員那一列查出來、
事件寫進去之後 member_tags.apply_rule 是不是真的撈得到它。
用假物件測這些等於測我自己寫的假物件（2026-09-03 的 fake-pool 假綠燈就是這樣來的）。

規則版的「下一步建議」不碰資料庫，所以獨立成一個純函式的 TestCase：
沒有資料庫的環境也該跑得到它，那是它做成規則而不是 LLM 換來的好處之一。
"""
import datetime as dt
import json
import pathlib
import sys
import unittest
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from db_isolated_schema import IsolatedSchemaTestCase  # noqa: E402
from app import member_activity, member_tags, members  # noqa: E402


def _ago(**kwargs) -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc) - dt.timedelta(**kwargs)


class BrokenPool:
    """任何 acquire 都炸。用來驗旁路取捨：記不起來不該讓顧客卡住。"""

    def acquire(self):
        class Ctx:
            async def __aenter__(inner):
                raise RuntimeError("資料庫掛了")

            async def __aexit__(inner, *exc):
                return False
        return Ctx()


class MemberActivityWiringTests(IsolatedSchemaTestCase):
    WHAT = "顧客行為事件接線（menu_click／form_submit／link_click）"
    PREFIX = "member_activity"
    # 024 不在核心清單裡，但「事件能不能餵給貼標規則」正是這一刀的目的，
    # 少了它就只能驗到寫入、驗不到用途。
    EXTRA_MIGRATIONS = ("024-member-tags.sql",)

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.uid = f"U{uuid.uuid4().hex}"
        self.tenant_id = await self._brand("a")
        self.other_tenant_id = await self._brand("b")

    async def _brand(self, tag: str) -> int:
        stamp = f"{tag}-{uuid.uuid4().hex[:8]}"
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"act-{stamp}", f"行為測試服務 {stamp}")
            return await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"act-{stamp}", f"行為測試品牌 {stamp}", sid)

    async def _member(self, tenant_id: int | None = None) -> int:
        return await members.ensure_member(
            self.pool, tenant_id=tenant_id or self.tenant_id, channel="line",
            external_user_id=f"U{uuid.uuid4().hex}")

    async def _events(self, member_id: int) -> list[dict]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT event_type, source, payload, channel, channel_account_id"
                "  FROM member_events WHERE member_id=$1 ORDER BY id", member_id)
        out = []
        for row in rows:
            item = dict(row)
            # asyncpg 沒註冊 JSONB codec 時回的是字串（同 forms._decode_json 的理由）。
            if isinstance(item["payload"], (str, bytes)):
                item["payload"] = json.loads(item["payload"])
            out.append(item)
        return out

    # ------------------------------------------------------------- allow 面
    async def test_a_menu_click_lands_on_the_timeline(self):
        mid = await member_activity.record_menu_click(
            self.pool, tenant_id=self.tenant_id, channel="line",
            external_user_id=self.uid, postback_data="action=product&id=insole")
        self.assertIsNotNone(mid, "選單點擊沒有記成——這條免費的興趣訊號漏掉了")
        events = await self._events(mid)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event_type"], members.MENU_CLICK)
        self.assertEqual(events[0]["source"], "menu:product")
        # 原始 data 一定要留：解析規則之後會改，改完要能拿舊資料重跑。
        self.assertEqual(events[0]["payload"]["data"], "action=product&id=insole")
        self.assertEqual(events[0]["payload"]["params"]["id"], "insole")

    async def test_a_menu_click_keeps_the_account_coordinate(self):
        """同一個 userId 在兩個官方帳號是兩個人，事件不能記到別家帳號頭上。"""
        mid = await member_activity.record_menu_click(
            self.pool, tenant_id=self.tenant_id, channel="line",
            external_user_id=self.uid, postback_data="action=coupon",
            channel_account_id=7)
        events = await self._events(mid)
        self.assertEqual(events[0]["channel_account_id"], 7)

    async def test_the_menu_click_is_what_a_tagging_rule_picks_up(self):
        """接上（插電）實證：事件寫進去 ≠ 貼標規則撈得到。

        規格 §4 的自動貼標條件是靠 member_tags.apply_rule 回溯掃事件的，
        這條驗的是「點過選單的人」真的會被那句 SQL 撈起來貼上標籤——
        少了這一步，前面那些事件只是躺在表裡沒人用的字。
        """
        await member_activity.record_menu_click(
            self.pool, tenant_id=self.tenant_id, channel="line",
            external_user_id=self.uid, postback_data="action=product&id=insole")
        await member_tags.create_tag(
            self.pool, tenant_id=self.tenant_id, slug="clicked-menu",
            name="點過選單", category=member_tags.AUTO)
        tagged = await member_tags.apply_rule(
            self.pool, tenant_id=self.tenant_id, tag_slug="clicked-menu",
            event_type=members.MENU_CLICK)
        self.assertEqual(tagged, 1, "點過選單的人沒有被貼標規則撈到")

    async def test_a_form_submit_lands_on_the_timeline(self):
        mid = await self._member()
        ok = await member_activity.record_form_submit(
            self.pool, tenant_id=self.tenant_id, member_id=mid,
            form_slug="satisfaction", kind="survey", status="submitted")
        self.assertTrue(ok)
        events = await self._events(mid)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event_type"], members.FORM_SUBMIT)
        self.assertEqual(events[0]["source"], "form:satisfaction")
        self.assertEqual(events[0]["payload"], {"kind": "survey", "status": "submitted"})
        # 通路欄位是從會員那一列查出來的，不是呼叫端傳的。
        self.assertEqual(events[0]["channel"], "line")

    async def test_a_waitlisted_signup_is_recorded_as_waitlisted(self):
        """正取與候補要分得出來：把候補者當成報名成功的人發訊息，
        代價是活動當天多來一群沒有座位的人。"""
        mid = await self._member()
        await member_activity.record_form_submit(
            self.pool, tenant_id=self.tenant_id, member_id=mid,
            form_slug="expo-signup", kind="signup", status="waitlisted")
        events = await self._events(mid)
        self.assertEqual(events[0]["payload"]["status"], "waitlisted")

    async def test_a_link_click_by_a_known_member_lands_on_the_timeline(self):
        mid = await self._member()
        result = await member_activity.record_link_click(
            self.pool, code="Ab3XyZ9", member_id=mid, tenant_id=self.tenant_id)
        self.assertTrue(result.recorded)
        self.assertEqual(result.reason, "recorded")
        events = await self._events(mid)
        self.assertEqual(events[0]["event_type"], members.LINK_CLICK)
        # 短碼大小寫有意義（short_links 的字元集同時有 A 與 a），不能被正規化掉。
        self.assertEqual(events[0]["source"], "link:Ab3XyZ9")

    async def test_an_interaction_refreshes_the_last_seen_time(self):
        """填問卷、點連結都是「他還在」的鐵證。

        不更新 last_seen_at 的話，上週才填過問卷的人會在 30 天後被
        suggest_next_action 建議「喚回」，而那封訊息會讓顧客覺得我們沒在看。
        """
        mid = await self._member()
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE members SET last_seen_at = NOW() - INTERVAL '40 days' WHERE id=$1",
                mid)
            await member_activity.record_form_submit(
                self.pool, tenant_id=self.tenant_id, member_id=mid,
                form_slug="satisfaction", kind="survey", status="submitted")
            stale = await conn.fetchval(
                "SELECT last_seen_at < NOW() - INTERVAL '1 day' FROM members WHERE id=$1",
                mid)
        self.assertFalse(stale, "記了事件卻沒更新活躍時間——這個人會被誤判成該喚回")

    # -------------------------------------------------------------- deny 面
    async def test_an_anonymous_link_click_is_not_recorded(self):
        """認不出人的點擊不進會員時間軸——沒有人就沒有時間軸可以掛。

        但呼叫端要能分辨「認不出人」與「寫失敗」：前者每天都在發生，
        後者是要有人去看的故障。兩者都回 False 的話，故障永遠不會被發現。
        """
        result = await member_activity.record_link_click(
            self.pool, code="Ab3XyZ9", member_id=None, tenant_id=self.tenant_id)
        self.assertFalse(result.recorded)
        self.assertEqual(result.reason, "anonymous")
        async with self.pool.acquire() as conn:
            total = await conn.fetchval(
                "SELECT count(*) FROM member_events WHERE event_type=$1",
                members.LINK_CLICK)
        self.assertEqual(total, 0, "認不出人卻硬記了一筆事件——那筆掛在誰身上？")

    async def test_an_empty_postback_is_not_recorded(self):
        """LINE 規定 postback 一定帶 data；空的代表我們自己的按鈕設定漏填了。
        記下來只會長出一排既不能貼標、也查不出是哪顆按鈕的雜訊。"""
        mid = await member_activity.record_menu_click(
            self.pool, tenant_id=self.tenant_id, channel="line",
            external_user_id=self.uid, postback_data="   ")
        self.assertIsNone(mid)
        async with self.pool.acquire() as conn:
            total = await conn.fetchval("SELECT count(*) FROM member_events")
        self.assertEqual(total, 0)

    async def test_a_form_submit_for_another_brand_is_not_recorded(self):
        """品牌牆寫在 WHERE 裡（沿用 member_tags 的寫法）：
        帶了 B 品牌卻拿 A 品牌的人來記，是一條不存在的路徑，不是一條被擋下的路徑。"""
        mid = await self._member(self.tenant_id)
        ok = await member_activity.record_form_submit(
            self.pool, tenant_id=self.other_tenant_id, member_id=mid,
            form_slug="satisfaction", kind="survey", status="submitted")
        self.assertFalse(ok)
        self.assertEqual(await self._events(mid), [])

    async def test_a_form_submit_without_a_slug_is_not_recorded(self):
        """slug 是空的話 source 會變成 'form:'，所有表單的事件從此擠在同一格。"""
        mid = await self._member()
        ok = await member_activity.record_form_submit(
            self.pool, tenant_id=self.tenant_id, member_id=mid,
            form_slug="  ", kind="survey", status="submitted")
        self.assertFalse(ok)
        self.assertEqual(await self._events(mid), [])

    # ------------------------------------------------------- 旁路（不拋例外）
    async def test_none_of_the_three_raises_when_the_write_fails(self):
        """三個函式都掛在顧客等待中的路徑上：按了選單、送出表單、點了連結。
        記不起來是我們的損失，讓顧客卡住是顧客的損失。"""
        broken = BrokenPool()
        self.assertIsNone(await member_activity.record_menu_click(
            broken, tenant_id=self.tenant_id, channel="line",
            external_user_id=self.uid, postback_data="action=product"))
        self.assertFalse(await member_activity.record_form_submit(
            broken, tenant_id=self.tenant_id, member_id=1,
            form_slug="satisfaction", kind="survey", status="submitted"))
        result = await member_activity.record_link_click(
            broken, code="Ab3XyZ9", member_id=1)
        self.assertFalse(result.recorded)
        self.assertEqual(result.reason, "not_written",
                         "寫入失敗被講成 anonymous 的話，故障會被當成正常")


class PostbackParsingTests(unittest.TestCase):
    """postback data 的格式約定。純函式，不需要資料庫。"""

    def test_the_agreed_format_becomes_a_menu_source(self):
        source, payload = member_activity.parse_postback("action=product&id=insole")
        self.assertEqual(source, "menu:product")
        self.assertEqual(payload["params"], {"action": "product", "id": "insole"})

    def test_the_short_key_works_too(self):
        source, _ = member_activity.parse_postback("a=coupon&campaign=88")
        self.assertEqual(source, "menu:coupon")

    def test_a_malformed_payload_degrades_to_the_raw_string(self):
        """畸形的 data 多半是我們自己按鈕設錯了。
        這時原文是唯一能查出「是哪顆按鈕」的線索，比一律回 unknown 有用得多。"""
        source, payload = member_activity.parse_postback("買鞋墊")
        self.assertEqual(source, "menu:買鞋墊")
        self.assertEqual(payload["data"], "買鞋墊")
        self.assertEqual(payload["params"], {})

    def test_a_query_string_without_an_action_still_says_something(self):
        source, _ = member_activity.parse_postback("id=insole&from=rich-menu")
        self.assertEqual(source, "menu:id-insole-from-rich-menu")

    def test_unsafe_characters_never_reach_the_source(self):
        """source 會被貼到後台設定、寫進 SQL 條件、印進報表——
        夾一個空白或引號，這三個地方會有三種不同的壞法。"""
        source, _ = member_activity.parse_postback("action=Buy Now'; DROP")
        self.assertEqual(source, "menu:buy-now-drop")

    def test_nothing_at_all_does_not_blow_up(self):
        source, payload = member_activity.parse_postback(None)
        self.assertEqual(source, "menu:unknown")
        self.assertEqual(payload["data"], "")


class NextActionRuleTests(unittest.TestCase):
    """下一步建議的五條規則與預設。**這是規則不是 AI**——
    可測試正是不用 LLM 換來的好處，這個類別就是那句話的兌現。"""

    def _member(self, **overrides) -> dict:
        """一位「什麼都正常」的會員：有電話、最近有互動、加入很久了。"""
        base = {
            "is_blocked": False,
            "joined_at": _ago(days=90),
            "last_seen_at": _ago(days=1),
            "contact_phone": "0912345678",
            "contact_email": None,
            "contact_landline": None,
            "tags": [],
        }
        base.update(overrides)
        return base

    def test_a_blocked_member_should_not_be_pushed_again(self):
        """對封鎖的人推播是「發不出去還照算配額」，所以它排在最前面。"""
        self.assertEqual(
            member_activity.suggest_next_action(
                self._member(is_blocked=True, last_seen_at=_ago(days=60))),
            member_activity.NEXT_STOP_PUSHING)

    def test_a_compliance_sensitive_tag_asks_for_a_human(self):
        """法遵風險大於任何行銷機會：問過醫材的人寧可讓真人晚一點回，
        也不要讓自動流程回一句不能回的話。"""
        self.assertEqual(
            member_activity.suggest_next_action(
                self._member(tags=[{"slug": "問過醫材"}])),
            member_activity.NEXT_HUMAN_HANDOFF)

    def test_a_plain_slug_list_works_as_tags_too(self):
        self.assertEqual(
            member_activity.suggest_next_action(self._member(tags=["medical-question"])),
            member_activity.NEXT_HUMAN_HANDOFF)

    def test_a_quiet_member_should_be_won_back(self):
        self.assertEqual(
            member_activity.suggest_next_action(
                self._member(last_seen_at=_ago(days=31), contact_phone=None)),
            member_activity.NEXT_WIN_BACK,
            "快掉的人比資料不全的人急——喚回要排在留資前面")

    def test_someone_who_just_joined_and_never_spoke_gets_a_welcome(self):
        joined = _ago(days=2)
        self.assertEqual(
            member_activity.suggest_next_action(
                self._member(joined_at=joined, last_seen_at=joined)),
            member_activity.NEXT_WELCOME)

    def test_a_member_without_any_contact_detail_should_be_asked(self):
        self.assertEqual(
            member_activity.suggest_next_action(
                self._member(contact_phone=None, contact_email=None)),
            member_activity.NEXT_ASK_CONTACT)

    def test_an_email_counts_as_a_contact_detail(self):
        self.assertEqual(
            member_activity.suggest_next_action(
                self._member(contact_phone=None, contact_email="a@example.com")),
            member_activity.NEXT_KEEP_WATCHING)

    def test_a_healthy_member_needs_nothing_special(self):
        """預設不是「想不出來」，是一個明確的結論：現在不必打擾他。"""
        self.assertEqual(member_activity.suggest_next_action(self._member()),
                         member_activity.NEXT_KEEP_WATCHING)

    def test_a_naive_timestamp_does_not_disable_the_rule(self):
        """手工組出來的 dict 可能沒有時區。為了一個沒時區的時間戳就放棄判斷，
        會讓建議在最需要它的舊資料上剛好消失。"""
        naive = dt.datetime.utcnow() - dt.timedelta(days=45)
        self.assertEqual(
            member_activity.suggest_next_action(self._member(last_seen_at=naive)),
            member_activity.NEXT_WIN_BACK)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
