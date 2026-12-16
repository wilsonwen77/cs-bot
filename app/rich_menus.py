"""圖文選單（Rich Menu）的資料層與 LINE API 呼叫。

圖文選單是顧客打開聊天室就看到的那塊按鈕區。它同時是兩件事：

    **顧客最常按的入口。**沒有人會打字問「有什麼優惠」，但六格按鈕擺在那裡，
    按下去只要一根手指。這個系統到目前為止的每一條主動路徑（群發、旅程）
    都要花錢而且會打擾人；選單是唯一一條「顧客自己走過來」的路。

    **免費的興趣訊號來源。**按鈕走 postback，我們用 Reply 回應完全不計費，
    而 `app/channels/line_channel.py` 已經會把每一次 postback 記成
    `MENU_CLICK` 事件（`app/member_activity.record_menu_click`）——
    也就是說「他點過哪一顆」現在就是分眾條件，邊際成本是零。
    這也是本檔強制按鈕一律用 postback 的理由，見下面「為什麼不准用 message」。

---------------------------------------------------------------- 三個設計決定

**1. 先呼叫 LINE，成功了才寫資料庫。**

四個會改變狀態的動作（建立、上傳圖片、設為預設、刪除）順序完全一致：
先讓 LINE 那邊真的發生，拿到結果，再寫我們這邊。反過來寫（先寫、失敗就回滾）
在這裡是錯的，理由在「設為預設」上最清楚：

    先寫再呼叫：DB 說「這個選單已經上線了」，而 LINE 那趟其實失敗了。
                後台顯示綠燈，顧客看到的還是舊選單，沒有人會發現——
                直到有人問「為什麼我按不到新按鈕」。
    先呼叫再寫：LINE 成功、DB 寫失敗時，顧客看到新的、我們的紀錄還是舊的。
                一樣是不一致，但方向是「我們少知道一件事」而不是
                「我們以為做到了一件沒做到的事」。而且它會留 error log。

兩邊都會壞的時候，選會被發現的那一種壞法。

**但「會留 error log」不等於「會被發現」。**上面那段話漏掉了一件事：
LINE 成功、DB 失敗的那一刻，後台顯示的是**舊的預設**——一個看起來完全正常、
而且沒有任何記號的畫面。顧客手上已經是新選單了，後台說沒事。
沒有人會去查一個沒有症狀的畫面，於是那份 error log 只有在別人來抱怨之後
才會有人去讀。錯得看不出來，就等於沒有人在修。

所以三個作用在**既有選單**上的動作（上傳圖、設為預設、刪除）都改成三拍：

    1. 先自己提交一列「我正要做這件事」（`rich_menu_events`，stage=pending）。
    2. 呼叫 LINE。
    3. 在同一個交易裡改狀態，並把第 1 拍那一列標成 confirmed。

崩在 1 之前 → 什麼都沒發生。
LINE 拒絕   → 那一列標成 failed（標不動就留 pending，寧可多警告一次）。
崩在 3 中間 → 那一列留在 pending，後台清單頁把它顯示成「有一次操作沒有結果，
              請到 LINE 確認」——不一致從此是看得見的。

代價只是每個動作多一列事件（那張表本來就是為了留痕存在的）。
換到的是那條判準：**崩潰之後，後台顯示的東西要嘛是對的，要嘛看得出這裡有問題，
不會是一個看起來正常但其實錯的畫面。**

「建立」不走這條路，因為它走不了：`rich_menu_events.rich_menu_id` 指向的那一列
還不存在，第 1 拍無處可寫。它用的是另一種補救——LINE 建好了但 DB 寫不進去時，
回頭把 LINE 那個選單刪掉（見 `create_menu`）。這對建立是夠的：
一個還沒有底圖、也不是預設的選單，沒有任何顧客看得到它。

**2. 圖片規格在送出去之前就檢查完。**

LINE 對底圖的要求很硬：尺寸必須正好等於版型、格式只收 JPEG／PNG、
檔案不得超過 1 MB。不合格時 LINE 回的是一句英文的 400，
而使用者手上是一張 Photoshop 匯出的圖——那句話不會告訴他該改哪裡。
所以 `check_image` 在任何一趟 HTTP 之前就把圖看完，並且用人話說哪裡不對
（「這張圖是 2500×1440，需要 2500×1686，高度差 246 像素」）。
順帶的好處是：規格不合時我們一個 API 都沒打，也就不可能留下半套紀錄。

**3. 按鈕一律用 postback，不准用 message。**

LINE 的按鈕動作型別可以是 message（幫顧客「說」一句話）或 postback
（送一份只有我們看得到的資料）。這個檔案只產得出 postback，理由有兩條：

    message 會在顧客自己的對話裡憑空多出一句他沒有說過的話。那句話會被
    存進 messages、被算進對話紀錄、被客服在工作台上讀到——而它不是他說的。
    postback 走的是我們已經接好的那條線。`member_activity.parse_postback`
    看得懂 `action=xxx` 這個形狀，而每一顆按鈕的 data 都帶了
    action／menu／i 三個欄位，事後查得出「他按的是哪一個選單的第幾顆」。

第二條有機械化的保證：`_postback_data` 產出的每一串 data 都會當場拿去給
`member_activity.parse_postback` 讀一次，讀不出動作就拒絕建立。
一顆記不下來的按鈕，跟一顆不存在的按鈕價值相同。
"""
from __future__ import annotations

import json
import logging
import re
import struct
from dataclasses import dataclass

from . import member_activity

logger = logging.getLogger(__name__)

# LINE 的兩個網域。**選單本體與底圖不在同一個 host 上**——這是官方文件裡
# 最容易漏看的一行，而打錯 host 得到的是 404，看起來像「選單不存在」。
LINE_API = "https://api.line.me/v2/bot"
LINE_DATA_API = "https://api-data.line.me/v2/bot"


class RichMenuError(ValueError):
    """圖文選單的前置條件不成立，或 LINE 那頭拒絕了。

    訊息一律寫成「哪裡不對 ＋ 該怎麼改」，因為後台會把它原字顯示出來。
    這一層刻意不吞例外（與 `app/short_links.create` 同一個取捨）：
    這是有人按下按鈕的同步動作，失敗要讓按的人立刻知道——
    安靜失敗的話他會以為選單換好了，然後對著沒換的畫面找一個小時。

    `status` 帶的是 LINE 回的 HTTP 狀態碼（我們自己擋下來的則是 None）。
    有它才能讓呼叫端分辨「LINE 說找不到」與「LINE 說你沒權限」，
    而不必去比對錯誤訊息的字串——訊息是寫給人看的，隨時會被改寫。
    """

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


# ------------------------------------------------------------------ 版型

@dataclass(frozen=True)
class MenuSize:
    key: str
    width: int
    height: int
    label: str


