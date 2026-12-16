"""品牌的 LINE 憑證存不存得進去，對真的 PostgreSQL 問一次。

這個檔案的存在是一次迴歸的結果。`sql/026-multi-oa.sql` 為了讓一個品牌
可以掛多個官方帳號，把 `tenant_channels` 的 `(tenant_id, kind)` 唯一約束
拿掉了；而後台存憑證那一段還在用 `ON CONFLICT (tenant_id, kind)`。
沒有那個約束，PostgreSQL 會直接拋
「no unique or exclusion constraint matching the ON CONFLICT specification」
——也就是 026 上線之後，那個表單一次都存不進去。

**全套測試當時是全綠的。** 因為那段 SQL 沒有任何測試碰得到它：
要走到那裡需要真資料庫加上一次表單提交，而既有的後台測試用的是假 pool，
假 pool 對 SQL 合不合法沒有意見。這正是 `tests/test_admin_forms_live.py`
那一輪學到的同一件事，只是那次是預防、這次是實犯。

所以這裡刻意直接對真資料庫執行那兩句 SQL，不繞過任何一層。
"""
import ast
import json
import pathlib
import sys
import unittest
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from db_isolated_schema import IsolatedSchemaTestCase  # noqa: E402

ADMIN_SOURCE = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")


class TenantChannelSaveTests(IsolatedSchemaTestCase):
    WHAT = "品牌 LINE 憑證存檔"
    PREFIX = "chansave"
    EXTRA_MIGRATIONS = ("026-multi-oa.sql",)

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"ch-{stamp}", f"憑證測試服務 {stamp}")
            self.tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"ch-{stamp}", "憑證測試品牌", sid)

    async def _save(self, **fields) -> None:
        """複製後台那一段的形狀：查一次、有就更新、沒有就新增。"""
        async with self.pool.acquire() as conn:
            existing = await conn.fetchrow(
                "SELECT id, credentials FROM tenant_channels"
                " WHERE tenant_id=$1 AND kind='line' ORDER BY id LIMIT 1",
                self.tenant_id)
            raw = existing["credentials"] if existing else None
            creds = raw if isinstance(raw, dict) else (
                json.loads(raw) if isinstance(raw, str) and raw else {})
            creds.update({k: v for k, v in fields.items() if v})
            if existing:
                await conn.execute(
                    "UPDATE tenant_channels SET credentials = $2::jsonb WHERE id = $1",
                    existing["id"], json.dumps(creds))
            else:
                await conn.execute(
                    "INSERT INTO tenant_channels (tenant_id, kind, credentials)"
                    " VALUES ($1, 'line', $2::jsonb)",
                    self.tenant_id, json.dumps(creds))

    async def _creds(self) -> dict:
        async with self.pool.acquire() as conn:
            raw = await conn.fetchval(
                "SELECT credentials FROM tenant_channels"
                " WHERE tenant_id=$1 AND kind='line' ORDER BY id LIMIT 1",
                self.tenant_id)
        return raw if isinstance(raw, dict) else json.loads(raw or "{}")

    async def _rows(self) -> int:
        async with self.pool.acquire() as conn:
            return await conn.fetchval(
                "SELECT count(*) FROM tenant_channels WHERE tenant_id=$1", self.tenant_id)

    # ------------------------------------------------------- 這一條就是迴歸
    async def test_the_constraint_the_old_code_relied_on_is_really_gone(self):
        """先確認前提：沒有這個約束，`ON CONFLICT (tenant_id, kind)` 必定失敗。

        釘住它是因為「約束不見了」與「程式改對了」是兩件事，
        而未來若有人把約束加回來，這條會紅，提醒他多官方帳號會一起壞掉。
        """
        async with self.pool.acquire() as conn:
            names = [r["conname"] for r in await conn.fetch(
                "SELECT conname FROM pg_constraint"
                " WHERE conrelid = 'tenant_channels'::regclass AND contype = 'u'")]
        self.assertNotIn("tenant_channels_tenant_id_kind_key", names,
                         "唯一約束又回來了——那會讓一個品牌掛不了第二個官方帳號")

    async def test_the_old_on_conflict_statement_would_have_failed(self):
        """直接把舊寫法送給資料庫，證明它真的炸——
        不然「修好了」只是一句宣稱。"""
        import asyncpg
        with self.assertRaises(asyncpg.exceptions.InvalidColumnReferenceError):
            async with self.pool.acquire() as conn:
                await conn.execute(
                    "INSERT INTO tenant_channels (tenant_id, kind, credentials)"
                    " VALUES ($1, 'line', $2::jsonb)"
                    " ON CONFLICT (tenant_id, kind) DO UPDATE SET credentials = $2::jsonb",
                    self.tenant_id, json.dumps({"destination": "U123"}))

    # --------------------------------------------------------- 修好之後
    async def test_a_brand_with_no_line_yet_gets_its_first_credentials(self):
        await self._save(destination="Uaaaa", channel_secret="s1", channel_token="t1")
        self.assertEqual(await self._rows(), 1)
        self.assertEqual((await self._creds())["destination"], "Uaaaa")

    async def test_saving_again_updates_instead_of_adding_a_second_row(self):
        """存兩次要變成改同一列。多一列的話 webhook 分流會拿到哪一份憑證
        變成看 id 順序，而那種錯只有在換憑證的那一天才會爆。"""
        await self._save(destination="Uaaaa", channel_secret="s1", channel_token="t1")
        await self._save(destination="Ubbbb")
        self.assertEqual(await self._rows(), 1, "存第二次時多長了一列")
        self.assertEqual((await self._creds())["destination"], "Ubbbb")

    async def test_leaving_the_secret_blank_keeps_the_old_one(self):
        """密碼欄留空＝不變更。少了這條，改一次品牌名稱就要重打兩組金鑰，
        而重打就會有人貼錯。"""
        await self._save(destination="Uaaaa", channel_secret="s1", channel_token="t1")
        await self._save(destination="Ubbbb", channel_secret="", channel_token="")
        creds = await self._creds()
        self.assertEqual(creds["channel_secret"], "s1")
        self.assertEqual(creds["channel_token"], "t1")

    async def test_a_second_official_account_can_still_be_added(self):
        """026 的目的就是這件事——修迴歸不能把它修回去。"""
        await self._save(destination="Uaaaa", channel_secret="s1", channel_token="t1")
        async with self.pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO tenant_channels (tenant_id, kind, credentials, label)"
                " VALUES ($1, 'line', $2::jsonb, $3)",
                self.tenant_id, json.dumps({"destination": "Uzzzz"}), "第二個帳號")
        self.assertEqual(await self._rows(), 2)


class TheFixIsInTheAdminTests(unittest.TestCase):
    def test_the_admin_no_longer_uses_the_dropped_constraint(self):
        """只看真正會被送到資料庫的字串常數，不看整個檔案。

        第一版是 `assertNotIn(..., ADMIN_SOURCE)`，結果被**修好之後留下的
        那句解釋性註解**判成紅的——那句註解正好在說「原本的
        ON CONFLICT (tenant_id, kind) 會直接拋」。同一天已經是第四次
        被註解騙到；字串比對分不出「在用它」與「在解釋為什麼不用它」。
        """
        offenders = [
            node.value for node in ast.walk(ast.parse(ADMIN_SOURCE))
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
            and "ON CONFLICT (tenant_id, kind)" in node.value
        ]
        self.assertEqual(offenders, [],
                         "後台還在對資料庫送一個已經被 sql/026 拿掉的約束")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
