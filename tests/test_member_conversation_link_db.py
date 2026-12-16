"""會員名單 → 對話內容的接點，在真 PostgreSQL 上驗。

2026-09-08 團隊：「會員名單要可以連動到對話內容」。members 與
conversations 之間沒有外鍵，靠 (tenant_id, channel, external_user_id) 對接。

這裡刻意用真資料庫而不是假 pool：這條 SQL 的風險全部在 SQL 裡——欄位在不在、
join 條件夠不夠、品牌牆有沒有漏。假 pool 對這些一律沒有意見，會回一個
我自己編的答案，然後測試全綠。

最重要的是品牌牆那條：schema.sql 原始的 conversations 沒有 tenant_id
（002 遷移才加），只讀原始定義就會寫出跨品牌的查詢，而那個錯在畫面上
長得跟正常一模一樣。
"""
from __future__ import annotations

import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import db_isolated_schema
from app.admin import MEMBER_CONVERSATION_SQL

WHAT = "會員名單連到對話內容時的品牌牆與「查無對話」判斷，"


class MemberConversationLinkTests(db_isolated_schema.IsolatedSchemaTestCase):
    WHAT = WHAT
    PREFIX = "qf_member_conv"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        async with self.pool.acquire() as conn:
            service = await conn.fetchval("SELECT id FROM services ORDER BY id LIMIT 1")
            self.t_a = await conn.fetchval(
                "INSERT INTO tenants(service_id,slug,name,allowed_origins)"
                " VALUES($1,'mc-a','MC A','{}') RETURNING id", service)
            self.t_b = await conn.fetchval(
                "INSERT INTO tenants(service_id,slug,name,allowed_origins)"
                " VALUES($1,'mc-b','MC B','{}') RETURNING id", service)

    async def _member(self, tenant, channel, ext):
        async with self.pool.acquire() as conn:
            return await conn.fetchval(
                "INSERT INTO members(tenant_id,channel,external_user_id)"
                " VALUES($1,$2,$3) RETURNING id", tenant, channel, ext)

    async def _conv(self, tenant, channel, ext, hours_ago):
        async with self.pool.acquire() as conn:
            return await conn.fetchval(
                "INSERT INTO conversations(tenant_id,channel,external_user_id,"
                " preferred_lang,updated_at) VALUES($1,$2,$3,'zh-TW',"
                " NOW() - ($4 * INTERVAL '1 hour')) RETURNING id",
                tenant, channel, ext, hours_ago)

    async def _lookup(self, member_id):
        async with self.pool.acquire() as conn:
            return await conn.fetchrow(MEMBER_CONVERSATION_SQL, member_id)

    async def test_it_finds_the_members_conversation(self):
        cid = await self._conv(self.t_a, "line", "U-one", 1)
        row = await self._lookup(await self._member(self.t_a, "line", "U-one"))
        self.assertEqual(row["conversation_id"], cid)
        self.assertEqual(row["tenant_id"], self.t_a)

    async def test_one_person_in_one_brand_has_exactly_one_conversation(self):
        """資料庫本身保證一人一對話，所以「挑最新那場」是個不存在的問題。

        我原本寫的是「要挑最新的那一場」，跑起來才發現插不進第二筆：
        conversations 上有 UNIQUE(tenant_id, channel, external_user_id)。
        查詢裡的 ORDER BY ... LIMIT 1 因此是多餘的保險，不是選擇邏輯。
        這一條把那個約束釘住——它哪天被拿掉，這裡會先紅。
        """
        await self._conv(self.t_a, "line", "U-one-only", 1)
        with self.assertRaises(Exception) as caught:
            await self._conv(self.t_a, "line", "U-one-only", 2)
        self.assertIn("conversations_tenant_channel_user_key", str(caught.exception))

    async def test_the_brand_wall_holds(self):
        """同一個 LINE 帳號在兩個品牌下是兩位客戶，不可讀到對方的對話。

        本檔最重要的一條。少了 tenant_id 條件時，這裡會拿到 B 品牌的對話 id，
        而使用者只會看到「一段別人的對話」，不會看到任何錯誤。
        """
        b_conv = await self._conv(self.t_b, "line", "U-shared", 1)
        member_a = await self._member(self.t_a, "line", "U-shared")
        row = await self._lookup(member_a)
        self.assertEqual(row["tenant_id"], self.t_a)
        self.assertIsNone(row["conversation_id"],
                          f"A 品牌的會員讀到了 B 品牌的對話 {b_conv}——品牌牆破了")

    async def test_a_member_who_never_spoke_has_no_conversation(self):
        """加入了但沒說過話。要回 None，讓畫面能說明，而不是丟出例外。"""
        row = await self._lookup(await self._member(self.t_a, "line", "U-silent"))
        self.assertIsNotNone(row, "會員存在時不可整列回 None")
        self.assertIsNone(row["conversation_id"])

    async def test_an_unknown_member_returns_no_row(self):
        self.assertIsNone(await self._lookup(999_999_999))

    async def test_channel_is_part_of_the_join(self):
        """同一個識別字串出現在不同通道時不可互相牽連。

        web 的 session id 與 LINE 的 userId 格式不同，現實中不會相撞；
        但 join 條件少了 channel 也照樣能通過上面每一條測試，
        所以這裡刻意造一次相撞來釘住它。
        """
        web_conv = await self._conv(self.t_a, "web", "same-id", 1)
        row = await self._lookup(await self._member(self.t_a, "line", "same-id"))
        self.assertIsNone(row["conversation_id"],
                          f"LINE 會員讀到了 web 的對話 {web_conv}——join 少了 channel")


if __name__ == "__main__":
    import venv_guard
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