# 只提供兩種版型。LINE 文件上還有 1200×810、800×540 等幾組，但它們是
# 同樣比例的縮小版，選了只會讓設計師多一次「我到底該存哪一個尺寸」的困惑，
# 而畫面上看起來一模一樣。少一個選項換來的是「圖片必須正好是這個尺寸」
# 這條規則講得完——而規則講得完，人才檢查得了。
SIZES = {
    "full": MenuSize("full", 2500, 1686, "大版 2500×1686（佔畫面約一半，放得下六格）"),
    "compact": MenuSize("compact", 2500, 843, "小版 2500×843（只有一排，比較不擋對話）"),
}
DEFAULT_SIZE = "full"

# 按鈕數 →（列, 欄）。寫成資料而不是一串 if：新增排法時只有一個地方要改。
#
# 小版（2500×843）配兩列時每一格只有 421 像素高，在手機上大約是一根手指的寬度，
# 按得到但很容易按錯隔壁。所以小版預設只建議一列——這是建議不是禁止，
# 因為「三格太少、想放四格」是真實需求，而擋掉它只會讓人去改程式。
_LAYOUTS = {1: (1, 1), 2: (1, 2), 3: (1, 3), 4: (2, 2), 6: (2, 3)}

# 底圖上限。LINE 寫的是「1 MB」，而 1 MB 可以讀成 1,000,000 或 1,048,576。
# 取小的那個：被我們擋下來的代價是「請把圖再壓小一點」，
# 被 LINE 擋下來的代價是一句英文 400 加上一次不知道為什麼失敗的上傳。
IMAGE_MAX_BYTES = 1_000_000

# 只收這兩種。判斷靠檔頭的魔術位元組，不靠副檔名也不靠瀏覽器送來的
# Content-Type——那兩個都是使用者那端說了算的字串，而一張改了副檔名的
# GIF 送出去，LINE 回的會是一句跟格式無關的錯誤。
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
JPEG_MAGIC = b"\xff\xd8\xff"
CONTENT_TYPES = {"png": "image/png", "jpeg": "image/jpeg"}

# 動作代號：會被寫進 postback data，也會變成 member_events.source 的一部分
# （`menu:coupon`）。限制成小寫英數與連字號，理由與 member_activity.MAX_ACTION
# 同源——這串字會被人手抄進貼標規則設定，抄不對的規則會安靜地對不到人。
ACTION_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,39}$")
SLUG_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")

# 按鈕文字上限。這串字不會顯示在畫面上（顧客看到的是底圖），
# 它只出現在無障礙朗讀與我們自己的後台，但 LINE 對 label 有 20 字元的限制。
MAX_LABEL = 20
MAX_CHAT_BAR = 14


# ---------------------------------------------------------------- 圖片檢查

@dataclass(frozen=True)
class ImageFacts:
    """一張圖被看出來的三件事。分開回是因為錯誤訊息要能指名道姓。"""

    fmt: str
    width: int
    height: int
    size_bytes: int

    @property
    def content_type(self) -> str:
        return CONTENT_TYPES[self.fmt]


def _png_dimensions(data: bytes) -> tuple[int, int]:
    """PNG 的寬高固定在 IHDR 區塊，也就是檔頭之後的第 16～24 個位元組。"""
    if len(data) < 24:
        raise RichMenuError("這個 PNG 檔只有幾個位元組，讀不到尺寸——檔案可能沒有上傳完整。")
    width, height = struct.unpack(">II", data[16:24])
    return width, height


def _jpeg_dimensions(data: bytes) -> tuple[int, int]:
    """JPEG 要一段一段跳過去找 SOF 標記，寬高就寫在那裡。

    刻意不用影像函式庫來解：這裡只需要讀檔頭的十幾個位元組，
    而把一張來路不明的圖交給解碼器展開，是一個用 1 MB 換掉幾 GB 記憶體的
    已知攻擊（decompression bomb）。這段程式從頭到尾沒有解開任何一個像素。
    """
    index = 2
    total = len(data)
    while index + 9 < total:
        if data[index] != 0xFF:
            # 標記一定以 0xFF 開頭。對不上代表這不是我們認得的 JPEG 結構。
            break
        marker = data[index + 1]
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
            index += 2
            continue
        length = struct.unpack(">H", data[index + 2:index + 4])[0]
        # SOF0～SOF15，扣掉 DHT(C4)／JPG(C8)／DAC(CC) 這三個不是影格開頭的。
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            height, width = struct.unpack(">HH", data[index + 5:index + 9])
            return width, height
        index += 2 + length
    raise RichMenuError("這個 JPEG 檔裡找不到尺寸資訊——檔案可能損毀或沒有上傳完整。")


def inspect_image(data: bytes) -> ImageFacts:
    """只看檔頭，回報格式與尺寸。看不懂就拋。

    獨立成純函式（不碰資料庫、不碰網路），理由與 `forms.validate_answers`
    相同：這是整個模組唯一在解析外來二進位資料的地方，要能被單獨測完。
    """
    if not data:
        raise RichMenuError("沒有收到圖片檔。請選一張底圖再送出。")
    if data.startswith(PNG_MAGIC):
        width, height = _png_dimensions(data)
        return ImageFacts("png", width, height, len(data))
    if data.startswith(JPEG_MAGIC):
        width, height = _jpeg_dimensions(data)
        return ImageFacts("jpeg", width, height, len(data))
    raise RichMenuError(
        "這個檔案不是 JPEG 也不是 PNG。LINE 的圖文選單只收這兩種格式——"
        "如果手上是 GIF、WebP 或 HEIC，請先另存成 PNG 再上傳。"
        "（判斷看的是檔案內容，改副檔名沒有用。）")


def check_image(data: bytes, size_key: str) -> ImageFacts:
    """底圖三項規格：尺寸、格式、檔案大小。任何一項不合就拋，一趟 API 都不打。

    三項一起檢查、而且**三句話都要說完**，不是遇到第一項就回。
    理由很實際：使用者改完尺寸再上傳一次，才發現檔案還太大，
    然後壓完再上傳一次，又發現格式不對——一次講完可以少兩趟。
    """
    size = SIZES.get(size_key)
    if size is None:
        raise RichMenuError(
            f"不認得的版型 {size_key!r}。可用的是：{'、'.join(SIZES)}。")

    facts = inspect_image(data)          # 格式與尺寸讀不出來時，這裡先拋
    problems: list[str] = []

    if (facts.width, facts.height) != (size.width, size.height):
        detail = f"這張圖是 {facts.width}×{facts.height}，需要 {size.width}×{size.height}"
        if facts.width == size.width:
            gap = abs(facts.height - size.height)
            detail += f"（寬度對了，高度差 {gap} 像素）"
        elif facts.height == size.height:
            gap = abs(facts.width - size.width)
            detail += f"（高度對了，寬度差 {gap} 像素）"
        problems.append(
            f"尺寸不對：{detail}。LINE 要求底圖與版型的像素完全相同，"
            "縮放或裁切都不行——按鈕的位置是用像素座標定義的，"
            "圖差一點點，顧客按到的就是隔壁那一格。")

    if facts.size_bytes > IMAGE_MAX_BYTES:
        problems.append(
            f"檔案太大：{facts.size_bytes / 1000:.0f} KB，上限是 "
            f"{IMAGE_MAX_BYTES // 1000} KB。"
            "圖文選單多半是色塊與文字，存成 PNG-8 或把 JPEG 品質調到 80 左右，"
            "通常就會少一半以上，而顧客看不出差別。")

    if problems:
        raise RichMenuError("這張底圖 LINE 不會收。" + "".join(f"\n・{p}" for p in problems))
    return facts


