"""會員後台：一人一頁、標籤、多品牌總覽與表單管理。

存在理由：`app/members.py`（會員與事件流）、`app/member_tags.py`（標籤）、
`app/segments.py`（分眾）、`app/forms.py`（表單引擎）四個模組都已經在跑，
但後台沒有任何畫面——資料一直在累積，而沒有一個人看得到。
資料存了卻沒人看得到，跟沒存的差別只在硬碟用量。

為什麼獨立一個檔而不是加進 app/admin.py：
    admin.py 已經四千多行、而且是多人同時在改的熱檔。會員頁是一整組新頁面，
    塞進去只會讓那個檔更難改、也更容易兩個人改到同一段。
    這裡自己開一個 APIRouter（prefix 相同，掛載由 app/main.py 決定），
    版面與權限則直接沿用 admin.py 的既有元件——使用者不該看得出來
    這兩組頁面是分兩個檔寫的。

三個貫穿全檔的取捨：

1. 每個端點都先問「這個 tenant 是不是你的」，不是只問「你有沒有登入」。
   這一頁顯示的是個資（姓名、電話、對話事件）。沒有這一關，任何登入者
   都能翻別家品牌的顧客資料——2026-09-01 稽核在 tenants/save 抓過同型 IDOR。
   member_id 與 form_id 是流水號、猜得到，所以順序一定是
   **先查出這筆資料屬於哪個品牌，再檢查 actor 有沒有那個品牌的權限**。
   不屬於的一律回 _forbidden()，而且訊息與「不存在」完全一樣——
   回「這個 id 存在但不是你的」等於免費送給對方一台會員數量探測器。

2. 個資顯示到剛好夠工作為止，而且「看過」這件事要留得下來。
   外部識別碼（LINE userId）全站只出現遮罩版，理由見 _mask_external_id。
   電話與 Email 在清單頁**根本不查出來**（SQL 只回傳有沒有留），
   一人一頁只印遮罩值——完整值不在那一頁的 HTML 裡，要另外送一次
   POST /admin/members/{id}/contact 才拿得到，而那一次會寫進稽核紀錄。
   後台會被截圖、會被螢幕分享，預設攤開等於把顧客個資散佈出去；
   先前用 <details> 折疊的做法只是把值藏在畫面下，值本身早就送出去了
   （理由見 reveal_contact 的 docstring）。

3. 「下一步建議」是規則不是 AI，而且規則只有一份。
   行動建議整句來自 `app/member_activity.suggest_next_action`——後台不自己
   再寫一套 if/else，否則同一位顧客在兩個畫面會被建議做不同的事，
   而且兩套各自都「看起來對」，沒有人會發現它們早就對不上了。
   本檔只把那句話翻成畫面樣式，再補兩條「資料完整度」提醒（見 _next_steps）。
   刻意不接模型：這一格要能被人複述與反駁，而且它出現在每一位會員的
   頁面上，接模型等於每開一頁燒一次錢。
"""
from __future__ import annotations

import html
import logging
from datetime import datetime, timezone
from urllib.parse import quote

from fastapi import APIRouter, Cookie, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import forms as forms_model, member_activity, members as members_model, member_tags, segments
from .admin import (_allowed, _authed, _forbidden, _login_page, _mask_identifier,
                    _page, _page_number, _private_page, _tw_time, actor_from_token,
                    is_emergency_admin)
# 稽核直接用 admin_auth 那一支，不自己開第二張表：後台已經有一份
# 「誰在什麼時候做了什麼」的紀錄（admin_audit_logs，見 /admin/accounts 頁），
# 查個資的紀錄跟改資料的紀錄分兩個地方存，事後追查就得先記得要翻兩本帳。
from .admin_auth import audit

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin")

# 一頁列幾位會員。50 是「一個畫面捲兩三下看得完」與「不要每十筆就翻頁」之間的折衷；
# 沒有上限的清單在有十萬會員的品牌上會直接把後台拖垮。
PAGE_SIZE = 50

# 一人一頁的事件時間軸最多列幾筆。時間軸是拿來回答「他最近發生什麼事」，
# 不是稽核紀錄——真的要查全部歷史是另一個（尚未實作的）匯出功能。
EVENT_LIMIT = 50

# 事件型別的中文說法。key 用 members 的常數而不是自己打一次字串——
# 打錯字的話畫面會安靜地顯示英文代碼，而沒有人看得出那是筆誤還是新型別。
# 查不到就原樣顯示型別代碼：新事件型別會一直長出來（見 sql/022 的註解），
# 顯示英文代碼至少看得出是哪一種，也看得出這裡該補一行。
EVENT_LABELS = {
    members_model.FOLLOW: "加入好友",
    members_model.UNFOLLOW: "封鎖／取消好友",
    members_model.MESSAGE: "傳了訊息",
    members_model.PUSH: "我們發了訊息給他",
    members_model.MENU_CLICK: "點了選單",
    members_model.FORM_SUBMIT: "填了表單",
    members_model.LINK_CLICK: "點了連結",
}

FORM_KIND_LABELS = {
    forms_model.SURVEY: "問卷",
    forms_model.POLL: "投票",
    forms_model.SIGNUP: "活動報名",
    forms_model.APPOINTMENT: "預約",
}

# 稽核紀錄裡「看了哪一種」那一格的動作代碼。與 admin_audit_logs.action 的
# 其他值（中介層寫的 GET／POST）長得不一樣是刻意的：翻紀錄的人要能一眼把
# 「有人看了顧客的個資」跟「有人改了設定」分開，而不是逐列去讀路徑。
VIEW_CONTACT = "VIEW_CONTACT"

# 完整聯絡方式的三種欄位。key 是表單送上來的 kind，也是稽核動作的後綴。
# 每一種各自綁一句**寫死的** SQL，而不是把欄位名拼進查詢字串：
# 這樣外面不管送什麼 kind 進來，都只可能命中這三句其中一句或什麼都不命中，
# 不需要再多信任一層「我前面有驗證過」的檢查。
# 三句都帶 tenant_id = $2，是第二道牆：就算哪天上面的權限判斷被改壞，
# 這一句也撈不出別的品牌的號碼。
# 每一句只多帶 display_name（揭露頁要說得出這是誰的號碼，避免開錯分頁就撥出去），
# 不順手把 external_user_id 一起撈：那一頁不需要它，而沒查出來的欄位漏不掉。
CONTACT_KINDS = {
    "phone": ("電話", "contact_phone",
              "SELECT contact_phone AS value, display_name"
              "  FROM members WHERE id = $1 AND tenant_id = $2"),
    "email": ("Email", "contact_email",
              "SELECT contact_email AS value, display_name"
              "  FROM members WHERE id = $1 AND tenant_id = $2"),
    "landline": ("市話", "contact_landline",
                 "SELECT contact_landline AS value, display_name"
                 "  FROM members WHERE id = $1 AND tenant_id = $2"),
}

# 稽核紀錄裡「誰把同意條款版本記下來」那一格的動作代碼。
# 它回答的是**誰記的**，不是誰同意的——members 只有「哪一版、什麼時候」兩欄，
# 記錄者是誰只有這張表答得出來。兩件事分開存不是疏漏：客服代記與顧客本人同意
# 是不同強度的證據，混進同一列之後就再也拆不開了。
RECORD_CONSENT = "RECORD_CONSENT"

# 版本代號的長度上限，從稽核那一欄反推：admin_audit_logs.action 只留 80 個字
# （admin_auth.audit 的 action[:80]），動作代碼與冒號先佔掉一部分。
# 版本被默默截掉的話，稽核紀錄會說「有人記了某一版」卻說不出是哪一版，
# 而那正好是這一列唯一要回答的問題。
CONSENT_VERSION_MAX = 80 - len(RECORD_CONSENT) - 1

# 後台的人填的是台北時間。少了這個偏移、直接當 UTC 存的話，每一筆同意時間都會
# 早八小時——而那個錯在畫面上長得像「他昨天就同意了」，不像壞掉。
# 寫成字串接在時間後面再解析，而不是做一個時區常數：本檔有一條既有護欄
# （tests/test_admin_members.py 的 NextStepTests）禁止出現 datetime 的時間差型別，
# 它擋的是「把喚回門檻的天數複製一份到後台」。我要的只是一個時區偏移，
# 但為了一個偏移去拆鬆那條線並不划算。
TAIPEI_OFFSET = "+08:00"

FORM_STATUS_LABELS = {
    forms_model.DRAFT: ("草稿", "pill"),
    forms_model.OPEN: ("收件中", "pill ok"),
    forms_model.CLOSED: ("已結束", "pill"),
}


# ------------------------------------------------------------------ 顯示層
def _mask_external_id(value: str | None) -> str:
    """顧客識別碼只顯示前後各 4 碼。

    為什麼不整串印出來：LINE userId 是顧客在這個 Provider 底下的唯一識別碼，
    後台頁面會被截圖貼進群組、會在螢幕分享時被錄下來。前後各 4 碼足夠讓
    客服比對「是不是同一個人」，而少了中間那段就沒辦法拿去別的系統對撞。
    直接沿用 admin._mask_identifier，不自己寫第二套遮罩規則——
    兩套規則會漂移，而漂移的那一天不會有人發現。
    """
    text = (value or "").strip()
    if not text:
        return "—"
    return _mask_identifier(text)


def _mask_contact(value: str | None) -> str:
    """電話與 Email 的遮罩版：看得出「有留、是哪一種」，看不出完整值。

    為什麼電話留末三碼而不是沿用前四後四：手機號碼只有十碼，
    前四後四會露出八碼——那已經是「猜兩位數就打得通」的程度。
    末三碼夠客服跟顧客口頭核對（「您的電話是不是尾號 678」），
    要真的撥出去時再點開 <details> 看完整值，那是一次刻意的動作。
    """
    text = (value or "").strip()
    if not text:
        return ""
    if "@" in text:
        local, _, domain = text.partition("@")
        return f"{local[:1] or '•'}{'•' * max(3, len(local) - 1)}@{domain}"
    digits = [ch for ch in text if ch.isdigit()]
    if len(digits) <= 3:
        return "•" * len(text)
    return "•" * (len(digits) - 3) + "".join(digits[-3:])


def _member_label(row) -> str:
    """畫面上這個人叫什麼。查不到名字就顯示遮罩過的識別碼。

    為什麼不顯示「匿名顧客」：三十個匿名顧客排在一起，客服分不出誰是誰，
    也沒辦法回頭找。遮罩過的識別碼難看，但它是唯一的。
    """
    name = (row.get("display_name") or "").strip()
    if name:
        return html.escape(name)
    return html.escape(_mask_external_id(row.get("external_user_id")))


def _confirm(message: str) -> str:
    """產生一個 onsubmit 確認。

    先做 JS 字串轉義再做 HTML 轉義，順序不能反：反過來的話
    HTML 解碼還原出來的單引號會提前結束 JS 字串，變成一個注入點。
    """
    safe = message.replace("\\", "\\\\").replace("'", "\\'")
    return f"onsubmit=\"return confirm('{html.escape(safe, quote=True)}')\""


def _bar_percent(count: int, total: int) -> int:
    """長條圖的寬度百分比。

    純 CSS 寬度百分比，不引任何圖表函式庫：後台是內部工具，
    為了幾根長條載入一整包 JS（以及它日後的版本相容問題）不划算。
    total 是 0 時回 0 而不是除以零——一份還沒有人填的表單要畫得出來。
    """
    if total <= 0 or count <= 0:
        return 0
    return max(1, round(count * 100 / total))


def _bar(count: int, total: int) -> str:
    pct = _bar_percent(count, total)
    return (f"<div style='background:var(--panel-3);border-radius:var(--r-pill);"
            f"height:10px;overflow:hidden;min-width:80px'>"
            f"<div style='width:{pct}%;height:100%;background:var(--brand)'></div></div>")


def _time_or_dash(value) -> str:
    return _tw_time(value) if value else "—"


