"""短網址與點擊追蹤的存取層。

這一層只做五件事：發一個短碼、把短碼換回目標網址、記下一次點擊、算成效，
以及**認出這次點擊是誰**。沒有活動邏輯、沒有發送、沒有分眾——
理由與 members 那一層相同：點擊是瞬間事件，今天沒攔到就永遠沒了；
而「怎麼用這些點擊」隨時可以補。

租戶邊界的決定（三個函式三種答案，刻意的）：

    create()       **要** tenant_id。連結屬於哪個品牌是建立當下的事實。
    resolve()      **不看** tenant_id。顧客點進來的網址上只有短碼，
                   沒有品牌資訊，所以解析只能靠短碼一把鑰匙。代價與可接受
                   的理由寫在 sql/025-short-links.sql 的 code 欄註解裡。
    record_click() 同 resolve()，走的是同一條顧客路徑。
    resolve_click()同 resolve()。識別碼綁的是連結自己的鹽，
                   而鹽只有那一條連結有，跨品牌盜用因此不必另外擋。
    personal_url() **不看** tenant_id，因為呼叫它的發送端已經在品牌牆裡面了
                   （能拿到 code 與 member_id 的人早就過了那道牆）。
    stats()        **可以**帶 tenant_id，而且後台一定要帶。
                   link_id 是流水號，猜得到；不帶品牌牆就等於讓 A 品牌
                   用 for 迴圈掃出 B 品牌每一檔活動的成效。

安全上最重要的一條在別的檔案裡但要在這裡講：轉址目標只有 create() 寫得進去。
resolve() 回傳的一定是當初存的那個 URL，執行期沒有任何參數能改變它。
少了這條約束，/r/{code} 就是一個 open redirect——釣魚網站最愛的東西，
因為連結長得像我們的網域，點下去卻到了別人家。

第二重要的一條是點擊歸戶為什麼要簽章（金鑰放哪、為什麼不放環境變數，
完整理由在 sql/032-click-attribution.sql）：「點過這檔活動的人」是分眾條件，
它決定下一則訊息發給誰。識別碼若改得動，外面的人就能把點擊算到別人頭上，
於是那個人開始收到自己從沒表達過興趣的行銷訊息——那不是統計失準，是騷擾。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import re
import secrets
from datetime import datetime
from typing import NamedTuple

from .config import settings

logger = logging.getLogger(__name__)


class ShortLinkError(ValueError):
    """連結本身不合法——當場退件。

    不合法的連結印在 DM、海報、Flex Message 上之後就收不回來了，
    所以寧可在建立的那一刻吵，也不要安靜地存進去。
    """


# 短碼字元集：拿掉 0/O/1/l/I。
#
# 為什麼在意：短網址不是只有點擊一種用法，它會被印在海報與包裝上讓人「照著打」。
# 0 與 O、1 與 l 與 I 在多數字體下幾乎一樣，打錯一個字元不是回到首頁，
# 而是落到**別人的**短碼上（全域命名空間），顧客會被轉到毫不相干的地方。
_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"

# 長度 7、字元集 57 → 約 1.95×10^12 種組合（≈ 2^40.8）。
# 這個長度同時要滿足兩件事：短到能印在紙上，大到不能被列舉。
# 若只求不碰撞，5 碼就夠了；多這兩碼買的是「猜不到別人的短碼」。
CODE_LENGTH = 7

# 碰撞重試次數。空間這麼大時碰撞機率趨近於零，這裡真正防的是
# 「亂數源壞了」之類的異常——那種情況要吵，不要無窮迴圈。
_MAX_CODE_ATTEMPTS = 5

# 目標網址長度上限。沒有上限時，一個超長 URL 會被原封不動塞進
# HTTP Location 標頭，有些代理與瀏覽器會直接把整個回應丟掉。
_MAX_TARGET_URL = 2000

# UA 與 referer 的截斷長度。留著是為了分辨爬蟲預覽與真人點擊，
# 不是為了做指紋——所以只留前面足以辨識的一段。
_MAX_USER_AGENT = 300
_MAX_REFERER = 500


def _clip(value: str | None, limit: int) -> str | None:
    """截斷成可存的長度；空字串一律當成沒有，不要在欄位裡留一堆 ''。"""
    text = (value or "").strip()
    return text[:limit] or None


def _new_code() -> str:
    # 用 secrets 而不是 random：random 的序列可以從幾個樣本反推，
    # 而短碼可以被猜到就等於別人能列舉出我們每一檔活動的連結與成效。
    return "".join(secrets.choice(_ALPHABET) for _ in range(CODE_LENGTH))


def _clean_target(url: str) -> str:
    """檢查並正規化目標網址；不合格就當場拋。"""
    cleaned = (url or "").strip()
    if not cleaned:
        raise ShortLinkError("短網址一定要有目標網址。")
    if not cleaned.lower().startswith("https://"):
        # http 不是「差一點」，是「不會動」：LINE 訊息裡的 http 連結會被
        # 擋掉或降級，顧客那端只看到點了沒反應，而我們這端不會收到任何錯誤。
        # 那種故障沒有人查得出來，所以在這裡就擋。
        raise ShortLinkError(f"目標網址必須是 https，收到的是：{cleaned[:60]}")
    if len(cleaned) > _MAX_TARGET_URL:
        raise ShortLinkError(f"目標網址超過 {_MAX_TARGET_URL} 字元。")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        # 這一條擋的是 HTTP 回應標頭注入：目標網址最後會進 Location 標頭，
        # URL 中間夾一個換行就能在回應裡多長出一整組標頭（甚至第二個回應）。
        # 框架通常會 quote 掉，但「通常」不是防線——這裡直接讓它進不了資料庫。
        raise ShortLinkError("目標網址不可含控制字元（換行會造成回應標頭注入）。")
    return cleaned


# ON CONFLICT DO NOTHING 而不是先 SELECT 再 INSERT：兩個後台同時建連結時，
# 「先查再寫」中間那一瞬間會讓兩邊都以為短碼可用。這裡讓資料庫的唯一鍵當裁判，
# 沒搶到的那一方拿到 NULL，換一個短碼再來。
_INSERT_LINK = """
    INSERT INTO short_links (tenant_id, code, target_url, campaign, created_by, expires_at)
    VALUES ($1, $2, $3, $4, $5, $6)
    ON CONFLICT (code) DO NOTHING
    RETURNING code