# ---------------------------------------------------------------- 按鈕與版面

def _postback_data(slug: str, action: str, index: int) -> str:
    """一顆按鈕的 postback data。

    形狀是 `action=coupon&menu=autumn-main&i=2`，三個欄位各有各的用途：

        action  唯一會進 member_events.source 的欄位（→ `menu:coupon`）。
                貼標規則問的是「他點過優惠類的按鈕嗎」，所以只有它進 source。
        menu    哪一個選單。同一個 action 可以出現在春季版與秋季版上，
                少了它就分不出「他是在哪一版按的」——而換版之後的點擊量比較
                正是最常被問的一個問題。
        i       第幾顆。同一個選單裡同一個 action 也可能放兩顆（左上一顆大的、
                右下一顆小的），要比較哪個位置比較好按就靠這個。

    menu 與 i 不進 source、只進 payload，理由見 `member_activity` 開頭：
    source 一旦長成 `menu:coupon:autumn:2`，每一條貼標規則都要去猜有幾層冒號。
    """
    return f"action={action}&menu={slug}&i={index}"


def _check_actionable(action: str, index: int) -> None:
    """點號分段裡不准有空段——`form.` 這種寫法存得進去，但永遠不會有反應。

    `ACTION_PATTERN` 只管字元集，所以 `form.` 通過。但點號簡寫的意思是
    「`form.<表單代號>`」，後面空著時通道層拆出來的代號是空字串，那顆按鈕
    不會啟動任何流程。品牌管理人少打一個字就會做出這種按鈕，而後台不會有
    任何異狀——這是「存進去了」與「有用」之間的差距。

    這條跟底下的 `_check_readable` 是同一件事的兩面：那邊擋「記不回來」，
    這邊擋「記得回來但永遠沒有反應」。**擋在建立的時候，不是等顧客按下去**——
    通道層再怎麼處理也只能決定「不啟動」，那顆按鈕已經在顧客的選單上了。

    刻意不 import `FORM_ACTION`／`LOTTERY_ACTION`（它們在 app/channels/），
    從這裡反向依賴通道層是分層倒置。用「空段」這個通則也順便涵蓋
    `a..b` 與日後任何新的 `xxx.<slug>` 簡寫。
    """
    if any(segment == "" for segment in action.split(".")):
        raise RichMenuError(
            f"第 {index + 1} 顆按鈕的動作代號 {action!r} 點號後面空著。"
            "這種寫法存得進去、顧客也按得下去，但按了不會有任何反應——"
            "要寫完整，例如 `form.sep-signup`。")


def _check_readable(data: str, action: str) -> None:
    """產出的 data 一定要能被我們自己的紀錄器讀回來。

    這一步不是形式檢查。`member_activity.parse_postback` 是實際會在
    顧客按下按鈕那一刻跑的那一支，讓它現在就讀一次，等於在建立選單的當下
    就確認「這顆按鈕按下去之後記得起來」。記不下來的按鈕與不存在的按鈕
    價值相同——差別只在前者會讓人以為自己有資料。
    """
    source, payload = member_activity.parse_postback(data)
    expected = member_activity.MENU_PREFIX + action
    if source != expected or payload.get("params", {}).get("menu") is None:
        raise RichMenuError(
            f"按鈕動作 {action!r} 產出的 postback 讀不回來（會被記成 {source!r}）。"
            "請改用小寫英數與連字號，例如 coupon、book-demo、faq。")


def build_areas(size_key: str, slug: str, buttons: list[dict]) -> list[dict]:
    """把「幾顆按鈕、各自叫什麼」變成 LINE 要的 areas 陣列。

    座標是自己算的等分格線，不開放讓人手填 bounds。手填的自由度換不到什麼——
    圖文選單的底圖本來就是照格子畫的——但它會帶來一整類查不出來的錯誤：
    兩格重疊時 LINE 收下不報錯，顧客按到的是先定義的那一格，
    而畫面上看起來完全正常。

    最後一欄與最後一列吃掉除不盡的餘數（2500 ÷ 3 = 833、833、834），
    這樣整張圖每一個像素都屬於某一格。差那一兩個像素的縫在手機上真的按得到，
    而按在縫裡的結果是什麼都不會發生——那是最讓人以為「壞掉了」的一種手感。
    """
    size = SIZES.get(size_key)
    if size is None:
        raise RichMenuError(f"不認得的版型 {size_key!r}。可用的是：{'、'.join(SIZES)}。")
    if not buttons:
        raise RichMenuError("圖文選單至少要有一顆按鈕，不然它只是一張擋住對話的圖。")
    layout = _LAYOUTS.get(len(buttons))
    if layout is None:
        raise RichMenuError(
            f"目前排得出來的按鈕數是 {'、'.join(str(n) for n in sorted(_LAYOUTS))} 顆，"
            f"收到 {len(buttons)} 顆。")

    rows, cols = layout
    areas = []
    for index, button in enumerate(buttons):
        label = str(button.get("label") or "").strip()
        action = str(button.get("action") or "").strip().lower()
        if not label:
            raise RichMenuError(f"第 {index + 1} 顆按鈕沒有名稱。")
        if not ACTION_PATTERN.match(action):
            raise RichMenuError(
                f"第 {index + 1} 顆按鈕的動作代號 {action or '（空白）'!r} 不合格式："
                "只能用小寫英文、數字與 - _ .，開頭要是英文或數字，最長 40 字。")
        data = _postback_data(slug, action, index)
        _check_actionable(action, index)
        _check_readable(data, action)

        row, col = divmod(index, cols)
        x = size.width * col // cols
        y = size.height * row // rows
        # 右邊界／下邊界用「下一格的起點」算，餘數自然落在最後一格身上。
        right = size.width if col == cols - 1 else size.width * (col + 1) // cols
        bottom = size.height if row == rows - 1 else size.height * (row + 1) // rows
        # 型別寫死 postback（檔頭第 3 點）。刻意不帶 displayText：
        # 帶了它，LINE 一樣會在顧客的對話裡顯示一句他沒說過的話——
        # 那正是我們避開 message 型別的原因，從另一個欄位繞回來一樣不行。
        areas.append({
            "bounds": {"x": x, "y": y, "width": right - x, "height": bottom - y},
            "action": {"type": "postback", "label": label[:MAX_LABEL], "data": data},
        })
    return areas


