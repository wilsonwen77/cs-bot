"""LINE 顧客個資（大頭照＋顯示名稱）快取。

存在理由：對話紀錄裡只有一串遮罩過的識別碼，客服看不出這位顧客是誰。
LINE 的 Get Profile API 能拿顯示名稱與大頭照；打一次、存進 members，
之後清單再長也不會每次渲染都去敲 LINE。

設計取捨：
  - 只在後台渲染時懶抓（每頁最多 MAX_FETCH_PER_PAGE 筆），
    不動顧客訊息的熱路徑——收訊慢一毫秒都是顧客體驗，後台慢一秒沒人死。
  - 抓不到（封鎖、解除好友、token 失效）也記一筆「抓過了」的負快取，
    否則同一批 404 每次開頁都重敲一輪。
  - 表還沒建（遷移未套）時整包靜默退化成「只顯示遮罩 id」——
    顯示性資料不值得讓整頁 500。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)

FETCH_TIMEOUT = 3.0
MAX_FETCH_PER_PAGE = 8
REFRESH_AFTER = timedelta(days=7)
PROFILE_URL = "https://api.line.me/v2/bot/profile/{user_id}"
BOT_INFO_URL = "https://api.line.me/v2/bot/info"

# OA 資訊敲不到時的記憶體負快取（token 失效等）：同一程序內一小時不重敲。
# 放記憶體而不是 credentials：失敗不值得寫進憑證列。
_oa_negative: dict[int, datetime] = {}
OA_NEGATIVE_TTL = timedelta(hours=1)


# ---------------------------------------------------------------- 純判定
def parse_profile(raw: bytes) -> tuple[str | None, str | None]:
    """LINE 回應 → (顯示名稱, 頭像網址)。看不懂的回應一律當抓不到。"""
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None, None
    name = data.get("displayName")
    picture = data.get("pictureUrl")
    return (name if isinstance(name, str) and name.strip() else None,
            picture if isinstance(picture, str) and picture.startswith("https://") else None)


def needs_refresh(fetched_at: datetime | None, now: datetime | None = None) -> bool:
    """負快取的鬧鐘：抓過的（不論成敗）在 REFRESH_AFTER 內不再敲。"""
    if fetched_at is None:
        return True
    now = now or datetime.now(timezone.utc)
    return now - fetched_at >= REFRESH_AFTER


def pick_fetch_targets(rows, cached: dict, now: datetime | None = None) -> list[tuple[int, str, str]]:
    """從本頁對話列挑出該去 LINE 抓的鍵，尊重負快取與每頁上限。

    rows：帶 tenant_id / channel / external_user_id 的列（dict 或 Record）。
    cached：{(tenant_id, channel, ext_id): {"fetched_at": ...}}。
    """
    targets: list[tuple[int, str, str]] = []
    seen: set[tuple[int, str, str]] = set()
    for row in rows:
        if row["channel"] != "line":
            continue
        key = (row["tenant_id"], row["channel"], row["external_user_id"])
        if key in seen:
            continue
        seen.add(key)
        hit = cached.get(key)
        if hit is not None and not needs_refresh(hit["fetched_at"], now):
            continue
        targets.append(key)
        if len(targets) >= MAX_FETCH_PER_PAGE:
            break
    return targets


# 台灣手機（09xx，容忍常見的 - 與空格分隔）與 email。
# 驗證是這條功能的靈魂：工單 transcript 裡混著表單提示語（「電話或 Email，擇一即可」）
# 與機器人示範文字，只有長得像真聯絡方式的值才准入庫。
# (?<!\d) 前界線：Codex 補審抓到「10922424235」會從第 2 碼誤抓出手機號。
_PHONE = re.compile(r"(?<!\d)09\d{2}[- ]?\d{3}[- ]?\d{3}\b")
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
CONTACT_BLOCK = "【顧客留下資訊】"
# 市話（含區碼 0X）與機構關鍵詞：出現任一＝「統一機構夥伴」線索。
# 團隊 裁示：這種線索只能判機構夥伴，必須再向顧客確認身分——不自動歸個人戶。
_LANDLINE = re.compile(r"(?<!\d)0[2-8][- ]?\d{3,4}[- ]?\d{4}\b")
_ORG_WORDS = re.compile(r"公司|診所|醫院|藥局|機構|長照|日照|護理之家|工作室|事務所|股份|有限")


def extract_contact(text: str) -> tuple[str | None, str | None]:
    """從一段文字撈出（電話, email）。多個值取最後一個——那是顧客最後確認的。"""
    if not text:
        return None, None
    phones = _PHONE.findall(text)
    emails = _EMAIL.findall(text)
    phone = phones[-1].replace("-", "").replace(" ", "") if phones else None
    return phone, (emails[-1] if emails else None)


def extract_org_hints(text: str) -> tuple[str | None, bool]:
    """（市話, 是否出現機構關鍵詞）。手機另由 extract_contact 處理。"""
    if not text:
        return None, False
    m = _LANDLINE.search(text)
    landline = m.group(0).replace("-", "").replace(" ", "") if m else None
    return landline, bool(_ORG_WORDS.search(text))


def contact_block_of(transcript: str) -> str:
    """只看最後一個【顧客留下資訊】區塊——那是顧客按過「同意並送出」的內容，
    對話中段的示範號碼、提示語都不算數。找不到區塊就回空字串。"""
    if not transcript or CONTACT_BLOCK not in transcript:
        return ""
    return transcript.rsplit(CONTACT_BLOCK, 1)[1]


async def account_id_for(conn, tenant_id: int, channel: str, external_user_id: str | None = None) -> int:
    """這個品牌、這個通道啟用中的帳號座標（tenant_channels.id）；沒有就 0。
    帶 external_user_id 時，webhook 事件的帳號只在「就是這個人的事件」時才算數（Codex r8：A 的事件不替 B 決定歸屬）。

    2026-09-11 E2：這一檔原本三處寫 members 都把 channel_account_id 寫死成 0，
    而 LINE 進線（line_channel）寫的是真實的通道 id——members 的唯一鍵含帳號座標
    （sql/026），於是同一個人變成兩列：姓名、電話、頭像在 0 那列，會員清單看到的
    1 那列是空的。正式庫三組重複都是這個形狀。
    只有 line 有帳號座標；web 等其他通道沒有 tenant_channels 列，維持 0。
    sql/040 保證一個品牌最多一個啟用中的 LINE 帳號，ORDER BY id 只是讓答案穩定。
    """
    from . import members
    return await members.account_id_for(conn, tenant_id, channel, external_user_id=external_user_id)


async def save_contact(pool, tenant_id: int, channel: str, external_user_id: str,
                       text: str) -> bool:
    """驗證後把聯絡方式掛到顧客個資。任何失敗都吞掉——留資流程不能被這裡打斷。"""
    phone, email = extract_contact(text)
    landline, org_hit = extract_org_hints(text)
    kind = "org_partner" if (landline or org_hit) else None
    if not phone and not email and not landline and not kind:
        return False
    # 後台標成內部人員（members.kind='staff'，見 members.set_staff）的人，留資時不能被蓋回
    # org_partner：否則他只要在對話裡留一次市話或機構名稱，標記就默默消失，健檢又把他算回顧客。
    # 這次偵測到的 org_partner 不丟掉，而是記進「標成 staff 之前」那一格，取消標記時還原得回來。
    # 只在「是 staff 而且這次看到 org_partner」時才寫，用 || 合併而不是整包覆寫：
    # 每次留資都寫的話，沒偵測到機構（kind=None）會把原本存的 org_partner 蓋成 null。
    # 方向只有 NULL → org_partner，不會反過來。INSERT 路徑不需要：新列本來就不是 staff。
    from . import members
    staff, prev_key = members.STAFF_KIND, members.KIND_BEFORE_STAFF
    try:
        async with pool.acquire() as conn:
            account_id = await account_id_for(conn, tenant_id, channel, external_user_id)
            await conn.execute(f"""
                INSERT INTO members
                       (tenant_id, channel, channel_account_id, external_user_id,
                        contact_phone, contact_email, contact_landline, kind, contact_at)
                VALUES ($1, $2, $8, $3, $4, $5, $6, $7, NOW())
                ON CONFLICT (tenant_id, channel, channel_account_id, external_user_id)
                DO UPDATE SET contact_phone = COALESCE(EXCLUDED.contact_phone,
                                                       members.contact_phone),
                              contact_email = COALESCE(EXCLUDED.contact_email,
                                                       members.contact_email),
                              contact_landline = COALESCE(EXCLUDED.contact_landline,
                                                          members.contact_landline),
                              kind = CASE WHEN members.kind = '{staff}' THEN '{staff}'
                                          ELSE COALESCE(EXCLUDED.kind, members.kind) END,
                              custom_fields = CASE
                                  WHEN members.kind = '{staff}' AND EXCLUDED.kind = 'org_partner'
                                  THEN members.custom_fields
                                       || jsonb_build_object('{prev_key}', 'org_partner')
                                  ELSE members.custom_fields END,
                              contact_at = NOW()
            """, tenant_id, channel, external_user_id, phone, email, landline, kind, account_id)
        return True
    except Exception:
        logger.exception("聯絡方式入庫失敗（不影響留資流程）")
        return False


# ---------------------------------------------------------------- 抓取與快取
def parse_bot_info(raw: bytes) -> tuple[str | None, str | None]:
    """LINE /v2/bot/info 回應 → (OA 顯示名稱, basic ID，如 @123abcd)。"""
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None, None
    name = data.get("displayName")
    basic = data.get("basicId")
    return (name if isinstance(name, str) and name.strip() else None,
            basic if isinstance(basic, str) and basic.strip() else None)


def _fetch_bot_info_sync(token: str) -> bytes | None:
    req = urllib.request.Request(BOT_INFO_URL,
                                 headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as resp:
            return resp.read()
    except (urllib.error.URLError, OSError, TimeoutError):
        return None


async def oa_labels(pool, tenant_ids: list[int]) -> dict[int, str]:
    """每個品牌的 LINE 官方帳號標籤：「OA 名稱（@basicId）」。

    快取進該通道 credentials JSONB 的 bot_display_name / bot_basic_id /
    bot_fetched_at 三個鍵——只加鍵、不碰 secret 與 token。
    抓不到就回品牌通道現有快取；連快取都沒有就空字串（畫面退化成純徽章）。
    """
    if not tenant_ids:
        return {}
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT tenant_id, credentials->>'channel_token' AS token,
                       credentials->>'bot_display_name' AS bot_name,
                       credentials->>'bot_basic_id' AS bot_basic,
                       credentials->>'bot_fetched_at' AS bot_fetched_at
                  FROM tenant_channels
                 WHERE kind = 'line' AND is_active AND tenant_id = ANY($1)
            """, list(set(tenant_ids)))
    except Exception:
        return {}
    labels: dict[int, str] = {}
    now = datetime.now(timezone.utc)
    for r in rows:
        tid = r["tenant_id"]
        fetched = None
        if r["bot_fetched_at"]:
            try:
                fetched = datetime.fromisoformat(r["bot_fetched_at"])
            except ValueError:
                fetched = None
        stale = needs_refresh(fetched, now)
        neg = _oa_negative.get(tid)
        if stale and r["token"] and (neg is None or now - neg >= OA_NEGATIVE_TTL):
            raw = await asyncio.to_thread(_fetch_bot_info_sync, r["token"])
            name, basic = parse_bot_info(raw or b"")
            if name or basic:
                try:
                    async with pool.acquire() as conn:
                        await conn.execute("""
                            UPDATE tenant_channels
                               SET credentials = credentials
                                   || jsonb_build_object('bot_display_name', $2::text,
                                                         'bot_basic_id', $3::text,
                                                         'bot_fetched_at', $4::text)
                             WHERE kind = 'line' AND tenant_id = $1
                        """, tid, name, basic, now.isoformat())
                except Exception:
                    logger.exception("寫入 OA 快取失敗（不影響顯示）")
                labels[tid] = _oa_label(name, basic)
                continue
            _oa_negative[tid] = now
        labels[tid] = _oa_label(r["bot_name"], r["bot_basic"])
    return labels


