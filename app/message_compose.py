"""讓人「直接寫一段圖文」，系統自動轉成 LINE 收得下的訊息。

後台原本的做法是填一堆欄位（標題填這格、內文填那格、按鈕再開一列），
問題不在麻煩，在於**填欄位的人看不到成品**——他要在腦中把七八個欄位
拼回一張卡片，拼錯了要等發出去才知道。這一層讓他改成寫一段東西：

    # 秋季保養提醒
    鞋墊用滿六個月了嗎？
    ![](https://example.com/a.jpg)
    [看保養方案](https://example.com/p)

寫的人看到的順序就是顧客看到的順序。

## 這一層在哪裡

    人寫的簡版標記  →  compose()  →  line_messages 的既有組裝函式  →  LINE payload

`app/line_messages.py` 管「這個形狀 LINE 收不收」，本模組管「人寫的東西
對得到哪一種形狀」。所有長度、按鈕數、URL 規則一律呼叫下層，
本模組不重抄任何一個數字——抄一份的下場是 LINE 改規則時只改到一邊。

## 為什麼不做通用 HTML 解析器

團隊 的原話是「圖文或是 HTML 的簡版編輯」。但 LINE 訊息沒有 HTML：
沒有粗體、沒有表格、沒有字級、沒有顏色。把 `<table>` 解析得再漂亮，
LINE 那頭也只能顯示成一團純文字。做通用解析器的真正代價不是工時，
是**把使用者的期待撐大然後讓他失望**——他會以為粗體有效，發給三千個人
之後才發現全是星號。

所以這裡的規則是：支援的標記少到一頁講得完，而且每一個都對得上
LINE 真的做得到的東西；做不到的當場列成警告，不安靜吃掉。

## 支援的標記（全部就這五個）

    # 標題                       這一段的標題（卡片標題／純文字的第一行）
    一般文字                     內文，一行一行往下接
    ![說明](https://…)          圖片（要自己占一整行）
    [按鈕文字](https://…)       按鈕（要自己占一整行）
    ---                         分段：下一則訊息，或輪播的下一張卡

## 怎麼選 LINE 的形式（`_messages_for` 的判斷理由）

    只有文字                → text
    圖＋文字                → image ＋ text 兩個 object 一次送出
    有按鈕                  → buttons template（圖文框）
    多段、每段都有按鈕      → carousel template（輪播，整組只佔 1 個 object）

圖文框需要「標題一行＋說明一行」（LINE 規定兩者都不能空）。只寫了一行字
加一個連結時湊不出來，這時降級成純文字並把網址列出來（在 LINE 裡一樣可以點），
同時發一條警告——不降級的話一個完全合理的寫法會寫不出訊息，
不警告的話人會以為自己做出了按鈕。

最後一條是省額度的關鍵：三張獨立圖文框是 3 個 object，同樣三張做成輪播
只有 1 個。單一 request 上限是 5 個 object 且多個 object 不加價
（docs/LINE-MESSAGE-QUOTA-RULES-20260904.md），所以「能併成輪播就併」
等於把 5 個位置省下來給別的東西。輪播併不成的時候（每張按鈕數不一樣、
或有一張超過 3 顆按鈕）會退回獨立卡片，並且**說出來**——
安靜退回會讓人以為省到了額度，其實沒有。

## 三個對外函式

    compose(markup)        → (messages, warnings)  主入口
    preview_text(messages) → str                   送出前給人看的預覽
    strip_html(raw)        → str                   把貼進來的 HTML 洗成簡版標記

`preview_text` 刻意從**組好的訊息**還原，而不是從原始標記重新排版：
預覽跟實際不一致比沒有預覽更糟——人會照著預覽按下送出。

純函式，不碰資料庫、不打網路。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from html import unescape
from html.parser import HTMLParser

from .line_messages import (
    CAROUSEL_BUTTONS_MAX,
    as_request,
    buttons_card,
    carousel_card,
    image_message,
    image_with_text,
    text_message,
)


class ComposeError(ValueError):
    """這段標記組不出訊息——當場退件。

    跟 line_messages.MessageError 分開，是因為兩者要修的地方不同：
    MessageError 是「內容超過 LINE 的限制」（改字數、減按鈕），
    ComposeError 是「這段標記寫得不完整」（補一行說明、把連結獨立一行）。
    兩者都是 ValueError，後台要嘛分開接、要嘛一起接 ValueError。

    沿用鄰居的態度：不自動補、不安靜略過。寫錯字的人正在螢幕前等回饋，
    這是他唯一一次能便宜地改掉錯誤的機會。
    """


# ---------------- 簡版標記的語法 ----------------

# 標題允許 # 到 ######，也允許 `#標題`（中文輸入法很少順手打空格）。
# 代價是 `#1 號商品` 會被當成標題——用一個標題換掉「打了 # 卻沒反應」的困惑，
# 後者比較常發生，而且比較難自己查出來。
_HEADING = re.compile(r"^\s{0,3}(#{1,6})\s*(.+?)\s*$")
_IMAGE = re.compile(r"^\s*!\[([^\]]*)\]\(\s*([^)\s]+)\s*\)\s*$")
_BUTTON = re.compile(r"^\s*\[([^\]]*)\]\(\s*([^)\s]+)\s*\)\s*$")
_DIVIDER = re.compile(r"^\s*-{3,}\s*$", re.MULTILINE)
# 圖片／按鈕沒有獨立成一行時的殘跡。抓到就警告，不猜他想幹嘛。
_INLINE_LINK = re.compile(r"\]\(")

# LINE 訊息沒有任何字體樣式。這些標記寫了會原樣顯示成符號，
# 而寫的人多半以為有效——所以每一個都要說出來。
_UNSUPPORTED_MARKS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"\*\*[^*\n]+\*\*|__[^_\n]+__"), "粗體（**文字**、__文字__）"),
    (re.compile(r"(?<!\*)\*[^*\s][^*\n]*\*(?!\*)"), "斜體（*文字*）"),
    (re.compile(r"~~[^~\n]+~~"), "刪除線（~~文字~~）"),
    (re.compile(r"`[^`\n]+`"), "行內程式碼（`文字`）"),
    (re.compile(r"^\s*\|.*\|\s*$", re.MULTILINE), "表格（| 欄 | 欄 |）"),
    (re.compile(r"^\s*>\s", re.MULTILINE), "引用區塊（> 文字）"),
]

_STYLE_WARNING = ("LINE 訊息沒有字體樣式，{what}會原樣顯示成符號。"
                  "要強調請換句話說，或用「◆」「【】」這類符號。")


# ---------------- 連結安全 ----------------

# `javascript:` 之類的協定要在比對前先把空白與控制字元清掉：
# `java\tscript:alert(1)` 在部分環境仍會執行，但字面上不以 javascript: 開頭。
_CONTROL = re.compile(r"[\s\x00-\x1f\x7f]")
_DANGEROUS_SCHEMES = ("javascript:", "vbscript:", "data:", "file:", "about:")


def _is_dangerous(url: str) -> bool:
    """這個網址是不是根本不該出現在訊息裡。

    後台使用者不是攻擊者，但他貼進來的東西可能是從別的網頁複製的，
    而那個網頁不是我們寫的。把外部貼進來的內容當敵意輸入處理，
    成本只有這幾行；不處理的話，一顆 `javascript:` 按鈕就是一個
    我們自己親手發給幾千個顧客的連結。
    """
    flat = _CONTROL.sub("", unescape(url or "")).lower()
    return flat.startswith(_DANGEROUS_SCHEMES)


def _warn(warnings: list[str], text: str) -> None:
    """同一種問題只講一次。

    一段標記裡有二十個 `**粗體**` 就吐二十條一樣的警告，等於沒有警告——
    人會直接把整塊捲過去。
    """
    if text not in warnings:
        warnings.append(text)


# ---------------- HTML → 簡版標記 ----------------

# 整段連內容一起丟掉的標籤。script/style 的內容不是給人看的文字，
# 留著只會在訊息裡出現一坨 JavaScript 原始碼。
_DROP_TAGS = {"script", "style", "noscript", "iframe", "object",
              "embed", "template", "svg", "head", "meta", "link"}
_HEADING_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
_BREAK_TAGS = {"p", "div", "br", "li", "tr", "td", "th",
               "section", "article", "blockquote", "pre", "ul", "ol"}
# LINE 做不到的排版。內容留著（那是人要說的話），但要說清楚樣式不會有。
_STYLE_TAGS = {"b": "粗體", "strong": "粗體", "i": "斜體", "em": "斜體",
               "u": "底線", "s": "刪除線", "del": "刪除線",
               "mark": "螢光標記", "code": "程式碼", "sup": "上標", "sub": "下標"}

_HTML_TAG = re.compile(r"<\s*/?\s*[A-Za-z][^>]*>")


class _HtmlToMarkup(HTMLParser):
    """把 HTML 洗成本模組的簡版標記。

    用 stdlib 的 HTMLParser 而不是正規表示式：正規表示式對付
    `<scr<script>ipt>`、屬性裡的 `>`、沒關的標籤這些東西一定會漏，
    而這裡處理的正是「從別處複製貼上」的內容，畸形 HTML 是常態不是例外。
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.warnings: list[str] = []
        self._skip_depth = 0          # 位於 script/style 之類要整段丟掉的區塊裡
        self._link: list | None = None  # [href, [文字片段]]，收集 <a> 的內文

    # -- 輸出 --------------------------------------------------
    def _emit(self, text: str) -> None:
        """正在收 <a> 的內文時，文字要進連結標籤而不是直接落地。"""
        if self._link is not None:
            self._link[1].append(text)
        else:
            self.parts.append(text)

    # -- 標籤 --------------------------------------------------
    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        values = {(k or "").lower(): (v or "") for k, v in attrs}

        # onclick / onerror 這類事件屬性：我們本來就只讀 href 與 src，
        # 其餘屬性全部落地不了，所以「移除」是自動的。仍然要講出來，
        # 因為貼進來的人可能以為那個互動會跟著過來。
        if any(k.startswith("on") for k in values):
            _warn(self.warnings, "原始 HTML 裡有 onclick 這類事件屬性，已移除——"
                                 "LINE 訊息不能執行任何程式。")

        if tag in _DROP_TAGS:
            self._skip_depth += 1
            if tag in ("script", "style", "noscript"):
                _warn(self.warnings,
                      f"原始 HTML 裡有 <{tag}>，整段（含內容）已移除。")
            return
        if self._skip_depth:
            return

        if tag == "hr":
            self.parts.append("\n---\n")
            return
        if tag == "img":
            self._image(values)
            return
        if tag == "a":
            self._link = [values.get("href", ""), []]
            return
        if tag in _STYLE_TAGS:
            _warn(self.warnings, _STYLE_WARNING.format(what=_STYLE_TAGS[tag]))
        if tag == "table":
            _warn(self.warnings, "LINE 訊息不支援表格，<table> 的內容會被拉平成一行行文字。"
                                 "欄位多的資料建議改放網頁連結。")
        if tag in _HEADING_TAGS:
            self.parts.append("\n# ")
        elif tag in _BREAK_TAGS:
            self._emit("\n")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in _DROP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth:
            return
        if tag == "a" and self._link is not None:
            self._close_link()
            return
        if tag in _HEADING_TAGS or tag in _BREAK_TAGS:
            self._emit("\n")

    def handle_data(self, data):
        if self._skip_depth:
            return
        self._emit(data)

    # -- 元素 --------------------------------------------------
    def _image(self, values: dict) -> None:
        src = (values.get("src") or "").strip()
        if not src:
            _warn(self.warnings, "有一張 <img> 沒有 src，已略過。")
            return
        if _is_dangerous(src):
            _warn(self.warnings, "有一張圖片的網址不是正常的 https 網址（例如 data: 或 "
                                 "javascript: 開頭），已移除。")
            return
        # alt 是別人網頁寫的字，可能含 ] 或換行，會把標記語法弄壞。
        alt = _CONTROL.sub(" ", values.get("alt", "")).replace("]", "").strip()
        self.parts.append(f"\n![{alt}]({src})\n")

    def _close_link(self) -> None:
        href, buffer = self._link
        self._link = None
        label = _CONTROL.sub(" ", "".join(buffer)).strip()
        href = href.strip()

        if not href or _is_dangerous(href):
            # 這裡中和而不是整份拒收：strip_html 的工作是「把別處貼來的東西洗乾淨」，
            # 遇到一顆髒連結就整份退件，人只會知道「不能用」而不知道要改哪裡。
            # 文字留著（那是他要說的話），連結拿掉，並且說明。
            # 注意：人自己在簡版標記裡手寫 javascript: 則是直接退件（見 _parse_segment）——
            # 那不是「洗乾淨」，那是他自己打的，當場退件才改得動。
            if href:
                _warn(self.warnings, f"連結「{label or href}」的網址是 {href.split(':')[0]}: 開頭，"
                                     "不是可以點的網頁，已改成純文字。")
            self.parts.append(label)
            return
        if not label:
            # 沒有文字的連結不能自己編一個按鈕名稱——編出來的字會直接發給顧客。
            # 退成純文字網址，資訊不遺失，也讓人知道要自己補按鈕文字。
            _warn(self.warnings, "有一個連結沒有文字，已改成純文字網址。"
                                 "要變成按鈕請補上按鈕文字。")
            self.parts.append(f"\n{href}\n")
            return
        self.parts.append(f"\n[{label}]({href})\n")

    def result(self) -> str:
        if self._link is not None:
            # 沒有關的 <a>（貼上時只複製到一半是常事）。不收尾的話，
            # 連結內的文字會留在暫存區裡直接消失——人只會看到訊息少了一段，
            # 完全不知道是被什麼吃掉的。
            self._close_link()
        text = "".join(self.parts)
        text = re.sub(r"[ \t]+\n", "\n", text)     # 行尾空白
        text = re.sub(r"\n{3,}", "\n\n", text)     # HTML 巢狀標籤會疊出一堆空行
        return text.strip()


