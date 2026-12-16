"""表單引擎：問卷、投票、活動報名、預約客服拜訪共用的一套存取層。

為什麼是一個模組而不是四個：理由寫在 sql/027-forms.sql 的開頭——
四個需求的動詞是同一組（出題、收答、限額、貼標），差別只在 kind 與有沒有名額。

四個貫穿全檔的取捨：

1. 送進來的答案一律不信任。
   answers 是顧客可控的輸入（LIFF 表單、LINE postback、之後可能是公開網頁），
   所以 submit() 不是「把答案寫進去」，而是「拿題目定義去檢查這份答案」：
   題號必須是這份表單的題目、選項必須是這題給過的選項、評分必須在範圍內。
   為什麼嚴到要擋不存在的題號：那代表送件端跟表單版本不同步，或有人在偽造。
   兩種情況寫進去都會變成一筆「沒有題目可以對照」的答案，統計時只能丟掉，
   而丟掉的時候沒有人記得它為什麼在那裡。

2. 名額滿了進候補，不退件。
   規格 §10 明列候補名單，而且退件的人不會再回來填第二次。
   submit() 的回傳值一定說得出這次是正取還是候補（status／waitlisted），
   呼叫端不必自己再查一次——「不知道自己上了沒」是報名流程最糟的體驗。

3. 品牌牆是查出來的，不是檢查出來的（沿用 app/member_tags.py 的寫法）。
   表單是從「這個會員自己的 tenant」JOIN 出來的，所以「拿 B 品牌的人去填
   A 品牌的表單」不是一條被擋下來的路徑，而是一條不存在的路徑——
   它會直接變成「找不到這份表單」。比起先查 tenant 再比對，這個寫法沒有
   「忘了比對」這種漏法。讀路徑也照樣帶一次，防的是日後某個新寫入點忘了牆。

4. 錯誤處理沿用 members.py／member_tags.py 的分法。
   參數與答案錯誤一律拋例外（都是 ValueError 的子類，呼叫端可以只接 ValueError），
   因為這些是「送件端寫錯了」，安靜通過會變成一筆沒人看得懂的資料。
   只有「完成後自動貼標」是旁路：回覆已經寫進去了，貼標失敗不該讓顧客
   看到提交失敗——但也不能安靜吞掉，所以它出現在回傳值的 tagged 欄位裡。
"""
from __future__ import annotations

import datetime as _dt
import json
import logging

from app import member_tags

logger = logging.getLogger(__name__)

# 四種範本。與 sql/027 的 CHECK 一字對應。
SURVEY = "survey"            # 問卷：多題、無名額
POLL = "poll"                # 投票：單題單選、統計是重點
SIGNUP = "signup"            # 活動報名：有名額、候補是重點
APPOINTMENT = "appointment"  # 預約客服拜訪：日期＋時段
KINDS = (SURVEY, POLL, SIGNUP, APPOINTMENT)

DRAFT, OPEN, CLOSED = "draft", "open", "closed"
STATUSES = (DRAFT, OPEN, CLOSED)

# 規格 §10 列的題型。
SINGLE, MULTI, RATING, TEXT, DATE, TIME = (
    "single", "multi", "rating", "text", "date", "time")
QUESTION_KINDS = (SINGLE, MULTI, RATING, TEXT, DATE, TIME)
CHOICE_KINDS = (SINGLE, MULTI)

SUBMITTED, WAITLISTED = "submitted", "waitlisted"

# 評分題沒指定範圍時的預設。1..5 是最常見的滿意度尺度，
# 而讓它有預設值的理由是：出題的人忘了設範圍時，該拿到一份能用的問卷，
# 不是一個「這題永遠驗不過」的地雷。
DEFAULT_RATING = {"min": 1, "max": 5}

# 文字題的長度上限。顧客可控的輸入沒有上限，等於允許有人一次塞一本書進資料庫，
# 而那本書之後每次載入這份表單的統計都要被讀出來一遍。
MAX_TEXT = 2000

# 一次最多列出多少筆回覆。與 segments.MAX_PAGE 同一個理由：
# 名單是要拿去打擾真人或匯出的，沒有上限等於允許一次把整個品牌撈進記憶體。
MAX_PAGE = 1000


class FormError(ValueError):
    """表單相關的錯誤總稱。繼承 ValueError，讓呼叫端可以只接 ValueError。"""