def _oa_label(name: str | None, basic: str | None) -> str:
    if name and basic:
        return f"{name}（{basic}）"
    return name or basic or ""


def _fetch_sync(token: str, user_id: str) -> bytes | None:
    req = urllib.request.Request(PROFILE_URL.format(user_id=user_id),
                                 headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as resp:
            return resp.read()
    except (urllib.error.URLError, OSError, TimeoutError):
        return None  # 404/逾時/斷網都一樣：這次抓不到，記負快取


async def household_matches(pool, rows) -> dict[tuple[int, str, str], list[dict]]:
    """同戶偵測（刀 F・計算式）：同一 tenant 內留過相同手機或 email 的
    其他通道身分。SQL 硬含 tenant 等值——品牌牆絕對，跨品牌永遠不相認。
    零寫入：這是顯示關聯，不是合併。"""
    keys = {(r["tenant_id"], r["channel"], r["external_user_id"]) for r in rows}
    if not keys:
        return {}
    try:
        async with pool.acquire() as conn:
            pairs = await conn.fetch("""
                SELECT a.tenant_id, a.channel, a.external_user_id,
                       b.channel AS other_channel, b.external_user_id AS other_ext
                  FROM members a
                  JOIN members b
                    ON b.tenant_id = a.tenant_id
                   AND (b.channel, b.external_user_id)
                        IS DISTINCT FROM (a.channel, a.external_user_id)
                   AND ((a.contact_phone IS NOT NULL AND a.contact_phone = b.contact_phone)
                        OR (a.contact_email IS NOT NULL AND a.contact_email = b.contact_email))
                 WHERE a.tenant_id = ANY($1) AND a.external_user_id = ANY($2)
            """, list({k[0] for k in keys}), list({k[2] for k in keys}))
    except Exception:
        return {}
    grouped: dict[tuple[int, str, str], list[dict]] = {}
    for r in pairs:
        key = (r["tenant_id"], r["channel"], r["external_user_id"])
        if key in keys:
            grouped.setdefault(key, []).append(
                {"channel": r["other_channel"], "external_user_id": r["other_ext"]})
    return grouped


async def _saved_profile(conn, prev: dict | None, tid: int, ch: str, ext: str, account_id: int) -> dict:
    """寫完之後回頭讀這個人存下來的姓名頭像，組成回傳給頁面的那份。

    挑列跟 for_conversations 初讀同一套：**有姓名的列優先**、其次才是帳號那列（Codex r10）——
    過渡期舊列有姓名、帳號列空白時，帳號優先會回一個「LINE 顧客」連到空白列。"""
    saved = await conn.fetchrow(
        "SELECT id AS member_id, display_name, picture_url FROM members"
        " WHERE tenant_id = $1 AND channel = $2 AND external_user_id = $3"
        " ORDER BY (NULLIF(BTRIM(display_name), '') IS NOT NULL) DESC, (channel_account_id = $4) DESC, id LIMIT 1",
        tid, ch, ext, account_id)
    base = dict(prev or {})
    if saved is not None:
        base.update(dict(saved))
    return {**base, "tenant_id": tid, "channel": ch, "external_user_id": ext,
            "display_name": base.get("display_name"), "picture_url": base.get("picture_url"),
            "fetched_at": datetime.now(timezone.utc)}


async def for_conversations(pool, rows) -> dict[tuple[int, str, str], dict]:
    """給一頁對話列，回 {(tenant_id, channel, ext_id): profile}。

    內部完成：讀快取 → 挑缺的 → 敲 LINE → 回寫。任何一步失敗都退化成
    「有多少給多少」，絕不讓對話紀錄頁跟著炸。
    """
    keys = {(r["tenant_id"], r["channel"], r["external_user_id"]) for r in rows}
    if not keys:
        return {}
    try:
        async with pool.acquire() as conn:
            # 用 tenant×ext_id 兩個 ANY 撈（可能多撈到別通道的同 id 列，
            # 但回傳 dict 以三元組為鍵，多撈的自然用不到）。
            records = await conn.fetch("""
                SELECT id AS member_id,
                       tenant_id, channel, external_user_id,
                       display_name, picture_url, profile_fetched_at AS fetched_at,
                       contact_phone, contact_email, contact_landline, kind
                  FROM members
                 WHERE tenant_id = ANY($1) AND external_user_id = ANY($2)
                 ORDER BY (NULLIF(BTRIM(display_name), '') IS NOT NULL),
                          (channel_account_id IN (SELECT id FROM tenant_channels tc
                                                   WHERE tc.tenant_id = members.tenant_id
                                                     AND tc.kind = members.channel AND tc.is_active))
            """, list({k[0] for k in keys}), list({k[2] for k in keys}))
    except Exception:
        logger.info("會員個資表不可用（遷移未套？），本頁以遮罩 id 顯示")
        return {}
    # 同一個人若仍有 acct=0 的舊列與真實帳號的列（E2 合併前的過渡期），
    # 上面 ORDER BY 讓「有姓名的列」最後寫入這張表、其中再以「目前啟用中的帳號」那列為後——
    # 跟 _saved_profile 同一套挑法：姓名頭像 member_id 來自同一列，空白的帳號列不能蓋掉有姓名的舊列
    # （Codex r10；r2：不能用帳號 id 大小代替「是不是目前的帳號」，sql/040 允許停舊換新）。
    cached = {(r["tenant_id"], r["channel"], r["external_user_id"]): dict(r) for r in records}

    targets = pick_fetch_targets(rows, cached)
    if targets:
        try:
            async with pool.acquire() as conn:
                # token 與帳號 id 同一句查出來、綁在一起用：抓頭像用的是哪個帳號的 token，
                # 就寫到哪個帳號的列（Codex 異質審查 2026-09-11：分兩次查會在切換帳號時寫錯列）。
                token_rows = await conn.fetch("""
                    SELECT tenant_id, id, credentials->>'channel_token' AS token
                      FROM tenant_channels
                     WHERE kind = 'line' AND is_active AND tenant_id = ANY($1)
                     ORDER BY id
                """, list({t[0] for t in targets}))
            tokens = {r["tenant_id"]: r["token"] for r in token_rows if r["token"]}
            token_accounts = {r["tenant_id"]: int(r["id"]) for r in token_rows if r["token"]}
            fetched = await asyncio.gather(*[
                asyncio.to_thread(_fetch_sync, tokens[tid], ext)
                for tid, _ch, ext in targets if tid in tokens
            ])
            async with pool.acquire() as conn:
                idx = 0
                accounts: dict[tuple[int, str, str], int] = {}
                for tid, ch, ext in targets:
                    # 帳號座標跟 LINE 進線寫的同一個（見 account_id_for），不然頭像快取會另開一列。
                    if (tid, ch, ext) not in accounts:
                        accounts[(tid, ch, ext)] = (token_accounts[tid] if tid in token_accounts and ch == "line"
                                                    else await account_id_for(conn, tid, ch, ext))
                    account_id = accounts[(tid, ch, ext)]
                    if tid not in tokens:
                        # Codex 審查採納：沒 token 也記負快取，
                        # 否則這批列每開一頁都空轉一輪挑選與查詢。
                        # 先更新這個人**既有的**列（不管帳號座標）；一列都沒有才新增——
                        # 快取不能憑失敗結果替只有舊列的人多開一列真實帳號列（Codex r5 F2）。
                        touched = await conn.execute(
                            "UPDATE members SET profile_fetched_at = NOW()"
                            " WHERE tenant_id = $1 AND channel = $2 AND external_user_id = $3", tid, ch, ext)
                        if touched == "UPDATE 0":
                            await conn.execute("""
                                INSERT INTO members
                                       (tenant_id, channel, channel_account_id, external_user_id, profile_fetched_at)
                                VALUES ($1, $2, $4, $3, NOW())
                                ON CONFLICT (tenant_id, channel, channel_account_id, external_user_id)
                                DO UPDATE SET profile_fetched_at = NOW()
                            """, tid, ch, ext, account_id)
                        # 回傳給頁面的快取也一樣：沒抓到不等於沒名字，既有的姓名頭像留著（Codex r7）。
                        cached[(tid, ch, ext)] = await _saved_profile(conn, cached.get((tid, ch, ext)), tid, ch, ext, account_id)
                        continue
                    name, picture = parse_profile(fetched[idx] or b"")
                    idx += 1
                    # 同上：先寫進既有的列（舊 acct=0 列也算），一列都沒有才新增。
                    # 抓失敗（404／逾時 → (None, None)）只記抓取時間，不動既有的姓名頭像——
                    # 失敗不是「他沒有名字」的證據（Codex r6 F2）。
                    # 一列都沒有時的 INSERT 也一樣：失敗那支的 ON CONFLICT 只碰時間——
                    # 「UPDATE 0 → 別的請求先插了有姓名的列 → 這邊撞鍵」時不能用 NULL 蓋掉它（Codex r7）。
                    if name is None and picture is None:
                        touched = await conn.execute(
                            "UPDATE members SET profile_fetched_at = NOW()"
                            " WHERE tenant_id = $1 AND channel = $2 AND external_user_id = $3", tid, ch, ext)
                        if touched == "UPDATE 0":
                            await conn.execute("""
                                INSERT INTO members
                                       (tenant_id, channel, channel_account_id, external_user_id, profile_fetched_at)
                                VALUES ($1, $2, $4, $3, NOW())
                                ON CONFLICT (tenant_id, channel, channel_account_id, external_user_id)
                                DO UPDATE SET profile_fetched_at = NOW()
                            """, tid, ch, ext, account_id)
                    else:
                        # 只回了其中一欄（例如有頭像沒姓名）：有值的欄才蓋，空的那欄留原值（Codex r8 minor）。
                        touched = await conn.execute(
                            "UPDATE members SET display_name = COALESCE($4, display_name),"
                            " picture_url = COALESCE($5, picture_url), profile_fetched_at = NOW()"
                            " WHERE tenant_id = $1 AND channel = $2 AND external_user_id = $3", tid, ch, ext, name, picture)
                        if touched == "UPDATE 0":
                            await conn.execute("""
                                INSERT INTO members
                                       (tenant_id, channel, channel_account_id, external_user_id,
                                        display_name, picture_url, profile_fetched_at)
                                VALUES ($1, $2, $6, $3, $4, $5, NOW())
                                ON CONFLICT (tenant_id, channel, channel_account_id, external_user_id)
                                DO UPDATE SET display_name = COALESCE(EXCLUDED.display_name, members.display_name),
                                              picture_url = COALESCE(EXCLUDED.picture_url, members.picture_url),
                                              profile_fetched_at = NOW()
                            """, tid, ch, ext, name, picture, account_id)
                    # 回傳的是資料庫**實際存下來的**值，不是「這次抓到的」：撞鍵時贏家的姓名在 DB 裡、
                    # 不在 prev 也不在這次回應裡（Codex r9 minor）。
                    cached[(tid, ch, ext)] = await _saved_profile(conn, cached.get((tid, ch, ext)), tid, ch, ext, account_id)
        except Exception:
            logger.exception("抓 LINE 顧客個資失敗，本頁先用現有快取")
    return cached