def menu_body(name: str, chat_bar_text: str, size_key: str, areas: list[dict]) -> dict:
    """送給 LINE 的選單定義。`selected` 固定 False——預設收合。

    展開的選單會擋掉約一半的對話畫面。第一次進來的顧客看到的應該是
    「有人在跟我說話」，不是「一整片按鈕」；要用選單的人自己會點開那條橫桿。
    """
    size = SIZES[size_key]
    return {
        "size": {"width": size.width, "height": size.height},
        "selected": False,
        "name": name[:300],
        "chatBarText": chat_bar_text[:MAX_CHAT_BAR],
        "areas": areas,
    }


# ------------------------------------------------------------- 官方帳號座標

def _as_dict(value) -> dict:
    """asyncpg 對 JSONB 可能回 dict 也可能回 str，兩種都要能吃。"""
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


_LINE_ACCOUNTS = """
    SELECT id, label, credentials
      FROM tenant_channels
     WHERE tenant_id = $1 AND kind = 'line' AND is_active
     ORDER BY id
"""


async def accounts_for(pool, tenant_id: int) -> list[dict]:
    """這個品牌有哪些 LINE 官方帳號。後台的帳號選單、以及 token 解析都靠它。

    **永遠不回傳 channel_token 本身。**只回「有沒有設定」。
    憑證值一旦離開這一層，它就會出現在 HTML、在網址、在瀏覽器歷史、
    在某個人截圖給同事的畫面上——而 access token 換掉的成本是重新設定 webhook。
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(_LINE_ACCOUNTS, tenant_id)
    accounts = []
    for row in rows:
        creds = _as_dict(row["credentials"])
        accounts.append({
            "id": row["id"],
            "label": (row["label"] or "").strip(),
            "destination": creds.get("destination") or "",
            "has_token": bool(creds.get("channel_token")),
        })
    return accounts


async def account_token(pool, tenant_id: int, channel_account_id: int) -> str:
    """取出「這個品牌的這個官方帳號」的 access token。

    這一支是整個檔案裡最容易被寫錯、而且錯了最難發現的地方。
    偷懶的寫法是「拿這個品牌的第一個 LINE 通道」，它在只有一個帳號的品牌上
    永遠是對的——所以測試會綠、示範會成功、上線也不會有事，
    直到某個客戶開了第二個官方帳號。那時候的症狀是：後台顯示 A 帳號的選單
    換好了，而實際被換掉的是 B 帳號所有顧客的畫面。兩邊都不會報錯。

    所以：帳號座標對不上就拒絕，不猜。唯一允許不指定（傳 0）的情況是
    「這個品牌真的只有一個 LINE 帳號」——那時候沒有猜的空間。
    有兩個以上還傳 0，拒絕：`sql/026-multi-oa.sql` 之後，
    「第一個」不再是一個有意義的答案。
    """
    accounts = await accounts_for(pool, tenant_id)
    if not accounts:
        raise RichMenuError(
            "這個品牌還沒有接上任何 LINE 官方帳號，所以沒有地方可以掛圖文選單。"
            "請先到品牌設定頁把 LINE 通道接起來。")

    if channel_account_id:
        match = next((a for a in accounts if a["id"] == channel_account_id), None)
        if match is None:
            # 與「這個品牌沒有這個帳號」回同一句話：帳號 id 是流水號，
            # 分得出「存在但不是你的」與「不存在」的話，這裡就變成帳號探測器。
            raise RichMenuError(
                f"找不到編號 {channel_account_id} 的官方帳號，或它不屬於這個品牌。")
    elif len(accounts) > 1:
        names = "、".join(a["label"] or f"#{a['id']}" for a in accounts)
        raise RichMenuError(
            f"這個品牌有 {len(accounts)} 個 LINE 官方帳號（{names}），"
            "必須指定要對哪一個操作。圖文選單是一個帳號一份的，"
            "選錯的話被換掉的是另一群顧客的畫面。")
    else:
        match = accounts[0]

    async with pool.acquire() as conn:
        creds = _as_dict(await conn.fetchval(
            "SELECT credentials FROM tenant_channels WHERE id = $1 AND tenant_id = $2",
            match["id"], tenant_id))
    token = str(creds.get("channel_token") or "").strip()
    if not token:
        raise RichMenuError(
            f"官方帳號「{match['label'] or match['id']}」還沒有填 access token，"
            "所以呼叫不了 LINE。請先到品牌設定頁補上。")
    return token


# ------------------------------------------------------------- LINE API 呼叫
#
# 所有對外呼叫都走同一支 `call`，而且它是**參數**不是直接 import。
# 理由與 `app/broadcast_sender.send_campaign` 的 push 完全相同：
# 測試要能證明「規格不合的圖片一趟 API 都沒打」，而那句話只能用
# 「假的呼叫函式被呼叫了幾次」來證明——直接呼叫的話，我們只能相信註解。
# 順帶的好處是測試永遠打不到真的 LINE，也就動不到顧客看得到的畫面。


async def _real_call(method: str, url: str, *, token: str,
                     payload: dict | None = None, data: bytes | None = None,
                     content_type: str = "") -> dict:
    """真的打出去。非 2xx 一律轉成 RichMenuError。

    回應內容**不寫進 log**（沿用 `line_channel._post` 的處置）：
    LINE 的錯誤回應會原樣附上我們送過去的請求，而那裡面有 Authorization 標頭
    以外的一切——包含還沒公開的活動文案。log 是會被貼進工單的東西。
    """
    import httpx

    headers = {"Authorization": f"Bearer {token}"}
    if content_type:
        headers["Content-Type"] = content_type
    # 圖片上傳最久，給它比較長的時間；其餘用短逾時，讓後台不會卡著轉圈。
    timeout = 60 if data is not None else 15
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.request(method, url, headers=headers,
                                        json=payload, content=data)
    except Exception as exc:
        raise RichMenuError(
            f"連不上 LINE（{type(exc).__name__}）。這一次什麼都沒有改變，"
            "稍後再試一次即可。") from exc
    if resp.status_code >= 400:
        logger.error("LINE 圖文選單 API 失敗 %s %s status=%s（回應內容不寫入 log）",
                     method, url.rsplit("/", 1)[-1], resp.status_code)
        raise RichMenuError(_status_hint(resp.status_code), status=resp.status_code)
    if not resp.content:
        return {}
    try:
        body = resp.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {"data": body}


def _status_hint(status: int) -> str:
    """把 HTTP 狀態碼翻成「下一步該做什麼」。

    直接把 400 顯示給使用者等於什麼都沒說。這幾句是照 LINE 圖文選單端點
    實際會回的狀態碼寫的，每一句都指向一個具體動作。
    """
    hints = {
        400: "LINE 說這份選單設定不合法（400）。多半是按鈕座標超出底圖範圍，"
             "或聊天列文字超過 14 個字。",
        401: "LINE 不認得這個 access token（401）。多半是憑證換過了或貼錯行，"
             "請到品牌設定頁重新確認。",
        403: "這個 LINE 帳號沒有圖文選單的權限（403）。"
             "Messaging API 的官方帳號才有這個功能，LINE 官方帳號管理後台建立的沒有。",
        404: "LINE 那邊找不到這個選單（404）。它可能已經被別人從 LINE 官方後台刪掉了。",
        413: "檔案太大，LINE 直接拒收（413）。底圖上限是 1 MB。",
        429: "呼叫太頻繁，LINE 要求稍等（429）。等一分鐘再按一次即可，"
             "這一次沒有造成任何改變。",
    }
    if status in hints:
        return hints[status]
    if status >= 500:
        return f"LINE 那邊出了問題（{status}）。這一次什麼都沒有改變，稍後再試。"
    return f"LINE 拒絕了這次操作（HTTP {status}）。"


# ------------------------------------------------------------------ 資料存取

_INSERT = """
    INSERT INTO rich_menus
        (tenant_id, channel_account_id, slug, name, chat_bar_text,
         size_key, width, height, areas, line_rich_menu_id, created_by)
    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9::jsonb, $10, $11)
    RETURNING id
