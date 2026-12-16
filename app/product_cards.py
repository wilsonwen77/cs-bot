"""商品介紹卡：把品牌自己的商品清單變成一則 LINE 輪播。

顧客問「有什麼產品」「這個多少錢」時，目前只回得出純文字。LINE 的輪播
一次最多 10 張、每張有圖＋標題＋說明＋按鈕，那是介紹商品最好的形狀。

這個模組只做兩件事：**從資料庫拿商品**，以及**把商品排成卡片**。
訊息本身的每一條上限（標題 40、內文 60、按鈕 3 顆、輪播 10 張、只收 https）
一律交給 app/line_messages.py，這裡一條都不重寫——那些檢查在那邊有
docstring 說明每一條的來歷，抄一份過來只會多一份會漂移的規則。

================================================================ 價格這一條紅線

**卡片上的價格只有一個合法來源：sql/037 的 price_min / price_max。**

app/qwen_answer_quality.py 的 FORBIDDEN_FACT_RE 已經把「NT$／$數字／數字元／
數字%」列為模型答案的退件條件——模型講價格，整句話丟掉。這個模組是那條紅線
的另一半：**提供一個查得到的價格**，讓系統不必靠猜。

於是這裡的規矩比「不要編造」更嚴一階：

    沒填價格的商品，卡片上不出現價格那一行。

不是顯示「請洽詢」再附一個約略數字，不是「NT$1,000 起（參考）」，
也不是拿同類商品的價格代打。因為一旦允許「沒有價格時說點什麼」，
那句話遲早會從別的地方長出數字，而顧客會把它當成報價。少一行的代價是
顧客得問一句；多一個猜測的代價是我們報錯價。

`price_text()` 就是這條保護的所在地，它是純函式、只讀那兩欄，
tests/test_product_cards.py 對它做過突變驗證（拿掉那道保護會變紅）。

================================================================ 接線位置

這裡只提供「給我這個品牌的商品卡」，不自己決定什麼時候發：

    群發    app/broadcast.py 的訊息內容——`product_carousel()` 的回傳值
            就是一個 LINE message object，直接放進 campaign 的 messages 陣列。
    問答    顧客問「有什麼產品」時的回覆——`product_cards_for()` 取卡片後
            交給既有的回覆路徑送出。

兩邊都不必知道商品表長什麼樣子，也不必自己碰價格。
"""
from __future__ import annotations

import logging
from decimal import Decimal, InvalidOperation

from . import line_messages

logger = logging.getLogger(__name__)

# 一次最多幾張。直接引用 line_messages 的常數而不是自己寫 10：
# 哪天 LINE 改了上限，改一個地方就好，不會有兩個數字各說各話。
MAX_CARDS = line_messages.CAROUSEL_COLUMNS_MAX

# 幣別代碼 → 顯示符號。查不到就直接顯示代碼（「USD 1,280」），
# 不猜符號——猜錯的符號會讓顧客看成另一種幣別的價格。
_CURRENCY_SYMBOLS = {"TWD": "NT$"}

# 沒有連結的商品，按鈕改走 postback：點下去回到 webhook，
# 既留得住「他對哪個商品有興趣」這個訊號，又完全不計費
# （理由同 app/channels/line_channel.py 對 postback 的說明）。
POSTBACK_PREFIX = "action=product&slug="

DEFAULT_BUTTON_LABEL = "看詳情"


class ProductCardError(ValueError):
    """商品卡組不出來——當場退件。

    刻意不「自動截掉」超長的說明或安靜丟掉組不出來的那一張：
    安靜處理會讓行銷以為自己設定的東西發出去了，等到顧客那頭
    少了一張卡片才發現。做法與 line_messages.MessageError 一致。
    """


# --------------------------------------------------------------------- 價格

def _amount(value) -> str:
    """數字轉成人看的金額：1280 → 「1,280」、1280.5 → 「1,280.50」。

    整數價格不顯示 .00：目錄上的「NT$1,280.00」看起來像系統吐出來的，
    而「NT$1,280」看起來像有人寫的。
    """
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        # 價格算不出來時**不回退成空字串**——空字串會讓這張卡看起來
        # 像「這個商品本來就沒有標價」，而它其實是有價格但我們沒讀懂。
        # 兩種狀況對顧客的意義完全不同，不能長成一樣。
        raise ProductCardError(f"價格 {value!r} 不是一個數字，無法顯示。") from exc
    text = f"{number:,.2f}"
    return text[:-3] if text.endswith(".00") else text