# ---------------------------------------------------------- 下一步建議（規則）
def _next_steps(member: dict, *, tags, now: datetime | None = None) -> list[tuple[str, str]]:
    """會員頁的「下一步建議」。回傳 [(pill 樣式, 建議文字)]。

    ⚠️ 這是**規則**不是 AI，而且規則只有一份：行動建議整句來自
    `app/member_activity.suggest_next_action`（封鎖→合規→喚回→歡迎→留資→觀察）。

    為什麼不在後台自己再寫一套 if/else：那會讓同一位顧客在兩個地方被建議
    做不同的事，而且沒有人會發現——兩套規則各自都「看起來對」。
    這裡只做兩件後台特有的事：
      1. 把那一句話翻成畫面上的樣式（封鎖是警示色、一切正常是綠色）。
      2. 補上「資料完整度」提醒。它跟行動建議是不同層次的東西：
         suggest_next_action 回答「現在該對他做什麼」，這兩條回答
         「他的檔案缺什麼，導致以後做不了事」，所以是加在後面而不是取代。

    純函式、不碰資料庫，所以測得動。
    """
    action = member_activity.suggest_next_action(dict(member, tags=tags), now=now)
    style = ("pill warn" if action == member_activity.NEXT_STOP_PUSHING else
             "pill ok" if action == member_activity.NEXT_KEEP_WATCHING else "pill")
    steps: list[tuple[str, str]] = [(style, action)]

    if not tags:
        # 沒有標籤的人不會出現在任何一份用標籤做的名單裡。
        steps.append(("pill", "還沒有任何標籤。分眾是靠標籤撈人的，沒貼標等於撈不到他。"))

    if not member.get("consent_version"):
        # 這一句在 2026-09-07 之前是一句空話：它叫客服去記一件事，而系統沒有任何
        # 地方記得下來（`app/members.record_consent` 零呼叫端）。他照著提示去找、
        # 找不到，然後學會不要相信這一格說的話——那比少一個功能貴得多。
        # 現在同一頁下面就有「同意條款版本」那張卡，所以這裡指得出去；指的是
        # 同一頁、同一道權限，不會變成一個看的人打不開的出口。
        steps.append(("pill",
                      "沒有記錄同意條款的版本。行銷類推播前先確認他同意過，"
                      "而且要記下同意的是哪一版——這一頁下面的「同意條款版本」記得下來。"))
    return steps


# ------------------------------------------------ 會員卡：內外部標記與階段
# 兩個都不自己算：內外部讀 members.kind（M-10 內部人員標記寫進去的那個欄位），
# 階段把 suggest_next_action 已經算出的判定映射成一個名稱——與 _next_steps
# 同一個決策來源，避免「頁面另算一套階段」跟行動建議對不起來。
_STAGE_BY_NEXT = {
    member_activity.NEXT_STOP_PUSHING: "封鎖中",
    member_activity.NEXT_HUMAN_HANDOFF: "待真人接手",
    member_activity.NEXT_WIN_BACK: "沉睡待喚回",
    member_activity.NEXT_WELCOME: "新加入待歡迎",
    member_activity.NEXT_ASK_CONTACT: "待留資",
    member_activity.NEXT_KEEP_WATCHING: "活躍觀察",
}


def _member_stage(member: dict, *, tags, now: datetime | None = None) -> str:
    """會員現在在哪個階段。**與下一步建議同一個決策來源**（suggest_next_action），
    只是把那句話換成一個階段名稱；不在這裡另寫一套 if/else，理由同 _next_steps。
    純函式、吃得下 now，所以測得動、不吃牆上時鐘。"""
    action = member_activity.suggest_next_action(dict(member, tags=tags), now=now)
    return _STAGE_BY_NEXT.get(action, "—")


def _kind_badge(member: dict) -> str:
    """內外部標記：staff＝內部人員（M-10 標的那個 kind），org_partner＝合作夥伴，
    其餘＝一般顧客。健檢與群發都靠 kind 分內外部，卡上看不到的話客服會把自己人當顧客追。"""
    kind = (member.get("kind") or "").strip()
    if kind == members_model.STAFF_KIND:
        return "<span class='pill warn'>內部人員</span>"
    if kind == "org_partner":
        return "<span class='pill'>合作夥伴</span>"
    return "<span class='pill ok'>一般顧客</span>"


# ------------------------------------------------ 同意條款版本（合規證據）
def _parse_consent_time(raw: str | None, *, now: datetime | None = None):
    """表單那格「顧客同意的時間」轉成帶時區的時間。回 (時間或 None, 錯誤或 None)。

    留空是常態不是例外：客服當場問、顧客當場答，那就是現在。留空時回
    (None, None)，讓 `members.record_consent` 自己蓋時戳，而不是在這裡先算一個
    「現在」——兩個現在只會差幾毫秒，多算一次沒有換到任何東西。

    為什麼要收這一格，而不是一律用現在：sql/022 那一行寫著「同意版本要在同意的
    當下記，事後補等於重新取得同意」。客服手上常常是一張前天簽的紙，硬記成今天
    的話，這一列講的就不是那件事發生的時間。收下來的代價是它填得出假的，所以
    「按下按鈕的是誰、什麼時候按的」另外由稽核紀錄蓋章（見 record_member_consent）
    ——兩個時間分開存，事後對得起來。

    未來時間一律拒絕：那不是紀錄，那是提醒自己之後要去問。

    純函式、不碰資料庫，所以測得動。
    """
    text = (raw or "").strip()
    if not text:
        return None, None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None, "同意時間看不懂。格式像 2026-09-07 14:30，或者留空代表現在。"
    if parsed.tzinfo is None:
        # <input type="datetime-local"> 送上來的沒有時區，補成台北時間再往下走。
        parsed = datetime.fromisoformat(text + TAIPEI_OFFSET)
    if parsed > (now or datetime.now(timezone.utc)):
        return None, "同意時間不能是未來。這一格記的是他同意的時間，不是之後要問他。"
    return parsed, None


def _consent_error(member_id: int, message: str) -> RedirectResponse:
    """記不成的時候回會員頁，並且說得出為什麼。

    抽成一支是因為這一段在四個地方各要寫一次，而寫成「操作失敗」的那一次，
    使用者只會原封不動再按一遍。
    """
    return RedirectResponse(f"/admin/members/{member_id}?error={quote(message)}",
                            status_code=303)


def _consent_card(member_id: int, member: dict) -> str:
    """「同意條款版本」那張卡：現在記著什麼，加一張補記的表單。

    ⚠️ 這張卡從頭到尾在講同一件事：**這是客服代記的，不是顧客本人按的同意。**
    文案不能省，也不能只寫在某個說明段落裡——這一列日後會被拿去回答顧客那句
    「你憑什麼發行銷訊息給我」。有人想拿它當「顧客本人同意過」的證據時，唯一
    擋得住的是畫面上當時就寫著它不是。

    「誰記的」不在 members 上（那張表只有版本與時間兩欄），它在稽核紀錄裡，
    所以這裡直接把路指出去，而不是留一個沒有人找得到的答案。

    ⚠️ **「帳號與稽核」那四個字刻意不做成連結，不是漏掉的。**
    `accounts_page`（app/admin.py:4026）開頭就是 `if actor.role != "admin": return _forbidden()`，
    而這一頁走的 `_guard` 只檢查有沒有登入、**不看角色**。做成連結的話，客服點進去會拿到
    403 那串裸 JSON——**一個看的人打不開的出口，比沒有出口更糟**：沒有出口的人會去問，
    點了一片空白的人會以為系統壞了。2026-09-07 已經有兩次同型事故。

    同一個檔的 :1034 與 :1124 目前還是連結（本輪範圍外，另案處理）。
    **哪天要「順手統一」的話，方向是把那兩個拆掉，不是把這裡補成連結。**
    """
    version = (member.get("consent_version") or "").strip()
    if version:
        current = (f"<b>{html.escape(version)}</b><span class='muted'>　"
                   f"記於 {_time_or_dash(member.get('consent_at'))}</span>")
        button = "改記成另一版"
        # 蓋掉舊版本是破壞性的：members 只留得下一個版本，舊的那一版之後只剩
        # 稽核紀錄查得到。所以問一次再蓋，形狀與撕標籤那顆按鈕一樣。
        confirm = _confirm("這會蓋掉現在記著的「" + version + "」。"
                           "舊的那一版之後只查得到稽核紀錄，會員檔案上找不回來。"
                           "確定要改嗎？")
    else:
        current = "<span class='muted'>還沒有人記過。行銷類推播之前要先有這一格。</span>"
        button = "記下來"
        confirm = ""
    return f"""<div class="card"><h2>同意條款版本</h2>
<p class="muted"><b>這一格是客服代記的，不是顧客本人在畫面上按的同意。</b>
它記的是「你確認過他同意了哪一版」，證據力到此為止——不要拿它去回答
「顧客本人同意過嗎」，那要回去翻他自己留下的紀錄。
按下去之後，「是誰記的、什麼時候記的」會寫進「帳號與稽核」那一頁，那裡才答得出這一格是誰按的。</p>
<p>目前記著：{current}</p>
<form method="post" action="/admin/members/{member_id}/consent" class="actions" {confirm}>
<input name="version" required maxlength="{CONSENT_VERSION_MAX}"
 placeholder="他同意的是哪一版，例如 2026-09 會員條款 v3">
<input type="datetime-local" name="agreed_at">
<button type="submit">{button}</button></form>
<p class="muted">中間那一格填<b>他同意的時間</b>（台北時間），留空就當作現在。
前天簽的紙就填前天——記成今天的話，這一列講的不是那件事發生的時間。</p></div>"""


# 誰可以把會員標成／取消內部人員。只有主管級：這個標記改的是零流量健檢的「誰算顧客」，
# 比較像群發、貼標規則那一類影響全品牌的動作，而不是聯絡、同意、標籤那種客服日常動作
# （那幾支只擋品牌、不看角色，所以 agent 也能 POST）。
# 預設 admin＋supervisor：這個系統沒有叫「品牌管理員」的角色，最接近的是管得到自己品牌的
# supervisor。要不要只限 admin 是 團隊 的決定（intent ut-staff-flag-20260919 R1）。
STAFF_TOGGLE_ROLES = ("admin", "supervisor")


def _can_toggle_staff(actor) -> bool:
    """角色對、而且不是緊急權杖。緊急權杖的稽核 user_id 是 NULL，追不到人；
    中介層已用 EMERGENCY_ADMIN_DENIED 前綴擋它，這裡再擋一次，前綴哪天被改窄也不會漏。"""
    return actor.role in STAFF_TOGGLE_ROLES and not is_emergency_admin(actor)


def _staff_card(member_id: int, member: dict, actor) -> str:
    """「內部人員」那張卡。只對 LINE 會員、只給能切換的人看。

    畫面上藏起來不是權限（權限在 toggle_member_staff 與 members.set_staff），
    只是不讓看的人面對一顆按了會被拒絕的按鈕。
    網頁會員不顯示：零流量健檢只對 LINE 看 kind，網頁那一側標了也沒有效果。
    """
    if member.get("channel") != "line" or not _can_toggle_staff(actor):
        return ""
    is_staff = member.get("kind") == members_model.STAFF_KIND
    if is_staff:
        state = "<span class='pill'>是</span>"
        value, button = "0", "取消內部人員標記"
        confirm = _confirm("取消後，這個 LINE 帳號的訊息會重新算進零流量健檢的顧客流量。確定要取消嗎？")
    else:
        state = "<span class='muted'>否</span>"
        value, button = "1", "標成內部人員"
        confirm = _confirm("標成內部人員後，這個 LINE 帳號的訊息不再算進零流量健檢的顧客流量。"
                           "這會套用到此 LINE 帳號的所有會員列。確定要標記嗎？")
    return f"""<div class="card"><h2>內部人員</h2>
<p class="muted">同事或自己測試用的 LINE 帳號標成內部人員之後，零流量健檢就不會把他的訊息當成顧客流量。
<b>這會套用到此 LINE 帳號的所有會員列</b>（同一個人在不同官方帳號下可能有好幾張卡）。
群發、旅程、生日與會員數<b>不受影響</b>：他照樣會收到訊息、照樣算進會員數。
每次標記或取消都會寫進稽核紀錄（誰、什麼時候、改前改後）。</p>
<p>目前：{state}</p>
<form method="post" action='/admin/members/{member_id}/staff' class="actions" {confirm}>
<input type="hidden" name="on" value="{value}">
<button type="submit">{button}</button></form></div>"""