"""

_EVENT = """
    INSERT INTO rich_menu_events (rich_menu_id, tenant_id, event, actor, detail)
    VALUES ($1, $2, $3, $4, $5::jsonb)
"""

# 意圖那一列與一般事件是同一句 INSERT，差別只在要拿回 id 才標得動它。
_EVENT_RETURNING = _EVENT + " RETURNING id"

# 結案用 jsonb 合併而不是整份覆寫：當初寫進去的細節（檔案大小、richMenuId）
# 正是出事時第一個要看的東西，覆寫掉就沒了。
_SETTLE = "UPDATE rich_menu_events SET detail = detail || $2::jsonb WHERE id = $1"

# 同一個選單、同一種動作，先前那些沒有結果的紀錄一起結案。
# 「再做一次」正是我們在錯誤訊息裡要求的修復動作，所以它成功之後警告要收回去。
# 少了這一句，清單頁上會永遠掛著一條沒有人消得掉的警告——
# 而一條永遠亮著的警告，等於沒有警告。
# $4 傳 NULL＝這個選單身上全部的待確認都結案（只有「確定刪掉了」用得上：
# 選單都不在了，剩下的疑問沒有東西可以修）。
_SETTLE_STALE = """
    UPDATE rich_menu_events
       SET detail = detail || $3::jsonb
     WHERE rich_menu_id = $1
       AND id <> $2
       AND detail ->> 'stage' = 'pending'
       AND ($4::text IS NULL OR event = $4)
"""

# 一列事件的三種下場。存在 detail 裡而不是新開一欄，是因為欄位要改 schema，
# 而 schema 改動要另外一刀；detail 本來就是 JSONB，加一個鍵不動任何結構。
PENDING = "pending"      # 我們試過，但不知道結果——唯一需要人去看一眼的狀態
CONFIRMED = "confirmed"  # LINE 與我們這邊都完成了
FAILED = "failed"        # LINE 拒絕了，什麼都沒有改變

# 沒有結果的操作。後台清單頁靠這一句把「不一致」變成畫面上看得見的東西。
# JOIN 回 rich_menus 是為了直接給出選單名字——只給編號的話，
# 看到警告的人還要自己去對，而多一步就等於少一次真的去查。
_UNRESOLVED = """
    SELECT e.id, e.rich_menu_id, e.tenant_id, e.event, e.actor, e.occurred_at,
           m.name, m.slug, m.channel_account_id, m.line_rich_menu_id
      FROM rich_menu_events e
      JOIN rich_menus m ON m.id = e.rich_menu_id
     WHERE e.tenant_id = ANY($1::int[])
       AND e.detail ->> 'stage' = 'pending'
     ORDER BY e.occurred_at DESC
     LIMIT 100
"""

# 品牌牆寫在 WHERE 裡而不是「先查回來再比對」（沿用 member_tags 的寫法）：
# 帶了品牌而這個選單不屬於它時，這句回 0 列，呼叫端拿到 None，
# 「不是你的」與「查無此選單」對外是同一個結果。
_ONE = """
    SELECT id, tenant_id, channel_account_id, slug, name, chat_bar_text,
           size_key, width, height, areas, line_rich_menu_id,
           image_uploaded_at, image_bytes, image_format,
           is_default, created_by, created_at, deleted_at
      FROM rich_menus
     WHERE id = $1 AND ($2::int IS NULL OR tenant_id = $2)
"""

_LIST = """
    SELECT id, tenant_id, channel_account_id, slug, name, chat_bar_text,
           size_key, width, height, areas, line_rich_menu_id,
           image_uploaded_at, image_bytes, image_format,
           is_default, created_by, created_at, deleted_at
      FROM rich_menus
     WHERE tenant_id = ANY($1::int[])
       AND ($2::bool OR deleted_at IS NULL)
     ORDER BY tenant_id, channel_account_id, is_default DESC, created_at DESC
     LIMIT 300
"""

_HISTORY = """
    SELECT e.event, e.actor, e.detail, e.occurred_at
      FROM rich_menu_events e
     WHERE e.rich_menu_id = $1
     ORDER BY e.occurred_at DESC, e.id DESC
     LIMIT $2
"""


async def load_menu(pool, menu_id: int, *, tenant_id: int | None = None) -> dict | None:
    """一個選單的全部欄位。查無、或不屬於這個品牌，都回 None。"""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(_ONE, menu_id, tenant_id)
    return dict(row) if row else None


async def list_menus(pool, tenant_ids: list[int], *,
                     include_deleted: bool = False) -> list[dict]:
    """後台清單。預設不含已刪除的——它們只在單一選單的歷史裡有意義。"""
    if not tenant_ids:
        return []
    async with pool.acquire() as conn:
        rows = await conn.fetch(_LIST, tenant_ids, include_deleted)
    return [dict(r) for r in rows]


async def history(pool, menu_id: int, limit: int = 50) -> list[dict]:
    """這個選單身上發生過的事，新的在前。後台的「誰在什麼時候換上去的」讀這裡。

    `detail` 在這裡就轉成 dict，不留給呼叫端處理：asyncpg 沒註冊 JSONB codec 時
    回的是字串，而畫面那一側若忘了轉，`detail["stage"]` 會變成逐字元索引——
    那不會報錯，只會安靜地把每一列都判成「正常」。
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(_HISTORY, menu_id, limit)
    out = []
    for row in rows:
        item = dict(row)
        item["detail"] = _as_dict(item.get("detail"))
        out.append(item)
    return out


async def _record(conn, menu_id: int, tenant_id: int, event: str,
                  actor: str = "", detail: dict | None = None) -> None:
    await conn.execute(_EVENT, menu_id, tenant_id, event, actor or None,
                       json.dumps(detail or {}, ensure_ascii=False))