def price_text(product: dict) -> str:
    """把一筆商品的價格欄位變成要印在卡片上的那一行；沒有價格就回空字串。

    ⚠️ 這是本模組的紅線所在。回空字串代表「這張卡不要有價格那一行」，
    **不是**代表「換一句話代替」。任何在這裡替沒有價格的商品生出文字的改動，
    都等於讓系統開始報一個沒有人核可過的價——即使那句話只是「約 NT$1,000」。

    三種合法輸出：
        兩欄都有        NT$1,280–1,880
        只有 price_min  NT$1,280 起
        兩欄都空        ""（卡片上就少那一行）

    只有 price_max 沒有 price_min 是壞資料，sql/037 的
    product_cards_price_upper_needs_lower 擋在前面；真的漏進來（舊資料、
    人工修補）就當成沒有價格，不從上限反推一個下限。
    """
    minimum = product.get("price_min")
    maximum = product.get("price_max")
    if minimum is None:
        # ↑ 這一行就是保護本身。拿掉它、改成「回一個看起來合理的價格」，
        #   tests/test_product_cards.py 的 test_..._never_invents_a_price 會紅。
        return ""
    code = (product.get("currency") or "TWD").upper()
    symbol = _CURRENCY_SYMBOLS.get(code, f"{code} ")
    low = _amount(minimum)
    if maximum is None:
        return f"{symbol}{low} 起"
    if Decimal(str(maximum)) == Decimal(str(minimum)):
        # 上下限一樣就是單一價格，寫成「1,280–1,280」只會讓人以為系統壞了。
        return f"{symbol}{low}"
    return f"{symbol}{low}–{_amount(maximum)}"


# --------------------------------------------------------------------- 組卡片

def card_body(product: dict) -> str:
    """卡片內文＝一句話說明（＋價格那一行，如果有的話）。

    長度在這裡就先算一次，而不是丟給 line_messages 在送出前才炸：
    這個函式也被 `upsert_product` 用，所以「說明加上價格會超過 LINE 的上限」
    這件事會在**後台存檔那一刻**就講出來，而不是等某天群發按下去才發現。
    錯誤訊息帶上超出的字數，是因為「請縮短」對正在打字的人沒有用。
    """
    blurb = (product.get("blurb") or "").strip()
    if not blurb:
        raise ProductCardError(
            f"商品「{product.get('name') or product.get('slug') or '?'}」沒有一句話說明，"
            "卡片上會只有一個標題。")
    price = price_text(product)
    body = f"{blurb}\n{price}" if price else blurb
    if len(body) > line_messages.TEMPLATE_TEXT_MAX:
        over = len(body) - line_messages.TEMPLATE_TEXT_MAX
        raise ProductCardError(
            f"商品「{product.get('name') or product.get('slug')}」的說明加上價格共 "
            f"{len(body)} 個字，超過 LINE 的 {line_messages.TEMPLATE_TEXT_MAX} 字上限 {over} 個字。"
            "請把說明縮短——價格那一行不能動。")
    return body


def _button(product: dict, label: str) -> dict:
    """每張卡固定一顆按鈕。

    為什麼固定一顆（而不是「有連結就放連結、沒有就不放」）：
    LINE 規定輪播每一張的按鈕數必須相同，否則**整則訊息**被拒收
    （line_messages.carousel_card 會先擋下來）。而「有沒有官網連結」是
    行銷一個一個填的，遲早會有一批商品填了、一批沒填——那時候整則群發
    會在送出的瞬間失敗，而失敗的原因看起來跟商品資料無關。
    沒有連結時改用 postback，按鈕數永遠是 1，這個問題就不存在了。
    """
    link = (product.get("link_url") or "").strip()
    if link:
        return {"label": label, "url": link}
    slug = (product.get("slug") or "").strip()
    if not slug:
        raise ProductCardError(
            f"商品「{product.get('name') or '?'}」既沒有連結也沒有代號，"
            "按鈕點下去不會有任何反應。")
    return {"label": label, "data": f"{POSTBACK_PREFIX}{slug}"}