def _html_to_markup(raw: str) -> tuple[str, list[str]]:
    parser = _HtmlToMarkup()
    parser.feed(raw)
    parser.close()
    return parser.result(), parser.warnings


def strip_html(raw: str, warnings: list[str] | None = None) -> str:
    """把貼進來的 HTML 轉成本模組的簡版標記。

    `<h1>`→`#`、`<img>`→`![]()`、`<a href>`→`[]()`、`<hr>`→`---`；
    `<b>` 這類 LINE 做不到的只留文字並記警告；`<script>`、事件屬性、
    `javascript:` 連結一律移除。

    warnings 傳一個 list 進來就能拿到說明（例如「粗體不會生效」）。
    不傳也能用——因為 `compose()` 本來就會自動偵測 HTML 並收下警告，
    這個函式主要是給後台「先看看洗成什麼樣」用的。
    """
    markup, found = _html_to_markup(raw or "")
    if warnings is not None:
        for item in found:
            _warn(warnings, item)
    return markup


# ---------------- 簡版標記 → 訊息 ----------------

@dataclass
class _Block:
    """一段（兩個 `---` 之間）的內容。"""

    title: str = ""
    lines: list[str] = field(default_factory=list)
    image: str = ""
    buttons: list[dict] = field(default_factory=list)

    @property
    def body(self) -> str:
        text = "\n".join(self.lines)
        return re.sub(r"\n{3,}", "\n\n", text).strip()

    def is_empty(self) -> bool:
        return not (self.title or self.body or self.image or self.buttons)