# ------------------------------------------------------------------ 權限
def _guard(csbot_admin: str | None):
    """回 (actor, 錯誤回應)。兩者必有一個是 None。

    抽成一個函式的理由：這段「沒登入給登入頁、登入了但沒有 actor 給 403」
    要在七個端點裡各寫一次，而寫錯一次就是一個 IDOR。
    """
    if not _authed(csbot_admin):
        return None, _login_page()
    actor = actor_from_token(csbot_admin)
    if actor is None:
        return None, _forbidden()
    return actor, None


def _allowed_tenants(request: Request, actor) -> list:
    return [t for t in request.app.state.tenants.all() if _allowed(actor, t.id)]


async def _member_tenant(request: Request, member_id: int) -> int | None:
    """這位會員屬於哪個品牌。

    這一句就是防 IDOR 的關鍵：member_id 是流水號，網址上改個數字就是別人。
    所以**先查出他的品牌**，再拿去比對 actor 的權限——反過來（先信任網址上的
    tenant 參數）等於讓攻擊者自己宣告他有權限。
    """
    async with request.app.state.pool.acquire() as conn:
        return await conn.fetchval("SELECT tenant_id FROM members WHERE id = $1", member_id)


async def _form_tenant(request: Request, form_id: int) -> int | None:
    """這份表單屬於哪個品牌。理由同 _member_tenant：form_id 也是流水號。"""
    async with request.app.state.pool.acquire() as conn:
        return await conn.fetchval("SELECT tenant_id FROM forms WHERE id = $1", form_id)


# ------------------------------------------------------------- 會員清單
# 刻意不 SELECT contact_phone／contact_email：清單頁不需要值，只需要「有沒有」。
# 個資不查出來，就不會有人在清單的某個角落不小心把它印出來——
# 少一個欄位比多一段小心處理可靠。
_MEMBER_LIST = """
    SELECT m.id, m.tenant_id, m.channel, m.channel_account_id, m.external_user_id,
           m.display_name, m.join_source, m.joined_at, m.last_seen_at, m.is_blocked,
           (m.contact_phone IS NOT NULL OR m.contact_email IS NOT NULL) AS has_contact
      FROM members m
     WHERE m.tenant_id = ANY($1::int[]) {only_active}
     ORDER BY m.last_seen_at DESC, m.id DESC
     LIMIT {limit} OFFSET {offset}
"""

_MEMBER_COUNT = """
    SELECT count(*)::int FROM members m
     WHERE m.tenant_id = ANY($1::int[]) {only_active}
"""

# 一次把這一頁所有人的標籤查回來，而不是每一列查一次：
# 50 列各一次來回是 50 次來回，而且它會隨著 PAGE_SIZE 一起長。
# 品牌牆照 member_tags 的寫法帶在 JOIN 上（t.tenant_id = m.tenant_id）。
_TAGS_FOR_MEMBERS = """
    SELECT l.member_id, t.slug, t.name
      FROM member_tag_links l
      JOIN members m     ON m.id = l.member_id
      JOIN member_tags t ON t.id = l.tag_id AND t.tenant_id = m.tenant_id
     WHERE l.member_id = ANY($1::bigint[])
     ORDER BY t.category, t.slug
"""


