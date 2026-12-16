"""會員標籤的存取層。

這一層跟 app/members.py 一樣只做「記下來」，不做業務判斷：
它不知道什麼人該被貼什麼標，只知道怎麼把一次貼標寫得冪等、寫得不跨品牌。
「誰該被貼」是規則，規則由呼叫端（後台或排程）給，理由見 apply_rule。

三個貫穿全檔的取捨：

1. 品牌牆是查出來的，不是檢查出來的。
   貼標時標籤是「從這個會員自己的 tenant」查出來的（見 _RESOLVE_TAG_FOR_MEMBER），
   所以「把 A 品牌的標籤貼到 B 品牌的人身上」不是一條被擋下來的路徑，
   而是一條不存在的路徑——它會直接變成「找不到這個標籤」。
   比起先查 tenant 再比對，這個寫法沒有「忘了比對」這種漏法。

2. 每個寫入都冪等。
   自動貼標規則會被每天重跑，重跑要能只補增量而不是複製一份。
   冪等靠 sql/024 的 UNIQUE (member_id, tag_id) 加 ON CONFLICT DO NOTHING，
   不靠呼叫端記得先查有沒有貼過。

3. 錯誤處理沿用 members.py 的分法。
   attach() 可能掛在顧客訊息流程的旁路上（點了選單就自動貼標），
   貼不上是我們的損失但不該讓顧客收不到回覆——吞例外、記 warning、回 False。
   create_tag()／apply_rule()／detach() 是後台或排程主動按下去的，
   失敗必須讓呼叫端看見，否則後台會顯示「已建立」而其實什麼都沒發生。
   兩者共通的是：**參數錯誤一律拋 ValueError**，不吞。
   打錯 slug 卻回一個安靜的 0，是這個模組最糟的失敗模式。
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

# 規格 §4 列的九種標籤類型，與 sql/024 的 CHECK 約束一字對應。
# 在 Python 這一層再擋一次的理由：資料庫的 CHECK 失敗訊息是給 DBA 看的，
# 後台使用者需要的是「分類只能是這九種」這句話。
BASIC = "basic"          # 基礎標籤
MANUAL = "manual"        # 手動標籤
AUTO = "auto"            # 自動標籤
SYSTEM = "system"        # 系統標籤
CAMPAIGN = "campaign"    # 活動標籤
INTEREST = "interest"    # 產品興趣標籤
BEHAVIOUR = "behaviour"  # 消費行為標籤
SUPPORT = "support"      # 客服標籤
RISK = "risk"            # 風險標籤
CATEGORIES = (BASIC, MANUAL, AUTO, SYSTEM, CAMPAIGN,
              INTEREST, BEHAVIOUR, SUPPORT, RISK)

# 一次最多列出多少人。與 app/segments.py 的 MAX_PAGE 同一個理由：
# 名單是要拿去打擾真人的，沒有上限等於允許一次打爆整月推播配額。
# 刻意不 import segments 的常數——這兩個模組沒有相依關係，
# 為了共用一個整數而把分眾綁進標籤的載入路徑不划算。
MAX_PAGE = 1000


def _clean_slug(slug: str | None) -> str:
    """統一 slug 的寫法。

    為什麼要正規化而不是照收：'VIP' 與 'vip' 若是兩個標籤，後台的標籤清單
    會出現兩行看起來一模一樣的字，而分眾選了其中一個就漏掉另一半的人。
    這種錯只會在人數對不上時才被發現，而那時已經發出去了。
    """
    cleaned = (slug or "").strip().lower()
    if not cleaned:
        # 空 slug 進得去的話，之後每次查詢都會安靜地對不到任何標籤。
        raise ValueError("標籤 slug 不能是空的。")
    return cleaned


_CREATE_TAG = """
    INSERT INTO member_tags (tenant_id, slug, name, category, color, is_system)
    VALUES ($1, $2, $3, $4, $5, $6)
    ON CONFLICT (tenant_id, slug) DO UPDATE SET
        -- 只補空值，不覆蓋。重複建立多半來自「初始化腳本又跑了一次」，
        -- 而後台有人把標籤改名成中文之後，不該被第二次初始化蓋回英文預設值。
        -- 這裡仍寫成 DO UPDATE 而不是 DO NOTHING，是因為 DO NOTHING 不會
        -- RETURNING 出既有列的 id，呼叫端就拿不到「這個標籤是哪一個」。
        color = COALESCE(member_tags.color, EXCLUDED.color)
    RETURNING id
"""

# 品牌牆寫在 JOIN 條件裡：標籤是從這個會員自己的 tenant 查出來的。
# 呼叫端沒有機會指定「用哪個品牌的標籤」，所以也沒有機會指定錯。
_RESOLVE_TAG_FOR_MEMBER = """
    SELECT t.id
      FROM members m
      JOIN member_tags t ON t.tenant_id = m.tenant_id AND t.slug = $2
     WHERE m.id = $1