class FormNotOpen(FormError):
    """表單現在不收件。`reason` 說得出是哪一種——四種的處理方式完全不同：

    draft        還沒開放：後台要去按開放，顧客等一下就有。
    closed       已經被手動關閉：不會再開，該給顧客替代方案。
    not_yet_open 預約開放時間還沒到：可以告訴顧客幾點開始。
    expired      過了截止時間：這是最需要講清楚的一種，因為顧客通常剛看到分享連結。

    合成一句「表單無法提交」的話，客服接到問題時只能一個個去後台查。
    """

    def __init__(self, message: str, reason: str):
        super().__init__(message)
        self.reason = reason


class AnswerRejected(FormError):
    """答案沒通過驗證。`question_id` 指出是哪一題，讓前端能把游標移過去。"""

    def __init__(self, message: str, question_id: int | None = None):
        super().__init__(message)
        self.question_id = question_id


def _clean_slug(slug: str | None) -> str:
    """統一 slug 的寫法（與 member_tags._clean_slug 同一個理由）。

    'Satisfaction' 與 'satisfaction' 若是兩份表單，QR code 印出去之後
    才會發現掃進來的那份是空的，而海報已經貼滿門市了。
    """
    cleaned = (slug or "").strip().lower()
    if not cleaned:
        raise FormError("表單 slug 不能是空的。")
    return cleaned


# ------------------------------------------------------------------- SQL
# 冪等：重複建立多半來自「初始化腳本又跑了一次」。
# 只補空值不覆蓋，理由同 member_tags._CREATE_TAG：後台把標題改成中文、
# 把 status 按成 open 之後，不該被第二次初始化推回英文預設值與 draft——
# 那會讓一份正在收件的表單安靜地停止收件。
_CREATE_FORM = """
    INSERT INTO forms (tenant_id, slug, title, kind, status,
                       opens_at, closes_at, capacity, completion_tag_slug)
    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
    ON CONFLICT (tenant_id, slug) DO UPDATE SET
        opens_at            = COALESCE(forms.opens_at, EXCLUDED.opens_at),
        closes_at           = COALESCE(forms.closes_at, EXCLUDED.closes_at),
        capacity            = COALESCE(forms.capacity, EXCLUDED.capacity),
        completion_tag_slug = COALESCE(forms.completion_tag_slug,
                                       EXCLUDED.completion_tag_slug)
    RETURNING id
"""

# 完成標籤是不是這個品牌自己的標籤。
# completion_tag_slug 沒有外鍵可以擋（理由見 sql/027：存 slug 而不是 tag_id，
# 表單範本才複製得到別的品牌），所以這一句是唯一擋得住跨品牌標籤的地方。
_TAG_IN_TENANT = """
    SELECT 1 FROM member_tags WHERE tenant_id = $1 AND slug = $2
"""

_FORM_TENANT = """
    SELECT tenant_id FROM forms WHERE id = $1
"""

_SET_COMPLETION_TAG = """
    UPDATE forms SET completion_tag_slug = $2 WHERE id = $1
"""

# 順序自動接在最後一題後面。用 MAX(position)+1 而不是 COUNT+1：
# 中間刪過題目的話 COUNT 會撞到既有的 position，而那條 UNIQUE 會擋下來，
# 於是「刪過題的表單再也加不了題」——一個只在特定歷史下才發作的 bug。
_ADD_QUESTION = """
    INSERT INTO form_questions (form_id, position, kind, prompt, options, required)
    VALUES ($1,
            COALESCE($2::int,
                     (SELECT MAX(position) + 1 FROM form_questions WHERE form_id = $1),
                     1),
            $3, $4, $5::jsonb, $6)
    RETURNING id
"""

# 品牌牆寫在 JOIN 條件裡：表單是從這個會員自己的 tenant 查出來的，
# 呼叫端沒有機會指定「用哪個品牌的表單」，所以也沒有機會指定錯。
#
# 順便取 NOW()：開放與截止要拿資料庫的時間比，不是應用程式的時間。
# 兩台機器差三十秒，在截止的那一分鐘就會出現「有人送得出去、有人送不出去」，
# 而那三十秒正是報名最擠的三十秒。
_LOAD_FORM_FOR_MEMBER = """
    SELECT f.id, f.tenant_id, f.slug, f.title, f.kind, f.status,
           f.opens_at, f.closes_at, f.capacity, f.completion_tag_slug,
           NOW() AS db_now
      FROM forms f
      JOIN members m ON m.id = $2 AND m.tenant_id = f.tenant_id
     WHERE f.id = $1
"""

_QUESTIONS_OF = """
    SELECT id, position, kind, prompt, options, required
      FROM form_questions WHERE form_id = $1 ORDER BY position
"""


