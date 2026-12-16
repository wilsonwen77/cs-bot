"""生日祝福：收集月日、找出今天生日的人、產生一份名單。**不送**。

這個模組沒有送出訊息的能力，而且是刻意的：它連 `push` 參數都沒有，
也沒有 import 任何一個送得出訊息的模組。主動推播在這個專案裡只有一條路——
`app/broadcast_sender.send_campaign`，帶著人指定的 allow_list、預設 dry-run。
理由見那個檔案的開頭（每月 200 則不可加購、被打擾到封鎖不可逆、
團隊 保留第一則真實推播的收件人由他指定）。

所以 `plan_greetings` 的 `apply=True` 不是「真的送」，而是**直接拒絕並告訴你
該走哪條路**。用一個會拒絕的參數而不是不提供這個參數，理由是：
呼叫端遲早會有人照著群發那一支的形狀寫 `apply=True`，那時他該撞到一句
講清楚下一步的話，而不是撞到 `TypeError: unexpected keyword argument`。

----------------------------------------------------- 只存月日，不存年

完整取捨寫在 `sql/036-member-birthday.sql` 的開頭（四個理由、三項代價）。
這裡只重述在讀程式時最容易踩到的那一段：

    **在 members 只存月日，並不會讓年份消失。**

如果收集用的表單是一題 `date` 題，完整生日（含年份）會原封不動留在
`form_responses.answers` 裡，那一整段隱私論證就白寫了。所以收集端要問
「月」與「日」兩題，年份從頭到尾不存在——見 `collect_from_form`。

------------------------------------------------- 生日怎麼收集：用表單

用既有的表單引擎（`app/forms`）做一份「完善資料」表單，理由與抽獎那一刀
選 forms 是同一組（見 `app/lottery.py` 開頭），另外多兩個：

  * **顧客自己填的生日比客服代填準。** 客服代填是聽寫，而月與日是最容易
    聽錯與寫反的兩個數字（3/5 與 5/3）。祝錯人不是大事，但顧客會記得。
  * **客服代填的路由住在 `app/admin.py`**，那是另一個人的檔案。
    所以這一刀把代填的**能力**做好（`set_birthday` 就是那個入口，
    帶 source 參數記得住是誰填的），把代填的**畫面**留給接得動 admin 的人。
    兩者都走同一個函式，所以之後補畫面時不會長出第二套驗證。
"""
from __future__ import annotations

import calendar
import datetime as _dt
import json
import logging
from dataclasses import dataclass, field

from . import members
from .taiwan_calendar import TAIPEI


def today(now: _dt.datetime | None = None) -> _dt.date:
    """生日的「今天」錨在台北，不看這台機器設在哪一區。

    裸 `date.today()` 問的是作業系統。這台 Windows 設在 +08:00，所以它現在
    答得對——但那是機器設定對，不是程式對。同一份程式跑在 UTC 的容器上，
    台北 16:00–23:59 那段會算成前一天：名單少一天份的人，而且名單非空、
    有人收到祝福，**失敗長得跟「那天生日的人比較少」一模一樣**。
    觸發條件是換執行環境，不是等時間過去。

    用固定位移不查時區表。2026-09-07 實測這台的 Git Bash：`TZ=Asia/Taipei`、
    `TZ=America/New_York`、隨便亂打的時區，三者輸出完全相同（都是 UTC），
    因為它沒有 tzdata——而輸出裡沒有任何欄位分得出「查到了」與「查失敗」。
    固定位移不問，所以不會被答錯。代價是它處理不了日光節約：台灣沒有，
    搬到有日光節約的地區必須改成具名查詢，並讓查不到時拋例外而不是回預設。

    `now` 可注入，是為了讓測試餵得進「台北已跨日、UTC 還沒跨日」那一刻。
    """
    return (now or _dt.datetime.now(_dt.timezone.utc)).astimezone(TAIPEI).date()


logger = logging.getLogger(__name__)