"""

_RESOLVE_TAG_IN_TENANT = """
    SELECT id FROM member_tags WHERE tenant_id = $1 AND slug = $2
"""

_LINK = """
    INSERT INTO member_tag_links (member_id, tag_id, source)
    VALUES ($1, $2, $3)
    ON CONFLICT (member_id, tag_id) DO NOTHING
"""

_UNLINK = """
    DELETE FROM member_tag_links WHERE member_id = $1 AND tag_id = $2
"""

# 讀路徑也帶一次 t.tenant_id = m.tenant_id。防的不是本模組的寫入
# （那條路徑已經封死），而是手動 INSERT 的資料修補、以及未來某個新寫入點
# 忘了牆。讀的時候多一個等值條件幾乎不花錢，漏出去一次就收不回來。
_TAGS_OF = """
    SELECT t.id, t.slug, t.name, t.category, t.color, t.is_system,
           l.source, l.tagged_at
      FROM member_tag_links l
      JOIN members m     ON m.id = l.member_id
      JOIN member_tags t ON t.id = l.tag_id AND t.tenant_id = m.tenant_id
     WHERE l.member_id = $1
     ORDER BY t.category, t.slug
"""

_MEMBERS_WITH = """
    SELECT m.id, m.channel, m.external_user_id, m.display_name,
           m.last_seen_at, l.source, l.tagged_at
      FROM member_tag_links l
      JOIN member_tags t ON t.id = l.tag_id
      JOIN members m     ON m.id = l.member_id AND m.tenant_id = t.tenant_id
     WHERE t.tenant_id = $1 AND t.slug = $2
     ORDER BY m.id
     LIMIT {limit} OFFSET {offset}
"""

# 回溯貼標。這是整個模組最有價值的一句話，理由見 apply_rule 的 docstring。
# tenant_id 在三個地方都硬含：事件、會員、標籤——任何一處漏掉，
# 這一句就會變成一台跨品牌貼標機，而它一次貼的是全品牌的人。
_APPLY_RULE = """
    INSERT INTO member_tag_links (member_id, tag_id, source)
    SELECT DISTINCT m.id, $3::bigint, $4::text
      FROM member_events e
      JOIN members m ON m.id = e.member_id AND m.tenant_id = $1
     WHERE e.tenant_id = $1 AND e.event_type = $2
       AND ($5::text IS NULL OR e.source = $5)
       AND ($6::text IS NULL OR (e.payload::jsonb)->>'status' = $6)
    ON CONFLICT (member_id, tag_id) DO NOTHING
    RETURNING member_id