def _decode_json(value, fallback):
    """asyncpg 沒註冊 JSONB codec 時回的是字串，有註冊時回的是 Python 物件。

    這裡兩種都吃，理由不是「保險起見」而是一個具體的漏洞：
    選項若以字串 '["A","B"]' 的形態進到驗證，`"A" in options` 會變成**子字串**比對，
    於是 "A"、"["、'","' 全都會通過選項檢查——一條防偽造的驗證會安靜地失效。
    這個模組不該對呼叫端的連線池設定有意見，所以在邊界上解一次。
    """
    if isinstance(value, (str, bytes)):
        try:
            return json.loads(value)
        except ValueError:
            return fallback
    return fallback if value is None else value


async def _load_questions(conn, form_id: int) -> list[dict]:
    """題目，選項已經從 JSONB 解回 Python 物件。所有讀題目的路徑都走這裡。"""
    out = []
    for row in await conn.fetch(_QUESTIONS_OF, form_id):
        question = dict(row)
        question["options"] = _decode_json(question["options"], [])
        out.append(question)
    return out

_EXISTING_RESPONSE = """
    SELECT id, status FROM form_responses WHERE form_id = $1 AND member_id = $2
"""

# 只有正取佔名額。候補多少人不影響還剩幾個位子——那正是候補的意思。
_TAKEN_SEATS = """
    SELECT count(*)::int FROM form_responses
     WHERE form_id = $1 AND status = 'submitted'
"""

# 額滿判定要在這一句之前鎖住表單那一列，理由見 submit()。
_LOCK_FORM = "SELECT capacity FROM forms WHERE id = $1 FOR UPDATE"

# 重複提交＝更新答案。status 用 EXCLUDED 的值，而那個值在 Python 那邊
# 已經算成「維持既有狀態」——正取的人改答案不該被別人擠成候補，
# 候補的人改答案也不該插隊變正取（遞補順序是先來先排，不是誰最後動過）。
_UPSERT_RESPONSE = """
    INSERT INTO form_responses (form_id, member_id, answers, status)
    VALUES ($1, $2, $3::jsonb, $4)
    ON CONFLICT (form_id, member_id) DO UPDATE SET
        answers      = EXCLUDED.answers,
        status       = EXCLUDED.status,
        submitted_at = NOW()
    RETURNING id
"""

# 讀路徑也硬含一次「回覆者與表單同品牌」。防的不是本模組的寫入
# （那條路徑已經封死），而是手動 INSERT 的資料修補與未來某個新寫入點忘了牆。
# 讀的時候多一個等值條件幾乎不花錢，統計數字洩到別家去一次就收不回來。
_RESPONSES_OF_FORM = """
    SELECT r.member_id, r.answers, r.status, r.submitted_at
      FROM form_responses r
      JOIN forms f   ON f.id = r.form_id
      JOIN members m ON m.id = r.member_id AND m.tenant_id = f.tenant_id
     WHERE r.form_id = $1
     ORDER BY r.submitted_at, r.id
     LIMIT {limit}
"""

_FORM_BY_ID = """
    SELECT id, tenant_id, slug, title, kind, status, capacity
      FROM forms WHERE id = $1
"""

_RESPONSES_OF_MEMBER = """
    SELECT f.id AS form_id, f.slug, f.title, f.kind, f.status AS form_status,
           r.status, r.answers, r.submitted_at
      FROM form_responses r
      JOIN members m ON m.id = r.member_id
      JOIN forms f   ON f.id = r.form_id AND f.tenant_id = m.tenant_id
     WHERE r.member_id = $1
     ORDER BY r.submitted_at DESC
     LIMIT {limit}
"""


# ------------------------------------------------------------------ 出題
async def create_form(pool, *, tenant_id: int, slug: str, title: str | None = None,
                      kind: str = SURVEY, status: str = DRAFT,
                      opens_at: _dt.datetime | None = None,
                      closes_at: _dt.datetime | None = None,
                      capacity: int | None = None,
                      completion_tag_slug: str | None = None) -> int:
    """建立表單；同品牌同 slug 重複建立是冪等的，回傳同一個 id。

    不吞例外：這是後台按下去的動作，建不起來要當場讓人知道，
    否則後台會顯示「已建立」而 QR code 指向一份不存在的表單。
    """
    if not tenant_id:
        # 沒有品牌的表單是一份誰都填得到的公用表單，那就是牆破了。
        raise FormError("表單一定要屬於某個品牌——沒有 tenant_id 的表單會跨品牌收件。")
    clean = _clean_slug(slug)
    if kind not in KINDS:
        raise FormError(f"表單類型只能是 {KINDS} 其中之一，收到的是 {kind!r}。")
    if status not in STATUSES:
        raise FormError(f"表單狀態只能是 {STATUSES} 其中之一，收到的是 {status!r}。")
    if capacity is not None and capacity <= 0:
        # capacity=0 的表單看起來像「限額零人」，實際上是「每個人都進候補」，
        # 沒有人會刻意要這個結果；多半是前端把空字串轉成 0 了。
        raise FormError(f"名額要是正整數，收到的是 {capacity}；不限名額請留空。")
    if opens_at and closes_at and closes_at <= opens_at:
        raise FormError("截止時間必須晚於開放時間，否則這份表單永遠不會開。")
    tag = _clean_slug(completion_tag_slug) if completion_tag_slug else None
    async with pool.acquire() as conn:
        if tag:
            await _require_own_tag(conn, tenant_id, tag)
        return await conn.fetchval(
            _CREATE_FORM, tenant_id, clean, (title or clean).strip(), kind, status,
            opens_at, closes_at, capacity, tag)