"""


async def create(pool, tenant_id: int, target_url: str, *,
                 campaign: str | None = None,
                 expires_at: datetime | None = None,
                 created_by: str | None = None) -> str:
    """建立一條短網址，回傳短碼。失敗一律拋 ShortLinkError。

    這裡刻意**不吞例外**（與同專案 members.ensure_member 的做法相反）：
    那一層掛在顧客訊息流程上，記不起來也不該讓顧客收不到回覆；
    這一層是後台按下「建立」的同步動作，失敗就要讓按的人立刻知道，
    否則他會拿著一個不存在的短碼去印文宣。
    """
    if not tenant_id:
        raise ShortLinkError("短網址一定要屬於某個品牌。")
    target = _clean_target(target_url)

    async with pool.acquire() as conn:
        for _ in range(_MAX_CODE_ATTEMPTS):
            code = await conn.fetchval(
                _INSERT_LINK, tenant_id, _new_code(), target,
                campaign, created_by, expires_at)
            if code:
                return code
    raise ShortLinkError(
        f"連續 {_MAX_CODE_ATTEMPTS} 次都撞到既有短碼，這不該發生——請檢查亂數來源。")


# 過期與停用在 SQL 裡就過濾掉，不是取回來再由呼叫端判斷。
# 理由：呼叫端會有很多個（轉址端點、後台預覽、之後的訊息組裝），
# 只要有一個忘記檢查，過期的連結就活過來了。讓它連查都查不到最省事。
_RESOLVE = """
    SELECT target_url
      FROM short_links
     WHERE code = $1
       AND is_active
       AND (expires_at IS NULL OR expires_at > NOW())