def stage_of(detail) -> str:
    """一列事件的下場：pending／confirmed／failed。

    沒有 stage 欄位的舊資料一律當成 confirmed。它們是在「意圖紀錄」這個做法
    之前寫下來的，那時候一列事件存在就代表事情已經做完了——
    把它們算成 pending 的話，升級的那一天後台會憑空長出一整排假警告，
    而一排假警告會讓人學會忽略這個警告。
    """
    return _as_dict(detail).get("stage") or CONFIRMED


async def _intent(pool, menu_id: int, tenant_id: int, event: str,
                  actor: str, detail: dict) -> int:
    """在呼叫 LINE 之前先留下「我正要做這件事」，回傳那一列的 id。

    它自己一個交易、當場提交，**不能**跟後面的狀態變更包在一起：
    包在一起的話它會跟著回滾，而回滾掉的意圖不會留下任何線索——
    那就退回成原本那個「看起來正常但其實錯了」的畫面。

    這一步失敗時整個動作就停在這裡，而且是對的：資料庫都寫不進去了，
    這時候還去呼叫 LINE 只會製造一個我們絕對記不下來的改變。
    """
    async with pool.acquire() as conn:
        return await conn.fetchval(
            _EVENT_RETURNING, menu_id, tenant_id, event, actor or None,
            json.dumps({**detail, "stage": PENDING}, ensure_ascii=False))


async def _settle(conn, event_id: int, stage: str, extra: dict | None = None) -> None:
    """把意圖那一列結案。收 conn 而不是 pool，因為成功的那一次必須與
    狀態變更在**同一個交易**裡——分開兩個交易的話，中間又多一個裂縫。"""
    await conn.execute(_SETTLE, event_id,
                       json.dumps({**(extra or {}), "stage": stage},
                                  ensure_ascii=False))


async def _clear_stale(conn, menu_id: int, keep_id: int,
                       event: str | None = None) -> None:
    """把這個選單先前那些「不知道結果」的紀錄一併結案。

    只在**這一次真的做完了**的交易裡呼叫：這一次成功本身就是證據——
    重按一次是我們要求的修復，做到了就該把警告收掉。
    """
    await conn.execute(_SETTLE_STALE, menu_id, keep_id,
                       json.dumps({"stage": CONFIRMED, "resolved_by": keep_id},
                                  ensure_ascii=False), event)


async def _abandon(pool, event_id: int, reason: str) -> None:
    """LINE 那趟失敗了，把意圖標成「沒有發生」。

    這裡吞掉例外：此刻正在處理 LINE 的失敗，再拋一次會蓋掉使用者真正需要看到的
    那句話（同 `_rollback_remote` 的取捨）。標不動的話那一列留在 pending，
    後台會多警告一次——多警告一次的代價是有人去 LINE 看一眼，
    少警告一次的代價是沒有人知道要去看。
    """
    try:
        async with pool.acquire() as conn:
            await _settle(conn, event_id, FAILED, {"reason": reason[:200]})
    except Exception:
        logger.error("圖文選單意圖 %s 標記失敗狀態時也失敗了，它會留在待確認清單上",
                     event_id, exc_info=True)


async def unresolved(pool, tenant_ids: list[int]) -> list[dict]:
    """有意圖、沒有結果的操作。這是「不一致看得見」的那個出口。

    回傳的每一列都代表一次「我們對 LINE 做了什麼，但不知道成功了沒有」。
    正確的處理是人去 LINE 官方後台看一眼，然後把該做的動作重做一次——
    三個動作都是可以重做的（重設同一個預設、重傳同一張圖、重刪同一個選單）。

    刻意**不**排除「剛剛才寫下、現在還在呼叫 LINE」的那幾秒：那幾秒裡別人打開
    清單頁，確實會看到一筆待確認，而那句話當下是真的——我們的確還不知道結果。
    加一個「幾秒內不算」的寬限窗，換到的是那幾秒的安靜，賠掉的是
    真正的半成功在最前面那段時間看不見；而人最可能重新整理的時機正是那段時間。
    """
    if not tenant_ids:
        return []
    async with pool.acquire() as conn:
        rows = await conn.fetch(_UNRESOLVED, tenant_ids)
    return [dict(r) for r in rows]


# ------------------------------------------------------------------ 建立

async def create_menu(pool, *, tenant_id: int, channel_account_id: int,
                      slug: str, name: str, chat_bar_text: str,
                      buttons: list[dict], token: str,
                      size_key: str = DEFAULT_SIZE, created_by: str = "",
                      call=None) -> int:
    """建一個選單。回傳我們這邊的 id。

    順序：**全部驗完 → 呼叫 LINE → 寫資料庫**（檔頭第 1 點）。

    最後一段的補償刪除是這一支唯一的例外處理：LINE 已經建好、我們卻寫不進去時，
    LINE 那邊會留下一個沒有人管得到的選單（它不會自己消失，而且會佔用
    每個帳號 1000 個的額度）。所以回頭把它刪掉，刪不掉就把 richMenuId 印進
    error log——那串 id 是之後唯一能手動清掉它的線索。
    """
    call = call or _real_call
    slug = (slug or "").strip().lower()
    name = (name or "").strip()
    chat_bar_text = (chat_bar_text or "").strip()

    if not SLUG_PATTERN.match(slug):
        raise RichMenuError(
            "選單代號只能用小寫英文、數字與 - _，開頭要是英文或數字，最長 40 字。"
            "它會被寫進每一顆按鈕的 postback，所以建立之後不能改。")
    if not name:
        raise RichMenuError("選單要有名字——之後在清單裡要認得出是哪一個。")
    if not chat_bar_text:
        raise RichMenuError("聊天列文字不能空白：那是選單收起來時顧客唯一看得到的提示。")
    if len(chat_bar_text) > MAX_CHAT_BAR:
        raise RichMenuError(
            f"聊天列文字最多 {MAX_CHAT_BAR} 個字，現在有 {len(chat_bar_text)} 個。")
    if size_key not in SIZES:
        raise RichMenuError(f"不認得的版型 {size_key!r}。可用的是：{'、'.join(SIZES)}。")

    areas = build_areas(size_key, slug, buttons)
    body = menu_body(name, chat_bar_text, size_key, areas)

    result = await call("POST", f"{LINE_API}/richmenu", token=token, payload=body,
                        content_type="application/json")
    line_id = str(result.get("richMenuId") or "").strip()
    if not line_id:
        raise RichMenuError(
            "LINE 收下了這份選單卻沒有回 richMenuId，我們因此接不住它。"
            "請到 LINE 官方後台確認是否多了一個沒有名字的選單。")

    size = SIZES[size_key]
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                menu_id = await conn.fetchval(
                    _INSERT, tenant_id, channel_account_id, slug, name, chat_bar_text,
                    size_key, size.width, size.height,
                    json.dumps(areas, ensure_ascii=False), line_id, created_by)
                await _record(conn, menu_id, tenant_id, "created", created_by,
                              {"line_rich_menu_id": line_id, "buttons": len(areas),
                               "size_key": size_key})
    except Exception as exc:
        await _rollback_remote(call, line_id, token)
        if "rich_menus_slug_idx" in str(exc):
            raise RichMenuError(
                f"這個品牌已經有代號 {slug!r} 的選單了。代號要唯一，"
                "因為顧客按下按鈕時我們是靠它認出是哪一個選單的。") from exc
        raise RichMenuError(
            "選單在 LINE 那邊建好了，但我們這邊沒有記下來，所以已經把它撤回。"
            "請再試一次；若連續失敗請看伺服器記錄。") from exc

    logger.info("建立圖文選單 tenant=%s account=%s slug=%s menu=%s",
                tenant_id, channel_account_id, slug, menu_id)
    return menu_id