def _parse_segment(raw: str, index: int, warnings: list[str]) -> _Block:
    block = _Block()
    for line in raw.split("\n"):
        stripped = line.strip()

        image = _IMAGE.match(stripped)
        if image:
            url = image.group(2)
            if _is_dangerous(url):
                raise ComposeError(f"第 {index} 段的圖片網址「{url}」不是網頁位址，不能用。")
            if block.image:
                # 一則 image 訊息只放得下一張圖，圖文框的縮圖也只有一張。
                # 安靜丟掉第二張會讓人以為兩張都發出去了。
                _warn(warnings, f"第 {index} 段有不只一張圖，LINE 一段只放得下一張，"
                                "用了第一張。要放多張請用 --- 分成不同段。")
                continue
            block.image = url
            continue

        button = _BUTTON.match(stripped)
        if button:
            label, url = button.group(1).strip(), button.group(2)
            if _is_dangerous(url):
                # 人自己手寫的 javascript: 一律退件（跟 strip_html 的中和不同，
                # 理由見 _close_link）：這是他打的字，當場講他才改得動。
                raise ComposeError(
                    f"按鈕「{label}」的網址是 {url.split(':')[0]}: 開頭，不是可以點的網頁。"
                    "LINE 的按鈕只能開 https 網址。")
            block.buttons.append({"label": label, "url": url})
            continue

        heading = _HEADING.match(stripped)
        if heading:
            hashes, text = heading.group(1), heading.group(2)
            if len(hashes) > 1:
                _warn(warnings, "LINE 的卡片只有一層標題，## 與 # 效果一樣。")
            if block.title:
                # 第二個標題不丟掉，降級成內文——他寫的字還是他要說的話。
                _warn(warnings, f"第 {index} 段有不只一個標題，LINE 一段只有一個標題位置，"
                                "第二個之後會變成內文。")
                block.lines.append(text)
            else:
                block.title = text
            continue

        if _INLINE_LINK.search(stripped):
            _warn(warnings, "圖片與按鈕要各自占一整行，寫在句子中間的 [文字](網址) "
                            "會原樣顯示成文字。")
        for pattern, what in _UNSUPPORTED_MARKS:
            if pattern.search(stripped):
                _warn(warnings, _STYLE_WARNING.format(what=what))
        block.lines.append(stripped)
    return block