def build_cards(products, *, button_label: str = DEFAULT_BUTTON_LABEL) -> list[dict]:
    """商品列 → carousel_card 吃的卡片列。

    超過 10 張時**當場退件**而不是取前 10 張：安靜截斷會讓行銷以為
    整份目錄都發出去了，而排在後面的商品從來沒有人看過。
    要挑哪 10 個是行銷的決定（sort_order 或 is_active），不是這裡的。
    """
    items = list(products or ())
    if not items:
        raise ProductCardError("沒有可以介紹的商品（可能是全部下架了）。")
    if len(items) > MAX_CARDS:
        raise ProductCardError(
            f"輪播一次最多 {MAX_CARDS} 張，收到 {len(items)} 個商品。"
            "請調整排序或先下架幾個，不要讓系統替你決定砍掉哪幾個。")
    cards = []
    for product in items:
        card = {
            "title": (product.get("name") or "").strip(),
            "body": card_body(product),
            "buttons": [_button(product, button_label)],
        }
        image = (product.get("image_url") or "").strip()
        if image:
            card["image_url"] = image
        cards.append(card)
    return cards


def product_carousel(products, *, alt_text: str = "",
                     button_label: str = DEFAULT_BUTTON_LABEL) -> dict:
    """一則可以直接送出的輪播訊息（給群發或問答回覆用）。

    altText 是通知列會顯示的字。留空就用一句通則，而不是拿第一個商品的
    名字當代表——「NT$1,280」出現在通知列會被當成推銷，而通知列的字
    是唯一一個顧客不點開也會看到的地方。
    """
    cards = build_cards(products, button_label=button_label)
    return line_messages.carousel_card(cards, alt_text or "為您介紹幾項商品")


def product_buttons(product: dict, *, alt_text: str = "",
                    button_label: str = DEFAULT_BUTTON_LABEL) -> dict:
    """單一商品用圖文框而不是只有一張的輪播。

    一張卡的輪播在手機上會留下一塊「還可以往右滑」的空白，看起來像壞掉。
    """
    return line_messages.buttons_card(
        title=(product.get("name") or "").strip(),
        body=card_body(product),
        buttons=[_button(product, button_label)],
        image_url=(product.get("image_url") or "").strip() or None,
        alt_text=alt_text or (product.get("name") or "").strip())


# --------------------------------------------------------------------- 資料層

# 每一句 SQL 都自己帶 tenant_id 等值，不靠呼叫端記得帶（規矩見 app/segments.py
# 開頭）。商品清單是要拿去對顧客介紹的東西，把隔壁品牌的商品連同價格
# 一起唸給顧客聽，是這個系統最難解釋的一種錯。
_COLUMNS = ("id, tenant_id, slug, name, blurb, image_url, link_url, "
            "price_min, price_max, currency, sort_order, is_active")


async def list_products(pool, tenant_id: int, *, include_inactive: bool = False,
                        limit: int = MAX_CARDS) -> list[dict]:
    """這個品牌的商品，照行銷排的順序。

    預設只給上架中的：這個函式的回傳值會直接變成顧客看到的卡片，
    預設值錯的方向必須是「少介紹一個」而不是「介紹了一個已經停售的」。
    """
    if limit < 1:
        raise ProductCardError(f"limit 至少要 1，收到 {limit}。")
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"""SELECT {_COLUMNS}
                  FROM product_cards
                 WHERE tenant_id = $1
                   AND ($2 OR is_active)
                 ORDER BY sort_order, id
                 LIMIT $3""",
            tenant_id, include_inactive, limit)
    return [dict(row) for row in rows]


async def get_product(pool, tenant_id: int, slug: str) -> dict | None:
    """單一商品。查不到回 None，讓呼叫端自己決定要說什麼——
    這裡不替它編一個「查無此商品」的句子，因為顧客問法百百種。"""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            f"SELECT {_COLUMNS} FROM product_cards WHERE tenant_id = $1 AND slug = $2",
            tenant_id, (slug or "").strip())
    return dict(row) if row else None


async def product_cards_for(pool, tenant_id: int, *, alt_text: str = "",
                            limit: int = MAX_CARDS,
                            button_label: str = DEFAULT_BUTTON_LABEL) -> dict | None:
    """「給我這個品牌的商品卡」——本模組對外的那一個能力。

    沒有任何上架商品時回 None（而不是拋例外）：群發與問答兩邊都要能
    「沒有就算了，改走原本的純文字」，而那不是錯誤狀況。
    """
    products = await list_products(pool, tenant_id, limit=limit)
    if not products:
        return None
    if len(products) == 1:
        return product_buttons(products[0], alt_text=alt_text, button_label=button_label)
    return product_carousel(products, alt_text=alt_text, button_label=button_label)