async def _require_own_tag(conn, tenant_id: int, tag: str) -> None:
    """完成標籤不屬於這個品牌就當場拒絕。

    為什麼一定要在設定的當下擋，而不是留給提交時的貼標去發現：
    貼標失敗是**每一份**回覆各失敗一次，而失敗留下的痕跡只有一行 warning；
    後台看到的是「這個活動的標籤一直是空的」——那跟「還沒有人填」
    在畫面上長得一模一樣。等到有人察覺不對，活動已經辦完了，
    而那批人是誰只能回頭撈 form_responses 手動補，補得回來也已經晚了。

    擋在這裡而不是擋在後台的 handler：直接送上來的 POST 繞得過畫面，
    繞不過這一句。而 tenant_id 是呼叫端給的沒關係——呼叫端要先證明
    自己有這個品牌的權限（見 admin_forms.create_form 的 _allowed），
    這裡問的是另一個問題：這個標籤在不在那個品牌底下。
    """
    if await conn.fetchval(_TAG_IN_TENANT, tenant_id, tag) is None:
        raise FormError(
            f"這個品牌底下沒有標籤「{tag}」。填完自動貼的標籤只能用這份表單"
            "自己品牌的標籤——選到別家品牌的，每一份填完都會貼標失敗，"
            "而你在後台看到的會是「這個活動的標籤一直是空的」，"
            "跟還沒有人填分不出來。")


async def set_completion_tag(pool, *, form_id: int,
                             completion_tag_slug: str | None) -> str | None:
    """改掉或清掉一份表單的「填完自動貼的標籤」。回傳實際存進去的 slug。

    為什麼標籤可以事後改，而題目不行：標籤只影響**下一個**填完的人，
    已經收到的回覆一個欄位都不會動。題目不同——改一題會讓既有的答案
    對到一道沒有人被問過的問題（見 app/admin_forms.py 檔頭）。
    兩件事的代價不同，所以界線也不該畫在同一個地方；把標籤一起鎖住的結果是
    「選錯一個下拉」要整份表單連題目重建，而重建出來的是另一份統計。

    品牌一律從資料庫那一列自己查回來，不收呼叫端傳進來的 tenant_id：
    信任呼叫端宣告的品牌，等於讓他自己宣告他有權限（同 admin_forms._form_tenant）。
    """
    if not form_id:
        raise FormError("要改完成標籤一定要指定 form_id。")
    tag = _clean_slug(completion_tag_slug) if completion_tag_slug else None
    async with pool.acquire() as conn:
        tenant_id = await conn.fetchval(_FORM_TENANT, form_id)
        if tenant_id is None:
            raise FormError(f"找不到表單 {form_id}。")
        if tag:
            await _require_own_tag(conn, tenant_id, tag)
        await conn.execute(_SET_COMPLETION_TAG, form_id, tag)
    return tag


def _normalise_options(kind: str, options) -> str:
    """把題目的選項設定整理成要存進 JSONB 的字串，順便把出錯的題目擋在建立階段。

    為什麼要在出題時就擋：一題選項是空陣列的單選題，要等到第一位顧客
    打開表單、看到一題沒有任何選項可以按、然後關掉，才會被發現。
    """
    if kind in CHOICE_KINDS:
        items = list(options or [])
        cleaned = [str(o).strip() for o in items if str(o).strip()]
        if len(cleaned) < 2:
            # 只有一個選項的單選題不是題目，是公告。
            raise FormError(f"{kind} 題至少要有兩個選項，收到的是 {options!r}。")
        if len(set(cleaned)) != len(cleaned):
            # 兩個一模一樣的選項在統計裡會合併成一格，而使用者以為自己選的是另一格。
            raise FormError(f"選項不能重複：{cleaned}。")
        return json.dumps(cleaned, ensure_ascii=False)
    if kind == RATING:
        span = dict(options or DEFAULT_RATING)
        try:
            low, high = int(span.get("min", 1)), int(span.get("max", 5))
        except (TypeError, ValueError):
            raise FormError(f"評分範圍要是整數，收到的是 {options!r}。") from None
        if low >= high:
            raise FormError(f"評分範圍的 min 要小於 max，收到的是 {low}..{high}。")
        return json.dumps({"min": low, "max": high})
    if options:
        # 給了選項卻不會被用到，代表出題的人以為這題是選擇題。
        # 安靜忽略的話，他會一直等著那些選項出現在畫面上。
        raise FormError(f"{kind} 題不吃選項，但收到了 {options!r}；題型是不是選錯了？")
    return "[]"