# 一次最多列出多少人。與 segments.MAX_PAGE、forms.MAX_PAGE 同一個理由：
# 名單是要拿去打擾真人或匯出的，沒有上限等於允許一次把整個品牌撈進記憶體。
MAX_PAGE = 1000

# 各月的最大日數。二月給 29——只存月日的世界裡 2/29 是一個合法的生日，
# 它只是有些年份不出現（見下面的 _match_pairs）。
# 與 sql/036 的 CHECK 是同一組數字，兩邊要一致；資料庫那一份才是保證，
# 這一份是為了讓錯誤在寫入之前就變成一句人話。
_DAYS_IN_MONTH = {1: 31, 2: 29, 3: 31, 4: 30, 5: 31, 6: 30,
                  7: 31, 8: 31, 9: 30, 10: 31, 11: 30, 12: 31}

LEAP_DAY = (2, 29)


class BirthdayError(ValueError):
    """生日資料或查詢的前置條件不成立。繼承 ValueError，
    讓呼叫端可以只接 ValueError（沿用 forms.FormError、lottery.LotteryError）。"""


@dataclass
class GreetingPlan:
    """一份生日祝福名單。

    欄位名刻意與 `broadcast_sender.SendReport`／`journeys.RunReport` 對齊
    （applied／planned），因為這份名單最後要交給群發那一支去送。
    兩套講法會讓接手的人先讀兩份文件，然後在其中一份上做出錯的假設。
    """

    tenant_id: int
    on: _dt.date
    applied: bool = False
    planned: int = 0
    recipients: list[dict] = field(default_factory=list)
    # 今年已經祝過、這次跳過的人數。顯示出來而不是安靜扣掉：
    # 「今天有 12 個人生日但只發 3 則」一定會被問，而答案要看得到。
    already_greeted: int = 0

    def as_dict(self) -> dict:
        return {"tenant_id": self.tenant_id, "on": self.on.isoformat(),
                "applied": self.applied, "planned": self.planned,
                "recipients": self.recipients}


def _check_month_day(month, day) -> tuple[int, int]:
    """檢查月日並轉成整數。錯的當場拋，不寫進資料庫。

    為什麼這裡要驗一次，資料庫也有 CHECK：
        資料庫那一條是保證（程式會被改、會被繞過），這一條是**訊息**。
        違反 CHECK 的錯誤長成 `violates check constraint
        "members_birthday_month_day_check"`，客服看了不知道自己把 3/5 打成 3/50。
    """
    try:
        m, d = int(month), int(day)
    except (TypeError, ValueError):
        raise BirthdayError(f"生日的月與日要是整數，收到的是 {month!r}／{day!r}。") from None
    if m not in _DAYS_IN_MONTH:
        raise BirthdayError(f"月份要在 1 到 12 之間，收到的是 {m}。")
    if not 1 <= d <= _DAYS_IN_MONTH[m]:
        # 具體講出那個月只有幾天，比「日期不合法」有用得多——
        # 打錯的人多半是把 6/31 當成有這一天。
        raise BirthdayError(f"{m} 月只有 {_DAYS_IN_MONTH[m]} 天，收到的日是 {d}。")
    return m, d


def _match_pairs(on: _dt.date) -> tuple[tuple[int, int], ...]:
    """這一天要祝賀哪些（月, 日）組合。平常就是它自己，只有一個特例。

    特例是 2/29：只存月日的直接後果是，2/29 出生的人在平年沒有生日。
    平年的 2/28 要同時把他們算進來，否則他們四年才被祝賀一次，
    而那看起來就像我們把他們忘了。

    為什麼併到 2/28 而不是 3/1：
        「無相當日者，以該月末日為準」是台灣民法算期間時就在用的慣例
        （民法 §121），戶政與多數系統也是這樣處理。而且 3/1 已經是三月了，
        當事人說的是「我二月生的」——被三月祝賀會覺得我們算錯。
    """
    if on.month == 2 and on.day == 28 and not calendar.isleap(on.year):
        return ((2, 28), LEAP_DAY)
    return ((on.month, on.day),)