async def _rollback_remote(call, line_id: str, token: str) -> None:
    """補償刪除。失敗只留 log——這時候已經在處理另一個例外了，
    再拋一次會把真正的原因蓋掉，而使用者需要看到的是原本那一個。"""
    try:
        await call("DELETE", f"{LINE_API}/richmenu/{line_id}", token=token)
    except Exception:
        logger.error(
            "圖文選單建立後寫入失敗，且撤回也失敗：LINE 上留下了孤兒選單 %s，"
            "請手動刪除（這串 id 是唯一的線索）", line_id, exc_info=True)


# ------------------------------------------------------------------ 上傳圖片

async def upload_image(pool, menu_id: int, data: bytes, *,
                       tenant_id: int, token: str, actor: str = "", call=None) -> dict:
    """上傳底圖。**圖片規格在任何一趟 HTTP 之前就檢查完**（檔頭第 2 點）。

    可以重複上傳：換一張圖不必重建選單，LINE 會直接覆蓋。這也是為什麼
    這一支不檢查「是不是已經有圖了」——換圖是正常操作，而且比重建安全，
    因為重建會產生新的 richMenuId，已經設為預設的那一個就要再設一次。
    """
    call = call or _real_call
    menu = await load_menu(pool, menu_id, tenant_id=tenant_id)
    if menu is None or menu["deleted_at"] is not None:
        raise RichMenuError("找不到這個選單，或它已經被刪掉了。")

    facts = check_image(data, menu["size_key"])

    # 三拍的第一拍（檔頭第 1 點）。這一支的半成功長這樣：圖已經在 LINE 上，
    # 我們這邊還寫著「還缺底圖」。多數時候只是白重傳一次，
    # 但這個選單**如果正好是預設**，顧客手上的畫面在那一刻就已經換了，
    # 而後台會說它連上線資格都沒有。
    intent_id = await _intent(pool, menu_id, menu["tenant_id"], "image_uploaded",
                              actor, {"bytes": facts.size_bytes, "format": facts.fmt,
                                      "width": facts.width, "height": facts.height})
    try:
        await call("POST",
                   f"{LINE_DATA_API}/richmenu/{menu['line_rich_menu_id']}/content",
                   token=token, data=data, content_type=facts.content_type)
    except Exception as exc:
        await _abandon(pool, intent_id, f"{type(exc).__name__}: {exc}")
        raise

    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "UPDATE rich_menus SET image_uploaded_at = NOW(), image_bytes = $2,"
                    " image_format = $3 WHERE id = $1",
                    menu_id, facts.size_bytes, facts.fmt)
                await _settle(conn, intent_id, CONFIRMED)
                await _clear_stale(conn, menu_id, intent_id, "image_uploaded")
    except Exception as exc:
        logger.error("圖文選單底圖已經上傳到 LINE 但我們沒有記下來 menu=%s richMenuId=%s",
                     menu_id, menu["line_rich_menu_id"], exc_info=True)
        raise RichMenuError(
            "底圖已經送到 LINE 了，但我們這邊沒有記下來。清單頁會把這個選單標成"
            "「有一次操作沒有結果」——重新上傳同一張圖就會把紀錄補上，"
            "重傳不會有任何額外後果。") from exc
    logger.info("上傳圖文選單底圖 menu=%s bytes=%s", menu_id, facts.size_bytes)
    return {"format": facts.fmt, "width": facts.width, "height": facts.height,
            "bytes": facts.size_bytes}


# ------------------------------------------------------------------ 設為預設

async def set_default(pool, menu_id: int, *, tenant_id: int, token: str,
                      actor: str = "", call=None) -> dict:
    """把這個選單掛給該官方帳號的**所有**顧客。

    這是整個模組唯一一個會立刻改變顧客畫面的動作，而且不可逆：
    LINE 沒有「還原上一個預設」這種東西，舊的在同一秒就被換下來了。
    要復原只能再把舊的設一次——前提是舊的還沒被刪掉。

    兩道前置檢查都是為了避免「換上去之後才發現不能用」：

        沒有底圖的選單 LINE 會拒收，而錯誤訊息不會說是因為缺圖。
        已經是預設的就直接回，不重打一次 API——重打不會出錯，
        但會在歷史上多一筆看起來像「有人換過」的紀錄，而那會誤導稽核。

    寫入端刻意用一個交易把「舊的取消」與「新的設上」包在一起：
    中間斷掉的話，唯一索引會擋住第二次 UPDATE（同一個帳號兩個預設），
    於是這一列會失敗回滾，而不是留下一份自相矛盾的紀錄。

    **這一支是三拍那條規則最重要的地方**（檔頭第 1 點）。這裡的半成功
    ——LINE 換好了、我們的交易掛掉——是整個模組唯一一個「顧客已經看到新畫面、
    後台卻顯示舊預設」的狀態。它沒有任何症狀：清單頁上那個綠色的「使用中」
    指著錯的那一個，而人會照著它做決定（例如放心地把新的那個刪掉）。
    所以呼叫 LINE 之前先提交一列 pending，交易成功時才把它標成 confirmed。
    """
    call = call or _real_call
    menu = await load_menu(pool, menu_id, tenant_id=tenant_id)
    if menu is None or menu["deleted_at"] is not None:
        raise RichMenuError("找不到這個選單，或它已經被刪掉了。")
    if menu["image_uploaded_at"] is None:
        raise RichMenuError(
            "這個選單還沒有底圖，不能上線。顧客看到的整塊區域就是那張圖——"
            "沒有圖的話按鈕在哪裡沒有人知道，所以 LINE 也不會接受。")
    if menu["is_default"]:
        return {"changed": False, "replaced": None}

    # 第一拍：意圖。這一列同時就是最後那筆 set_default 事件——
    # 不另外再記一筆，否則歷史上會出現兩筆看起來像「換過兩次」的紀錄。
    intent_id = await _intent(pool, menu_id, menu["tenant_id"], "set_default", actor,
                              {"channel_account_id": menu["channel_account_id"],
                               "line_rich_menu_id": menu["line_rich_menu_id"]})
    try:
        await call("POST", f"{LINE_API}/user/all/richmenu/{menu['line_rich_menu_id']}",
                   token=token)
    except Exception as exc:
        # LINE 拒絕＝顧客畫面沒有變，這一列標成 failed 就結案了。
        await _abandon(pool, intent_id, f"{type(exc).__name__}: {exc}")
        raise

    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                # 同一個品牌的同一個官方帳號，先把舊的那一個取消掉。
                # 範圍一定要同時帶 channel_account_id：只用 tenant_id 的話，
                # 換 A 帳號的選單會把 B 帳號的預設也一起清成「沒有預設」，
                # 而 B 帳號的顧客畫面其實一點都沒變——紀錄會開始說謊。
                previous = await conn.fetchrow(
                    "UPDATE rich_menus SET is_default = FALSE"
                    " WHERE tenant_id = $1 AND channel_account_id = $2"
                    "   AND is_default AND deleted_at IS NULL AND id <> $3"
                    " RETURNING id, name, slug",
                    menu["tenant_id"], menu["channel_account_id"], menu_id)
                await conn.execute(
                    "UPDATE rich_menus SET is_default = TRUE WHERE id = $1", menu_id)
                if previous is not None:
                    await _record(conn, previous["id"], menu["tenant_id"],
                                  "unset_default", actor,
                                  {"replaced_by": menu_id,
                                   "replaced_by_slug": menu["slug"]})
                await _settle(conn, intent_id, CONFIRMED,
                              {"replaced": dict(previous) if previous else None})
                await _clear_stale(conn, menu_id, intent_id, "set_default")
    except Exception as exc:
        # 這裡刻意**不做補償**（不把舊的那一個再設回去）。理由是這個動作
        # 沒有安全的補償：舊的可能已經被刪、也可能根本不存在，而且補償本身
        # 又是一趟會失敗的 LINE 呼叫——補償失敗時，狀態會比現在更難說明。
        # 留下的是一列 pending：顧客看到的是新的（那本來就是人要的結果），
        # 後台看得到「這一次沒有結果，去確認」，而重按一次就把紀錄補上了。
        logger.error("圖文選單已經在 LINE 換成 %s，但我們這邊沒有寫成功 "
                     "menu=%s tenant=%s——顧客看到的已經是新的選單",
                     menu["line_rich_menu_id"], menu_id, menu["tenant_id"],
                     exc_info=True)
        raise RichMenuError(
            "LINE 那邊已經換過去了——顧客現在看到的就是這個新選單——"
            "但我們這邊沒有記下來，所以清單頁顯示的預設還是舊的那一個。"
            "請再按一次「設為預設」把紀錄補上：顧客看到的畫面不會再變一次，"
            "因為它已經是這一個了。") from exc

    logger.info("圖文選單設為預設 menu=%s tenant=%s account=%s by=%s",
                menu_id, menu["tenant_id"], menu["channel_account_id"], actor or "-")
    return {"changed": True,
            "replaced": dict(previous) if previous is not None else None}


