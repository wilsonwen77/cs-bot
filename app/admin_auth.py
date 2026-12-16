"""個別後台帳號、短期工作階段與權限判斷。"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass

ITERATIONS = 310_000
USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{2,39}$")
ROLES = {"admin", "supervisor", "agent"}


@dataclass(frozen=True)
class Actor:
    user_id: int | None
    username: str
    display_name: str
    role: str
    tenant_ids: frozenset[int]
    bootstrap: bool = False
    must_change_password: bool = False


# token -> (actor, 這筆快取的到期時間戳)
#
# 快取本來永不過期：命中就直接回傳，再也不查資料庫。於是停用帳號、撤銷 session、
# 調整品牌授權，全都要等行程重啟才生效。給它一個短到期時間後，中介層在快取失效時
# 會回資料庫重驗（restore_session 有查 revoked_at / expires_at / is_active），
# 撤銷最慢一分鐘內生效，代價只是每分鐘一次查詢。
_SESSIONS: dict[str, tuple[Actor, float]] = {}
SESSION_DAYS = 1
SESSION_CACHE_SECONDS = 60


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_invite_token() -> str:
    return secrets.token_urlsafe(32)


def hash_password(password: str, salt: bytes | None = None) -> str:
    if len(password) < 12:
        raise ValueError("PASSWORD_TOO_SHORT")
    salt = salt or os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ITERATIONS)
    return f"pbkdf2_sha256${ITERATIONS}${base64.b64encode(salt).decode()}${base64.b64encode(digest).decode()}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        kind, rounds, salt, expected = encoded.split("$", 3)
        if kind != "pbkdf2_sha256" or int(rounds) < ITERATIONS:
            return False
        actual = hashlib.pbkdf2_hmac("sha256", password.encode(), base64.b64decode(salt), int(rounds))
        return hmac.compare_digest(actual, base64.b64decode(expected))
    except (ValueError, TypeError):
        return False


def _cache(token: str, actor: Actor) -> None:
    _SESSIONS[token] = (actor, time.time() + SESSION_CACHE_SECONDS)


def new_session(actor: Actor) -> str:
    token = secrets.token_urlsafe(32)
    _cache(token, actor)
    return token


def session_actor(token: str | None) -> Actor | None:
    entry = _SESSIONS.get(token or "")
    if entry is None:
        return None
    actor, expires_at = entry
    if time.time() >= expires_at:
        # 過期就丟掉，讓下一次走 restore_session 回資料庫重驗。
        _SESSIONS.pop(token or "", None)
        return None
    return actor


def drop_session(token: str | None) -> None:
    if token:
        _SESSIONS.pop(token, None)


def revoke_user(user_id: int) -> None:
    for token, (actor, _expires_at) in list(_SESSIONS.items()):
        if actor.user_id == user_id:
            _SESSIONS.pop(token, None)


async def persist_session(pool, token: str, actor: Actor) -> None:
    if actor.user_id is None:
        return
    expires = datetime.now(timezone.utc) + timedelta(days=SESSION_DAYS)
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO admin_sessions(token_hash,user_id,expires_at)
               VALUES($1,$2,$3) ON CONFLICT(token_hash) DO NOTHING""",
            token_hash(token), actor.user_id, expires,
        )


async def restore_session(pool, token: str | None) -> Actor | None:
    if not token:
        return None
    cached = session_actor(token)
    if cached:
        return cached
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """SELECT u.id,u.username,u.display_name,u.role,u.must_change_password
                 FROM admin_sessions s JOIN admin_users u ON u.id=s.user_id
                WHERE s.token_hash=$1 AND s.revoked_at IS NULL AND s.expires_at>NOW()
                  AND u.is_active""", token_hash(token),
        )
        if row is None:
            return None
        grants = await conn.fetch("SELECT tenant_id FROM admin_user_tenants WHERE user_id=$1", row["id"])
        await conn.execute("UPDATE admin_sessions SET last_seen_at=NOW() WHERE token_hash=$1", token_hash(token))
    actor = Actor(row["id"], row["username"], row["display_name"], row["role"],
                  frozenset(r["tenant_id"] for r in grants),
                  must_change_password=bool(row["must_change_password"]))
    _cache(token, actor)
    return actor


async def revoke_session(pool, token: str | None) -> None:
    drop_session(token)
    if token:
        async with pool.acquire() as conn:
            await conn.execute("UPDATE admin_sessions SET revoked_at=NOW() WHERE token_hash=$1", token_hash(token))


async def revoke_user_sessions(pool, user_id: int) -> None:
    revoke_user(user_id)
    async with pool.acquire() as conn:
        await conn.execute("UPDATE admin_sessions SET revoked_at=NOW() WHERE user_id=$1 AND revoked_at IS NULL", user_id)