"""


async def resolve(pool, code: str) -> str | None:
    """短碼換目標網址。查不到、過期、停用都回 None（呼叫端一視同仁）。

    刻意不區分「不存在」與「已過期」：對顧客來說兩者都是同一句話
    「這個連結用不了」，而區分它們等於告訴掃描的人哪些短碼曾經存在。
    """
    if not code:
        return None
    async with pool.acquire() as conn:
        return await conn.fetchval(_RESOLVE, code)


# ============================================================ 點擊識別碼
#
# 形狀：/r/{短碼}~{會員 id}~{簽章}，例如 /r/AbC2xyz~4821~kQ7-mZ1t
#
# 為什麼識別碼走路徑而不是 query 參數（?m=…）：
# 轉址端點有一條硬規則是「絕不讀請求參數」，因為一旦它開始讀參數，
# 離「順手支援一個轉跳參數」就只差一步，而那一步就是 open redirect
# （app/channels/link_channel.py 規則 1，而且有測試盯著那個檔案的原始碼看）。
# 識別碼若走 query，那條線當場就得鬆掉。走路徑則一個參數都不必碰：
# 整段路徑本來就是那個端點唯一的、而且早就在讀的輸入。
#
# 附帶的好處：使用者手動把網址剪短、或聊天軟體切掉尾巴時，
# 剩下的 /r/AbC2xyz 仍然是一條有效的連結，只是認不出人——
# 壞掉的方向是「少知道一件事」，不是「顧客看不到頁面」。
_TOKEN_SEP = "~"
# 選 ~ 的理由：它是 RFC 3986 的 unreserved 字元（中間層不會改寫它），
# 不在短碼字元集裡（拆得開），也不在 base64url 字元集裡（不會咬到簽章）。
# 刻意不用 '.'：有些 CDN 看到「像是有副檔名」的路徑就當靜態檔快取，
# 那會讓點擊根本到不了我們這裡，而且是安靜地到不了。

# 簽章長度：6 bytes = 48 bits，剛好編成 8 個 base64url 字元（6 是 3 的倍數，
# 所以沒有 padding 要清）。
#
# 為什麼 48 bits 就夠，而不是把 SHA-256 整個 32 bytes 放上去：
# 偽造者沒有離線驗證的辦法——他猜對沒有，只有把網址點出去、
# 再從我們的後台才看得出來。也就是說每猜一次要花一趟網路來回，
# 48 bits 對這種線上猜測而言是天文數字。而多出來的每一個字元，
# 都要出現在顧客 LINE 訊息裡的那條網址上。
_SIG_BYTES = 6

# 會員 id 的位數上限。BIGINT 最多 19 位；擋在這裡是為了不讓人拿一長串數字
# 逼我們去做 int()。這一段只有長度檢查，沒有資料庫查詢。
_MAX_MEMBER_DIGITS = 19


def _sign(salt: str, code: str, member_id: int) -> str:
    """算出「這條連結、這個人」的識別碼簽章。

    訊息裡帶上 code 而不只是 member_id：鹽本來就一條連結一把，照理說
    已經把簽章綁死在這條連結上了。多帶一個 code 是為了萬一——
    有人複製一列連結（連鹽一起複製）、或哪天有人「順手」讓兩條連結共用鹽，
    帶了 code 的簽章在另一條連結上就是對不起來。多這幾個位元組，
    買的是「複製一列資料不會變成一個安全漏洞」。
    """
    digest = hmac.new(salt.encode("utf-8"),
                      f"{code}:{member_id}".encode("utf-8"),
                      hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest[:_SIG_BYTES]).decode("ascii")


def _split_token(segment: str) -> tuple[str, int | None, str | None]:
    """把路徑片段拆成（短碼, 宣稱的會員 id, 簽章）。

    **任何形狀怪異的識別碼都當成「沒有識別碼」，不當成錯誤。**
    這與 record_click 的契約同源：顧客正在等一個頁面，識別碼壞掉是我們的
    統計問題，不該變成他螢幕上的 404。所以這個函式不拋、也不回錯誤碼，
    拆不開就只回短碼。
    """
    parts = segment.split(_TOKEN_SEP)
    if len(parts) != 3:
        # 多一段或少一段都不猜。猜錯的代價是把點擊算到不相干的人頭上。
        return parts[0], None, None
    code, claimed, signature = parts
    if not (claimed.isascii() and claimed.isdigit()
            and 0 < len(claimed) <= _MAX_MEMBER_DIGITS):
        # isascii() 不能省：isdigit() 認得全形與各國數字，int() 也照吃，
        # 於是「１２３」與「123」會變成同一個人——那是一條免費的混淆管道。
        return code, None, None
    return code, int(claimed), signature or None


def _verify(salt: str | None, code: str,
            claimed: int | None, signature: str | None) -> int | None:
    """簽章對得上才回會員 id，其餘一律回 None（＝這次算匿名點擊）。"""
    if not (salt and claimed and signature):
        return None
    if not hmac.compare_digest(_sign(salt, code, claimed), signature):
        # compare_digest 而不是 ==：字串比較會在第一個不同的字元就回來，
        # 那個時間差可以被一個字元一個字元地量出來，於是簽章可以被「磨」出來。
        # 這裡的差別大概是幾微秒，量得到與量不到之間卻是整條防線。
        return None
    return claimed


class ClickTarget(NamedTuple):
    """一次點擊解析的結果。四個欄位分開回，因為呼叫端要拿它們做不同的事。

    code       記點擊要用的**純短碼**——識別碼絕不能跟著寫進點擊紀錄。
    target     轉址目的地。查不到、過期、停用時是 None。
    member_id  歸戶對象。認不出人（含簽章不符）時是 None。
    tenant_id  這條連結屬於哪個品牌。**會員事件那一句的品牌牆要用它。**

    tenant_id 為什麼要從這裡出來，而不是讓呼叫端自己去查會員屬於誰：
        那等於用「被宣稱的身分」去反推品牌，於是品牌牆的依據變成了
        待驗證的那個東西本身。連結的品牌是資料表上的事實、跟簽章無關，
        拿它當牆才擋得住「A 品牌的連結把點擊算到 B 品牌的人頭上」。
        不帶識別碼的老路徑仍然回 None——那條路 member_id 一定是 None，
        沒有人可以歸戶，也就沒有東西需要被擋。
    """

    code: str
    target: str | None
    member_id: int | None
    tenant_id: int | None = None


# 帶了識別碼才走這一句：目標網址與鹽在同一列，一次就查得完。
# 為什麼不拆成「先 resolve() 再查一次鹽」：這是顧客等待中的路徑，
# 每多一趟資料庫來回都是他螢幕上多出來的一段空白。
# 過期與停用的過濾條件與 _RESOLVE 完全相同，兩邊要一起改。
# tenant_id 跟著同一列回來，理由同上：品牌牆不值得再花一趟來回。
_RESOLVE_CLICK = """
    SELECT target_url, click_salt, tenant_id
      FROM short_links
     WHERE code = $1
       AND is_active
       AND (expires_at IS NULL OR expires_at > NOW())