"""


async def create_tag(pool, *, tenant_id: int, slug: str, name: str | None = None,
                     category: str = MANUAL, color: str | None = None,
                     is_system: bool = False) -> int:
    """建立標籤定義；同一品牌同一 slug 重複建立是冪等的，回傳同一個 id。

    不吞例外：這是後台按下去的動作，寫不進去要當場讓人知道。
    """
    if not tenant_id:
        # 沒有品牌的標籤會變成一個誰都貼得到的公用標籤，那就是牆破了。
        raise ValueError("標籤一定要屬於某個品牌——沒有 tenant_id 的標籤會跨品牌。")
    clean = _clean_slug(slug)
    if category not in CATEGORIES:
        raise ValueError(f"標籤分類只能是 {CATEGORIES} 其中之一，收到的是 {category!r}。")
    async with pool.acquire() as conn:
        return await conn.fetchval(
            _CREATE_TAG, tenant_id, clean, (name or clean).strip(),
            category, color, is_system)


async def attach(pool, *, member_id: int, tag_slug: str,
                 source: str | None = None) -> bool:
    """貼標。冪等：重複貼不報錯、不重複，回傳值也一樣。

    回傳的是「現在這個人身上有沒有這個標籤」，不是「這次有沒有真的寫進去」——
    對呼叫端而言，本來就貼過與剛剛貼上是同一個結果，只有寫入真的失敗才是壞消息。

    source 建議帶上（'admin:12'、'rule:menu_click'…）：日後要撤銷某條規則
    貼過的標，這一欄是唯一的線索；留空等於自己把回收路徑砍掉。
    """
    if not member_id:
        raise ValueError("貼標一定要指定 member_id。")
    slug = _clean_slug(tag_slug)
    try:
        async with pool.acquire() as conn:
            tag_id = await conn.fetchval(_RESOLVE_TAG_FOR_MEMBER, member_id, slug)
            if tag_id is None:
                # 兩種情況共用這個訊息：標籤不存在、或標籤屬於別的品牌。
                # 對呼叫端來說是同一件事——在這個人的品牌裡沒有這個標籤。
                raise ValueError(
                    f"這位會員的品牌裡沒有標籤 {slug!r}（會員 {member_id}）；"
                    "若標籤屬於另一個品牌，貼標本來就不該成立。")
            await conn.execute(_LINK, member_id, tag_id, source)
        return True
    except ValueError:
        # 參數錯誤要炸給呼叫端看，不能跟資料庫故障混為一談。
        raise
    except Exception:
        # 顧客流程旁路：貼不上是我們的損失，但不該讓顧客收不到回覆。
        logger.warning("貼標失敗 member=%s tag=%s", member_id, slug, exc_info=True)
        return False


async def detach(pool, *, member_id: int, tag_slug: str) -> bool:
    """撕標。回傳是否真的撕掉一筆。

    本來就沒貼不算錯（目標狀態已經達成），但 slug 不存在算錯——
    撕標打錯字如果安靜通過，那個標籤會一直留在人身上而沒人發現。

    不吞例外：撕標多半是「這個人要求不要再收到某類訊息」的執行動作，
    失敗被吞掉會變成我們以為已經處理、實際上還在發。
    """
    if not member_id:
        raise ValueError("撕標一定要指定 member_id。")
    slug = _clean_slug(tag_slug)
    async with pool.acquire() as conn:
        tag_id = await conn.fetchval(_RESOLVE_TAG_FOR_MEMBER, member_id, slug)
        if tag_id is None:
            raise ValueError(f"這位會員的品牌裡沒有標籤 {slug!r}（會員 {member_id}）。")
        result = await conn.execute(_UNLINK, member_id, tag_id)
    # asyncpg 回的是 'DELETE n'
    return result.rsplit(" ", 1)[-1] != "0"


async def tags_of(pool, member_id: int) -> list[dict]:
    """這個人有哪些標籤。依分類排序，讓後台不必自己排。"""
    if not member_id:
        raise ValueError("查標籤一定要指定 member_id。")
    async with pool.acquire() as conn:
        rows = await conn.fetch(_TAGS_OF, member_id)
    return [dict(r) for r in rows]


async def members_with(pool, *, tenant_id: int, tag_slug: str,
                       limit: int = MAX_PAGE, offset: int = 0) -> list[dict]:
    """這個標籤有哪些人。

    排序用 m.id 而不是 tagged_at：分頁要穩定。照貼標時間排的話，
    翻頁翻到一半有人被自動規則貼上新標，後面的頁次就會有人被跳過或看兩次。
    """
    if not tenant_id:
        raise ValueError("查名單一定要指定品牌——沒有品牌的名單會跨品牌。")
    slug = _clean_slug(tag_slug)
    if limit <= 0 or limit > MAX_PAGE:
        raise ValueError(f"一次最多取 {MAX_PAGE} 人，收到 limit={limit}。")
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            _MEMBERS_WITH.format(limit=int(limit), offset=int(offset)),
            tenant_id, slug)
    return [dict(r) for r in rows]


async def apply_rule(pool, *, tenant_id: int, tag_slug: str, event_type: str,
                     source: str | None = None, event_source: str | None = None,
                     payload_status: str | None = None) -> int:
    """回溯貼標：把「做過某事件的人」全部貼上某個標籤。回傳新貼上的人數。

    event_source：只算來源等於它的事件（2026-09-07 加）。選單點擊全是
    event_type='menu_click'、只差 source='menu:<按鈕>'——沒有這個過濾，
    「按過媽媽鈕的人」跟「按過任何鈕的人」是同一群，分三組的劇本做不出來。
    不帶＝舊行為（不分來源）。`source` 是另一件事：它是寫進 member_tag_links
    的「誰貼的」標記，不過濾任何東西。

    payload_status：只算 payload 裡 status 等於它的事件（2026-09-07 Codex 補審
    Major 2 加）。表單的正取與候補記的是**同一種**事件、同一個 source，差別只在
    payload.status（見 member_activity.record_form_submit 的取捨）。forms.submit
    只給正取貼完成標籤；回溯補標若不帶這個過濾，就會把候補者一起貼上——
    而「已報名」標籤最常見的用途是發活動通知，代價是活動當天多來一群沒有座位的人。
    補表單標籤時要帶 forms.SUBMITTED；選單點擊沒有 status，不帶＝舊行為。

    為什麼這個函式是整個模組的重點：
        規格 §4 列的自動貼標條件（點擊選單、完成問卷、領優惠券、從特定 QR
        加入……）全部都是事件，而事件從 sql/022 那一刀起就已經記在
        member_events 裡了。所以貼標規則可以**事後才寫**，寫完立刻回溯套用到
        過去所有的資料——反過來（先有規則才開始記）永遠補不回歷史。

    為什麼是一句 INSERT ... SELECT 而不是「撈出名單再逐一貼」：
        1. 逐一貼在幾萬人的品牌上是幾萬次來回，而規則是每天要重跑的。
        2. 逐一貼在中途失敗會留下貼了一半的狀態，沒人知道停在哪；
           一句 SQL 在同一個交易裡，要嘛全貼要嘛全不貼。
        3. ON CONFLICT DO NOTHING 讓同一條規則可以每天重跑而只補新的人。
           這是規則能「持續生效」而不只是「補一次歷史」的關鍵——
           第一次跑是回溯，之後每次跑是增量，程式碼是同一句。

    不吞例外：這是後台或排程主動觸發的批次動作，失敗要進日誌與告警，
    而不是回一個看起來很正常的 0。
    """
    if not tenant_id:
        raise ValueError("回溯貼標一定要指定品牌——不指定就是對全部品牌貼標。")
    slug = _clean_slug(tag_slug)
    if not (event_type or "").strip():
        raise ValueError("回溯貼標一定要指定 event_type。")
    # 預設把規則本身寫進 source，理由同 attach：這是日後撤銷這條規則的唯一線索。
    tagged_by = source or f"rule:{event_type}"
    async with pool.acquire() as conn:
        tag_id = await conn.fetchval(_RESOLVE_TAG_IN_TENANT, tenant_id, slug)
        if tag_id is None:
            # 這裡若安靜地貼 0 個人，看起來會跟「沒有人符合條件」一模一樣，
            # 而規則寫錯字要好幾週後看報表才會被發現。
            raise ValueError(
                f"品牌 {tenant_id} 沒有標籤 {slug!r}；請先建立標籤再套用規則。")
        rows = await conn.fetch(
            _APPLY_RULE, tenant_id, event_type.strip(), tag_id, tagged_by,
            (event_source or "").strip() or None,
            (payload_status or "").strip() or None)
    return len(rows)


# --------------------------------------------------------------- 改名與停用
#
# 後台原本只能建立標籤：打錯一個字就只能再建一個，舊的永遠留在清單上。
# 而標籤清單是分眾時要一眼掃過的東西，多幾個廢棄的就多幾次選錯的機會。

_RENAME_TAG = """
    UPDATE member_tags SET name = $3
     WHERE tenant_id = $1 AND slug = $2
