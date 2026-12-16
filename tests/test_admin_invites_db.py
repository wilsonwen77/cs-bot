from pathlib import Path
import asyncio
import os
import sys
import unittest
from uuid import uuid4

try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

sys.path.insert(0, str(Path(__file__).resolve().parent))  # 直接執行本檔時也找得到 db_guard
import db_guard

ROOT = Path(__file__).parents[1]
AUTH = (ROOT / "app" / "admin_auth.py").read_text(encoding="utf-8")
ADMIN = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")
MAIN = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
SQL = (ROOT / "sql" / "014-admin-invite-first-login.sql").read_text(encoding="utf-8")


class AdminInviteContractTests(unittest.TestCase):
    def test_schema_is_additive_and_hash_only(self):
        self.assertIn("ADD COLUMN IF NOT EXISTS must_change_password", SQL)
        self.assertIn("CREATE TABLE IF NOT EXISTS admin_password_invites", SQL)
        self.assertIn("token_hash CHAR(64) NOT NULL UNIQUE", SQL)
        self.assertIn("used_at TIMESTAMPTZ", SQL)
        self.assertIn("expires_at TIMESTAMPTZ NOT NULL", SQL)
        self.assertIn("token_hash ~ '^[0-9a-f]{64}$'", SQL)
        self.assertNotIn("token TEXT", SQL)
        self.assertNotIn("DROP TABLE", SQL.upper())

    def test_temp_passwords_force_change_and_finish_clears_flag(self):
        self.assertIn("must_change_password)\n                   VALUES($1,$2,$3,$4,TRUE)", AUTH)
        self.assertIn("SET password_hash=$1,must_change_password=TRUE", AUTH)
        self.assertIn("SET password_hash=$1,must_change_password=FALSE", AUTH)
        self.assertIn("u.must_change_password", AUTH)
        self.assertIn("must_change_password=bool(row[\"must_change_password\"])", AUTH)

    def test_invite_token_is_one_time_expiring_and_not_plaintext_stored(self):
        self.assertIn("new_invite_token()", AUTH)
        self.assertIn("token_hash(token)", AUTH)
        self.assertIn("INSERT INTO admin_password_invites(token_hash,user_id,created_by_admin_id,expires_at)", AUTH)
        self.assertIn("WHERE i.token_hash=$1 AND i.used_at IS NULL AND i.expires_at>NOW()", AUTH)
        self.assertIn("FOR UPDATE OF i", AUTH)
        self.assertIn("UPDATE admin_password_invites SET used_at=NOW() WHERE id=$1", AUTH)
        # 原本這裡還有一條 `assertNotIn("VALUES(token", AUTH)`，想守「原文權杖不准
        # 進資料庫」。它守不住：`VALUES($1,...)` 配上 `token` 當參數（而不是
        # `token_hash(token)`）一樣把原文存進去，而那個改動不會產生「VALUES(token」
        # 這串字。改由下面的 test_raw_invite_token_never_lands_in_any_column 用真的
        # 資料庫掃全部欄位。

    def test_forced_change_blocks_other_admin_pages_until_done(self):
        self.assertIn("actor.must_change_password", MAIN)
        self.assertIn('"/admin/change-password"', MAIN)
        self.assertIn("RedirectResponse(\"/admin/change-password\"", MAIN)
        self.assertIn("change_own_password", ADMIN)
        self.assertIn("new_session(fresh_actor)", ADMIN)


async def _prepare_invite_schema(dsn: str) -> tuple[str, int]:
    """開一個用完就丟的 schema，建好邀請流程會碰到的表，回傳 (schema, user_id)。

    抽出來共用是因為下面兩條測試需要一模一樣的起點。手抄兩份的話，
    改了一份忘了另一份，兩條測試就會在驗不同的資料庫——而那件事不會有人發現。
    """
    import asyncpg
    from app import admin_auth

    schema = "invite_test_" + uuid4().hex
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(f'CREATE SCHEMA "{schema}"')
        await conn.execute(f'SET search_path TO "{schema}"')
        await conn.execute("""CREATE TABLE admin_users(
            id BIGSERIAL PRIMARY KEY,
            username TEXT NOT NULL UNIQUE,
            display_name TEXT NOT NULL,
            role TEXT NOT NULL,
            password_hash TEXT NOT NULL,
            is_active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            last_login_at TIMESTAMPTZ
        )""")
        await conn.execute("""CREATE TABLE admin_sessions(
            token_hash CHAR(64) PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES admin_users(id) ON DELETE CASCADE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            expires_at TIMESTAMPTZ NOT NULL,
            revoked_at TIMESTAMPTZ,
            last_seen_at TIMESTAMPTZ
        )""")
        await conn.execute(SQL)
        user_id = await conn.fetchval(
            """INSERT INTO admin_users(username,display_name,role,password_hash,must_change_password)
               VALUES('invite.user','Invite User','agent',$1,TRUE) RETURNING id""",
            admin_auth.hash_password("temporary-password-1"),
        )
    finally:
        await conn.close()
    return schema, int(user_id)


async def _drop_schema(dsn: str, schema: str) -> None:
    import asyncpg
    cleanup = await asyncpg.connect(dsn)
    try:
        await cleanup.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
    finally:
        await cleanup.close()