"""


async def resolve_click(pool, segment: str) -> ClickTarget:
    """轉址端點的單一入口：一次查詢同時解出「要去哪」與「這是誰」。

    **驗不過時 target 照樣回，只有 member_id 變成 None。**
    這是這一刀最重要的一條契約，與 record_click 同源：
    歸戶失敗是我們少一個數字，轉址失敗是顧客看不到活動頁。
    哪一邊該吃虧，025 那一刀就已經決定了，這裡只是延續。

    簽章不符時刻意不擋、也不回任何訊息。擋下來沒有好處：目的地本來就是
    一個對外公開的行銷頁面，而回一個「識別碼不對」等於告訴猜的人
    「你猜錯了，再試」——那是替他縮小範圍。

    不帶識別碼的網址（這一刀之前印出去的那些，以及所有被剪短的）走的是
    原本那一句 resolve()，連鹽都不查出來。兩個理由：沒有人要驗章的時候，
    金鑰就不該離開資料庫；而且那條老路徑的行為因此一個位元都沒變——
    已經印在 DM 與海報上的連結收不回來，它們的行為不該被這一刀動到。
    兩條路都只花一次查詢。
    """
    code, claimed, signature = _split_token(segment or "")
    if not code:
        return ClickTarget("", None, None)
    if claimed is None:
        return ClickTarget(code, await resolve(pool, code), None)
    async with pool.acquire() as conn:
        row = await conn.fetchrow(_RESOLVE_CLICK, code)
    if not row:
        return ClickTarget(code, None, None)
    return ClickTarget(code, row["target_url"],
                       _verify(row["click_salt"], code, claimed, signature),
                       row["tenant_id"])


async def personal_url(pool, code: str, member_id: int | None, *,
                       base_url: str | None = None) -> str:
    """組出「這個人專屬」的短網址，發送端用它。

    認不出人時（member_id 是空的、短碼不存在、那一列沒有鹽）回的是不帶識別碼
    的一般短網址，**不是 None，也不拋**。理由與轉址那一端對稱：這一層失敗的
    後果是「這次點擊之後歸不到戶」，而回 None 會逼呼叫端在該發訊息的時候
    發不出訊息——那是把一個統計問題升級成一個顧客問題。

    唯一會拋的是「沒有對外網址可用」。那時組得出來的只有一段相對路徑，
    貼進 LINE 訊息就是一條必定點不開的連結，而顧客那端只看得到點了沒反應。
    這種錯要在按下發送之前吵（同 create() 的取捨），不能等顧客點了才發現。
    """
    base = (settings.public_base_url if base_url is None else base_url).rstrip("/")
    if not base:
        raise ShortLinkError(
            "沒有設定 PUBLIC_BASE_URL，組不出對外點得開的短網址。")
    clean = (code or "").strip()
    if not clean:
        raise ShortLinkError("要組短網址一定要有短碼。")

    plain = f"{base}/r/{clean}"
    if not member_id:
        return plain
    async with pool.acquire() as conn:
        salt = await conn.fetchval(
            "SELECT click_salt FROM short_links WHERE code = $1", clean)
    if not salt:
        # 短碼不存在、或某列的鹽被清掉了。發一條不帶識別碼的連結是對的，
        # 但這件事要有人知道：整批發送都認不出人，代表這一檔活動的
        # 「誰點過」會是空的，而分眾會在下一檔安靜地少掉一群人。
        logger.warning("短網址缺鹽或短碼不存在，改發不帶識別碼的網址 code=%s", clean)
        return plain
    return f"{plain}{_TOKEN_SEP}{member_id}{_TOKEN_SEP}{_sign(salt, clean, member_id)}"


# 用 INSERT ... SELECT 一句寫完，而不是先查 link_id 再寫入：
# 少一次來回，而且「連結不存在」時自然變成 0 列，不必額外分支。
#
# member_id 走一層子查詢而不是直接填 $2，防的是外鍵：會員被刪掉之後
# （例如個資刪除請求），他手上那條帶識別碼的連結還在世界上，而且還會被點。
# 直接填的話那次 INSERT 會撞上 member_id 的外鍵而整列失敗——
# 連「這條連結被點了一次」都留不下來。子查詢讓找不到的人變成 NULL，
# 也就是退回成一次匿名點擊：少知道是誰，但點擊數不會憑空消失。
# 這個風險是識別碼帶進來的：在這一刀之前 member_id 永遠是 NULL，外鍵從不會被碰到。
_INSERT_CLICK = """
    INSERT INTO short_link_clicks (link_id, member_id, user_agent, referer)
    SELECT l.id, (SELECT m.id FROM members m WHERE m.id = $2), $3, $4
      FROM short_links l WHERE l.code = $1