# ------------------------------------------------------------------- SQL

# 兩欄同進同出：清除生日時兩欄一起變 NULL，否則會留下一個「只有月」的
# 半筆資料——它祝不了人，但在報表上看起來像已經收集到了。
#
# 品牌牆寫在 WHERE 裡，不靠呼叫端先做過 join（沿用 _ON_DAY 與 segments 的做法）。
# 這兩句原本只有 `WHERE id = $1`：當時的公開入口都會先用 form／member 的 join
# 把品牌限住，所以「暫時沒有洞」。問題是那個安全來自呼叫端的形狀，而形狀會變——
# 下一個 admin 頁或背景排程只要拿著一個從網址列來的 member_id 進來，
# 就能讀到、也能改掉別的品牌的生日，而兩邊都不會報錯。
# member_id 是全域流水號，猜得到；品牌牆要長在最靠近資料的那一句上。
_SET_BIRTHDAY = """
    UPDATE members
       SET birth_month = $2, birth_day = $3,
           birthday_source = $4, birthday_updated_at = NOW(),
           updated_at = NOW()
     WHERE id = $1 AND tenant_id = $5
"""

_GET_BIRTHDAY = """
    SELECT birth_month, birth_day, birthday_source, birthday_updated_at
      FROM members WHERE id = $1 AND tenant_id = $2
"""

# 「這一天生日的人」。
#
# 品牌牆寫成等值條件而不是靠呼叫端記得帶（沿用 app/segments 的做法）：
# 生日名單最後會被交給群發，跨品牌一次就收不回來。
#
# 預設排除封鎖過我們的人：他們收不到訊息，把他們列進「今天要祝賀 12 人」
# 只會讓那個數字每年都偏高，而偏高的數字沒有人查得出原因。
#
# 也限定通路：祝福是 LINE 訊息，把 web 訪客列進來只會產生一批送不出去的名單。
_ON_DAY = """
    SELECT m.id AS member_id, m.external_user_id, m.display_name,
           m.birth_month, m.birth_day, m.is_blocked
      FROM members m
     WHERE m.tenant_id = $1
       AND m.birth_month = $2 AND m.birth_day = $3
       AND ($4::text IS NULL OR m.channel = $4)
       AND (NOT $5::boolean OR NOT m.is_blocked)
     ORDER BY m.id
     LIMIT $6
"""

# 今年已經祝過的人。
#
# 為什麼不開一張 birthday_greetings 表：送出去的那一刻，群發那一支本來就會
# 寫一筆 members.PUSH 事件（見 broadcast_sender），來源欄帶著活動編號。
# 只要祝福用的來源標記固定，事件流本身就是去重紀錄——多開一張表的代價是
# 「有沒有祝過」變成兩個地方各說一次，而它們一定會分岔：
# 送出成功但去重表寫入失敗的那一次，明年這個人會被跳過；反過來則是被祝兩次。
#
# 比對的是**年份**不是「最近 N 天」：一個人一年只有一個生日，
# 用天數窗會在閏日與跨年的邊界上出錯，而那種錯一年只出現一次、最難查。
_GREETED_THIS_YEAR = """
    SELECT DISTINCT e.member_id
      FROM member_events e
     WHERE e.tenant_id = $1
       AND e.event_type = $2
       AND e.source LIKE $3
       AND date_part('year', e.occurred_at AT TIME ZONE 'Asia/Taipei') = $4
       AND e.member_id = ANY($5::bigint[])
"""

# 祝福的來源標記。固定字首讓去重查得到，後面帶年份是為了讓人一眼看出
# 這是哪一年的祝福——事件流是給人看的時間軸，不只是給程式查的索引。
GREETING_SOURCE_PREFIX = "birthday:"


def greeting_source(year: int) -> str:
    """送出時要帶的 source。去重與這一支必須用同一個字首，所以只有一個出處。"""
    return f"{GREETING_SOURCE_PREFIX}{year}"


