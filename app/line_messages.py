"""把要說的話組成 LINE 認得的訊息格式。

涵蓋一般推廣會用到的四種：
    純文字        text
    圖片＋文字     image ＋ text（兩個 message object，同一次送出）
    圖文框＋連結   buttons template（圖 ＋ 標題 ＋ 內文 ＋ 最多 4 個按鈕）
    多張輪播      carousel template（最多 10 張，每張最多 3 個按鈕）

為什麼是純函式、不打網路：訊息長相是最容易改壞的地方（少一個欄位、
按鈕多一個、標題長一個字），而這些錯誤在真的送出去之前很難發現。
組裝與發送分開，組裝就能被單元測試釘住每一條 LINE 的限制。

一次 request 最多 5 個 message object，而且官方明文
「Using multiple message objects doesn't increase the cost per message.」
（docs/LINE-MESSAGE-QUOTA-RULES-20260904.md）——所以圖片＋文字要在
同一次送出，那跟只發一則文字的成本一模一樣。分兩次發是白花一則額度。
"""
from __future__ import annotations

from urllib.parse import urlsplit

# 以下數字全部來自 LINE Messaging API 的官方限制，不是我們自己訂的。
MAX_MESSAGE_OBJECTS = 5      # 單一 request
MAX_TEXT_CHARS = 5000
TEMPLATE_TITLE_MAX = 40
TEMPLATE_TEXT_MAX = 60       # 有標題或縮圖時是 60；純文字模板才有 160
BUTTONS_MAX = 4              # buttons template
CAROUSEL_COLUMNS_MAX = 10
CAROUSEL_BUTTONS_MAX = 3     # 輪播每張最多 3 個
LABEL_MAX = 20
ALT_TEXT_MAX = 400


class MessageError(ValueError):
    """訊息組不出來——當場退件。

    這裡刻意不「自動截斷」超長的標題或多餘的按鈕：安靜截掉會讓人以為
    自己設定的東西發出去了，等到顧客那頭少了一顆按鈕才發現。
    """


def _check_url(url: str, what: str) -> str:
    """LINE 只收 https。http 連結不會報錯，它會安靜地不能點。"""
    url = (url or "").strip()
    if not url:
        raise MessageError(f"{what}沒有填連結。")
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.netloc:
        raise MessageError(f"{what}的連結必須是 https 開頭的完整網址，收到的是「{url}」。")
    return url


def _check_len(value: str, limit: int, what: str) -> str:
    value = (value or "").strip()
    if not value:
        raise MessageError(f"{what}不能空白。")
    if len(value) > limit:
        raise MessageError(f"{what}最多 {limit} 個字，收到 {len(value)} 個。")
    return value


def text_message(body: str) -> dict:
    return {"type": "text", "text": _check_len(body, MAX_TEXT_CHARS, "訊息內容")}


def image_message(image_url: str, preview_url: str | None = None) -> dict:
    """圖片訊息。preview 留空就用原圖——LINE 兩個欄位都要，不能只給一個。"""
    url = _check_url(image_url, "圖片")
    return {"type": "image", "originalContentUrl": url,
            "previewImageUrl": _check_url(preview_url or url, "圖片預覽")}


def image_with_text(image_url: str, body: str, preview_url: str | None = None) -> list[dict]:
    """圖片＋文字：兩個 object 一次送出。

    順序是圖在前、字在後——顧客的視線先被圖抓住，再讀說明。
    這兩個 object 一起送的成本與只送一則相同（見模組開頭）。
    """
    return [image_message(image_url, preview_url), text_message(body)]


def _action(label: str, url: str | None = None, data: str | None = None) -> dict:
    """按鈕。給 url 就是開網頁；給 data 就是回傳到 webhook（可記事件、免訊息費）。"""
    label = _check_len(label, LABEL_MAX, "按鈕文字")
    if url:
        return {"type": "uri", "label": label, "uri": _check_url(url, f"按鈕「{label}」")}
    if data:
        return {"type": "postback", "label": label, "data": _check_len(data, 300, "按鈕資料")}
    raise MessageError(f"按鈕「{label}」既沒有連結也沒有動作，點下去不會有反應。")