"""


async def record_click(pool, code: str, member_id: int | None = None,
                       user_agent: str | None = None,
                       referer: str | None = None) -> bool:
    """記一次點擊。回傳有沒有記成功。

    **這個函式契約上永遠不拋例外。**轉址端點在顧客等待的路徑上呼叫它，
    而統計失敗絕對不值得讓顧客看不到目的地——少一筆點擊數字是我們的損失，
    點了沒反應是顧客的損失。哪一邊該吃虧很清楚。

    失敗只留 log；地基是否健在由日檢負責喊，不靠這裡拋例外
    （同 app/members.py 的處置方式）。
    """
    if not code:
        return False
    try:
        async with pool.acquire() as conn:
            result = await conn.execute(
                _INSERT_CLICK, code, member_id,
                _clip(user_agent, _MAX_USER_AGENT), _clip(referer, _MAX_REFERER))
        # asyncpg 的 execute 回傳 'INSERT 0 1' 這種字串，最後一段是影響列數；
        # 0 代表短碼不存在。讀它比再查一次資料庫便宜。
        return str(result or "").rsplit(" ", 1)[-1] not in ("", "0")
    except Exception:
        logger.warning("短網址點擊記錄失敗 code=%s", code, exc_info=True)
        return False


# LEFT JOIN 從 short_links 出發而不是從 clicks：零點擊的連結也要回得出
# 「0 次」，而不是回 None 讓後台顯示空白——「還沒有人點」跟「查無此連結」
# 是完全不同的兩件事，後台要分得出來。
#
# $2 是品牌牆：帶了 tenant_id 而連結不屬於它時，這句回 0 列，
# 呼叫端拿到 None，與「查無此連結」同一個結果。這是故意的——
# 不告訴問的人「這個 id 存在但不是你的」。
_STATS = """
    SELECT count(c.id)::int                        AS clicks,
           count(DISTINCT c.member_id)::int        AS members,
           max(c.clicked_at)                       AS last_click_at
      FROM short_links l
      LEFT JOIN short_link_clicks c ON c.link_id = l.id
     WHERE l.id = $1 AND ($2::int IS NULL OR l.tenant_id = $2)
     GROUP BY l.id