# ------------------------------------------------------------------ 刪除

async def delete_menu(pool, menu_id: int, *, tenant_id: int, token: str,
                      actor: str = "", call=None) -> None:
    """從 LINE 刪掉，我們這邊留一列標記時間（軟刪）。

    **目前正在用的那一個刪不掉。**刪掉預設選單的後果是顧客的聊天室底下
    突然空一塊，而且沒有任何一個地方會提醒你——要換掉它，正確的順序是
    先把新的設為預設，舊的自然就不是預設了，那時候才刪得掉。

    LINE 回 404 當成「本來就不在了」繼續往下走：那多半是有人從 LINE 官方後台
    手動刪過。這時候硬要報錯，只會讓那一列永遠卡在我們的清單上刪不掉。
    """
    call = call or _real_call
    menu = await load_menu(pool, menu_id, tenant_id=tenant_id)
    if menu is None:
        raise RichMenuError("找不到這個選單。")
    if menu["deleted_at"] is not None:
        return                      # 冪等：重複刪除不是錯誤
    if menu["is_default"]:
        raise RichMenuError(
            f"「{menu['name']}」是這個官方帳號現在使用中的選單，不能直接刪。"
            "請先把另一個選單設為預設，換掉它之後再刪——"
            "直接刪掉的話，顧客的聊天室下方會空出一塊，而且不會有任何提示。")

    # 第一拍：意圖。這一支的半成功是「LINE 上已經沒有了，我們的清單上還有」——
    # 顧客畫面不會變（使用中的刪不掉），但後台會顯示一個實際上不存在的選單，
    # 而下一個人對它按任何動作都會拿到 404。
    intent_id = await _intent(pool, menu_id, menu["tenant_id"], "deleted", actor,
                              {"line_rich_menu_id": menu["line_rich_menu_id"]})

    already_gone = False
    try:
        await call("DELETE", f"{LINE_API}/richmenu/{menu['line_rich_menu_id']}",
                   token=token)
    except Exception as exc:
        # 比對狀態碼而不是錯誤訊息裡的字串：那句訊息是寫給人看的，
        # 有人把「404」改成「找不到」的那一天，這個分支會安靜地失效。
        if getattr(exc, "status", None) != 404:
            await _abandon(pool, intent_id, f"{type(exc).__name__}: {exc}")
            raise
        already_gone = True

    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "UPDATE rich_menus SET deleted_at = NOW() WHERE id = $1", menu_id)
                await _settle(conn, intent_id, CONFIRMED,
                              {"already_gone_on_line": already_gone})
                # 傳 None：選單確定不在了，它身上其他的疑問已經沒有東西可以修，
                # 留著只會讓清單頁掛一條永遠消不掉的警告。
                await _clear_stale(conn, menu_id, intent_id, None)
    except Exception as exc:
        logger.error("圖文選單已經從 LINE 刪掉但我們沒有記下來 menu=%s richMenuId=%s",
                     menu_id, menu["line_rich_menu_id"], exc_info=True)
        raise RichMenuError(
            "LINE 那邊已經刪掉了，但我們這邊還留著這一列，所以清單上仍然看得到它。"
            "清單頁會把它標成「有一次操作沒有結果」——再按一次刪除就會對齊，"
            "第二次刪除不會出錯（LINE 回的 404 會被當成「本來就不在了」）。") from exc
    logger.info("刪除圖文選單 menu=%s tenant=%s by=%s", menu_id, menu["tenant_id"],
                actor or "-")


# ------------------------------------------------------------- LINE 那邊有什麼

async def line_menus(token: str, *, call=None) -> list[dict]:
    """LINE 目前實際存在的選單清單。

    用途只有一個：對帳。我們的紀錄與 LINE 的實況會漂移——有人從 LINE 官方後台
    建了或刪了東西、某次補償刪除失敗留下孤兒。後台把兩邊並排顯示，
    對不上的地方才看得出來。

    它**不是**清單頁的資料來源（那是 `list_menus`）。這一趟會失敗，
    而失敗時清單頁仍然要看得到東西——見 sql/034 檔頭第 3 點。
    """
    call = call or _real_call
    result = await call("GET", f"{LINE_API}/richmenu/list", token=token)
    menus = result.get("richmenus")
    return [m for m in menus if isinstance(m, dict)] if isinstance(menus, list) else []