# 收集用：這份表單的回覆。品牌牆同樣寫在 JOIN 裡（沿用 forms._RESPONSES_OF_FORM）。
_RESPONSES = """
    SELECT r.member_id, r.answers
      FROM form_responses r
      JOIN forms f   ON f.id = r.form_id
      JOIN members m ON m.id = r.member_id AND m.tenant_id = f.tenant_id
     WHERE r.form_id = $1
     ORDER BY r.submitted_at, r.id
     LIMIT $2
"""

_QUESTIONS_IN_FORM = """
    SELECT id FROM form_questions WHERE form_id = $1 AND id = ANY($2::bigint[])
"""

# 這份表單屬於哪個品牌。收集端的品牌不由呼叫端說了算，而是由表單決定——
# 表單本來就綁死一個品牌，讓呼叫端另外傳一個 tenant_id 進來，
# 只會多出一個「兩個都填了但對不起來」的錯誤狀態。
_FORM_TENANT = "SELECT tenant_id FROM forms WHERE id = $1"


# --------------------------------------------------------------- 寫入生日

async def set_birthday(pool, *, tenant_id: int, member_id: int,
                       month: int | None, day: int | None,
                       source: str = "") -> bool:
    """設定（或清除）一位會員的生日。回傳有沒有改到那一列。

    `tenant_id` 是必填而不是選填：選填的參數第一個接手的人就會漏掉，
    而漏掉之後這一支就變成「知道 member_id 就能改任何品牌的生日」。
    帶錯品牌時回 False（那一列不屬於你，所以「沒有改到」），
    與「查無此人」同一個結果——分得出來的話這裡就成了會員探測器。

    `month` 與 `day` 同時給 None＝清除。刻意讓清除走同一個函式而不是另開一支：
    顧客要求刪除生日與客服打錯要重填是同一個動作，分成兩支函式的話，
    其中一支遲早會忘了把 birthday_source 一起清掉。

    `source` 記「這個生日是誰填的」：'form:birthday'、'agent:wilson'……
    之後一定會有人問這句話，尤其在祝錯人之後。
    """
    if not tenant_id:
        raise BirthdayError("要指定是哪一個品牌——沒有品牌的寫入會改到別家的資料。")
    if not member_id:
        raise BirthdayError("要指定是哪一位會員。")
    if month is None and day is None:
        clean_month = clean_day = None
        clean_source = None
    elif month is None or day is None:
        # 只給一半的生日祝不了人，但存進去之後看起來像「已收集」。
        raise BirthdayError("月與日要一起給，或一起留空（清除生日）。")
    else:
        clean_month, clean_day = _check_month_day(month, day)
        clean_source = (source or "").strip()[:200] or None
    async with pool.acquire() as conn:
        done = await conn.execute(_SET_BIRTHDAY, member_id, clean_month, clean_day,
                                  clean_source, tenant_id)
    return done.endswith(" 1")


async def birthday_of(pool, member_id: int, *, tenant_id: int) -> dict | None:
    """這位會員的生日。沒填回 None——「沒填」是一個正常的答案，不是錯誤。

    別的品牌的會員也回 None，與「沒填」同一個結果：生日是個資，
    「這個編號的人有沒有生日」本身就已經是不該外流的一句話。
    """
    if not tenant_id:
        raise BirthdayError("要指定是哪一個品牌——生日是個資，不能跨品牌讀。")
    if not member_id:
        raise BirthdayError("要指定是哪一位會員。")
    async with pool.acquire() as conn:
        row = await conn.fetchrow(_GET_BIRTHDAY, member_id, tenant_id)
    if row is None or row["birth_month"] is None:
        return None
    return dict(row)