def _card_fields(block: _Block) -> tuple[str, str] | None:
    """圖文框需要的標題與內文；湊不出來回傳 None。

    LINE 的 buttons template 兩者都是必填。沒有 `# 標題` 時就拿第一行當標題，
    因為多數人會直接寫「秋季保養提醒」再換行寫說明——那第一行本來就是標題。

    真的只有一行字時回 None 而不是自己編一句：編出來的字會原樣發給顧客。
    由呼叫端決定退而求其次要怎麼做（見 `_message_for` 的降級）。
    """
    lines = [line for line in block.lines if line]
    if block.title:
        title, body_lines = block.title, lines
    elif lines:
        title, body_lines = lines[0], lines[1:]
    else:
        return None
    body = "\n".join(body_lines).strip()
    if not title or not body:
        return None
    return title, body


def _message_for(block: _Block, index: int, warnings: list[str]):
    """一段 → 一則（或一組）LINE 訊息。選擇理由見模組開頭。"""
    fields = _card_fields(block) if block.buttons else None
    if fields:
        return buttons_card(title=fields[0], body=fields[1], buttons=block.buttons,
                            image_url=block.image or None)

    # 沒有按鈕時，標題沒有獨立欄位可放，就當成內文的第一行——
    # 那正是純文字訊息裡「標題」本來的樣子。
    parts = [line for line in [block.title, block.body] if line]

    if block.buttons:
        # 有按鈕但湊不出「標題＋說明」（最常見：只寫了一行字加一個連結）。
        # 這裡降級成純文字並把網址直接列出來，而不是退件：
        #   退件會讓一個完全合理的寫法寫不出訊息；
        #   而純文字裡的網址在 LINE 裡本來就可以點，只是沒有按鈕的外觀。
        # 但一定要講出來——不講的話，人會以為自己做出了按鈕。
        _warn(warnings,
              f"第 {index} 段只有一行字（或只有圖），做不成有按鈕的圖文框——"
              "LINE 的圖文框規定標題和說明各要一行。這一段改成純文字，"
              "連結直接列在下面（在 LINE 裡一樣可以點）。"
              "想要真的按鈕，請補一行說明文字。")
        parts.extend(f"{b['label']}：{b['url']}" if b.get("label") else b["url"]
                     for b in block.buttons)

    text = "\n".join(parts).strip()
    if block.image and text:
        return image_with_text(block.image, text)
    if block.image:
        return image_message(block.image)
    return text_message(text)