"""

# 停用／恢復共用一句。品牌牆寫在 WHERE 裡（不是靠呼叫端記得帶），
# 因為這一句改的是「哪些標籤還挑得到」，而挑得到誰就決定誰會收到訊息。
_SET_TAG_ACTIVE = """
    UPDATE member_tags SET is_active = $3
     WHERE tenant_id = $1 AND slug = $2
       AND (NOT is_system OR $3)
"""


async def rename_tag(pool, *, tenant_id: int, slug: str, name: str) -> bool:
    """改顯示名稱。**改不到 slug，這是刻意的。**

    自動貼標規則、分眾條件、活動標記寫的都是 slug（見 sql/024 的註解）。
    改 slug 會讓那些規則安靜失效——不報錯，只是從此挑不到人，
    而且要等到「這檔活動怎麼一個人都沒發出去」才會有人發現。
    所以這支函式的簽名裡沒有新 slug 這個參數：改不了比擋得住更可靠。
    """
    clean = _clean_slug(slug)
    if not name.strip():
        raise ValueError("標籤要有名字——清單上認不出來的標籤等於不存在。")
    async with pool.acquire() as conn:
        result = await conn.execute(_RENAME_TAG, tenant_id, clean, name.strip())
    return str(result or "").rsplit(" ", 1)[-1] not in ("", "0")


async def set_tag_active(pool, *, tenant_id: int, slug: str, active: bool) -> bool:
    """停用或恢復一個標籤。回傳有沒有改到。

    停用不是刪除：`member_tag_links`（誰身上有這個標籤）原封不動。
    那些連結是分眾的依據，刪掉的後果是一批人從此收不到該收的活動，
    而且沒有任何跡象——所以這裡只把它從「可以挑的清單」拿掉，隨時改得回來。

    系統標籤停不掉（SQL 的 `NOT is_system OR $3`）：`is_system` 講的正是
    「誰有權動它」（sql/024 的註解）。但恢復永遠允許——若哪天有人用別的方式
    把系統標籤停掉了，這裡要有辦法救回來，而不是連救都救不了。
    """
    clean = _clean_slug(slug)
    async with pool.acquire() as conn:
        result = await conn.execute(_SET_TAG_ACTIVE, tenant_id, clean, active)
    return str(result or "").rsplit(" ", 1)[-1] not in ("", "0")