async def authenticate(pool, username: str, password: str) -> Actor | None:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id,username,display_name,role,password_hash,must_change_password FROM admin_users WHERE username=$1 AND is_active",
            username.strip().lower(),
        )
        if row is None or not verify_password(password, row["password_hash"]):
            return None
        grants = await conn.fetch("SELECT tenant_id FROM admin_user_tenants WHERE user_id=$1", row["id"])
        await conn.execute("UPDATE admin_users SET last_login_at=NOW() WHERE id=$1", row["id"])
    return Actor(row["id"], row["username"], row["display_name"], row["role"],
                 frozenset(r["tenant_id"] for r in grants),
                 must_change_password=bool(row["must_change_password"]))


async def create_user(pool, username: str, display_name: str, role: str,
                      password: str, tenant_ids: list[int]) -> int:
    username = username.strip().lower()
    if not USERNAME_RE.fullmatch(username):
        raise ValueError("USERNAME_INVALID")
    if role not in ROLES:
        raise ValueError("ROLE_INVALID")
    encoded = hash_password(password)
    async with pool.acquire() as conn:
        async with conn.transaction():
            user_id = await conn.fetchval(
                """INSERT INTO admin_users(username,display_name,role,password_hash,must_change_password)
                   VALUES($1,$2,$3,$4,TRUE) RETURNING id""",
                username, display_name.strip() or username, role, encoded,
            )
            if tenant_ids:
                await conn.executemany(
                    "INSERT INTO admin_user_tenants(user_id,tenant_id) VALUES($1,$2)",
                    [(user_id, int(t)) for t in sorted(set(tenant_ids))],
                )
    return user_id


async def reset_password(pool, user_id: int, password: str) -> None:
    encoded = hash_password(password)
    async with pool.acquire() as conn:
        result = await conn.execute(
            """UPDATE admin_users SET password_hash=$1,must_change_password=TRUE,updated_at=NOW()
               WHERE id=$2 AND is_active""",
            encoded, int(user_id),
        )
    if result == "UPDATE 0":
        raise ValueError("USER_NOT_FOUND")


async def change_own_password(pool, user_id: int, password: str) -> None:
    encoded = hash_password(password)
    async with pool.acquire() as conn:
        result = await conn.execute(
            """UPDATE admin_users SET password_hash=$1,must_change_password=FALSE,updated_at=NOW()
               WHERE id=$2 AND is_active""",
            encoded, int(user_id),
        )
    if result == "UPDATE 0":
        raise ValueError("USER_NOT_FOUND")


async def create_password_invite(pool, user_id: int, created_by: int | None,
                                 *, days: int = 3) -> str:
    token = new_invite_token()
    expires = datetime.now(timezone.utc) + timedelta(days=days)
    async with pool.acquire() as conn:
        result = await conn.execute(
            """UPDATE admin_password_invites SET used_at=NOW()
               WHERE user_id=$1 AND used_at IS NULL AND expires_at>NOW()""",
            int(user_id),
        )
        del result
        user_exists = await conn.fetchval(
            "SELECT EXISTS(SELECT 1 FROM admin_users WHERE id=$1 AND is_active)",
            int(user_id),
        )
        if not user_exists:
            raise ValueError("USER_NOT_FOUND")
        await conn.execute(
            """INSERT INTO admin_password_invites(token_hash,user_id,created_by_admin_id,expires_at)
               VALUES($1,$2,$3,$4)""",
            token_hash(token), int(user_id), created_by, expires,
        )
    return token


async def invite_summary(pool, token: str):
    async with pool.acquire() as conn:
        return await conn.fetchrow(
            """SELECT i.id,u.username,u.display_name,i.expires_at,i.used_at
                 FROM admin_password_invites i JOIN admin_users u ON u.id=i.user_id
                WHERE i.token_hash=$1 AND u.is_active""",
            token_hash(token),
        )


async def set_password_with_invite(pool, token: str, password: str) -> str:
    encoded = hash_password(password)
    async with pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                """SELECT i.id,i.user_id,u.username
                     FROM admin_password_invites i JOIN admin_users u ON u.id=i.user_id
                    WHERE i.token_hash=$1 AND i.used_at IS NULL AND i.expires_at>NOW()
                      AND u.is_active
                    FOR UPDATE OF i""",
                token_hash(token),
            )
            if row is None:
                raise ValueError("INVITE_INVALID")
            await conn.execute(
                """UPDATE admin_users SET password_hash=$1,must_change_password=FALSE,updated_at=NOW()
                   WHERE id=$2""",
                encoded, row["user_id"],
            )
            await conn.execute("UPDATE admin_password_invites SET used_at=NOW() WHERE id=$1", row["id"])
    revoke_user(int(row["user_id"]))
    await revoke_user_sessions(pool, int(row["user_id"]))
    return row["username"]


async def audit(pool, actor: Actor, action: str, path: str, status_code: int, ip: str) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO admin_audit_logs(user_id,username,role,action,path,status_code,ip_address)
               VALUES($1,$2,$3,$4,$5,$6,$7)""",
            actor.user_id, actor.username, actor.role, action[:80], path[:300], status_code, ip[:80],
        )