async def add_question(pool, *, form_id: int, kind: str, prompt: str,
                       options=None, required: bool = False,
                       position: int | None = None) -> int:
    """加一題。position 留空就接在最後一題後面。

    不吞例外，理由同 create_form：出題是後台動作，失敗要看得見。
    """
    if not form_id:
        raise FormError("加題一定要指定 form_id。")
    if kind not in QUESTION_KINDS:
        raise FormError(f"題型只能是 {QUESTION_KINDS} 其中之一，收到的是 {kind!r}。")
    text = (prompt or "").strip()
    if not text:
        # 沒有題目文字的題目，顧客看到的是一片空白加一組選項。
        raise FormError("題目不能是空的。")
    payload = _normalise_options(kind, options)
    async with pool.acquire() as conn:
        # 先確認表單存在：直接 INSERT 的話外鍵會擋下來，但錯誤訊息是
        # 「violates foreign key constraint」，後台使用者看了不知道是 form_id 打錯。
        if await conn.fetchval("SELECT 1 FROM forms WHERE id = $1", form_id) is None:
            raise FormError(f"找不到表單 {form_id}。")
        return await conn.fetchval(
            _ADD_QUESTION, form_id, position, kind, text, payload, required)


# ------------------------------------------------------------- 收件與驗證
def _opening_problem(form, now) -> tuple[str, str] | None:
    """表單現在收不收件；收不了的話回 (reason, 給人看的說法)。"""
    if form["status"] == DRAFT:
        return DRAFT, "這份表單還沒開放填寫。"
    if form["status"] == CLOSED:
        return CLOSED, "這份表單已經結束收件。"
    if form["opens_at"] and now < form["opens_at"]:
        return "not_yet_open", f"這份表單要到 {form['opens_at']} 才開放。"
    if form["closes_at"] and now >= form["closes_at"]:
        return "expired", f"這份表單已於 {form['closes_at']} 截止。"
    return None


def _rating_span(question) -> tuple[int, int]:
    span = question["options"] if isinstance(question["options"], dict) else DEFAULT_RATING
    return int(span.get("min", 1)), int(span.get("max", 5))


def _check_one(question, value):
    """驗一題的答案，回傳要存起來的正規化值。

    每一種題型都要問同一件事：**這個值有沒有可能不是我們給的那些值之一。**
    選擇題的答案是我們自己列出來的字串，所以任何不在清單裡的字串都是
    偽造或版本不同步；評分題的合法值是一段整數區間；日期時間是格式。
    只有文字題我們無法限制內容，所以改為限制長度。
    """
    qid, kind = question["id"], question["kind"]

    if kind == SINGLE:
        if isinstance(value, (list, tuple, set)):
            # 單選送多個值進來，多半是前端把複選元件接錯了。
            # 取第一個值當作「他大概是想選這個」是在幫忙猜，而猜錯沒人會發現。
            raise AnswerRejected(f"第 {question['position']} 題是單選，只能給一個答案。", qid)
        text = str(value).strip()
        if text not in question["options"]:
            raise AnswerRejected(
                f"第 {question['position']} 題沒有 {text!r} 這個選項。", qid)
        return text

    if kind == MULTI:
        if not isinstance(value, (list, tuple)):
            raise AnswerRejected(f"第 {question['position']} 題是複選，答案要給一個陣列。", qid)
        picked = [str(v).strip() for v in value]
        for one in picked:
            if one not in question["options"]:
                raise AnswerRejected(
                    f"第 {question['position']} 題沒有 {one!r} 這個選項。", qid)
        if len(set(picked)) != len(picked):
            # 同一個選項送兩次會讓這一票在統計裡算兩次。
            raise AnswerRejected(f"第 {question['position']} 題有重複的選項。", qid)
        return picked

    if kind == RATING:
        low, high = _rating_span(question)
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            raise AnswerRejected(f"第 {question['position']} 題的評分要是數字。", qid)
        try:
            score = int(str(value).strip())
        except ValueError:
            raise AnswerRejected(f"第 {question['position']} 題的評分要是整數。", qid) from None
        if not low <= score <= high:
            # 超出範圍的評分會把平均值拉成一個沒有人給過的數字，
            # 而那個平均值會被拿去做決策。
            raise AnswerRejected(
                f"第 {question['position']} 題的評分要在 {low} 到 {high} 之間，"
                f"收到的是 {score}。", qid)
        return score

    if kind == TEXT:
        text = str(value).strip()
        if len(text) > MAX_TEXT:
            raise AnswerRejected(
                f"第 {question['position']} 題最多 {MAX_TEXT} 字，收到 {len(text)} 字。", qid)
        return text

    if kind == DATE:
        try:
            return _dt.date.fromisoformat(str(value).strip()).isoformat()
        except ValueError:
            raise AnswerRejected(
                f"第 {question['position']} 題要填日期（YYYY-MM-DD），"
                f"收到的是 {value!r}。", qid) from None

    # TIME：容許 HH:MM 與 HH:MM:SS，統一存成 HH:MM:SS 讓排序與比對只有一種形狀。
    try:
        return _dt.time.fromisoformat(str(value).strip()).isoformat()
    except ValueError:
        raise AnswerRejected(
            f"第 {question['position']} 題要填時間（HH:MM），收到的是 {value!r}。",
            qid) from None