async def _columns_containing(conn, schema: str, needle: str) -> list[str]:
    """整個 schema 裡，哪些欄位的文字內容含有 needle。

    用 `strpos` 而不是 `LIKE '%'||$1||'%'`：邀請權杖是 URL-safe base64，
    裡面本來就有 `_`，而 `_` 在 LIKE 裡是萬用字元——那會讓比對變寬鬆，
    寬鬆的比對在這裡等於「亂報一個不存在的外洩」。
    """
    columns = await conn.fetch(
        """SELECT table_name, column_name FROM information_schema.columns
            WHERE table_schema=$1 ORDER BY table_name, column_name""", schema)
    hits: list[str] = []
    for row in columns:
        where = f'"{row["column_name"]}"::text'
        try:
            found = await conn.fetchval(
                f'SELECT EXISTS(SELECT 1 FROM "{schema}"."{row["table_name"]}" '
                f'WHERE strpos({where}, $1) > 0)', needle)
        except Exception as exc:
            # 檢查不了就算命中（fail-closed）。一個轉不成文字的新型別，
            # 不該讓這條護欄安靜地少掃一欄。
            hits.append(f'{row["table_name"]}.{row["column_name"]}（掃不了：{exc}）')
            continue
        if found:
            hits.append(f'{row["table_name"]}.{row["column_name"]}')
    return hits


class AdminInviteDatabaseTests(unittest.TestCase):
    def test_raw_invite_token_never_lands_in_any_column(self):
        """發一張邀請，再把整個 schema 的每一欄掃一遍，找那串原文權杖。

        原本守這件事的是 `assertNotIn("VALUES(token", AUTH)`，而它守不住：
        `VALUES($1,$2,$3,$4)` 只要把第一個參數從 `token_hash(token)` 換成
        `token`，原文就進資料庫了，SQL 一個字都沒變。資料庫被看一眼
        等於所有邀請連結外洩，這條護欄卻連那個改動的形狀都碰不到。

        也不只看 `admin_password_invites.token_hash` 那一欄：會出事的從來不是
        名字裡有 hash 的那欄，而是原文被多寫到別的地方——多一個方便除錯的欄位、
        順手寫進 admin_sessions、哪天加一張寄信佇列表。逐欄掃描問的是
        「這串字在不在資料庫裡」，不預設它會出現在哪。
        """
        dsn = db_guard.require_database(self, "邀請權杖只存雜湊、不存原文，")

        async def scenario():
            try:
                import asyncpg
                from app import admin_auth
            except Exception as exc:
                db_guard.database_unavailable(
                    self, f"裝不到 asyncpg：{exc}（pip install -r requirements.txt）",
                    "邀請權杖只存雜湊、不存原文，")
            schema, user_id = await _prepare_invite_schema(dsn)
            pool = await asyncpg.create_pool(dsn, min_size=1, max_size=1,
                                             server_settings={"search_path": schema})
            try:
                token = await admin_auth.create_password_invite(pool, user_id, None, days=1)
                digest = admin_auth.token_hash(token)
                async with pool.acquire() as db:
                    leaked = await _columns_containing(db, schema, token)
                    # 反向對照：拿雜湊當針，掃描器必須掃得到。少了這一半，
                    # 上面那個「沒找到原文」可能只是因為掃描器本身壞了。
                    hashed_at = await _columns_containing(db, schema, digest)
                self.assertEqual(leaked, [], f"原文邀請權杖出現在這些欄位：{leaked}")
                self.assertIn("admin_password_invites.token_hash", hashed_at,
                              f"雜湊沒有存進去，掃描器也可能是壞的：{hashed_at}")
            finally:
                await pool.close()
                await _drop_schema(dsn, schema)

        asyncio.run(scenario())

    def test_invite_token_lifecycle_in_isolated_schema(self):
        # 走共用閘門：沒有資料庫又沒宣告就直接紅。
        # 原本這裡是安靜 skip，等於邀請碼的一次性／過期保護在 CI 上不存在。
        dsn = db_guard.require_database(self, "管理員邀請碼的一次性與過期保護，")

        async def scenario():
            try:
                import asyncpg
                from app import admin_auth
            except Exception as exc:
                db_guard.database_unavailable(
                    self, f"裝不到 asyncpg：{exc}（pip install -r requirements.txt）",
                    "管理員邀請碼的一次性與過期保護，")
            schema, user_id = await _prepare_invite_schema(dsn)
            pool = await asyncpg.create_pool(dsn, min_size=1, max_size=1,
                                             server_settings={"search_path": schema})
            try:
                token = await admin_auth.create_password_invite(pool, user_id, None, days=1)
                async with pool.acquire() as db:
                    stored = await db.fetchrow("SELECT token_hash,used_at FROM admin_password_invites WHERE user_id=$1", user_id)
                    self.assertNotEqual(stored["token_hash"], token)
                    self.assertEqual(stored["token_hash"], admin_auth.token_hash(token))
                    self.assertIsNone(stored["used_at"])
                username = await admin_auth.set_password_with_invite(pool, token, "new-secure-password")
                self.assertEqual(username, "invite.user")
                async with pool.acquire() as db:
                    row = await db.fetchrow("SELECT password_hash,must_change_password FROM admin_users WHERE id=$1", user_id)
                    used = await db.fetchval("SELECT used_at IS NOT NULL FROM admin_password_invites WHERE user_id=$1", user_id)
                    self.assertTrue(admin_auth.verify_password("new-secure-password", row["password_hash"]))
                    self.assertFalse(row["must_change_password"])
                    self.assertTrue(used)
                with self.assertRaisesRegex(ValueError, "INVITE_INVALID"):
                    await admin_auth.set_password_with_invite(pool, token, "cannot-reuse-token")
            finally:
                await pool.close()
                await _drop_schema(dsn, schema)

        asyncio.run(scenario())


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