async def collect_from_form(pool, *, form_id: int, month_question_id: int,
                            day_question_id: int, source: str = "",
                            limit: int = MAX_PAGE) -> dict:
    """把一份「完善資料」表單裡的月與日同步到 members。回傳處理結果。

    **為什麼是月、日兩題，而不是一題 date 題**（這是本檔最重要的一段）：
        `date` 題會把完整生日（含年份）原封不動寫進 `form_responses.answers`。
        那樣的話，就算 members 只存月日，年份仍然在資料庫裡——
        sql/036 開頭那四個「不存年」的理由會全部失效，
        而且失效的地方在另一張表，沒有人會想到要去那裡找。
        資料最小化要在**收集的那一刻**做到，不是在轉存的時候。

        代價是出題的人要記得出兩題，而且題型是選擇題（月 1-12、日 1-31）
        而不是好看的日曆元件。這個代價由出題的人付一次，
        年份留在資料庫的代價則是每一個顧客付、而且付很久。

    回傳 `{"scanned", "filled", "rejected"}`。
    `rejected` 逐筆列出哪個 member_id 為什麼沒收進來——安靜跳過的話，
    「500 人填了表單，只有 480 人有生日」這件事永遠查不出原因。
    """
    if not form_id:
        raise BirthdayError("要指定是哪一份表單。")
    if not month_question_id or not day_question_id:
        raise BirthdayError("要同時指定「月」與「日」兩題的題號。")
    if month_question_id == day_question_id:
        raise BirthdayError("月與日不能是同一題——那會把同一個數字當成月又當成日。")
    if limit <= 0 or limit > MAX_PAGE:
        raise BirthdayError(f"一次最多處理 {MAX_PAGE} 筆回覆，收到 limit={limit}。")

    async with pool.acquire() as conn:
        # 品牌從表單身上取，取不到就停。這一句同時是 set_birthday 的品牌來源——
        # 沒有它就只能把 tenant_id 留空，而留空的品牌牆等於沒有品牌牆。
        tenant_id = await conn.fetchval(_FORM_TENANT, form_id)
        if tenant_id is None:
            raise BirthdayError(f"找不到表單 {form_id}——是不是填錯編號了？")
        # 先確認兩題都真的屬於這份表單。少了這一步，題號打錯時每一筆回覆
        # 都會「找不到答案」而被跳過，結果是一個完全正常的 0 筆——
        # 那正是最難查的一種失敗（fail-closed，沿用 forms.validate_answers
        # 拒絕不存在題號的理由）。
        found = {r["id"] for r in await conn.fetch(
            _QUESTIONS_IN_FORM, form_id, [month_question_id, day_question_id])}
        missing = [q for q in (month_question_id, day_question_id) if q not in found]
        if missing:
            raise BirthdayError(
                f"表單 {form_id} 裡沒有題號 {missing}——題號是不是填錯了？")
        rows = await conn.fetch(_RESPONSES, form_id, int(limit))

    filled = 0
    rejected: list[dict] = []
    for row in rows:
        answers = row["answers"]
        if isinstance(answers, (str, bytes)):
            # asyncpg 沒註冊 JSONB codec 時回的是字串，兩種都要吃
            # （理由同 forms._decode_json：不該對呼叫端的連線池設定有意見）。
            answers = json.loads(answers)
        answers = answers or {}
        raw_month = answers.get(str(month_question_id))
        raw_day = answers.get(str(day_question_id))
        if raw_month is None or raw_day is None:
            # 非必填的題目沒答時 forms 不會存那個 key（見 forms.validate_answers），
            # 所以「沒填生日」在這裡長成缺 key，不是壞資料。
            rejected.append({"member_id": row["member_id"], "reason": "沒有填月或日"})
            continue
        try:
            month, day = _check_month_day(raw_month, raw_day)
        except BirthdayError as exc:
            # 2/30 這種組合擋在這裡。表單的兩題各自都合法（2 是合法的月、
            # 30 是合法的日），只有合起來才不合法，所以驗證只能在這一層做。
            rejected.append({"member_id": row["member_id"], "reason": str(exc)})
            continue
        if await set_birthday(pool, tenant_id=tenant_id, member_id=row["member_id"],
                              month=month, day=day,
                              source=source or f"form:{form_id}"):
            filled += 1
    if rejected:
        logger.info("生日收集：表單 %s 有 %s 筆沒有收進來", form_id, len(rejected))
    return {"scanned": len(rows), "filled": filled, "rejected": rejected}