def _messages_for(blocks: list[_Block], warnings: list[str]):
    """整組段落 → 訊息。能併成輪播就併，併不成要說出理由。"""
    if len(blocks) >= 2 and all(b.buttons for b in blocks):
        counts = {len(b.buttons) for b in blocks}
        fields = [_card_fields(b) for b in blocks]
        # LINE 規定輪播每張的按鈕數必須相同，每張最多 3 顆。
        # 這兩個限制的權威在 line_messages（那裡會擋、也會給人看得懂的訊息），
        # 這裡只用來決定「要不要走輪播這條路」。
        if len(counts) == 1 and max(counts) <= CAROUSEL_BUTTONS_MAX and all(fields):
            cards = []
            for (title, body), block in zip(fields, blocks):
                card = {"title": title, "body": body, "buttons": block.buttons}
                if block.image:
                    card["image_url"] = block.image
                cards.append(card)
            # LINE 不會拒收「有的張有圖、有的張沒有」的輪播，它會照發——
            # 然後每張卡的高度不一樣，滑過去像壞掉。不會被拒收的錯誤最難發現，
            # 因為測試環境一切正常，只有顧客看到那個歪掉的版面。
            if 0 < sum(1 for c in cards if "image_url" in c) < len(cards):
                _warn(warnings, "輪播裡有的卡片有圖、有的沒有，LINE 會照發但每張高度不一樣，"
                                "滑起來像壞掉。建議每張都放圖，或每張都不放。")
            return carousel_card(cards, alt_text=cards[0]["title"])
        if len(counts) > 1:
            reason = "每一段的按鈕數不一樣"
        elif max(counts) > CAROUSEL_BUTTONS_MAX:
            reason = f"有一段超過 {CAROUSEL_BUTTONS_MAX} 顆按鈕"
        else:
            reason = "有一段湊不出標題加說明"
        _warn(warnings, "這幾段本來可以合成一則輪播（整組只佔 1 個訊息位置），"
                        f"但{reason}，改成各自獨立（{len(blocks)} 個位置）。"
                        "每段都寫成「標題＋說明＋一樣多的按鈕」就能合併。")
    return [_message_for(block, index, warnings)
            for index, block in enumerate(blocks, start=1)]