def _is_blank(value) -> bool:
    """必填題的「沒答」。空字串與空陣列都算沒答——送一個空字串上來
    跟沒送是同一件事，而只擋 None 的話，前端的空輸入框會安靜地通過必填。"""
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple, set, dict)):
        return len(value) == 0
    return False


def validate_answers(questions: list[dict], answers: dict) -> dict:
    """拿題目定義檢查一份答案，回傳正規化後、可以存進 JSONB 的 dict。

    這個函式刻意獨立且不碰資料庫：它是整個模組唯一面對顧客輸入的地方，
    要能被單獨測、單獨讀完。key 統一成字串，因為 JSONB 的 key 只能是字串——
    寫進去是 "12" 讀出來也是 "12"，中間不該有一次隱形的型別轉換。
    """
    if not isinstance(answers, dict):
        raise AnswerRejected(f"答案要是「題號: 答案」的對照表，收到的是 {type(answers).__name__}。")
    by_id = {str(q["id"]): q for q in questions}
    incoming = {str(k): v for k, v in answers.items()}

    unknown = sorted(set(incoming) - set(by_id))
    if unknown:
        # 不存在的題號代表送件端跟表單版本不同步，或有人在偽造。
        # 收下來的話，統計時只能丟掉，而丟掉時沒有人記得它為什麼在那裡。
        raise AnswerRejected(f"這份表單沒有題號 {unknown}。")

    cleaned: dict = {}
    for qid, question in by_id.items():
        value = incoming.get(qid)
        if _is_blank(value):
            if question["required"]:
                raise AnswerRejected(
                    f"第 {question['position']} 題「{question['prompt']}」是必填的。",
                    question["id"])
            # 非必填沒答就不存這個 key。存一個 null 進去的話，統計要分辨
            # 「沒答」與「答了 null」，而那兩件事其實是同一件。
            continue
        cleaned[qid] = _check_one(question, value)
    return cleaned