# ----------------------------------------------------------------- 查名單

async def birthdays_on(pool, *, tenant_id: int, on: _dt.date | None = None,
                       channel: str | None = "line", include_blocked: bool = False,
                       limit: int = MAX_PAGE) -> list[dict]:
    """這一天生日的人。閏日的處理見 `_match_pairs`。

    `on` 留空＝今天。時間用呼叫端給的日期而不是資料庫的 CURRENT_DATE：
    「今天」對排程器來說是它自己那一輪要處理的日期，而排程可能補跑昨天的。
    """
    if not tenant_id:
        # 沒有品牌的生日名單會跨品牌發出去，理由同 segments.Criteria.validate。
        raise BirthdayError("查生日名單一定要指定品牌——沒有品牌的名單會跨品牌發出去。")
    if limit <= 0 or limit > MAX_PAGE:
        raise BirthdayError(f"一次最多取 {MAX_PAGE} 人，收到 limit={limit}。")
    day = on or today()

    out: list[dict] = []
    seen: set[int] = set()
    async with pool.acquire() as conn:
        for month, mday in _match_pairs(day):
            rows = await conn.fetch(_ON_DAY, tenant_id, month, mday, channel,
                                    not include_blocked, int(limit))
            for row in rows:
                if row["member_id"] in seen:
                    continue
                seen.add(row["member_id"])
                out.append(dict(row))
    # 兩組（月,日）各自取到 limit 筆時，合起來會超過。截在這裡而不是讓它溢出，
    # 因為 limit 是「一次最多打擾這麼多人」的煞車，不是查詢細節。
    return out[:limit]


async def plan_greetings(pool, *, tenant_id: int, on: _dt.date | None = None,
                         channel: str | None = "line",
                         limit: int = MAX_PAGE, apply: bool = False) -> GreetingPlan:
    """產生一份「今天要祝誰生日快樂」的名單。**只產生名單，不送**。

    `apply=True` 會被拒絕，而且拒絕的訊息要說出正確的下一步。
    這不是把功能做一半：生日祝福是一則主動推播，而主動推播在這個專案裡
    只有一條路（`broadcast_sender.send_campaign`，帶人指定的 allow_list、
    預設 dry-run）。在這裡多開一條，等於那三道鎖多一個沒有鎖的後門，
    而後門會在某個「今天有 30 個人生日、趕快發一下」的早上被走。

    回傳的 `applied` 永遠是 False，這也是刻意的：呼叫端若照著群發那一支的
    形狀寫 `if report.applied:`，在這裡永遠不會誤以為訊息已經送出去了。
    """
    if apply:
        raise BirthdayError(
            "這個模組不送訊息。生日祝福要送出去，請把這份名單交給 "
            "app/broadcast_sender.send_campaign，並由人明確指定 allow_list——"
            "主動推播只有那一條路，理由見該檔開頭。")
    day = on or today()
    people = await birthdays_on(pool, tenant_id=tenant_id, on=day, channel=channel,
                                limit=limit)

    # 今年已經祝過的人要拿掉。少了這一步，排程每天叫一次就會每天產生同一份
    # 名單——而 2/29 出生的人在平年被併到 2/28，那一天跑兩次就是兩則。
    # 被祝兩次生日快樂比沒被祝更奇怪：它看起來像系統壞了。
    skipped = []
    if people:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                _GREETED_THIS_YEAR, tenant_id, members.PUSH,
                f"{GREETING_SOURCE_PREFIX}%", day.year,
                [p["member_id"] for p in people])
        already = {r["member_id"] for r in rows}
        if already:
            skipped = [p for p in people if p["member_id"] in already]
            people = [p for p in people if p["member_id"] not in already]

    return GreetingPlan(tenant_id=tenant_id, on=day, applied=False,
                        planned=len(people), recipients=people,
                        already_greeted=len(skipped))