def compose(markup: str) -> tuple[list[dict], list[str]]:
    """主入口：把一段簡版標記變成 LINE 訊息。

    回傳 `(messages, warnings)`：
        messages —— 可以直接送出的 message object 清單（已通過 5 個上限檢查）
        warnings —— 人看得懂的提醒清單，後台要顯示出來

    為什麼警告要跟訊息一起回傳而不是用 log 或例外：
        「粗體不會生效」不足以擋下送出（訊息本身是合法的），但一定要讓人知道。
        寫進 log 等於沒人看得到；丟例外則會擋掉一則本來可以送的訊息。
        回傳清單是唯一能讓後台把它顯示在送出鈕旁邊的做法。

    HTML 貼進來會自動先洗過（含 `<script>`、事件屬性、`javascript:` 連結），
    並且一定會留下一條警告——自動轉換若無聲無息，人就不知道自己的排版去哪了。
    """
    if not isinstance(markup, str):
        raise ComposeError(f"訊息內容要是一段文字，收到 {type(markup).__name__}。")

    warnings: list[str] = []
    text = markup
    if _HTML_TAG.search(text):
        _warn(warnings, "偵測到 HTML，已自動轉成簡版標記。"
                        "LINE 訊息沒有 HTML，版面（字體、顏色、表格）不會跟著過來。")
        text = strip_html(text, warnings)

    if not text.strip():
        raise ComposeError("沒有內容可以送。至少要寫一行字。")

    segments = _DIVIDER.split(text)
    blocks = []
    for index, segment in enumerate(segments, start=1):
        block = _parse_segment(segment, index, warnings)
        if not block.is_empty():
            blocks.append(block)
    if not blocks:
        raise ComposeError("沒有內容可以送——只有分隔線 --- 而沒有任何文字。")

    # as_request 負責把巢狀清單攤平，並擋住超過 5 個 object 的組合。
    # 那個上限與「拆成兩次要花兩則額度」的說明都在 line_messages，不在這裡重寫。
    return as_request(_messages_for(blocks, warnings)), warnings


