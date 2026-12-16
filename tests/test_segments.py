"""分眾查詢的真資料庫測試。

為什麼要真 DB：分眾的價值全在 SQL 語義——品牌牆有沒有真的擋住、
「最近七天沒互動」算的是不是同一個時鐘、封鎖的人有沒有被排除。
這些用假物件測等於測我自己寫的假物件。

deny 面是重點：名單是要拿去打擾真人的，發錯人收不回來。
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
from app import member_tags, members, segments  # noqa: E402


class SegmentTests(IsolatedSchemaTestCase):
    WHAT = "分眾查詢（members 條件組合）"
    PREFIX = "segments"
    # 024 不在核心遷移清單裡（那份清單只放「大家都要」的表），標籤條件要用到
    # member_tags／member_tag_links，所以自己掛上來。沒掛的話標籤那幾條測試
    # 會紅在「表不存在」，而不是紅在真正的語義上。
    EXTRA_MIGRATIONS = ("024-member-tags.sql",)

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.brand_a = await self._brand("a")
        self.brand_b = await self._brand("b")

    async def _brand(self, tag: str) -> int:
        stamp = f"{tag}-{uuid.uuid4().hex[:8]}"
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"seg-{stamp}", f"分眾測試服務 {stamp}")
            return await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"seg-{stamp}", f"分眾測試品牌 {stamp}", sid)

    async def _member(self, tenant_id: int, *, source: str | None = None,
                      blocked: bool = False, last_seen_days_ago: int = 0,
                      phone: str | None = None, channel: str = "line",
                      account: int = 0, uid: str | None = None) -> int:
        """account／uid 是為了多官方帳號那幾條測試：同一個 LINE userId 在同品牌的
        兩個 OA 底下是兩列（sql/026 的理由），要造得出這個狀態才測得到帳號篩選。"""
        uid = uid or f"U{uuid.uuid4().hex}"
        member_id = await members.ensure_member(
            self.pool, tenant_id=tenant_id, channel=channel,
            external_user_id=uid, source=source, channel_account_id=account)
        async with self.pool.acquire() as conn:
            await conn.execute(
                """UPDATE members
                      SET is_blocked = $2,
                          last_seen_at = NOW() - ($3 * INTERVAL '1 day'),
                          contact_phone = $4
                    WHERE id = $1""",
                member_id, blocked, last_seen_days_ago, phone)
        return member_id

    # ------------------------------------------------- 品牌牆（最重要）
    async def test_a_segment_never_crosses_brands(self):
        """跨品牌名單一旦送出去就收不回來，所以這條是硬規則不是選項。"""
        await self._member(self.brand_a)
        await self._member(self.brand_b)
        await self._member(self.brand_b)
        self.assertEqual(await segments.estimate(
            self.pool, segments.Criteria(tenant_id=self.brand_a)), 1)
        self.assertEqual(await segments.estimate(
            self.pool, segments.Criteria(tenant_id=self.brand_b)), 2)

    async def test_a_segment_without_a_brand_is_refused(self):
        with self.assertRaises(segments.SegmentError):
            await segments.estimate(self.pool, segments.Criteria(tenant_id=0))

    # --------------------------------------------------------- 條件
    async def test_blocked_members_are_excluded_by_default(self):
        """封鎖的人不該再收到訊息——預設就排除，不是靠使用者記得勾。"""
        await self._member(self.brand_a)
        await self._member(self.brand_a, blocked=True)
        self.assertEqual(await segments.estimate(
            self.pool, segments.Criteria(tenant_id=self.brand_a)), 1)
        self.assertEqual(await segments.estimate(
            self.pool, segments.Criteria(tenant_id=self.brand_a, exclude_blocked=False)), 2)

    async def test_filtering_by_where_they_came_in(self):
        await self._member(self.brand_a, source="qr-pharmacy")
        await self._member(self.brand_a, source="qr-expo")
        self.assertEqual(await segments.estimate(
            self.pool, segments.Criteria(tenant_id=self.brand_a, join_source="qr-pharmacy")), 1)

    async def test_recently_active_and_gone_quiet_are_opposites(self):
        await self._member(self.brand_a, last_seen_days_ago=1)
        await self._member(self.brand_a, last_seen_days_ago=40)
        active = segments.Criteria(tenant_id=self.brand_a, active_within_days=7)
        quiet = segments.Criteria(tenant_id=self.brand_a, quiet_for_days=7)
        self.assertEqual(await segments.estimate(self.pool, active), 1)
        self.assertEqual(await segments.estimate(self.pool, quiet), 1)

    async def test_contradictory_time_conditions_are_refused(self):
        """「七天內有互動」且「七天內沒互動」是空集合——使用者八成想錯了。"""
        with self.assertRaises(segments.SegmentError):
            await segments.estimate(self.pool, segments.Criteria(
                tenant_id=self.brand_a, active_within_days=7, quiet_for_days=7))

    async def test_filtering_by_whether_they_left_contact_details(self):
        await self._member(self.brand_a, phone="0912345678")
        await self._member(self.brand_a)
        self.assertEqual(await segments.estimate(
            self.pool, segments.Criteria(tenant_id=self.brand_a, has_contact=True)), 1)
        self.assertEqual(await segments.estimate(
            self.pool, segments.Criteria(tenant_id=self.brand_a, has_contact=False)), 1)

    async def test_filtering_by_what_they_did_and_never_did(self):
        talked = await self._member(self.brand_a)
        await members.record_event(
            self.pool, tenant_id=self.brand_a, channel="line",
            external_user_id=(await self._external_of(talked)),
            event_type=members.MESSAGE)
        await self._member(self.brand_a)
        did = segments.Criteria(tenant_id=self.brand_a, did_event=members.MESSAGE)
        never = segments.Criteria(tenant_id=self.brand_a, never_did_event=members.MESSAGE)
        self.assertEqual(await segments.estimate(self.pool, did), 1)
        self.assertEqual(await segments.estimate(self.pool, never), 1)

    async def _external_of(self, member_id: int) -> str:
        async with self.pool.acquire() as conn:
            return await conn.fetchval(
                "SELECT external_user_id FROM members WHERE id=$1", member_id)

    # ----------------------------------------------------------- 標籤條件
    async def _tag(self, tenant_id: int, slug: str) -> int:
        return await member_tags.create_tag(self.pool, tenant_id=tenant_id, slug=slug)

    async def _tagged(self, tenant_id: int, *slugs: str, blocked: bool = False) -> int:
        member_id = await self._member(tenant_id, blocked=blocked)
        for slug in slugs:
            self.assertTrue(
                await member_tags.attach(self.pool, member_id=member_id, tag_slug=slug),
                f"標籤 {slug} 沒貼上去，後面的斷言都不算數")
        return member_id

    async def test_filtering_by_a_tag_they_have_or_lack(self):
        await self._tag(self.brand_a, "vip")
        await self._tagged(self.brand_a, "vip")
        await self._member(self.brand_a)
        self.assertEqual(await segments.estimate(self.pool, segments.Criteria(
            tenant_id=self.brand_a, has_tag="vip")), 1)
        self.assertEqual(await segments.estimate(self.pool, segments.Criteria(
            tenant_id=self.brand_a, lacks_tag="vip")), 1)

    async def test_any_all_and_none_of_several_tags(self):
        """規格 §4 要的 AND／OR／NOT，在標籤這一個維度上的三種形狀。"""
        for slug in ("vip", "coupon", "quiet"):
            await self._tag(self.brand_a, slug)
        both = await self._tagged(self.brand_a, "vip", "coupon")
        await self._tagged(self.brand_a, "vip")
        await self._tagged(self.brand_a, "quiet")
        pair = ("vip", "coupon")
        self.assertEqual(await segments.estimate(self.pool, segments.Criteria(
            tenant_id=self.brand_a, any_tags=pair)), 2, "任一個＝OR")
        self.assertEqual([m["id"] for m in await segments.members_in(
            self.pool, segments.Criteria(tenant_id=self.brand_a, all_tags=pair))],
            [both], "全都要有＝只剩兩個標籤都在身上的那一位")
        self.assertEqual(await segments.estimate(self.pool, segments.Criteria(
            tenant_id=self.brand_a, none_tags=pair)), 1, "一個都不能有＝NOT")

    async def test_repeating_a_tag_in_the_list_does_not_empty_the_group(self):
        """all_tags 是拿「命中的標籤種類數」比對清單長度；清單裡有重複而沒去重，
        那個比較永遠不成立，整條件會安靜地變成 0 人。"""
        await self._tag(self.brand_a, "vip")
        await self._tagged(self.brand_a, "vip")
        self.assertEqual(await segments.estimate(self.pool, segments.Criteria(
            tenant_id=self.brand_a, all_tags=("vip", "VIP", " vip "))), 1)

    async def test_a_tag_slug_shared_by_two_brands_is_not_the_same_tag(self):
        """A 品牌的 vip 與 B 品牌的 vip 是兩個毫不相干的標籤（sql/024 的
        UNIQUE (tenant_id, slug) 就是這個意思）。slug 同名是常態不是意外，
        所以標籤子查詢自己也得帶品牌等值——只比對 slug 會把別家的客人
        混進這一家的名單，而名單是要拿去打擾真人的。
        """
        await self._tag(self.brand_a, "vip")
        b_vip = await self._tag(self.brand_b, "vip")
        mine = await self._tagged(self.brand_a, "vip")
        await self._tagged(self.brand_b, "vip")
        self.assertEqual([m["id"] for m in await segments.members_in(
            self.pool, segments.Criteria(tenant_id=self.brand_a, has_tag="vip"))],
            [mine], "查 A 品牌的 vip 不該撈到 B 品牌的人")

        # 髒資料：有人直接用 SQL 把 A 品牌的會員接到 B 品牌的 vip 標籤上
        # （人工資料修補，或未來某個忘了品牌牆的新寫入點）。
        # app/member_tags 的貼標路徑走不到這個狀態，但讀的一端不能假設它不存在。
        stranger = await self._member(self.brand_a)
        async with self.pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO member_tag_links(member_id, tag_id, source)"
                " VALUES($1,$2,'manual-repair')", stranger, b_vip)
        brand_a = self.brand_a
        self.assertEqual([m["id"] for m in await segments.members_in(
            self.pool, segments.Criteria(tenant_id=brand_a, has_tag="vip"))],
            [mine], "掛著別品牌 vip 的人不該被算成這個品牌的 vip")
        self.assertEqual(await segments.estimate(self.pool, segments.Criteria(
            tenant_id=brand_a, any_tags=("vip",))), 1, "any_tags 也要擋")
        self.assertEqual(await segments.estimate(self.pool, segments.Criteria(
            tenant_id=brand_a, all_tags=("vip",))), 1, "all_tags 也要擋")
        self.assertEqual(await segments.estimate(self.pool, segments.Criteria(
            tenant_id=brand_a, lacks_tag="vip")), 1,
            "他沒有 A 品牌的 vip，就該出現在「沒有 vip」的那一群裡")
        self.assertEqual(await segments.estimate(self.pool, segments.Criteria(
            tenant_id=brand_a, none_tags=("vip",))), 1, "none_tags 也要擋")

    async def test_an_empty_tag_list_is_not_a_filter_at_all(self):
        """空清單＝這個條件沒被指定。
        不是「全不選」：後台的多選框沒選東西時送來的就是空清單，那時使用者
        的意思是「我不用標籤篩」，照 SQL 的天然語義（slug = ANY(空陣列) 恆為
        false）走，畫面會顯示 0 人而沒人知道為什麼。
        也不是把整組條件蓋掉的「全選」：封鎖排除照樣要生效。
        """
        await self._member(self.brand_a)
        await self._member(self.brand_a, blocked=True)
        plain = segments.Criteria(tenant_id=self.brand_a)
        empty = segments.Criteria(tenant_id=self.brand_a,
                                  any_tags=(), all_tags=(), none_tags=())
        self.assertEqual(await segments.estimate(self.pool, empty), 1,
                         "空清單不該讓名單變成 0 人，也不該讓封鎖的人跑回來")
        self.assertEqual(await segments.estimate(self.pool, empty),
                         await segments.estimate(self.pool, plain),
                         "空清單要跟「根本沒傳這個條件」一模一樣")

    async def test_a_blank_tag_name_is_refused(self):
        """空字串不是「不篩選」，是打錯字——安靜地對不到任何標籤最難查。"""
        for bad in (segments.Criteria(tenant_id=self.brand_a, has_tag=""),
                    segments.Criteria(tenant_id=self.brand_a, lacks_tag="   "),
                    segments.Criteria(tenant_id=self.brand_a, any_tags=("vip", ""))):
            with self.assertRaises(segments.SegmentError):
                await segments.estimate(self.pool, bad)

    async def test_wanting_and_not_wanting_the_same_tag_is_refused(self):
        with self.assertRaises(segments.SegmentError):
            await segments.estimate(self.pool, segments.Criteria(
                tenant_id=self.brand_a, has_tag="VIP", lacks_tag="vip"))

    async def test_tag_names_are_normalised_like_the_tag_module(self):
        """分眾與 app/member_tags 各留一份 slug 正規化（兩個模組刻意互不相依）。
        兩份一漂移，分眾就會查出 0 人，而 0 人看起來跟「這個標籤真的沒人」
        一模一樣。這條測試就是那兩份規則之間唯一的釘子。"""
        for raw in ("VIP", " vip ", "ViP"):
            self.assertEqual(segments._clean_slug(raw, "has_tag"),
                             member_tags._clean_slug(raw))
        await self._tag(self.brand_a, "VIP")      # 建立時就已被存成 'vip'
        await self._tagged(self.brand_a, "vip")
        self.assertEqual(await segments.estimate(self.pool, segments.Criteria(
            tenant_id=self.brand_a, has_tag=" VIP ")), 1)

    # ------------------------------------------------------- 多官方帳號
    async def test_the_same_person_under_two_accounts_is_two_rows(self):
        """LINE 的 userId 在同一個 Provider 底下是同一個（sql/026 的理由），
        所以同一個人加了兩個官方帳號就是兩列。只挑一個帳號發訊息時，
        帳號條件若沒生效，這個人會從他沒加過的帳號收到訊息。"""
        uid = f"U{uuid.uuid4().hex}"
        await self._member(self.brand_a, uid=uid, account=0)
        await self._member(self.brand_a, uid=uid, account=7)
        self.assertEqual(await segments.estimate(
            self.pool, segments.Criteria(tenant_id=self.brand_a)), 2, "不限帳號＝兩筆")
        self.assertEqual(await segments.estimate(self.pool, segments.Criteria(
            tenant_id=self.brand_a, channel_account_id=7)), 1)
        self.assertEqual(await segments.estimate(self.pool, segments.Criteria(
            tenant_id=self.brand_a, channel_account_id=0)), 1,
            "0 是合法的帳號座標，不是「不限帳號」")
        self.assertEqual(await segments.estimate(self.pool, segments.Criteria(
            tenant_id=self.brand_a, channel_account_id=99)), 0,
            "沒有人的帳號要回 0，不是安靜地退回全品牌")

    async def test_a_negative_account_is_refused(self):
        with self.assertRaises(segments.SegmentError):
            await segments.estimate(self.pool, segments.Criteria(
                tenant_id=self.brand_a, channel_account_id=-1))

    # ------------------------------------------------------- 多品牌總覽
    async def test_the_brand_overview_counts_each_brand_and_account(self):
        uid = f"U{uuid.uuid4().hex}"
        await self._member(self.brand_a, uid=uid, account=0)
        await self._member(self.brand_a, uid=uid, account=7)
        await self._member(self.brand_a, blocked=True)          # 封鎖：活躍也不算
        await self._member(self.brand_a, last_seen_days_ago=90)  # 太久沒出現
        await self._member(self.brand_b)
        rows = await segments.brand_overview(self.pool, [self.brand_a, self.brand_b])
        self.assertEqual([r["tenant_id"] for r in rows], [self.brand_a, self.brand_b],
                         "回傳順序要照呼叫端給的順序")
        first = rows[0]
        self.assertEqual(first["members"], 4)
        self.assertEqual(first["reachable"], 3, "封鎖的人發不出去")
        self.assertEqual(first["active_recent"], 2,
                         "封鎖的與 90 天沒出現的都不算活躍")
        self.assertEqual(first["active_window_days"], segments.ACTIVE_WINDOW_DAYS)
        by_account = {a["channel_account_id"]: a for a in first["accounts"]}
        self.assertEqual(by_account[0]["members"], 3)
        self.assertEqual(by_account[7]["members"], 1)
        self.assertEqual(rows[1]["members"], 1, "另一個品牌的人不該被算進來")

    async def test_a_brand_with_nobody_still_gets_a_row(self):
        """品牌從畫面上消失看起來像「這個品牌不存在」，但它只是還沒有人加入——
        那是兩件要採取不同行動的事。"""
        empty = await self._brand("c")
        rows = await segments.brand_overview(self.pool, [empty])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["members"], 0)
        self.assertEqual(rows[0]["accounts"], [])

    async def test_an_overview_of_no_brands_is_not_every_brand(self):
        """品牌不是條件，是牆。這裡把空清單當成「不限品牌」，
        一頁後台就會列出別家客戶的會員數。"""
        await self._member(self.brand_a)
        self.assertEqual(await segments.brand_overview(self.pool, []), [])
        self.assertEqual(await segments.brand_overview(self.pool, None), [])
        with self.assertRaises(segments.SegmentError):
            await segments.brand_overview(self.pool, [0])

    # ----------------------------------------------------------- 預覽
    async def test_the_preview_warns_when_the_group_is_too_small_to_narrowcast(self):
        """低於 50 人時 LINE 會先回 202 再在實際發送時失敗——那種失敗很難查。"""
        await self._member(self.brand_a)
        preview = await segments.preview(
            self.pool, segments.Criteria(tenant_id=self.brand_a))
        self.assertEqual(preview["total"], 1)
        self.assertFalse(preview["narrowcast_ready"])
        self.assertIn("50", preview["note"])

    async def test_paging_is_stable(self):
        """名單分頁若照最近互動排序，翻頁時有人會被跳過或發兩次。"""
        for _ in range(5):
            await self._member(self.brand_a)
        first = await segments.members_in(
            self.pool, segments.Criteria(tenant_id=self.brand_a), limit=2, offset=0)
        second = await segments.members_in(
            self.pool, segments.Criteria(tenant_id=self.brand_a), limit=2, offset=2)
        ids = [m["id"] for m in first] + [m["id"] for m in second]
        self.assertEqual(len(set(ids)), 4, "分頁之間不該有重複")
        self.assertEqual(ids, sorted(ids), "分頁順序要穩定")

    async def test_an_unbounded_list_is_refused(self):
        """沒有上限的名單等於允許一次打爆整月配額。"""
        with self.assertRaises(segments.SegmentError):
            await segments.members_in(
                self.pool, segments.Criteria(tenant_id=self.brand_a),
                limit=segments.MAX_PAGE + 1)

    # ------------------------------------------------------- 零寫入
    async def test_the_module_never_writes(self):
        source = (ROOT / "app" / "segments.py").read_text(encoding="utf-8")
        for forbidden in ("INSERT ", "UPDATE ", "DELETE "):
            self.assertNotIn(forbidden, source.upper(),
                             f"分眾模組出現寫入語句：{forbidden.strip()}")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