async def upsert_product(pool, *, tenant_id: int, slug: str, name: str, blurb: str,
                         image_url: str | None = None, link_url: str | None = None,
                         price_min=None, price_max=None, currency: str = "TWD",
                         sort_order: int = 100, is_active: bool = True) -> int:
    """新增或更新一個商品，回傳 id。

    寫入前先把這一筆組成卡片試一次（`card_body` ＋ `_button`）。理由：
    組不起來的商品存進去也只是一顆地雷——它會在某次群發按下送出時才爆，
    而那時候沒有人記得是誰在三週前填了那一行。當場退件才有人修得動。

    價格照原樣寫進 NUMERIC 欄位，這裡**不做任何換算或補值**：
    沒填就是 NULL，NULL 就是「這個商品沒有公開價」（見模組開頭那條紅線）。
    """
    slug = (slug or "").strip()
    if not slug:
        raise ProductCardError("商品要有代號（slug）——後台與按鈕都是靠它認人的。")
    candidate = {"slug": slug, "name": (name or "").strip(), "blurb": blurb,
                 "link_url": link_url, "price_min": price_min,
                 "price_max": price_max, "currency": currency}
    if not candidate["name"]:
        raise ProductCardError("商品要有名字——卡片標題就是它。")
    card_body(candidate)      # 長度與價格組不組得出來，現在就知道
    _button(candidate, DEFAULT_BUTTON_LABEL)

    async with pool.acquire() as conn:
        return await conn.fetchval(
            """INSERT INTO product_cards
                      (tenant_id, slug, name, blurb, image_url, link_url,
                       price_min, price_max, currency, sort_order, is_active)
               VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
               ON CONFLICT (tenant_id, slug) DO UPDATE
                  SET name = EXCLUDED.name, blurb = EXCLUDED.blurb,
                      image_url = EXCLUDED.image_url, link_url = EXCLUDED.link_url,
                      price_min = EXCLUDED.price_min, price_max = EXCLUDED.price_max,
                      currency = EXCLUDED.currency, sort_order = EXCLUDED.sort_order,
                      is_active = EXCLUDED.is_active, updated_at = NOW()
                WHERE product_cards.tenant_id = $1
               RETURNING id""",
            tenant_id, slug, candidate["name"], (blurb or "").strip(),
            (image_url or "").strip() or None, (link_url or "").strip() or None,
            _numeric(price_min), _numeric(price_max),
            (currency or "TWD").strip().upper(), sort_order, is_active)


def _numeric(value):
    """asyncpg 的 NUMERIC 欄位要 Decimal；float 進去會帶著二進位誤差落地。"""
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ProductCardError(f"價格 {value!r} 不是一個數字。") from exc


async def set_sort_order(pool, tenant_id: int, slug: str, sort_order: int) -> bool:
    """只調整輪播順序，其他欄位一個都不碰。回傳有沒有真的動到一列。

    為什麼不讓後台改順序時走 `upsert_product`：那一支要求整份商品欄位都在手上，
    而排序在畫面上是一個「填個數字就送出」的小格子。少帶一欄（例如說明）
    就會把它蓋成空的，然後 `card_body` 在下一次群發才會炸——那時候沒有人
    會把「卡片壞了」聯想到「三週前有人調過順序」。
    """
    async with pool.acquire() as conn:
        result = await conn.execute(
            "UPDATE product_cards SET sort_order = $3, updated_at = NOW()"
            " WHERE tenant_id = $1 AND slug = $2",
            tenant_id, (slug or "").strip(), int(sort_order))
    return result.rsplit(" ", 1)[-1] != "0"


async def set_active(pool, tenant_id: int, slug: str, is_active: bool) -> bool:
    """上下架。回傳有沒有真的動到一列——回 True 但其實查無此商品，
    後台就會顯示「已下架」而東西還掛在顧客眼前。"""
    async with pool.acquire() as conn:
        result = await conn.execute(
            "UPDATE product_cards SET is_active = $3, updated_at = NOW()"
            " WHERE tenant_id = $1 AND slug = $2",
            tenant_id, (slug or "").strip(), is_active)
    return result.rsplit(" ", 1)[-1] != "0"