# ---------------- 送出前的預覽 ----------------

def _preview_action(action: dict) -> str:
    label = action.get("label", "")
    if action.get("type") == "uri":
        return f"  ▸ {label} → {action.get('uri', '')}"
    if action.get("type") == "postback":
        return f"  ▸ {label}（按下回傳：{action.get('data', '')}）"
    if action.get("type") == "message":
        return f"  ▸ {label}（代顧客送出：{action.get('text', '')}）"
    return f"  ▸ {label}"


def _preview_column(column: dict) -> list[str]:
    out = []
    if column.get("thumbnailImageUrl"):
        out.append(f"[圖片] {column['thumbnailImageUrl']}")
    if column.get("title"):
        out.append(column["title"])
    if column.get("text"):
        out.append(column["text"])
    out.extend(_preview_action(a) for a in column.get("actions") or [])
    return out


def _preview_one(number: int, message: dict) -> list[str]:
    kind = message.get("type")
    if kind == "text":
        out = [f"第 {number} 則・文字", message.get("text", "")]
    elif kind == "image":
        out = [f"第 {number} 則・圖片", f"[圖片] {message.get('originalContentUrl', '')}"]
    elif kind == "template":
        template = message.get("template") or {}
        if template.get("type") == "carousel":
            columns = template.get("columns") or []
            out = [f"第 {number} 則・輪播（{len(columns)} 張）",
                   f"（通知列顯示：{message.get('altText', '')}）"]
            for position, column in enumerate(columns, start=1):
                out.append(f"── 第 {position} 張 ──")
                out.extend(_preview_column(column))
        else:
            out = [f"第 {number} 則・圖文框",
                   f"（通知列顯示：{message.get('altText', '')}）"]
            out.extend(_preview_column(template))
    else:
        out = [f"第 {number} 則・{kind}"]

    quick = message.get("quickReply")
    if isinstance(quick, dict):
        labels = [item.get("action", {}).get("label", "")
                  for item in quick.get("items") or []]
        out.append("  快速回覆：" + "／".join(labels))
    return out


def preview_text(messages) -> str:
    """把組好的訊息還原成人看得懂的純文字，給後台在送出前顯示。

    刻意從 `compose()` 的產物還原，不從原始標記重新排版：
    後台的人會照著預覽按下送出，所以預覽跟實際不一致，比沒有預覽更糟——
    沒有預覽他至少知道自己在賭，看到假預覽他會以為自己確認過了。

    也因此這裡把每一個會發出去的欄位都印出來：圖片網址、通知列文字、
    每顆按鈕連到哪。通知列文字（altText）特別容易被忘記，
    而顧客在點開訊息之前，看到的只有那一行。
    """
    blocks = []
    for number, message in enumerate(as_request(messages), start=1):
        blocks.append("\n".join(line for line in _preview_one(number, message)))
    return "\n\n".join(blocks)