def buttons_card(*, title: str, body: str, buttons: list[dict],
                 image_url: str | None = None, alt_text: str | None = None) -> dict:
    """圖文框＋連結：一張圖、標題、內文、最多四顆按鈕。

    buttons 每項是 {"label": "看方案", "url": "https://..."}
    或 {"label": "我要諮詢", "data": "action=consult"}。
    """
    if not buttons:
        raise MessageError("圖文框至少要有一顆按鈕，否則顧客看完不知道能做什麼。")
    if len(buttons) > BUTTONS_MAX:
        raise MessageError(f"圖文框最多 {BUTTONS_MAX} 顆按鈕，收到 {len(buttons)} 顆。"
                           "要放更多請改用輪播。")
    template = {
        "type": "buttons",
        "title": _check_len(title, TEMPLATE_TITLE_MAX, "標題"),
        "text": _check_len(body, TEMPLATE_TEXT_MAX, "內文"),
        "actions": [_action(b.get("label", ""), b.get("url"), b.get("data")) for b in buttons],
    }
    if image_url:
        template["thumbnailImageUrl"] = _check_url(image_url, "圖文框的圖片")
    # altText 是通知列與不支援模板的裝置會看到的字——留空的話顧客只看到
    # 一則空白通知，等於白發。預設用標題，比顯示「已傳送一則訊息」有用得多。
    return {"type": "template",
            "altText": _check_len(alt_text or title, ALT_TEXT_MAX, "通知文字"),
            "template": template}


def carousel_card(cards: list[dict], alt_text: str) -> dict:
    """多張輪播。每張 {"title","body","buttons",["image_url"]}。"""
    if not cards:
        raise MessageError("輪播至少要有一張卡片。")
    if len(cards) > CAROUSEL_COLUMNS_MAX:
        raise MessageError(f"輪播最多 {CAROUSEL_COLUMNS_MAX} 張，收到 {len(cards)} 張。")
    columns = []
    for index, card in enumerate(cards, start=1):
        buttons = card.get("buttons") or []
        if not buttons:
            raise MessageError(f"輪播第 {index} 張沒有按鈕。")
        if len(buttons) > CAROUSEL_BUTTONS_MAX:
            raise MessageError(
                f"輪播每張最多 {CAROUSEL_BUTTONS_MAX} 顆按鈕，第 {index} 張有 {len(buttons)} 顆。")
        column = {
            "title": _check_len(card.get("title", ""), TEMPLATE_TITLE_MAX, f"第 {index} 張標題"),
            "text": _check_len(card.get("body", ""), TEMPLATE_TEXT_MAX, f"第 {index} 張內文"),
            "actions": [_action(b.get("label", ""), b.get("url"), b.get("data")) for b in buttons],
        }
        if card.get("image_url"):
            column["thumbnailImageUrl"] = _check_url(card["image_url"], f"第 {index} 張圖片")
        columns.append(column)
    # LINE 規定輪播每一張的按鈕數必須相同，否則整則訊息會被拒收。
    counts = {len(c["actions"]) for c in columns}
    if len(counts) > 1:
        raise MessageError(
            f"輪播每一張的按鈕數必須一樣，目前有 {sorted(counts)} 種。"
            "少的那幾張補一顆（例如「了解更多」）就可以。")
    return {"type": "template", "altText": _check_len(alt_text, ALT_TEXT_MAX, "通知文字"),
            "template": {"type": "carousel", "columns": columns}}


def as_request(messages) -> list[dict]:
    """把一則或多則整理成可以送出的清單，並擋住超過 5 個 object 的組合。"""
    items = messages if isinstance(messages, list) else [messages]
    flat: list[dict] = []
    for item in items:
        flat.extend(item if isinstance(item, list) else [item])
    if not flat:
        raise MessageError("沒有內容可以送。")
    if len(flat) > MAX_MESSAGE_OBJECTS:
        raise MessageError(
            f"一次最多 {MAX_MESSAGE_OBJECTS} 則訊息，這組有 {len(flat)} 則。"
            "拆成兩次送會花掉兩則額度。")
    return flat