async def submit(pool, *, form_id: int, member_id: int, answers: dict,
                 tag_source: str | None = None) -> dict:
    """收一份回覆。回傳 {response_id, status, waitlisted, updated, tagged}。

    這是整個模組的重點，因為它同時是三件事：

    1. **信任邊界**：answers 由顧客控制，所以先拿題目定義檢查過才落地。
    2. **名額仲裁**：正取滿了就進候補，而不是退件（理由見 sql/027 的 status 欄）。
    3. **冪等入口**：同一人同一份表單只有一筆，重複提交是改答案不是再投一票。

    為什麼名額判定要包在交易裡並鎖住表單那一列：
        「數還剩幾個位子」與「寫進去」之間如果沒有鎖，兩個人同時按下送出時
        會各自數到「還剩 1 個」，然後兩個都變正取——限額 50 人的活動就會
        來 51 個人，而這種超賣只在報名最擠的那一刻發生，事後重現不了。
        鎖的粒度是「這一份表單」，所以它只讓同一份表單的提交排隊，
        不影響其他表單。只有設了名額的表單才鎖：投票沒有名額問題，
        讓幾千張票為了一個不存在的限制排隊不划算。

    為什麼貼標放在交易外面：
        貼標是另一個模組的寫入，把它放進同一個交易，等於讓「標籤打錯字」
        回滾掉顧客已經填好的整份問卷。回覆是顧客給的，標籤是我們自己的方便，
        不能拿前者去賠後者。
    """
    if not form_id or not member_id:
        raise FormError("提交一定要同時指定 form_id 與 member_id。")

    async with pool.acquire() as conn:
        async with conn.transaction():
            form = await conn.fetchrow(_LOAD_FORM_FOR_MEMBER, form_id, member_id)
            if form is None:
                # 三種情況共用這個訊息：表單不存在、會員不存在、兩者不同品牌。
                # 對呼叫端而言是同一件事——這個人填不到這份表單。
                raise FormError(
                    f"找不到表單 {form_id}（會員 {member_id}）；"
                    "若表單屬於另一個品牌，提交本來就不該成立。")

            problem = _opening_problem(form, form["db_now"])
            if problem:
                reason, message = problem
                raise FormNotOpen(message, reason)

            questions = await _load_questions(conn, form_id)
            if not questions:
                # 一份沒有題目的表單收到的回覆是空的，而且永遠說不清當時問了什麼。
                raise FormError(f"表單 {form_id} 還沒有任何題目，不該開放收件。")
            cleaned = validate_answers(questions, answers)

            existing = await conn.fetchrow(_EXISTING_RESPONSE, form_id, member_id)
            if existing is not None:
                # 已經有一筆就沿用它的狀態：正取的人改答案不該被擠成候補，
                # 候補的人改答案也不該插隊變正取。遞補是另一個動作（尚未實作），
                # 順序必須是先來先排，不是誰最後動過。
                status = existing["status"]
            elif form["capacity"] is None:
                status = SUBMITTED
            else:
                await conn.execute(_LOCK_FORM, form_id)   # 見上面的超賣說明
                taken = await conn.fetchval(_TAKEN_SEATS, form_id)
                status = SUBMITTED if taken < form["capacity"] else WAITLISTED

            response_id = await conn.fetchval(
                _UPSERT_RESPONSE, form_id, member_id,
                json.dumps(cleaned, ensure_ascii=False), status)

    tagged = None
    if form["completion_tag_slug"] and status == SUBMITTED:
        # 為什麼候補不貼標：標籤最常見的用途就是「發訊息給這群人」。
        # 把候補者混進「已報名」標籤，代價是活動當天多來一群沒有座位的人。
        # 候補者要不要貼標，等他真的遞補上去再說。
        tagged = await _tag_completion(
            pool, member_id, form["completion_tag_slug"],
            tag_source or f"form:{form['slug']}")

    # 記進會員事件流。這不是重複記錄——form_responses 回答「這份表單誰填了」，
    # 事件流回答「這個人身上發生過什麼」，而後者是一人一頁的時間軸、
    # 貼標規則與旅程條件讀的地方。延後匯入是為了避開循環相依
    # （member_activity 刻意不 import forms，所以由這一端連過去）。
    from . import member_activity
    await member_activity.record_form_submit(
        pool, tenant_id=form["tenant_id"], member_id=member_id,
        form_slug=form["slug"], kind=form["kind"], status=status)

    return {
        "response_id": response_id,
        "status": status,
        # 冗餘但值得：呼叫端最常問的就是這一句，而寫成 status == "waitlisted"
        # 的地方每多一處，就多一個把字串拼錯而永遠回 False 的機會。
        "waitlisted": status == WAITLISTED,
        "updated": existing is not None,
        "tagged": tagged,
    }


async def _tag_completion(pool, member_id: int, tag_slug: str, source: str):
    """完成後自動貼標。失敗回 False，不炸——回覆已經寫進去了。

    但也不安靜：警告進日誌，結果進 submit() 的回傳值。
    表單設定裡把標籤 slug 打錯是很常見的事（那一欄沒有外鍵，理由見 sql/027），
    如果貼標失敗完全不留痕跡，後台會以為活動標籤在長，而它是空的。
    """
    try:
        return await member_tags.attach(
            pool, member_id=member_id, tag_slug=tag_slug, source=source)
    except ValueError:
        logger.warning("表單完成貼標失敗：品牌裡沒有標籤 %r（會員 %s）",
                       tag_slug, member_id)
        return False


# --------------------------------------------------------------- 讀與統計
def _empty_tally(question) -> dict:
    """先把定義過的選項都放進去、值是 0。

    為什麼不等有票再建 key：沒人選的選項會從報表裡整個消失，
    而「這個選項零票」跟「沒有這個選項」是兩件完全不同的事——
    前者是有用的結論，後者看起來像出題出漏了。
    """
    if question["kind"] in CHOICE_KINDS:
        return {str(o): 0 for o in question["options"]}
    if question["kind"] == RATING:
        low, high = _rating_span(question)
        return {str(n): 0 for n in range(low, high + 1)}
    return {}


