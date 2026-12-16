# -*- coding: utf-8 -*-
"""scripts/merge_split_members.py（E2 資料修復）在真 PostgreSQL 上的 apply 路徑。

Codex 異質審查 2026-09-11 r2：「新測試沒有涵蓋合併 apply」。守的是：
    合併後只剩一列、關聯改指到保留列、內容依各自的時間欄整組取、備份先於寫入落盤
    撞唯一鍵 → 中止且什麼都沒改（不刪）
    重複組跟核准清單不一致 → 中止
    沒有事件時封鎖三欄沿用保留列
    乾跑什麼都不寫
"""
from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta, timezone

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from db_isolated_schema import IsolatedSchemaTestCase  # noqa: E402
from scripts import merge_split_members as ms  # noqa: E402

NOW = datetime.now(timezone.utc)


class MergeSplitMembersTests(IsolatedSchemaTestCase):
    WHAT = "拆成兩列的會員合併、舊單列轉正"
    PREFIX = "merge_split"
    # 七張關聯表都要在：腳本會逐張鎖、逐張改指，少一張就是 UndefinedTable。
    EXTRA_MIGRATIONS = ("024-member-tags.sql", "025-short-links.sql", "027-forms.sql",
                        "030-broadcast-campaigns.sql", "031-journeys.sql", "035-lottery.sql", "036-member-birthday.sql")

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.backup = ms.Backup(pathlib.Path(self._tmp.name) / "backup.jsonl")
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval("INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id", f"ms-{stamp}", "s")
            self.tenant = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id", f"ms{stamp}", "品牌", sid)
            self.account = await conn.fetchval(
                "INSERT INTO tenant_channels(tenant_id, kind, credentials, is_active) VALUES($1,'line','{}'::jsonb,TRUE) RETURNING id",
                self.tenant)
            self.uid = f"U{stamp}"
            # 0 那列：有姓名、電話、早加入；1 那列：空白、晚加入（正式庫三組就是這個形狀）
            self.zero = await conn.fetchval(
                "INSERT INTO members(tenant_id, channel, channel_account_id, external_user_id, display_name, contact_phone,"
                " contact_at, profile_fetched_at, joined_at, custom_fields) VALUES($1,'line',0,$2,'王小明','0912345678',$3,$3,$4,"
                " '{\"vip\": true, \"note\": \"old\"}'::jsonb) RETURNING id", self.tenant, self.uid, NOW - timedelta(days=2), NOW - timedelta(days=8))
            self.real = await conn.fetchval(
                "INSERT INTO members(tenant_id, channel, channel_account_id, external_user_id, joined_at, custom_fields, updated_at)"
                " VALUES($1,'line',$2,$3,$4,'{\"note\": \"new\"}'::jsonb, NOW()) RETURNING id", self.tenant, self.account, self.uid, NOW - timedelta(days=1))
            self.tag = await conn.fetchval(
                "INSERT INTO member_tags(tenant_id, slug, name, category) VALUES($1,'vip','VIP','manual') RETURNING id", self.tenant)
            await conn.execute("INSERT INTO member_tag_links(member_id, tag_id) VALUES($1,$2)", self.zero, self.tag)
            await conn.execute(
                "INSERT INTO member_events(member_id, tenant_id, channel, event_type, source, payload, occurred_at, channel_account_id)"
                " VALUES($1,$2,'line','follow','qr','{}'::jsonb,$3,$4)", self.real, self.tenant, NOW - timedelta(days=1), self.account)

    async def asyncTearDown(self):
        self._tmp.cleanup()
        await super().asyncTearDown()

    async def _members(self):
        async with self.pool.acquire() as conn:
            return [dict(r) for r in await conn.fetch(
                "SELECT id, channel_account_id, display_name, contact_phone, joined_at, is_blocked, custom_fields FROM members"
                " WHERE tenant_id=$1 AND external_user_id=$2 ORDER BY id", self.tenant, self.uid)]

    async def _run(self, apply: bool, approved=None):
        async with self.pool.acquire() as conn:
            return await ms.run(conn, tenant_id=self.tenant, channel="line",
                                approved=approved if approved is not None else {self.real: [self.zero]},
                                backup=self.backup, apply=apply)

    async def test_population(self):
        rows = await self._members()
        self.assertEqual([0, self.account], [r["channel_account_id"] for r in rows], "前提：一個人兩列")

    async def test_dry_run_changes_nothing(self):
        before = await self._members()
        report = await self._run(apply=False)
        self.assertEqual(1, len(report["groups"]))
        self.assertEqual(before, await self._members())
        self.assertFalse(self.backup.path.exists(), "乾跑不該落備份")

    async def test_apply_merges_into_the_real_row_and_repoints_links(self):
        report = await self._run(apply=True)
        rows = await self._members()
        self.assertEqual(1, len(rows), rows)
        kept = rows[0]
        self.assertEqual((self.real, self.account), (kept["id"], kept["channel_account_id"]))
        self.assertEqual(("王小明", "0912345678"), (kept["display_name"], kept["contact_phone"]), "姓名電話要從 0 那列補過來")
        self.assertEqual((NOW - timedelta(days=8)).date(), kept["joined_at"].date(), "joined_at 取早的")
        self.assertFalse(kept["is_blocked"], "只有 follow 事件＝沒被封鎖")
        cf = kept["custom_fields"] if isinstance(kept["custom_fields"], dict) else json.loads(kept["custom_fields"])
        self.assertEqual({"vip": True, "note": "new"}, cf, "衝突鍵取較新那列，其他鍵合併")
        async with self.pool.acquire() as conn:
            self.assertEqual(self.real, await conn.fetchval("SELECT member_id FROM member_tag_links WHERE tag_id=$1", self.tag))
        self.assertEqual({"member_tag_links": 1}, report["groups"][0]["refs"])
        phases = [json.loads(l)["phase"] for l in self.backup.path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(["before", "committed"], phases)
        before = json.loads(self.backup.path.read_text(encoding="utf-8").splitlines()[0])
        self.assertIn(str(self.zero), before["members"], "備份要有被刪那列的全文")
        self.assertEqual(1, len(before["refs"]["member_tag_links"]), "備份要有關聯列的全文")

    async def test_a_unique_key_collision_aborts_without_touching_anything(self):
        async with self.pool.acquire() as conn:
            await conn.execute("INSERT INTO member_tag_links(member_id, tag_id) VALUES($1,$2)", self.real, self.tag)
        before = await self._members()
        with self.assertRaises(ms.MergeAbort) as caught:
            await self._run(apply=True)
        self.assertIn("撞唯一鍵", str(caught.exception))
        self.assertEqual(before, await self._members(), "中止了卻改到東西")
        async with self.pool.acquire() as conn:
            self.assertEqual(2, await conn.fetchval("SELECT count(*) FROM member_tag_links WHERE tag_id=$1", self.tag), "撞鍵的列被刪了")
        self.assertFalse(self.backup.path.exists() and "committed" in self.backup.path.read_text(encoding="utf-8"))

    async def test_a_group_not_on_the_approved_list_aborts(self):
        with self.assertRaises(ms.MergeAbort):
            await self._run(apply=True, approved={self.real: [self.zero + 999]})
        self.assertEqual(2, len(await self._members()))

    async def test_without_events_the_kept_rows_block_flags_are_left_alone(self):
        """Codex r4 m2：沒有 follow／unfollow 事件時三欄沿用保留列——保留列已封鎖就還是封鎖。"""
        async with self.pool.acquire() as conn:
            await conn.execute("DELETE FROM member_events WHERE member_id = ANY($1)", [self.real, self.zero])
            await conn.execute("UPDATE members SET is_blocked=TRUE, blocked_at=NOW(), block_state_at=NOW() WHERE id=$1", self.real)
        await self._run(apply=True)
        rows = await self._members()
        self.assertTrue(rows[0]["is_blocked"], "沒有事件卻把保留列的封鎖旗標改掉了")

    async def test_blocked_state_follows_the_latest_event_not_row_defaults(self):
        async with self.pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO member_events(member_id, tenant_id, channel, event_type, payload, occurred_at, channel_account_id)"
                " VALUES($1,$2,'line','unfollow','{}'::jsonb,$3,$4)", self.real, self.tenant, NOW - timedelta(hours=1), self.account)
            # 0 那列的預設 block_state_at 更新（NOW）、is_blocked=false——不能被當成「解除封鎖」的證據
        await self._run(apply=True)
        rows = await self._members()
        self.assertTrue(rows[0]["is_blocked"], "最新事件是 unfollow，合併後應該是封鎖狀態")

    async def test_a_newer_but_empty_profile_does_not_erase_the_older_name(self):
        """Codex r3 M5：頭像抓取失敗會留下「時間較新、內容 NULL」的列——空白不是證據。"""
        async with self.pool.acquire() as conn:
            await conn.execute("UPDATE members SET display_name=NULL, picture_url=NULL, profile_fetched_at=NOW() WHERE id=$1", self.real)
        await self._run(apply=True)
        rows = await self._members()
        self.assertEqual("王小明", rows[0]["display_name"], "較新的空白列把有效的姓名清掉了")

    async def test_a_newer_row_with_only_a_picture_keeps_the_older_name(self):
        """Codex r8：較新的列頭像有值、姓名 NULL——整組贏了，但空欄不能把保留下來的「王小明」清掉。"""
        async with self.pool.acquire() as conn:
            await conn.execute("UPDATE members SET display_name=NULL, picture_url='https://img.example/new.jpg', profile_fetched_at=NOW()"
                               " WHERE id=$1", self.real)
            await conn.execute("UPDATE members SET profile_fetched_at=$2 WHERE id=$1", self.zero, NOW - timedelta(days=3))
        await self._run(apply=True)
        rows = await self._members()
        async with self.pool.acquire() as conn:
            picture = await conn.fetchval("SELECT picture_url FROM members WHERE id=$1", rows[0]["id"])
        self.assertEqual(("王小明", "https://img.example/new.jpg"), (rows[0]["display_name"], picture),
                         "姓名被較新但沒姓名的列清掉了")

    async def _birthday(self):
        async with self.pool.acquire() as conn:
            r = await conn.fetchrow("SELECT birth_month, birth_day, birthday_source FROM members WHERE id=$1", self.real)
        return tuple(r)

    async def test_a_cleared_birthday_does_not_come_back_from_the_old_row(self):
        """Codex r9：清掉生日是顧客的決定（birthdays.py 寫 NULL＋留時間），不是「沒抓到」——較新的清除要贏過舊列的生日。"""
        async with self.pool.acquire() as conn:
            await conn.execute("UPDATE members SET birth_month=5, birth_day=6, birthday_source='form', birthday_updated_at=$2 WHERE id=$1",
                               self.zero, NOW - timedelta(days=2))
            await conn.execute("UPDATE members SET birth_month=NULL, birth_day=NULL, birthday_source=NULL, birthday_updated_at=NOW() WHERE id=$1",
                               self.real)
        await self._run(apply=True)
        self.assertEqual((None, None, None), await self._birthday(), "清掉的生日被舊列復活了")

    async def test_a_new_birthday_does_not_inherit_the_old_rows_source(self):
        """Codex r9：整組一起拿——新生日來源 NULL 就是 NULL，不能從舊列補一個 'form' 進來。"""
        async with self.pool.acquire() as conn:
            await conn.execute("UPDATE members SET birth_month=5, birth_day=6, birthday_source='form', birthday_updated_at=$2 WHERE id=$1",
                               self.zero, NOW - timedelta(days=2))
            await conn.execute("UPDATE members SET birth_month=7, birth_day=8, birthday_source=NULL, birthday_updated_at=NOW() WHERE id=$1",
                               self.real)
        await self._run(apply=True)
        self.assertEqual((7, 8, None), await self._birthday(), "新生日繼承了舊列的來源")

    async def test_same_time_different_content_aborts(self):
        stamp = NOW - timedelta(days=2)
        async with self.pool.acquire() as conn:
            await conn.execute("UPDATE members SET display_name='另一個名字', profile_fetched_at=$2 WHERE id=$1", self.real, stamp)
            await conn.execute("UPDATE members SET profile_fetched_at=$2 WHERE id=$1", self.zero, stamp)
        with self.assertRaises(ms.MergeAbort) as caught:
            await self._run(apply=True)
        self.assertIn("時間相同", str(caught.exception))
        self.assertEqual(2, len(await self._members()))

    async def test_a_failure_after_writes_rolls_the_whole_group_back(self):
        """Codex r3：撞鍵測試是在第一次寫入前中止；這條讓 DELETE 才炸，證明改指與更新會一起回滾。"""
        async with self.pool.acquire() as conn:
            await conn.execute("""
                CREATE OR REPLACE FUNCTION qf_refuse_delete() RETURNS trigger AS $$
                BEGIN RAISE EXCEPTION 'qf: refuse delete'; END $$ LANGUAGE plpgsql;
                CREATE TRIGGER qf_refuse_member_delete BEFORE DELETE ON members
                    FOR EACH ROW EXECUTE FUNCTION qf_refuse_delete();""")
        before = await self._members()
        with self.assertRaises(Exception) as caught:
            await self._run(apply=True)
        self.assertIn("qf: refuse delete", str(caught.exception), "要炸在 DELETE 那一步，不是更早的地方")
        self.assertEqual(before, await self._members(), "刪除失敗時，改過的保留列沒有回滾")
        async with self.pool.acquire() as conn:
            self.assertEqual(self.zero, await conn.fetchval("SELECT member_id FROM member_tag_links WHERE tag_id=$1", self.tag),
                             "刪除失敗時，改指過的關聯沒有回滾")
        phases = [json.loads(l)["phase"] for l in self.backup.path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(["before"], phases, "沒提交就不該記 committed")

    async def test_undated_conflicting_content_aborts_instead_of_guessing(self):
        async with self.pool.acquire() as conn:
            await conn.execute("UPDATE members SET display_name='另一個名字', profile_fetched_at=NULL WHERE id=$1", self.real)
            await conn.execute("UPDATE members SET profile_fetched_at=NULL WHERE id=$1", self.zero)
        with self.assertRaises(ms.MergeAbort) as caught:
            await self._run(apply=True)
        self.assertIn("無法裁決", str(caught.exception))
        self.assertEqual(2, len(await self._members()))


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