@router.get("/members", response_class=HTMLResponse)
async def members_page(request: Request, tenant: int = Query(default=0),
                       only_active: str = Query(default=""),
                       page: str = Query(default="1"),
                       csbot_admin: str | None = Cookie(default=None)):
    """會員清單：這個品牌有哪些人、他們現在是什麼狀態。"""
    actor, denied = _guard(csbot_admin)
    if denied is not None:
        return denied
    tenants = _allowed_tenants(request, actor)
    names = {t.id: t.name for t in tenants}
    if tenant:
        # 網址上指定的品牌不在你的權限內就直接擋——這裡若只是「忽略無效參數、
        # 顯示全部」，看起來沒事，但它讓人以為篩選有生效而其實沒有。
        if tenant not in names:
            return _forbidden()
        tenant_ids = [tenant]
    else:
        tenant_ids = list(names)
    if not tenant_ids:
        return _page("會員", "<div class='card'><div class='empty'><b>你還沒有被指派任何品牌</b>"
                             "<span>請管理員在「帳號與稽核」指派品牌後再回來——那一頁只有管理員開得了，所以這裡不放連結。</span>"
                             "</div></div>")

    active_only = only_active == "1"
    clause = "AND NOT m.is_blocked" if active_only else ""
    async with request.app.state.pool.acquire() as conn:
        total = await conn.fetchval(_MEMBER_COUNT.format(only_active=clause), tenant_ids)
        total_pages = max(1, -(-total // PAGE_SIZE))
        current = _page_number(page, total_pages)
        rows = [dict(r) for r in await conn.fetch(
            _MEMBER_LIST.format(only_active=clause, limit=PAGE_SIZE,
                                offset=(current - 1) * PAGE_SIZE), tenant_ids)]
        tag_rows = await conn.fetch(_TAGS_FOR_MEMBERS, [r["id"] for r in rows]) if rows else []

    tags_by_member: dict[int, list[str]] = {}
    for row in tag_rows:
        tags_by_member.setdefault(row["member_id"], []).append(
            f"<span class='pill'>{html.escape(row['name'] or row['slug'])}</span>")

    def render(r: dict) -> str:
        blocked = ("<span class='pill warn'>已封鎖</span>" if r["is_blocked"]
                   else "<span class='pill ok'>可送達</span>")
        contact = ("<span class='pill ok'>有</span>" if r["has_contact"]
                   else "<span class='muted'>無</span>")
        source = html.escape(r["join_source"] or "") or "<span class='muted'>未記錄</span>"
        member_tag_pills = " ".join(tags_by_member.get(r["id"], [])) or \
            "<span class='muted'>未貼標</span>"
        # 同一個品牌可能有多個官方帳號（sql/026），所以通路要連帳號座標一起顯示，
        # 否則兩列「line」看起來像重複資料，其實是兩個不同的官方帳號。
        channel = html.escape(r["channel"])
        if r["channel_account_id"]:
            channel += f"<span class='oa-label'>帳號 #{r['channel_account_id']}</span>"
        return (f"<tr><td><a href='/admin/members/{r['id']}'>{_member_label(r)}</a><br>"
                f"<span class='muted'>{html.escape(_mask_external_id(r['external_user_id']))}</span></td>"
                f"<td>{html.escape(names.get(r['tenant_id'], ''))}</td>"
                f"<td>{channel}</td>"
                f"<td>{source}</td>"
                f"<td>{member_tag_pills}</td>"
                f"<td>{_time_or_dash(r['last_seen_at'])}</td>"
                f"<td>{blocked}</td><td>{contact}</td></tr>")

    body = "".join(render(r) for r in rows) or (
        "<tr><td colspan='8'><div class='empty'><b>這個條件下沒有會員</b>"
        "<span>會員是在顧客第一次跟官方帳號互動時建立的，所以空白代表還沒有人互動過，"
        "不代表資料掉了。<br>若確定有人加了好友，請到 <a href='/admin/tenants'>品牌管理</a> "
        "確認 LINE 接線狀態。</span></div></td></tr>")

    def link(**over) -> str:
        parts = {"tenant": tenant or "", "only_active": "1" if active_only else "",
                 "page": current}
        parts.update(over)
        return "/admin/members?" + "&".join(f"{k}={quote(str(v))}" for k, v in parts.items() if v)

    brand_chips = (f"<a class='pill{'' if tenant else ' sel'}' href='{link(tenant='', page=1)}'>全部品牌</a> "
                   + " ".join(f"<a class='pill{' sel' if t.id == tenant else ''}' "
                              f"href='{link(tenant=t.id, page=1)}'>{html.escape(t.name)}</a>"
                              for t in tenants))
    filter_chips = (f"<a class='pill{'' if active_only else ' sel'}' href='{link(only_active='', page=1)}'>全部</a> "
                    f"<a class='pill{' sel' if active_only else ''}' href='{link(only_active='1', page=1)}'>只看未封鎖</a>")
    pager = ""
    if total_pages > 1:
        prev_link = (f"<a class='pill' href='{link(page=current - 1)}'>上一頁</a>"
                     if current > 1 else "<span class='pill muted'>上一頁</span>")
        next_link = (f"<a class='pill' href='{link(page=current + 1)}'>下一頁</a>"
                     if current < total_pages else "<span class='pill muted'>下一頁</span>")
        pager = (f"<nav class='pager' aria-label='會員分頁'>{prev_link}"
                 f"<span class='pager-at'>第 {current} / {total_pages} 頁</span>{next_link}</nav>")

    return _page("會員", f"""
<div class="card"><h2>會員</h2>
<p class="muted">這是「跟官方帳號互動過的人」的名單，不是知識庫也不是工單。
點名字進去看他的完整檔案：從哪裡來、貼了什麼標籤、最近做過什麼。
顧客識別碼一律只顯示前後 4 碼——這一頁會被截圖。</p>
<div class="actions">{brand_chips}</div>
<div class="actions">{filter_chips}
<a href="/admin/brands">多品牌總覽</a><a href="/admin/forms">表單管理</a>
<a href="/admin/members/tags">標籤管理</a></div>
<p class="muted">共 {total} 位{'（已排除封鎖）' if active_only else ''}</p></div>
<div class="card">
<table><tr><th>顧客</th><th>品牌</th><th>通路</th><th>加入來源</th><th>標籤</th>
<th>最近互動</th><th>狀態</th><th>聯絡方式</th></tr>{body}</table>
{pager}</div>""")


# --------------------------------------------------------------- 標籤管理
#
# ⚠️ 這一段的**位置**本身就是正確性的一部分，不要往下搬。
#
# `/admin/members/tags` 與底下的 `/admin/members/{member_id}` 路徑形狀一樣
# （都是三段），而 FastAPI 是按**註冊順序**比對的：參數路由若先註冊，
# 「tags」就會被當成 member_id 拿去轉 int，使用者收到一頁 422，
# 而路由清單、log、`app.openapi()` 全部看起來正常——這種壞法今天才踩過一次。
# 字面路徑寫在參數路由前面，是唯一不必記得任何事的解法。
#
# ## 這一頁在補什麼洞
#
# `sql/039` 與 `app/member_tags.rename_tag` / `set_tag_active` 早就寫好了，
# 但是零呼叫端：品牌管理員建了一個打錯字的標籤之後，只能再建一個，
# 舊的永遠留在清單上。而標籤清單正是分眾時要一眼掃過的東西，
# 多幾個廢棄的就多幾次選錯的機會——選錯的後果是一整檔活動發給錯的人。
#
# ## 三個產品判斷（為什麼這樣選）
#
# 1. **改名不動 slug，所以既有的分眾與群發完全不受影響。**
#    分眾條件、自動貼標規則、短網址的活動標記引用的都是 slug
#    （見 sql/024 與 app/segments.py 的 JOIN），name 只是畫面上的字。
#    這正是 `rename_tag` 的簽名裡根本沒有新 slug 這個參數的理由：
#    改得了 slug 的話，那些規則會**安靜失效**——不報錯，只是從此挑不到人，
#    而要等到「這檔活動怎麼一個人都沒發出去」才會有人發現。
#    所以這一頁把 slug 印出來、標明不可更改，而不是假裝它不存在。
#
# 2. **退役的標籤仍然顯示在已經貼過的人身上，只是選單裡挑不到。**
#    退役不是刪除：`member_tag_links` 原封不動（sql/039 的註解說得很白）。
#    若連會員頁都不顯示，客服會看到一個「什麼標籤都沒有」的人，
#    然後照著空白檔案做判斷——而那個人其實還在某個舊分眾的名單裡。
#    看得到才解釋得了「他為什麼收到這封信」。所以會員頁照顯示、加註「已退役」，
#    只有「貼上標籤」的下拉選單會濾掉它（見 member_detail）。
#
# 3. **系統標籤的退役鈕直接畫成不能按，而不是按了才說。**
#    按了才說會讓人以為是系統壞了或自己權限不夠，於是再按三次。
#    但畫面上的 disabled 只是像素——真正擋住的是 `_SET_TAG_ACTIVE` 的
#    `AND (NOT is_system OR $3)`，POST 是誰都能自己發的。
#    兩者都要：disabled 是解釋，SQL 才是防線。
#    恢復（active=1）永遠允許，理由見 `set_tag_active` 的 docstring。

# 一頁最多列幾個標籤。理由同 _FORM_LIST 的 LIMIT 200：沒有上限的清單
# 在資料長起來之後會把後台拖垮，而且沒有人會捲到第 500 個標籤。
TAG_PAGE_LIMIT = 500

# 分類的中文說法。key 用 member_tags 的常數而不是自己打一次字串——
# 打錯字的話畫面會安靜地顯示英文代碼，而沒有人看得出那是筆誤還是新分類。
TAG_CATEGORY_LABELS = {
    member_tags.BASIC: "基礎",
    member_tags.MANUAL: "手動",
    member_tags.AUTO: "自動",
    member_tags.SYSTEM: "系統",
    member_tags.CAMPAIGN: "活動",
    member_tags.INTEREST: "產品興趣",
    member_tags.BEHAVIOUR: "消費行為",
    member_tags.SUPPORT: "客服",
    member_tags.RISK: "風險",
}

# 關卡要用的那一句：只問「這個標籤是誰家的」，不順手撈別的。
# 權限沒過之前不該有任何資料被讀出來，而沒查出來的欄位漏不掉。
_TAG_OWNER = """
    SELECT id, tenant_id, slug, name, category, is_system, is_active
      FROM member_tags WHERE id = $1
"""

# 貼在幾個人身上用子查詢，不用 LEFT JOIN + GROUP BY：
# 後者在某些寫法下會讓「還沒貼給任何人」的標籤整列消失，
# 而那正是最該被看到的一種——沒人用的標籤就是該退役的那些。
_TAG_MANAGE_LIST = """
    SELECT t.id, t.tenant_id, t.slug, t.name, t.category, t.is_system, t.is_active,
           (SELECT count(*)::int FROM member_tag_links l WHERE l.tag_id = t.id) AS members
      FROM member_tags t
     WHERE t.tenant_id = ANY($1::int[])
     ORDER BY t.tenant_id, t.is_active DESC, t.category, t.slug
     LIMIT {limit}
"""


async def _guard_tag(request: Request, csbot_admin: str | None, tag_id: int):
    """單一標籤的共同關卡：登入 → 找得到 → 是你家品牌的。

    回 (actor, 那一列) 或 (None, 要回給瀏覽器的回應)，兩種形狀擇一。

    為什麼要有這一支，而不是在每個端點各抄一次：
        `tag_id` 是流水號，網址上改個數字就是別家品牌的標籤。
        「看得到 ≠ 可以拿來用」——清單頁只撈得到你管得到的品牌，
        但只要路由收了一個編號要去動它，就得**自己**再問一次歸屬。
        每個端點各抄一次的話，寫錯一次就是一個 IDOR，
        而 2026-09-01 稽核抓到的 tenants/save 正是這個形狀。

    「找不到」與「不是你家的」刻意回**一模一樣**的 `_forbidden()`：
    分得出來的話，這個端點就變成用連號 id 掃出別家品牌有幾個標籤的工具。

    寫入時的品牌與 slug 都取自這裡回傳的那一列，不取自網址或表單——
    呼叫端沒有機會指定「要動哪個品牌的標籤」，所以也沒有機會指定錯
    （沿用 app/member_tags.py 的「品牌牆是查出來的，不是檢查出來的」）。
    """
    actor, denied = _guard(csbot_admin)
    if denied is not None:
        return None, denied
    async with request.app.state.pool.acquire() as conn:
        row = await conn.fetchrow(_TAG_OWNER, tag_id)
    if row is None or not _allowed(actor, row["tenant_id"]):
        return None, _forbidden()
    return actor, row


def _tags_back(notice: str = "", error: str = "") -> RedirectResponse:
    """做完就回標籤管理頁，用網址帶一句話。

    303 而不是 302：POST 之後要讓瀏覽器改用 GET，否則按重新整理會再送一次。
    改名重送是無害的（同樣的名字寫第二次），但退役重送會讓人以為
    自己按了兩次不同的東西，而畫面上看不出差別。
    """
    query = ""
    if error:
        query = "?error=" + quote(error)
    elif notice:
        query = "?notice=" + quote(notice)
    return RedirectResponse("/admin/members/tags" + query, status_code=303)


def _tag_manage_row(row: dict, brand: str) -> str:
    """標籤管理表格的一列：現況、改名表單、退役／恢復鈕。"""
    name = row["name"] or row["slug"]
    system = " <span class='pill'>系統</span>" if row["is_system"] else ""
    state = ("<span class='pill ok'>使用中</span>" if row["is_active"]
             else "<span class='pill idle'>已退役</span>")

    # 改名表單直接放在列上，不另開一頁：改一個字要點三下的介面，
    # 人就會選擇「算了，再建一個新的」——而那正是這一頁要消滅的行為。
    rename = (f"<form method='post' action='/admin/members/tags/{row['id']}/rename' "
              f"class='actions' style='margin:0'>"
              f"<input name='name' value='{html.escape(name, quote=True)}' "
              f"maxlength='60' required style='max-width:180px'>"
              f"<button class='ghost'>改名</button></form>")

    if row["is_active"]:
        if row["is_system"]:
            # 畫成不能按＋就地說明原因。按了才說會讓人以為是自己權限不夠，
            # 然後再按三次；真正的防線在 _SET_TAG_ACTIVE 的 SQL 裡。
            action = ("<button class='ghost' disabled>退役</button>"
                      "<div class='muted'>系統標籤退役不了：它被程式流程貼上，"
                      "停掉之後那些流程會安靜地少貼一個標籤。</div>")
        else:
            # 退役會改變「之後挑得到什麼」，所以按下去之前先問一次。
            ask = _confirm(f"確定要讓標籤「{name}」退役嗎？已經貼在人身上的不會被撕掉，"
                           "但之後就挑不到它來貼，也不會出現在新的分眾選項裡。")
            action = (f"<form method='post' "
                      f"action='/admin/members/tags/{row['id']}/active' {ask}>"
                      f"<input type='hidden' name='active' value='0'>"
                      f"<button class='ghost'>退役</button></form>")
    else:
        # 恢復永遠給得出來，系統標籤也一樣——若哪天有人用別的方式把它停掉了，
        # 這裡要有辦法救回來，而不是連救都救不了。
        action = (f"<form method='post' "
                  f"action='/admin/members/tags/{row['id']}/active'>"
                  f"<input type='hidden' name='active' value='1'>"
                  f"<button>恢復</button></form>")

    return (f"<tr><td><b>{html.escape(name)}</b>{system}<br>"
            f"<code class='muted'>{html.escape(row['slug'])}</code></td>"
            f"<td>{html.escape(brand)}</td>"
            f"<td>{html.escape(TAG_CATEGORY_LABELS.get(row['category'], row['category']))}</td>"
            f"<td>{row['members']}</td><td>{state}</td>"
            f"<td>{rename}</td><td>{action}</td></tr>")


@router.get("/members/tags", response_class=HTMLResponse)
async def member_tags_page(request: Request, notice: str = Query(default=""),
                           error: str = Query(default=""),
                           csbot_admin: str | None = Cookie(default=None)):
    """標籤管理：改顯示名稱、讓用不到的標籤退役、把退役的救回來。

    這一頁刻意**不做建立**：建立在 `/admin/form-setup` 已經有一張表單了
    （那裡建表單時要選「完成後自動貼哪個標籤」，兩件事連在一起）。
    同一個動作做兩個入口，遲早會有一邊漏掉某個欄位的驗證。
    """
    actor, denied = _guard(csbot_admin)
    if denied is not None:
        return denied
    tenants = _allowed_tenants(request, actor)
    names = {t.id: t.name for t in tenants}
    if not names:
        return _page("標籤管理", "<div class='card'><div class='empty'>"
                                 "<b>你還沒有被指派任何品牌</b>"
                                 "<span>標籤一定綁在某一個品牌底下，所以沒有授權品牌就沒有東西可以管。"
                                 "請管理員在「帳號與稽核」指派——那一頁只有管理員開得了，所以這裡不放連結。</span>"
                                 "</div></div>")

    async with request.app.state.pool.acquire() as conn:
        rows = [dict(r) for r in await conn.fetch(
            _TAG_MANAGE_LIST.format(limit=TAG_PAGE_LIMIT), list(names))]

    live = sum(1 for r in rows if r["is_active"])
    body = "".join(_tag_manage_row(r, names.get(r["tenant_id"], "")) for r in rows) or (
        "<tr><td colspan='7'><div class='empty'><b>這些品牌還沒有任何標籤</b>"
        "<span>標籤是分眾撈人的依據——沒有標籤，群發就只能發給「全部會員」。<br>"
        "到 <a href='/admin/form-setup'>表單與標籤</a> 建第一個，建完回來這裡就管得到。</span>"
        "</div></td></tr>")

    flash = ""
    if error:
        flash = f"<div class='card'><b>沒有完成：</b>{html.escape(error)}</div>"
    elif notice:
        flash = f"<div class='card'><b>{html.escape(notice)}</b></div>"

    return _page("標籤管理", f"""
{flash}
<div class="stats">
<div class="stat"><b>{len(rows)}</b><span>標籤總數</span></div>
<div class="stat"><b>{live}</b><span>還挑得到的</span></div>
<div class="stat"><b>{len(rows) - live}</b><span>已退役</span></div></div>
<div class="card"><h2>標籤管理</h2>
<p class="muted">這一頁只做兩件事：<b>改顯示名稱</b>與<b>退役／恢復</b>。</p>
<p class="muted"><b>改名不會影響任何既有的分眾條件或群發名單。</b>
它們引用的是底下那個灰色的代號（slug），不是顯示名稱——所以名稱怎麼改都不會讓
既有活動選錯人。代號本身<b>不能改</b>，正是因為改了會讓那些規則安靜失效：
不報錯，只是從此一個人都挑不到，而要等到「這檔活動怎麼沒發出去」才有人發現。</p>
<p class="muted"><b>退役不是刪除。</b>已經貼在人身上的標籤原封不動，
所以舊的分眾條件照樣撈得到那些人，會員頁上也照樣看得到（標成「已退役」）——
看得到才解釋得了顧客為什麼收到那封信。退役只是把它從「可以挑來貼」的清單拿掉，
隨時按「恢復」就回來。真的要刪除請先退役一段時間，確認沒有規則還在用它。</p>
<div class="actions"><a href="/admin/members">← 回會員清單</a>
<a href="/admin/form-setup">建立新標籤</a></div></div>
<div class="card">
<table><tr><th>標籤</th><th>品牌</th><th>分類</th><th>貼在幾人身上</th><th>狀態</th>
<th>改顯示名稱</th><th>退役／恢復</th></tr>{body}</table>
<p class="muted">最多列出 {TAG_PAGE_LIMIT} 個標籤。</p></div>""")


@router.post("/members/tags/{tag_id}/rename")
async def rename_member_tag(tag_id: int, request: Request, name: str = Form(...),
                            csbot_admin: str | None = Cookie(default=None)):
    """改標籤的顯示名稱。slug 不動，所以既有分眾與群發不受影響。

    品牌與 slug 都取自 `_guard_tag` 查回來的那一列，不取自表單——
    表單上若有一個 tenant_id 欄位，那就等於讓送出的人自己宣告他有權限。
    """
    actor, row = await _guard_tag(request, csbot_admin, tag_id)
    if actor is None:
        return row
    try:
        changed = await member_tags.rename_tag(
            request.app.state.pool, tenant_id=row["tenant_id"],
            slug=row["slug"], name=name)
    except ValueError as exc:
        # 空白名字。rename_tag 已經把理由講成一句人話，原樣轉出去——
        # 「操作失敗」對按下去的人沒有任何幫助。
        return _tags_back(error=str(exc))
    if not changed:
        # 查得到卻改不動：這一列在關卡查完之後被刪掉了（品牌整個被刪會連帶刪標籤）。
        # 極罕見，但誠實地說「沒有改到」比顯示「已更新」可靠——
        # 後者會讓人以為改好了，然後在清單上找不到新名字而懷疑自己記錯。
        return _tags_back(error="這個標籤已經不在了，名稱沒有改到。")
    return _tags_back(notice=f"標籤名稱已改成「{name.strip()}」。"
                             "代號沒有變，既有的分眾與群發不受影響。")


@router.post("/members/tags/{tag_id}/active")
async def set_member_tag_active(tag_id: int, request: Request,
                                active: str = Form(...),
                                csbot_admin: str | None = Cookie(default=None)):
    """讓標籤退役，或把退役的救回來。

    `active` 只認 "1"，其餘一律當成退役：外面送什麼進來都只會落在兩種結果
    其中之一，不需要再多信任一層「我前面驗證過了」的檢查。

    系統標籤退役不了是 `member_tags._SET_TAG_ACTIVE` 的 SQL 在擋
    （`AND (NOT is_system OR $3)`），這裡只負責把「0 列被改到」翻譯成人話。
    畫面上那顆 disabled 的按鈕是解釋，不是防線——POST 是誰都能自己發的。
    """
    actor, row = await _guard_tag(request, csbot_admin, tag_id)
    if actor is None:
        return row
    want = active == "1"
    changed = await member_tags.set_tag_active(
        request.app.state.pool, tenant_id=row["tenant_id"],
        slug=row["slug"], active=want)
    label = row["name"] or row["slug"]
    if not changed:
        # 走到這裡只有一種現實原因：想讓系統標籤退役。
        # （恢復永遠改得到；標籤在關卡之後才消失是理論上的第二種，
        #  訊息也涵蓋得到——兩種都是「這個動作沒有發生」。）
        return _tags_back(
            error=f"「{label}」是系統標籤，退役不了：它是被程式流程貼上的，"
                  "停掉之後那些流程會安靜地少貼一個標籤。")
    if want:
        return _tags_back(notice=f"「{label}」已退役。已經貼在人身上的沒有被撕掉，"
                                 "舊的分眾照樣撈得到那些人；只是之後挑不到它來貼。")
    return _tags_back(notice=f"「{label}」已恢復，現在又挑得到了。")


# --------------------------------------------------------------- 一人一頁
_MEMBER_EVENTS = """
    SELECT event_type, source, occurred_at, channel
      FROM member_events
     WHERE member_id = $1 AND tenant_id = $2
     ORDER BY occurred_at DESC, id DESC
     LIMIT {limit}
"""

# --------------------------------------------------- 顧客卡（規格 W2 的三欄）
#
# 顧客卡由 store._infer_customer_card 產生，存成對話上的 system message
# （model_used='memory-card'）。它掛在**對話**上、不在 members 上，但 conversations 與
# members 的唯一鍵剛好是同一組 (tenant_id, channel, external_user_id)，
# 所以會員頁拿自己的三個欄位就找得到——不必加欄位、不必多一張對照表。
#
# 兩件 2026-09-06 實查（正式庫、唯讀）決定了下面的寫法：
#
# 1. 一個會員只會有一場對話：conversations 有唯一索引
#    conversations_tenant_channel_user_key，3464 個 (品牌,通道,外部id) 全部恰好 1 場。
#    所以「多場對話怎麼合併」這個問題今天不存在，這裡不做任何合併。
# 2. 同一場對話會有多張卡：卡是每次重算就 INSERT 一筆新的，不是 UPDATE。
#    1478 場有卡，118 場有 2 張以上。每張新卡都是拿整段歷史重算的，
#    所以最新那一張已經是累積結果——取 id 最大的那筆，取錯張不會報錯，只會安靜地顯示舊資料。
#
# 兩句 SQL 都自己帶 tenant_id（這個 repo 的規矩）：同一個 external_user_id 在
# 兩個品牌是兩個不同的顧客（團隊 2026-09-03 裁定），隔壁品牌的卡與工單不能算進來。
#
# 兩句都從 members 出發、用 member_id 定址，三元組的比對放在 JOIN 條件裡，
# Python 這邊從頭到尾不讀 external_user_id：這一頁有一條 AST 守衛
# （test_external_ids_are_always_masked_in_the_rendering_path）認定任何沒包在
# _mask*() 裡的識別碼讀取都是裸露——它分不出「印到畫面」與「當 SQL 參數」，
# 而與其教它分，不如讓渲染路徑根本不碰那個值。
_LATEST_CARD_SQL = """
    SELECT m.content
      FROM messages m
      JOIN conversations cv ON cv.id = m.conversation_id
      JOIN members mb ON mb.tenant_id = cv.tenant_id
                     AND mb.channel = cv.channel
                     AND mb.external_user_id = cv.external_user_id
     WHERE mb.id = $1 AND mb.tenant_id = $2
       AND m.model_used = 'memory-card'
     ORDER BY m.id DESC
     LIMIT 1
"""

_HANDOFF_STATS_SQL = """
    SELECT count(h.id)                          AS handoffs,
           coalesce(sum(h.escalation_count), 0) AS urgings,
           max(h.created_at)                    AS last_at
      FROM handoffs h
      JOIN conversations cv ON cv.id = h.conversation_id
      JOIN members mb ON mb.tenant_id = cv.tenant_id
                     AND mb.channel = cv.channel
                     AND mb.external_user_id = cv.external_user_id
     WHERE mb.id = $1 AND mb.tenant_id = $2
"""

# 卡片裡「還沒判定」的字面值。store._infer_customer_card 兩個欄位都用這四個字。
CARD_UNDETERMINED = "尚未判定"

# 判不出來的時候給客服看的話。**對每個品牌都成立**，刻意不用品牌名分岔：
# 用 slug 判斷「哪些品牌算特例」的話，第五個品牌上線時這行不會報錯，只會默默把它
# 歸到另一類，然後有人要維護一張隱形清單（2026-09-06 cs-bot-71 指出，
# 跟同日早上修的寫死歡迎詞是同一種病）。
# 這句話講的是真相：推斷是關鍵詞比對，不是理解。客服知道這件事之後，
# 看到空欄位不會以為顧客沒需求，會自己去翻對話——那正是我們要的行為。
CARD_UNDETERMINED_HINT = ("系統還沒判斷出來。目前是用關鍵詞比對推斷的，"
                          "對話裡沒出現對得上的詞就會是空的。")


def _parse_customer_card(content: str | None) -> dict[str, str]:
    """把存在 messages 裡的卡片文字拆成 {欄名: 值}。沒有卡就回空 dict。

    格式是 store._infer_customer_card 決定的：
    第一行「customer_card:【顧客卡】」，之後每行「欄名：值」。
    只認全形冒號分隔的行，其他行略過——卡片格式若改了，這裡會拿到空 dict
    而不是炸掉，頁面照樣開得起來（然後三欄顯示「還沒判斷出來」，那是誠實的）。
    """
    if not content:
        return {}
    fields: dict[str, str] = {}
    for line in content.splitlines():
        if "：" not in line:
            continue
        key, _, value = line.partition("：")
        fields[key.strip()] = value.strip()
    return fields


async def _customer_card_of(pool, member_id: int, tenant_id: int) -> dict[str, str]:
    async with pool.acquire() as conn:
        content = await conn.fetchval(_LATEST_CARD_SQL, member_id, tenant_id)
    return _parse_customer_card(content)


async def _handoff_stats_of(pool, member_id: int, tenant_id: int) -> dict:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(_HANDOFF_STATS_SQL, member_id, tenant_id)
    return dict(row) if row else {"handoffs": 0, "urgings": 0, "last_at": None}


def _card_value_html(value: str | None) -> str:
    """一個卡片欄位的顯示：有值就印，「尚未判定」或沒有卡都印同一句提示。

    不印空欄位：空欄位跟「功能壞了」在畫面上長得一樣（同日兩次實犯，見
    docs/UI-GAP-AUDIT-20260904.md 的更正段）。
    """
    if not value or value == CARD_UNDETERMINED:
        return f"<span class='muted'>{html.escape(CARD_UNDETERMINED_HINT)}</span>"
    return html.escape(value)


def _handoff_stats_html(stats: dict) -> str:
    """「曾轉人工」欄：工單數與催促數是兩個數，兩個都給。

    escalation_count 是同一張工單被顧客重複要求轉真人的次數（刀 A 的去重計數）；
    「3 張工單、共催 3 次」跟「1 張工單、共催 5 次」是完全不同的兩位顧客，
    合成一個數字就分不出來了。
    """
    count = int(stats.get("handoffs") or 0)
    if count == 0:
        return "<span class='muted'>沒有轉過人工</span>"
    urgings = int(stats.get("urgings") or 0)
    last = _time_or_dash(stats.get("last_at"))
    return (f"<b>{count}</b> 張工單，共催 <b>{urgings}</b> 次"
            f"<span class='muted'>　最近 {last}</span>")


@router.get("/members/{member_id}", response_class=HTMLResponse)
async def member_detail(member_id: int, request: Request,
                        notice: str = Query(default=""), error: str = Query(default=""),
                        csbot_admin: str | None = Cookie(default=None)):
    """會員 360 度視圖：他是誰、從哪來、做過什麼、下一步該做什麼。

    這一頁顯示的是個資，所以它是全檔權限最嚴的一頁：
    member_id 是流水號，先查出這個人屬於哪個品牌，再檢查權限（見 _member_tenant）。
    查不到與沒有權限回同一個 _forbidden()——分成兩種回應等於告訴對方
    「這個 id 存在但不是你的」，那就是一台會員數量探測器。
    """
    actor, denied = _guard(csbot_admin)
    if denied is not None:
        return denied
    tenant_id = await _member_tenant(request, member_id)
    if tenant_id is None or not _allowed(actor, tenant_id):
        return _forbidden()

    pool = request.app.state.pool
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """SELECT id, tenant_id, channel, channel_account_id, external_user_id,
                      display_name, join_source, joined_at, last_seen_at, is_blocked,
                      blocked_at, consent_version, consent_at,
                      contact_phone, contact_email, contact_landline, kind
                 FROM members WHERE id = $1""", member_id)
        if row is None:
            # 查到品牌之後、讀資料之前這個人被刪掉了（品牌整個被刪會連帶刪會員）。
            # 極罕見，但 dict(None) 會炸成一頁 500，而 500 頁面對使用者
            # 什麼都沒說。回 _forbidden() 與其他找不到的情況一致。
            return _forbidden()
        member = dict(row)
        events = [dict(r) for r in await conn.fetch(
            _MEMBER_EVENTS.format(limit=EVENT_LIMIT), member_id, tenant_id)]
        # 連 is_active 一起查，一句話回答兩件事：「哪些還挑得到」（下拉選單）
        # 與「哪些已經退役」（已經貼在他身上的那些要標出來）。
        # 分兩句查多一次來回，而且兩句的排序與條件遲早會漂移。
        brand_tags = await conn.fetch(
            "SELECT slug, name, is_active FROM member_tags WHERE tenant_id = $1"
            " ORDER BY category, slug", tenant_id)
    tags = await member_tags.tags_of(pool, member_id)
    responses = await forms_model.responses_of(pool, member_id, limit=50)
    # 規格 W2 顧客卡的三欄：身份、關心主題、曾轉人工。來源與取法見 _LATEST_CARD_SQL 的說明。
    card = await _customer_card_of(pool, member_id, tenant_id)
    handoff_stats = await _handoff_stats_of(pool, member_id, tenant_id)

    brand = next((t.name for t in request.app.state.tenants.all() if t.id == tenant_id), "")

    card_html = f"""<div class="grid">
<div><span class="muted">可能身份</span><br>{_card_value_html(card.get('可能身份'))}</div>
<div><span class="muted">關心主題</span><br>{_card_value_html(card.get('關注方向'))}</div>
<div><span class="muted">曾轉人工</span><br>{_handoff_stats_html(handoff_stats)}</div>
<div><span class="muted">最近需求</span><br>{_card_value_html(card.get('最近需求'))}</div>
</div>"""

    # 身分：名字、通路、識別碼（遮罩）、加入時間與來源。
    # 幾個條件欄位先算好再進版型，不在樣板裡塞三層三元式——
    # 版型要能一眼看出「這一頁長什麼樣」，邏輯藏在裡面的話改版就會改壞判斷。
    blocked_html = (f"<span class='pill warn'>已封鎖（{_time_or_dash(member['blocked_at'])}）</span>"
                    if member["is_blocked"] else "<span class='pill ok'>可送達</span>")
    consent_html = (f"{html.escape(member['consent_version'])}"
                    f"（{_time_or_dash(member['consent_at'])}）"
                    if member["consent_version"] else "<span class='muted'>未記錄</span>")
    source_html = html.escape(member["join_source"] or "") or (
        "<span class='muted'>未記錄（LINE 的 follow 事件本來就不一定帶來源）</span>")
    identity = f"""<div class="grid">
<div><span class="muted">顧客</span><br><b>{_member_label(member)}</b></div>
<div><span class="muted">身分類型</span><br>{_kind_badge(member)}</div>
<div><span class="muted">品牌</span><br>{html.escape(brand)}</div>
<div><span class="muted">通路</span><br>{html.escape(member['channel'])}
<span class="oa-label">官方帳號座標 #{member['channel_account_id']}</span></div>
<div><span class="muted">顧客識別碼（已遮罩）</span><br>
<code class="pill">{html.escape(_mask_external_id(member['external_user_id']))}</code></div>
<div><span class="muted">加入時間</span><br>{_time_or_dash(member['joined_at'])}</div>
<div><span class="muted">加入來源</span><br>{source_html}</div>
<div><span class="muted">最近互動</span><br>{_time_or_dash(member['last_seen_at'])}</div>
<div><span class="muted">狀態</span><br>{blocked_html}</div>
<div><span class="muted">階段</span><br><b>{_member_stage(member, tags=tags)}</b></div>
<div><span class="muted">同意條款</span><br>{consent_html}</div>
</div>"""

    # 聯絡方式：這一頁只印遮罩值，完整值連進都不進這份 HTML。
    # 完整值是按下按鈕之後由 reveal_contact 另外送一次請求才拿到的——
    # 這樣「值離開伺服器」與「稽核寫下一筆」才是同一件事，理由見那支的 docstring。
    # member["contact_*"] 在這裡仍然讀得到，但它只被 _mask_contact 吃掉：
    # 遮罩要遮什麼，總得先知道原值是什麼。
    contact_rows = []
    for kind, (label, column, _sql) in CONTACT_KINDS.items():
        value = member[column]
        if not value:
            continue
        contact_rows.append(
            f"<tr><td>{label}</td><td><code>{html.escape(_mask_contact(value))}</code></td>"
            f"<td><form method='post' action='/admin/members/{member_id}/contact'>"
            f"<input type='hidden' name='kind' value='{kind}'>"
            f"<button class='ghost'>顯示完整</button></form></td></tr>")
    contact_html = (f"<table><tr><th>種類</th><th>顯示值</th><th>看完整值（會留紀錄）</th></tr>"
                    f"{''.join(contact_rows)}</table>" if contact_rows else
                    "<div class='empty'><b>沒有留下聯絡方式</b>"
                    "<span>目前只能從 LINE 找到這個人。他一旦封鎖官方帳號，就完全聯絡不上了。</span></div>")

    # 標籤：可以當場貼、當場撕。
    #
    # 退役的標籤**照樣顯示**在已經貼過的人身上，只是標出來（理由寫在
    # 檔案上半部的「標籤管理」那一段）：`member_tag_links` 沒有被動過，
    # 舊的分眾條件照樣撈得到他，所以看不到的話，客服會照著一份缺一塊的檔案
    # 做判斷，然後答不出顧客那句「我為什麼會收到這封信」。
    # 濾掉的只有「貼上標籤」的下拉選單——那才是「可以挑的清單」。
    retired_slugs = {t["slug"] for t in brand_tags if not t["is_active"]}
    tag_options = [t for t in brand_tags if t["is_active"]]

    def tag_pill(t) -> str:
        label = t["name"] or t["slug"]
        retired = ("<span class='muted' style='margin-left:4px'>（已退役）</span>"
                   if t["slug"] in retired_slugs else "")
        return (f"<span class='pill'>{html.escape(label)}{retired}"
                f"<form method='post' style='display:inline;margin-left:6px' "
                f"action='/admin/members/{member_id}/tags/{quote(t['slug'])}/remove' "
                f"{_confirm('確定要移除標籤「' + label + '」嗎？用這個標籤做的分眾之後就不會再包含這位顧客。')}>"
                f"<button class='ghost' style='padding:0 6px'>×</button></form></span> ")

    tag_pills = "".join(tag_pill(t) for t in tags) or \
        "<span class='muted'>還沒有任何標籤</span>"
    if tag_options:
        options = "".join(f"<option value='{html.escape(o['slug'])}'>"
                          f"{html.escape(o['name'] or o['slug'])}</option>" for o in tag_options)
        tag_form = (f"<form method='post' action='/admin/members/{member_id}/tags' class='actions'>"
                    f"<select name='slug'>{options}</select>"
                    f"<button type='submit'>貼上標籤</button></form>")
    elif retired_slugs:
        # 「有標籤但全部退役了」與「一個都還沒建」是兩件事，說成同一句話的話，
        # 使用者會去建一個已經存在的標籤，然後多一個重複的代號。
        tag_form = ("<p class='muted'>這個品牌的標籤全部退役了，所以沒有東西可以挑。"
                    "到 <a href='/admin/members/tags'>標籤管理</a> 把要用的那個恢復，"
                    "這裡就會出現選單。</p>")
    else:
        # 沒有標籤可選時給的是「怎麼建立」，不是一個空的下拉選單。
        tag_form = ("<p class='muted'>這個品牌還沒有建立任何標籤，所以沒有東西可以貼。"
                    "到 <a href='/admin/form-setup'>表單與標籤</a> 建第一個，"
                    "建立之後這裡就會出現選單。</p>")

    # 事件時間軸。
    dash = "<span class='muted'>—</span>"
    timeline = "".join(
        f"<tr><td>{_time_or_dash(e['occurred_at'])}</td>"
        f"<td>{html.escape(EVENT_LABELS.get(e['event_type'], e['event_type']))}</td>"
        f"<td>{html.escape(e['channel'] or '')}</td>"
        f"<td>{html.escape(e['source'] or '') or dash}</td></tr>"
        for e in events) or (
        "<tr><td colspan='4'><div class='empty'><b>還沒有事件</b>"
        "<span>加好友、封鎖、訊息、填表單都會記在這裡。空白代表這個人是舊資料"
        "（事件流是 2026-09-04 才開始記的），不代表他沒互動過。</span></div></td></tr>")

    # 填過的表單。候補與正取要一眼分得出來：這是顧客會打電話來問的第一件事。
    waitlisted_pill = "<span class='pill warn'>候補</span>"
    submitted_pill = "<span class='pill ok'>正取／已送出</span>"
    form_rows = "".join(
        f"<tr><td><a href='/admin/forms/{r['form_id']}'>{html.escape(r['title'])}</a></td>"
        f"<td>{FORM_KIND_LABELS.get(r['kind'], html.escape(r['kind']))}</td>"
        f"<td>{waitlisted_pill if r['status'] == forms_model.WAITLISTED else submitted_pill}</td>"
        f"<td>{_time_or_dash(r['submitted_at'])}</td></tr>"
        for r in responses) or (
        "<tr><td colspan='4'><span class='muted'>還沒填過任何表單。</span></td></tr>")

    steps = "".join(f"<li style='margin-bottom:6px'><span class='{cls}'>建議</span> {html.escape(text)}</li>"
                    for cls, text in _next_steps(member, tags=tags))

    flash = ""
    if error:
        flash = f"<div class='card'><b>沒有成功：</b>{html.escape(error)}</div>"
    elif notice:
        flash = f"<div class='card'><b>{html.escape(notice)}</b></div>"

    # 用 _private_page 而不是 _page：這一頁整頁都是個資，
    # 不該被瀏覽器或中間的快取留下來（Cache-Control: no-store, private）。
    return _private_page(f"會員 {member_id}", f"""
{flash}
<div class="card"><h2>{_member_label(member)}</h2>
<p class="muted">一位顧客的完整檔案。<a href="/admin/members">← 回會員清單</a></p>
{identity}</div>

<div class="card"><h2>下一步建議</h2>
<p class="muted">以下是<b>規則</b>算出來的，不是 AI：判斷依據全部是這一頁上看得到的事實
（有沒有聯絡方式、幾天沒互動、有沒有封鎖、有沒有貼標）。覺得不對就當它不存在。</p>
<ul style="margin:0;padding-left:20px">{steps}</ul></div>

<div class="card"><h2>顧客卡</h2>
<p class="muted">身份與主題是系統從對話裡用<b>關鍵詞比對</b>推斷的，不是理解——它只會列出對話裡出現過的詞對得上的分類。
拿它當線索，不要當結論；看到空的就去翻對話。「曾轉人工」是真的數出來的，不是推斷。</p>
{card_html}</div>

<div class="card"><h2>標籤</h2>
<p class="muted">標籤是分眾撈人的依據。貼錯不會怎樣，但沒貼就撈不到他。
標記「已退役」的標籤仍然算數——舊的分眾條件照樣會撈到他，只是之後挑不到它來貼。
要改名稱或讓標籤退役／恢復，到 <a href="/admin/members/tags">標籤管理</a>。</p>
<div class="actions" style="margin-bottom:10px">{tag_pills}</div>
{tag_form}</div>

<div class="card"><h2>聯絡方式</h2>
<p class="muted">這一頁上只有遮罩值，完整號碼<b>不在這一頁裡</b>——按「顯示完整」才會去拿。
按下去會在稽核紀錄留下一筆「誰、在什麼時候、看了這位顧客的哪一種聯絡方式」
（<a href="/admin/accounts">帳號與稽核</a> 看得到）。這不是為了防你，是為了顧客來問
「我的電話被誰看過」時答得出來。</p>
{contact_html}</div>

{_consent_card(member_id, member)}

{_staff_card(member_id, member, actor)}

<div class="card"><h2>事件時間軸</h2>
<p class="muted">最近 {EVENT_LIMIT} 筆。時間是事件真正發生的時間，不是寫進資料庫的時間。</p>
<table><tr><th>時間</th><th>事件</th><th>通路</th><th>來源</th></tr>{timeline}</table>
<div class="actions" style="margin-top:10px">
<a class="button" href="/admin/conversations?member_id={member_id}">查看對話內容</a>
<span class="muted">時間軸說「他做過什麼」，對話說「他說了什麼」。客服要判斷語氣與脈絡時要看後者。</span>
</div></div>

<div class="card"><h2>填過的表單</h2>
<table><tr><th>表單</th><th>類型</th><th>結果</th><th>送出時間</th></tr>{form_rows}</table></div>""")


@router.post("/members/{member_id}/contact", response_class=HTMLResponse)
async def reveal_contact(member_id: int, request: Request, kind: str = Form(...),
                         csbot_admin: str | None = Cookie(default=None)):
    """看一次完整的電話／Email／市話，並且把這一次「看」寫進稽核紀錄。

    為什麼完整值要另外請求，而不是留在會員頁上用 <details> 折起來：
        <details> 只是**畫面上**收合，值本身早就跟著 HTML 一起送到瀏覽器了。
        在那種寫法下記「他點開了」是一句假話——點開與否從頭到尾發生在瀏覽器裡，
        伺服器不知道；而不點開的人（檢視原始碼、Ctrl+S 存整頁、把頁面丟給工具）
        照樣拿得到完整號碼，卻不會留下任何一筆紀錄。
        稽核紀錄對不上真實揭露時，它比沒有更糟：沒有紀錄的人至少知道自己查不到，
        有假紀錄的人會拿它去回答顧客「只有這三個人看過」。
        改成一次獨立的 POST 之後，「值離開伺服器」與「寫下一筆紀錄」是同一件事的
        兩半，沒有一半可以單獨發生——這就是它不是假稽核的全部理由。

    為什麼是 POST 而不是 GET：GET 會被瀏覽器記進歷史、被書籤存下、被中間層記進
    存取紀錄，也會被預抓（prefetch）在沒有人按下的情況下觸發，那又是一筆假紀錄。

    為什麼還要自己寫這一筆，明明 app/main.py 的中介層已經記了每個後台 POST：
        中介層刻意不讀表單內容（那是對的，表單裡有密碼），所以它寫得出
        「有人 POST 了 /admin/members/42/contact」，寫不出看的是電話還是市話。
        「看了哪一種」正是個資查詢紀錄要回答的東西，所以這裡補一筆帶得出種類的。

    權限與 member_detail 完全一樣：member_id 是流水號，先查出這個人屬於哪個品牌，
    再比對 actor 的權限；查不到與沒有權限回同一個 _forbidden()。
    """
    actor, denied = _guard(csbot_admin)
    if denied is not None:
        return denied
    tenant_id = await _member_tenant(request, member_id)
    if tenant_id is None or not _allowed(actor, tenant_id):
        return _forbidden()

    entry = CONTACT_KINDS.get(kind)
    if entry is None:
        # 這三種以外的 kind 只可能是手打出來的請求。回 _forbidden() 而不是
        # 「參數錯誤」，理由同上面那一段：不要用不一樣的回應告訴對方他猜對了什麼。
        return _forbidden()
    label, _column, sql = entry

    async with request.app.state.pool.acquire() as conn:
        row = await conn.fetchrow(sql, member_id, tenant_id)
    value = (row["value"] if row else None) or ""
    if not value:
        # 沒有值就沒有東西被揭露，所以不寫「看過」那一筆——這張表要能回答
        # 「誰看到了什麼」，混進一堆什麼都沒看到的列只會讓它更難讀。
        # 這一次請求本身仍然被中介層記成一筆後台 POST，追得到有人來按過。
        return RedirectResponse(
            f"/admin/members/{member_id}?error={quote(f'這位顧客沒有留下{label}。')}",
            status_code=303)

    # 先寫稽核，再把值交出去。順序不能反：稽核寫不進去時，使用者該看到的是
    # 一句錯誤，不是號碼——否則「看了卻沒有紀錄」正好是這支端點要修的那個洞本身。
    try:
        await audit(request.app.state.pool, actor, f"{VIEW_CONTACT}:{kind}",
                    request.url.path, 200,
                    request.client.host if request.client else "?")
    except Exception:
        # 吞掉例外是為了不讓使用者看到一頁 500（那什麼都沒說），
        # 但這一筆一定要留在伺服器日誌裡：稽核寫不進去是維運事故，不是小狀況。
        logger.exception("個資查看稽核寫入失敗 member_id=%s kind=%s", member_id, kind)
        return RedirectResponse(
            f"/admin/members/{member_id}?error="
            f"{quote('稽核紀錄寫不進去，所以這次不顯示完整聯絡方式。請通知維運。')}",
            status_code=303)

    # 名字空白時退回「會員 #42」而不是 _member_label 的遮罩識別碼：
    # 這一格只是要讓人確認「我開的是不是那個人」，而識別碼本身也是個資，
    # 沒必要為了一個標題把它也帶到這一頁上。
    owner = html.escape((row["display_name"] or "").strip()) or f"會員 #{member_id}"

    # 用 _private_page：整頁只有一個完整的個資，更不該被瀏覽器或中間層留下來。
    return _private_page(f"{label}（完整）", f"""
<div class="card"><h2>{owner}的{html.escape(label)}</h2>
<p class="muted">這一次查看已經寫進稽核紀錄了（你的帳號、這位顧客、時間、{html.escape(label)}）。
用完請關掉這一頁，不要留在螢幕上。</p>
<p style="font-size:20px"><code class="pill">{html.escape(value)}</code></p>
<div class="actions"><a href="/admin/members/{member_id}">← 回這位顧客的檔案</a>
<a href="/admin/accounts">看稽核紀錄</a></div></div>""")


@router.post("/members/{member_id}/consent")
async def record_member_consent(member_id: int, request: Request,
                                version: str = Form(...),
                                agreed_at: str = Form(default=""),
                                csbot_admin: str | None = Cookie(default=None)):
    """記下「他同意了哪一版、什麼時候」，並且留得下**是誰記的**。

    ## 為什麼補這一支

    2026-09-07 稽核：欄位有（sql/022 的 consent_version / consent_at）、顯示有
    （member_detail）、提示有（_next_steps 那句「要記下同意的是哪一版」），
    只有寫入沒有——`app/members.record_consent` 零呼叫端。
    後果不是少一個功能，是這一頁在**叫客服做一件系統沒有提供的動作**：他照著
    提示去找，找不到任何可以記的地方。

    ## 三個順序上的決定

    1. **先查品牌、再比對權限。** member_id 是流水號，改個數字就是別人家的顧客。
       這是寫入端，漏掉這一關不是「看到別人的資料」，是「改到別人的資料」。
       查不到與不是你的回同一個 _forbidden()，理由同 member_detail。

    2. **先寫稽核、再寫資料。** 反過來的話，稽核失敗時資料已經改了，於是留下一列
       說不出來源的同意證據——那比沒有更糟：沒有的人知道要去補，有假的人會拿它
       去回答顧客。稽核寫不進去時這一次就整個不記，而且明白說出來。
       代價是反方向的殘留（稽核有、資料沒改），那個方向是安全的：它說的是
       「有人試過」，不會被誤讀成「顧客同意過」。

    3. **驗完才寫稽核。** 空白版本與看不懂的時間在碰到稽核之前就被擋掉，否則稽核
       紀錄會被一堆按錯的嘗試灌滿，真正的那幾筆反而難找。

    ## 「誰記的」存在哪裡

    members 只有版本與時間兩欄，存不下記錄者。這裡不加欄位、不另開一張表，而是
    寫進既有的 admin_audit_logs（動作是 `RECORD_CONSENT:<版本>`）——後台已經有一份
    「誰在什麼時候做了什麼」，同一件事分兩個地方存，事後追查就得先記得要翻兩本帳。
    動作字串帶上版本，是因為 app/main.py 的中介層刻意不讀表單內容，它寫得出
    「有人 POST 了這個路徑」，寫不出記的是哪一版。

    ## 給主線：我不動 app/admin.py，要看的兩件事寫在這裡

    * **緊急權杖禁區不需要新增任何一行。** `EMERGENCY_ADMIN_DENIED` 裡已經有
      `"/admin/members/"`，而比對方式是 `path.startswith(...)`（app/main.py:205），
      所以 `/admin/members/42/consent` 現在就已經擋住了。這件事有測試釘著
      （tests/test_admin_member_consent_live.py 的 EmergencyTokenTests），不是靠讀
      這段註解相信它；哪天有人把那個前綴改窄（例如只擋 `/admin/members/tags`），
      那條測試就會紅。
    * **第二道品牌牆**：`members.record_consent` 已支援 tenant_id；此處必須傳入
      查到並授權的品牌 ID，且只在 UPDATE 真的寫到一列時回成功。
    """
    actor, denied = _guard(csbot_admin)
    if denied is not None:
        return denied
    tenant_id = await _member_tenant(request, member_id)
    if tenant_id is None or not _allowed(actor, tenant_id):
        return _forbidden()

    version = version.strip()
    if not version:
        return _consent_error(member_id, "要填「同意的是哪一版」。沒有版本的同意紀錄"
                                         "回答不了「他當初同意的內容是什麼」。")
    if len(version) > CONSENT_VERSION_MAX:
        return _consent_error(
            member_id, f"版本代號最多 {CONSENT_VERSION_MAX} 個字。再長下去稽核紀錄"
                       "會被截斷，就看不出記的是哪一版了。")
    when, time_error = _parse_consent_time(agreed_at)
    if time_error:
        return _consent_error(member_id, time_error)

    pool = request.app.state.pool
    try:
        await audit(pool, actor, f"{RECORD_CONSENT}:{version}", request.url.path, 200,
                    request.client.host if request.client else "?")
    except Exception:
        logger.exception("同意版本稽核寫入失敗 member_id=%s version=%s", member_id, version)
        return _consent_error(member_id, "稽核紀錄寫不進去，所以這一次沒有記。"
                                         "沒有「誰記的」的同意紀錄不算數，請通知維運。")

    updated = await members_model.record_consent(
        pool, member_id=member_id, version=version, when=when, tenant_id=tenant_id)
    if not updated:
        return _consent_error(
            member_id, "這次沒有寫入同意紀錄。請重新確認顧客所屬品牌；若仍失敗，請通知維運。")
    return RedirectResponse(
        f"/admin/members/{member_id}?notice="
        + quote(f"已記下同意條款版本「{version}」。這是你代記的，稽核紀錄留得住。"),
        status_code=303)


@router.post("/members/{member_id}/staff")
async def toggle_member_staff(member_id: int, request: Request, on: str = Form(...),
                              csbot_admin: str | None = Cookie(default=None)):
    """把這位會員所屬的 LINE 帳號標成／取消內部人員（intent ut-staff-flag-20260919）。

    四道擋，每一道都在伺服器端：
      1. **角色**：admin 或 supervisor（STAFF_TOGGLE_ROLES），緊急權杖不行——放在查品牌之前，
         agent 連「這個 id 屬於哪個品牌」都問不到。同頁的聯絡、同意、標籤只擋品牌，這一支不能照抄。
      2. **品牌**：先查出會員屬於哪個品牌，再比對權限（理由同 member_detail）。
      3. **只有 LINE**：在 members.set_staff 裡、握著鎖的那個交易裡判斷，網頁會員回 refused。
      4. **稽核同交易**：稽核寫不進去或資料那一句失敗，整個交易退回，兩者皆無。
    查不到、不是你的、不是 LINE，回同一個 _forbidden()。
    """
    actor, denied = _guard(csbot_admin)
    if denied is not None:
        return denied
    if not _can_toggle_staff(actor):
        return _forbidden()
    tenant_id = await _member_tenant(request, member_id)
    if tenant_id is None or not _allowed(actor, tenant_id):
        return _forbidden()
    if on not in ("1", "0"):
        return _consent_error(member_id, "看不懂要標記還是取消，這一次沒有改任何東西。")
    try:
        result = await members_model.set_staff(
            request.app.state.pool, member_id=member_id, tenant_id=tenant_id, on=on == "1",
            actor=actor, path=request.url.path,
            ip=request.client.host if request.client else "?")
    except Exception:
        logger.exception("內部人員標記失敗 member_id=%s on=%s", member_id, on)
        return _consent_error(member_id, "稽核紀錄或資料寫不進去，所以這一次沒有改任何東西。"
                                         "請通知維運。")
    if result.status == "refused":
        return _forbidden()
    if result.status == "unchanged":
        message = "這個 LINE 帳號已經是內部人員了。" if on == "1" else "這個 LINE 帳號本來就不是內部人員。"
    elif on == "1":
        message = f"已標成內部人員（{result.rows} 張會員卡）。零流量健檢之後不會把他的訊息算成顧客流量。"
    else:
        message = f"已取消內部人員標記（{result.rows} 張會員卡），原本的身分已還原。"
    return RedirectResponse(f"/admin/members/{member_id}?notice={quote(message)}", status_code=303)


@router.post("/members/{member_id}/tags")
async def attach_member_tag(member_id: int, request: Request, slug: str = Form(...),
                            csbot_admin: str | None = Cookie(default=None)):
    """貼標。權限檢查與 member_detail 完全一樣：先查品牌、再比對權限。

    為什麼寫入端不能只靠「畫面上沒有這個按鈕」：按鈕只是畫面，
    POST 是誰都能自己發的。
    """
    actor, denied = _guard(csbot_admin)
    if denied is not None:
        return denied
    tenant_id = await _member_tenant(request, member_id)
    if tenant_id is None or not _allowed(actor, tenant_id):
        return _forbidden()
    try:
        await member_tags.attach(request.app.state.pool, member_id=member_id,
                                 tag_slug=slug, source=f"admin:{actor.username}")
    except ValueError as exc:
        # 打錯 slug 或標籤屬於別的品牌。attach 已經把兩種情況講成同一句話，
        # 原樣轉給使用者看——比「操作失敗」有用得多。
        return RedirectResponse(f"/admin/members/{member_id}?error={quote(str(exc))}",
                                status_code=303)
    return RedirectResponse(f"/admin/members/{member_id}?notice={quote('標籤已貼上。')}",
                            status_code=303)


@router.post("/members/{member_id}/tags/{slug}/remove")
async def detach_member_tag(member_id: int, slug: str, request: Request,
                            csbot_admin: str | None = Cookie(default=None)):
    """撕標。這是破壞性操作（分眾名單會跟著變），所以畫面上有 confirm。"""
    actor, denied = _guard(csbot_admin)
    if denied is not None:
        return denied
    tenant_id = await _member_tenant(request, member_id)
    if tenant_id is None or not _allowed(actor, tenant_id):
        return _forbidden()
    try:
        await member_tags.detach(request.app.state.pool, member_id=member_id, tag_slug=slug)
    except ValueError as exc:
        return RedirectResponse(f"/admin/members/{member_id}?error={quote(str(exc))}",
                                status_code=303)
    return RedirectResponse(f"/admin/members/{member_id}?notice={quote('標籤已移除。')}",
                            status_code=303)


# ------------------------------------------------------------- 多品牌總覽
@router.get("/brands", response_class=HTMLResponse)
async def brands_page(request: Request, csbot_admin: str | None = Cookie(default=None)):
    """多品牌總覽：每個品牌有多少人、還發得出去幾個、最近活躍幾個。

    數字全部來自 segments.brand_overview——定義只有一份，
    後台不自己再算一次「活躍」是什麼意思（兩個地方各算一次就會對不起來）。
    """
    actor, denied = _guard(csbot_admin)
    if denied is not None:
        return denied
    tenants = _allowed_tenants(request, actor)
    if not tenants:
        return _page("多品牌總覽", "<div class='card'><div class='empty'>"
                                   "<b>你還沒有被指派任何品牌</b>"
                                   "<span>請管理員在「帳號與稽核」指派——那一頁只有管理員開得了，所以這裡不放連結。</span>"
                                   "</div></div>")
    names = {t.id: t.name for t in tenants}
    overview = await segments.brand_overview(request.app.state.pool, list(names))

    # 官方帳號座標（members.channel_account_id）就是 tenant_channels.id
    # （見 app/tenants.py 的 creds["_account_id"]），所以這裡把它換成人看得懂的名字。
    # 只查 id/kind/label：credentials 裡有 LINE 憑證，後台頁面不需要它，
    # 不查出來就不會有人不小心把它印在畫面上。
    async with request.app.state.pool.acquire() as conn:
        channels = await conn.fetch(
            "SELECT id, tenant_id, kind, label FROM tenant_channels WHERE tenant_id = ANY($1::int[])",
            list(names))
    labels = {(c["tenant_id"], c["id"]): (c["label"] or f"{c['kind']} 帳號 #{c['id']}")
              for c in channels}

    def account_name(tenant_id: int, account: dict) -> str:
        """這個帳號座標在畫面上叫什麼。

        座標 0 的意思是「這個通路只有一個帳號」（sql/026），所以顯示通路名就夠了；
        非 0 才去 tenant_channels 找它的名字，找不到時退回帳號編號——
        顯示一個編號至少還查得到，顯示「未知」等於把線索也丟掉。
        """
        account_id = account["channel_account_id"]
        if not account_id:
            return account["channel"]
        return labels.get((tenant_id, account_id), f"帳號 #{account_id}")

    def account_list(row) -> str:
        if not row["accounts"]:
            return "<span class='muted'>還沒有人</span>"
        return " ".join(
            f"<span class='pill'>{html.escape(account_name(row['tenant_id'], a))}"
            f" {a['members']} 人（可送達 {a['reachable']}）</span>"
            for a in row["accounts"])

    rows = "".join(
        f"<tr><td><a href='/admin/members?tenant={row['tenant_id']}'>"
        f"{html.escape(names.get(row['tenant_id'], str(row['tenant_id'])))}</a></td>"
        f"<td>{row['members']}</td><td>{row['reachable']}</td>"
        f"<td>{row['active_recent']}</td>"
        f"<td>{account_list(row)}</td></tr>"
        for row in overview) or (
        "<tr><td colspan='5'><span class='muted'>還沒有任何會員。</span></td></tr>")

    total_members = sum(r["members"] for r in overview)
    total_reachable = sum(r["reachable"] for r in overview)
    window = overview[0]["active_window_days"] if overview else segments.ACTIVE_WINDOW_DAYS

    return _page("多品牌總覽", f"""
<div class="stats">
<div class="stat"><b>{len(overview)}</b><span>你管得到的品牌</span></div>
<div class="stat"><b>{total_members}</b><span>會員總數</span></div>
<div class="stat"><b>{total_reachable}</b><span>訊息還發得出去的人</span></div></div>
<div class="card"><h2>多品牌總覽</h2>
<p class="muted">「可送達」是還沒有封鎖我們的人——推播配額是花在這個數字上，不是會員總數。
「近 {window} 天活躍」已經排除封鎖的人，所以它可以直接拿來估這個月要發幾則。
同一個人加了同品牌的兩個官方帳號會是兩列，所以請看右邊的帳號分佈，不要只看總數。</p>
<table><tr><th>品牌</th><th>會員數</th><th>可送達</th><th>近 {window} 天活躍</th>
<th>各官方帳號分佈</th></tr>{rows}</table></div>""")


# ------------------------------------------------------------------ 表單
_FORM_LIST = """
    SELECT f.id, f.tenant_id, f.slug, f.title, f.kind, f.status, f.capacity,
           f.opens_at, f.closes_at, f.created_at,
           (SELECT count(*)::int FROM form_responses r WHERE r.form_id = f.id) AS responses,
           (SELECT count(*)::int FROM form_responses r
             WHERE r.form_id = f.id AND r.status = 'submitted') AS submitted
      FROM forms f
     WHERE f.tenant_id = ANY($1::int[])
     ORDER BY f.created_at DESC
     LIMIT 200
"""


@router.get("/forms", response_class=HTMLResponse)
async def forms_page(request: Request, csbot_admin: str | None = Cookie(default=None)):
    """表單清單：問卷、投票、報名、預約都在這裡（它們是同一套引擎）。"""
    actor, denied = _guard(csbot_admin)
    if denied is not None:
        return denied
    tenants = _allowed_tenants(request, actor)
    names = {t.id: t.name for t in tenants}
    if not names:
        return _page("表單", "<div class='card'><div class='empty'><b>你還沒有被指派任何品牌</b>"
                             "<span>請管理員在「帳號與稽核」指派——那一頁只有管理員開得了，所以這裡不放連結。</span>"
                             "</div></div>")
    async with request.app.state.pool.acquire() as conn:
        rows = [dict(r) for r in await conn.fetch(_FORM_LIST, list(names))]

    def render(r: dict) -> str:
        label, cls = FORM_STATUS_LABELS.get(r["status"], (r["status"], "pill"))
        seats = ("<span class='muted'>不限名額</span>" if r["capacity"] is None
                 else f"{max(0, r['capacity'] - r['submitted'])} / {r['capacity']}")
        return (f"<tr><td><a href='/admin/forms/{r['id']}'>{html.escape(r['title'])}</a><br>"
                f"<span class='muted'>{html.escape(r['slug'])}</span></td>"
                f"<td>{html.escape(names.get(r['tenant_id'], ''))}</td>"
                f"<td>{FORM_KIND_LABELS.get(r['kind'], html.escape(r['kind']))}</td>"
                f"<td><span class='{cls}'>{html.escape(label)}</span></td>"
                f"<td>{r['responses']}</td><td>{seats}</td>"
                f"<td>{_time_or_dash(r['closes_at'])}</td></tr>")

    # 空狀態要指得出下一步，而下一步會過期。
    #
    # 這句原本寫「目前要用程式建立表單（forms.create_form 加 add_question）」，
    # 那在表單設定頁做出來以前是對的。頁面上線之後那句話沒有跟著改，
    # 於是它把人導去寫 Python——而正確答案就在側欄上，兩個點擊的距離。
    #
    # 空狀態是最容易過期的文案：它只在「什麼都還沒有」的時候出現，
    # 而那正是沒有人會回頭看的狀態。寫的時候就該假設自己會過期，
    # 所以指的是**一個頁面**而不是一段程式——頁面搬家會有測試紅，
    # 而一句敘述不會。
    body = "".join(render(r) for r in rows) or (
        "<tr><td colspan='7'><div class='empty'><b>還沒有任何表單</b>"
        "<span>問卷、投票、活動報名、預約共用同一套引擎，四種範本。"
        "到<a href='/admin/form-setup'>表單設定</a>建第一份——"
        "建出來是草稿，加完題目才開得起來。這一頁負責看結果。</span>"
        "</div></td></tr>")

    return _page("表單", f"""
<div class="card"><h2>表單</h2>
<p class="muted">問卷、投票、活動報名、預約是同一套引擎的四種範本，所以列在同一頁。
「剩餘名額」只算正取——候補不佔位子，那正是候補的意思。</p>
<div class="actions"><a href="/admin/members">會員清單</a><a href="/admin/brands">多品牌總覽</a></div></div>
<div class="card">
<table><tr><th>表單</th><th>品牌</th><th>類型</th><th>狀態</th><th>回覆數</th>
<th>剩餘名額</th><th>截止</th></tr>{body}</table></div>""")


@router.get("/forms/{form_id}", response_class=HTMLResponse)
async def form_results(form_id: int, request: Request,
                       csbot_admin: str | None = Cookie(default=None)):
    """表單結果：每題各選項幾票、文字題逐筆列出、正取候補與剩餘名額。

    權限比照會員頁：form_id 也是流水號，先查出這份表單屬於哪個品牌再比對權限。
    表單的回答裡有顧客寫的自由文字，那是個資。
    """
    actor, denied = _guard(csbot_admin)
    if denied is not None:
        return denied
    tenant_id = await _form_tenant(request, form_id)
    if tenant_id is None or not _allowed(actor, tenant_id):
        return _forbidden()

    data = await forms_model.results(request.app.state.pool, form_id)
    form = data["form"]
    label, cls = FORM_STATUS_LABELS.get(form["status"], (form["status"], "pill"))

    blocks = []
    for q in data["questions"]:
        # 平均分只有評分題有；沒人評分時 forms.results 回的是 None 而不是 0，
        # 那個區別要保留到畫面上——0 分是一個真實的評價，「還沒有人評」不是。
        average = "" if q.get("average") is None else f"．平均 {q['average']}"
        head = (f"<h3 style='margin:0 0 6px'>第 {q['position']} 題 "
                f"{html.escape(q['prompt'])}</h3>"
                f"<p class='muted'>{html.escape(q['kind'])}"
                f"{'．必填' if q['required'] else ''}．{q['answered']} 人作答{average}</p>")
        if q["counts"]:
            total = max(q["counts"].values()) or 0
            # 長條的比例基準用「最高票」而不是「作答人數」：複選題一個人可以投多票，
            # 用人數當分母會出現超過 100% 的長條。
            rows = "".join(
                f"<tr><td style='width:30%'>{html.escape(str(option))}</td>"
                f"<td>{_bar(count, total)}</td>"
                f"<td style='width:64px;text-align:right'>{count}</td></tr>"
                for option, count in q["counts"].items())
            blocks.append(f"<div class='card'>{head}<table>{rows}</table></div>")
        else:
            # 文字／日期／時間題數不出東西來，就逐筆列出。
            answers = "".join(f"<li>{html.escape(str(a))}</li>" for a in q["answers"])
            body = (f"<ul style='margin:0;padding-left:20px'>{answers}</ul>" if answers
                    else "<p class='muted'>還沒有人回答這一題。</p>")
            blocks.append(f"<div class='card'>{head}{body}</div>")

    seats = ("不限名額" if data["seats_left"] is None
             else f"{data['seats_left']} / {form['capacity']}")
    return _private_page(f"表單 {form['title']}", f"""
<div class="card"><h2>{html.escape(form['title'])}
<span class="muted">{html.escape(form['slug'])}</span></h2>
<p class="muted"><span class="{cls}">{html.escape(label)}</span>
　{FORM_KIND_LABELS.get(form['kind'], html.escape(form['kind']))}
　<a href="/admin/forms">← 回表單清單</a></p></div>
<div class="stats">
<div class="stat"><b>{data['responses']}</b><span>總回覆數</span></div>
<div class="stat"><b>{data['submitted']}</b><span>正取／已送出</span></div>
<div class="stat"><b>{data['waitlisted']}</b><span>候補</span></div>
<div class="stat"><b>{seats}</b><span>剩餘名額</span></div></div>
{''.join(blocks) or "<div class='card'><div class='empty'><b>這份表單還沒有題目</b><span>沒有題目的表單不該開放收件——收到的回覆會是空的，而且永遠說不清當時問了什麼。<br>這一頁只看回覆；題目要到 <a href='/admin/form-setup'>表單設定</a> 找這份表單加。</span></div></div>"}""")