async def results(pool, form_id: int, *, limit: int = MAX_PAGE) -> dict:
    """統計：每題各選項幾票、文字題列出回答、正取與候補各幾人。

    為什麼在 Python 裡數而不是寫成 SQL 聚合：
        六種題型在 JSONB 裡的形狀不同（純值、陣列、數字、字串），
        寫成 SQL 會是好幾段 jsonb_array_elements 的 UNION，
        而它的維護成本要付在「每加一種題型就要再改一次那段 SQL」上。
        量級也不支持：一份表單的回覆是幾千筆，不是幾千萬筆。
        真的長到 SQL 才划算的那天，這個函式的介面不必改。

    選項統計把正取與候補都算進去：候補者的意見仍然是意見。
    「還有幾個位子」問的是 submitted 那個數字，兩件事分開報。
    """
    if not form_id:
        raise FormError("看統計一定要指定 form_id。")
    if limit <= 0 or limit > MAX_PAGE:
        raise FormError(f"一次最多取 {MAX_PAGE} 筆回覆，收到 limit={limit}。")
    async with pool.acquire() as conn:
        form = await conn.fetchrow(_FORM_BY_ID, form_id)
        if form is None:
            raise FormError(f"找不到表單 {form_id}。")
        questions = await _load_questions(conn, form_id)
        rows = [dict(r) for r in await conn.fetch(
            _RESPONSES_OF_FORM.format(limit=int(limit)), form_id)]

    stats = {}
    for question in questions:
        stats[question["id"]] = {
            "id": question["id"],
            "position": question["position"],
            "kind": question["kind"],
            "prompt": question["prompt"],
            "required": question["required"],
            "answered": 0,
            "counts": _empty_tally(question),
            "answers": [],   # 文字／日期／時間題：逐筆列出，數不出東西來
        }

    ratings: dict[int, list[int]] = {q["id"]: [] for q in questions
                                     if q["kind"] == RATING}
    for row in rows:
        for qid_text, value in _decode_json(row["answers"], {}).items():
            bucket = stats.get(int(qid_text))
            if bucket is None:
                # 題目被刪掉之後，舊回覆裡還留著那一題的答案。
                # 不是錯誤，也沒有地方可以放，就跳過。
                continue
            bucket["answered"] += 1
            if bucket["kind"] == MULTI:
                for one in value:
                    bucket["counts"][str(one)] = bucket["counts"].get(str(one), 0) + 1
            elif bucket["kind"] in (SINGLE, RATING):
                bucket["counts"][str(value)] = bucket["counts"].get(str(value), 0) + 1
                if bucket["kind"] == RATING:
                    ratings[bucket["id"]].append(int(value))
            else:
                bucket["answers"].append(value)

    for qid, scores in ratings.items():
        # 沒人評分時給 None 而不是 0：0 分是一個真實的評價，
        # 「還沒有人評」不是。報表把兩者畫成同一根柱子就會有人據此下決定。
        stats[qid]["average"] = round(sum(scores) / len(scores), 2) if scores else None

    submitted = sum(1 for r in rows if r["status"] == SUBMITTED)
    return {
        "form": {"id": form["id"], "slug": form["slug"], "title": form["title"],
                 "kind": form["kind"], "status": form["status"],
                 "capacity": form["capacity"]},
        "responses": len(rows),
        "submitted": submitted,
        "waitlisted": len(rows) - submitted,
        # 沒設名額時是 None，不是一個很大的數字——「不限名額」與「還剩很多」
        # 在畫面上要長得不一樣。
        "seats_left": (None if form["capacity"] is None
                       else max(0, form["capacity"] - submitted)),
        "questions": [stats[q["id"]] for q in questions],
    }


async def responses_of(pool, member_id: int, *, limit: int = MAX_PAGE) -> list[dict]:
    """這個人填過哪些表單。最近的排前面——客服開顧客檢視時要看的是剛剛那一份。"""
    if not member_id:
        raise FormError("查回覆一定要指定 member_id。")
    if limit <= 0 or limit > MAX_PAGE:
        raise FormError(f"一次最多取 {MAX_PAGE} 筆，收到 limit={limit}。")
    async with pool.acquire() as conn:
        rows = await conn.fetch(_RESPONSES_OF_MEMBER.format(limit=int(limit)), member_id)
    out = []
    for row in rows:
        item = dict(row)
        item["answers"] = _decode_json(item["answers"], {})
        out.append(item)
    return out