"""


async def stats(pool, link_id: int, *, tenant_id: int | None = None) -> dict | None:
    """一條連結的成效：總點擊、不重複會員數、最近一次點擊。查無此連結回 None。

    後台呼叫時**一定要帶 tenant_id**。link_id 是流水號，猜得到；
    沒有品牌牆的話，任何一個品牌的後台都能用 for 迴圈掃出別家每一檔活動
    的成效數字。這裡把它做成具名選項而不是必填參數，只是為了讓
    「系統層要看全域總量」那種呼叫不必假造一個 tenant——
    但那種呼叫應該少到你數得出來。

    「不重複會員數」只算得出認得出身分的那些點擊（member_id 非空），
    認不出人的匿名點擊不會被算進去，也不該被算——把它們當成不同的人
    會讓這個數字比真實人數大得多，而後台會拿它去算轉換率。
    """
    async with pool.acquire() as conn:
        row = await conn.fetchrow(_STATS, link_id, tenant_id)
    return dict(row) if row else None


# ---------------------------------------------------------------- 發送端接線
#
# `personal_url()` 要有人呼叫才有意義，而呼叫端手上拿的不是「一個短碼」，
# 是一整份已經寫好的 LINE 訊息，連結藏在 text、altText 或按鈕的 uri 裡。
# 所以真正好用的介面是「把這份訊息換成他的版本」，而不是「給我一個網址」。
#
# 只換以本站對外網址開頭的 /r/ 連結：訊息裡常常也有官網、產品頁、
# 甚至別人的短網址，那些一律不動。誤改別人的網址會讓顧客點到壞連結，
# 比認不出是誰點的嚴重得多。
_LINK_CHARS = r"[23456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz]"


def _link_pattern(base: str) -> "re.Pattern[str]":
    # 後面那個 negative lookahead 是為了不去碰已經帶了識別碼的連結
    # （形狀是 /r/{短碼}~...）。重複個人化會產生兩段識別碼，驗證必定失敗，
    # 於是「明明接上了卻全部算成匿名」——那種壞法從外面看不出來。
    return re.compile(
        re.escape(base.rstrip("/")) + r"/r/(" + _LINK_CHARS + "{" + str(CODE_LENGTH) + r"})"
        r"(?![" + _TOKEN_SEP + r"\w-])")


async def personalise(pool, message, member_id: int | None, *,
                      base_url: str | None = None):
    """把一份訊息（或訊息清單）裡的自家短網址換成這個人的專屬版本。

    回傳新的物件，不改原本那份——同一份稿子要發給幾千個人，就地修改的話
    第二個人會拿到第一個人的識別碼，而那比沒有識別碼糟得多：點擊會被
    算到別人頭上，然後分眾照著錯的資料去挑下一批收件人。

    認不出人（member_id 空）時原樣回傳，一個字都不動。
    """
    if not member_id:
        return message
    base = (settings.public_base_url if base_url is None else base_url).rstrip("/")
    if not base:
        # 沒有對外網址就沒有自家連結可換。這不是錯誤——訊息裡也許根本沒有連結。
        return message

    pattern = _link_pattern(base)
    resolved: dict[str, str] = {}

    async def swap(text: str) -> str:
        codes = {m.group(1) for m in pattern.finditer(text)}
        if not codes:
            return text
        for code in codes:
            if code not in resolved:
                # 一份訊息裡同一條連結常常出現兩次（文字一次、按鈕一次），
                # 而每次查鹽都是一趟資料庫。快取的鍵是短碼，值是這個人的網址，
                # 所以快取只在這一個人的這一次呼叫裡有效——跨人重用會出大事。
                resolved[code] = await personal_url(pool, code, member_id, base_url=base)
        # 逐一比對換掉：一份訊息裡可能有兩條不同的短網址，
        # 若用「一個 code 一次 sub」的寫法，第二次會把第一條也蓋掉。
        return pattern.sub(lambda m: resolved.get(m.group(1), m.group(0)), text)

    async def walk(node):
        if isinstance(node, str):
            return await swap(node) if "/r/" in node else node
        if isinstance(node, list):
            return [await walk(item) for item in node]
        if isinstance(node, dict):
            return {key: await walk(value) for key, value in node.items()}
        return node

    return await walk(message)
