"""分眾：把「我要發給哪些人」變成一句可執行的查詢。

為什麼分眾要先做（順序上排在群發之前）：
    輕用量方案每月只有 200 則主動推播的額度，而且不可加購。
    配額愈小，「發給對的人」愈值錢——分眾不是群發的附屬品，它是省錢工具。

設計原則：
    1. 純查詢，零寫入。這個模組永遠不該出現 INSERT／UPDATE／DELETE。
    2. 品牌牆絕對：每一句 SQL 都硬含 tenant_id 等值，分眾永遠不跨品牌。
       這不是可設定的選項，是寫死的——跨品牌名單一旦送出去就收不回來。
    3. 條件用組合而不是自由字串：呼叫端給的是 Criteria 物件，不是 WHERE 片段。
       讓使用者填 SQL 等於把資料庫交給前端。

目前支援的條件（規格 §4「自動貼標條件」，都是查得出來的事實）：
    未封鎖／加入來源／最近 N 天有互動／最近 N 天沒互動／有留電話或 Email／
    做過某種事件／沒做過某種事件／有或沒有某個標籤／多標籤的任一與全部／
    指定官方帳號。
標籤條件接的是 sql/024 的 member_tags＋member_tag_links（見 app/member_tags.py）；
官方帳號接的是 sql/026 的 members.channel_account_id。
"""
from __future__ import annotations

from dataclasses import dataclass, field

# 一次最多取多少人。名單是要拿去發訊息的，沒有上限就等於允許一次打爆配額；
# 真的要發給更多人時，呼叫端要自己分頁並且自己面對「這會用掉多少則」。
MAX_PAGE = 1000

# LINE 的 Narrowcast 在用屬性篩選時，最終收件人數少於 50 會失敗
# （docs/LINE-MESSAGE-QUOTA-RULES-20260904.md）。這個數字放在這裡是為了
# 讓分眾預覽能提早說「這群人太少，發不出去」，而不是等 API 回錯才知道。
NARROWCAST_MIN_RECIPIENTS = 50


class SegmentError(ValueError):
    """條件本身不合法——當場退件，不要送出一個語義不明的名單。"""


def _clean_slug(value: str | None, field_name: str) -> str:
    """標籤 slug 的寫法要跟 app/member_tags 對齊：去頭尾空白、轉小寫。

    為什麼分眾這一端也得正規化：後台建標籤時 'VIP' 已經被存成 'vip'，
    分眾若照收使用者打的 'VIP '，查出來永遠是 0 人——而 0 人看起來
    跟「這個標籤真的沒有人」一模一樣，錯了不會有人發現。

    刻意不從 member_tags import 這個規則：兩個模組互不相依（member_tags.py
    開頭也為了同一個理由不 import 本模組）。代價是規則有兩份、可能漂移，
    所以 tests/test_segments.py 有一條測試把兩邊的正規化結果釘在一起。
    """
    cleaned = (value or "").strip().lower()
    if not cleaned:
        # 空字串進得去的話，這個條件會安靜地對不到任何標籤，
        # 而使用者以為自己有在篩選。寧可當場退件。
        raise SegmentError(f"{field_name} 是空的標籤名稱；對不到任何標籤的條件不該送出。")
    return cleaned


def _clean_slugs(values, field_name: str) -> tuple[str, ...]:
    """清單版的正規化：順便去掉重複，順序保留。

    去重不只是省事：all_tags 是拿「命中的標籤種類數」去比對清單長度，
    清單裡有重複的話那個比較永遠不成立，整條件會安靜地變成 0 人。
    """
    cleaned: list[str] = []
    for value in values or ():
        slug = _clean_slug(value, field_name)
        if slug not in cleaned:
            cleaned.append(slug)
    return tuple(cleaned)


# 標籤條件一律走 EXISTS 子查詢，而且**子查詢自己也帶一次品牌等值**
# （t.tenant_id = m.tenant_id）。外層已經有品牌牆了為什麼還要這一條：
#   sql/024 的 UNIQUE (tenant_id, slug) 就明說了「A 品牌的 vip 與 B 品牌的 vip
#   是兩個毫不相干的標籤」——slug 同名是常態不是意外。只比對 slug 的話，
#   任何一列「A 品牌的人連到 B 品牌標籤」的髒資料（人工資料修補，或未來某個
#   忘了牆的新寫入點）都會讓這個人混進 A 的名單，而名單是要拿去打擾真人的。
#   多一個等值條件幾乎不花錢，漏出去一次就收不回來。
_HAS_TAG = ("EXISTS (SELECT 1 FROM member_tag_links l"
            " JOIN member_tags t ON t.id = l.tag_id AND t.tenant_id = m.tenant_id"
            " WHERE l.member_id = m.id AND t.slug = ${n})")

_HAS_ANY_TAG = ("EXISTS (SELECT 1 FROM member_tag_links l"
                " JOIN member_tags t ON t.id = l.tag_id AND t.tenant_id = m.tenant_id"
                " WHERE l.member_id = m.id AND t.slug = ANY(${n}::text[]))")

# 「這幾個標籤全都要有」用「命中的標籤種類數 = 清單長度」來算。
# 不寫成 N 個 EXISTS 串起來的理由：N 是執行期才知道的，條件數量隨參數變動的
# SQL 難讀、也讓資料庫每種長度都得重新規劃一次；這一句的形狀固定。
_HAS_ALL_TAGS = ("(SELECT count(DISTINCT t.slug) FROM member_tag_links l"
                 " JOIN member_tags t ON t.id = l.tag_id AND t.tenant_id = m.tenant_id"
                 " WHERE l.member_id = m.id AND t.slug = ANY(${n}::text[]))"
                 " = cardinality(${n}::text[])")


@dataclass(frozen=True)
class Criteria:
    """一組分眾條件。條件與條件之間一律 AND。

    OR 開放到什麼程度（規格 §4 要 AND／OR／NOT／條件群組）：
        只在「標籤清單」這一個維度裡開 OR，也就是 any_tags＝這幾個標籤任一個。
        刻意**不做**自由組合的巢狀條件群組——那能組出一個沒人能複述的名單，
        而名單是要拿去打擾真人的：說不清楚「這群是誰」的名單，發錯了也查不出
        哪一段條件寫壞。受控的三件組（任一／全部／都不要）涵蓋實務上九成的
        分眾需求，而且每一種都能用一句中文講完，後台畫得出來、客服解釋得清楚。
        真的遇到剩下那一成時，正確的做法是先用標籤把那群人標起來（貼標規則
        本來就跑得動、還能回溯），再用標籤分眾——而不是把 SQL 交給前端。

    空的標籤清單（any_tags=()）的語義：**這個條件沒有被指定**，等同於不傳。
        既不是「全選」也不是「全不選」，就只是不加進 WHERE，其他條件照常生效。
        為什麼不讓它變成「全不選」（SQL 的 slug = ANY(空陣列) 天然是 false）：
        後台的多選框沒選東西時送來的就是空清單，那時使用者的意思是「我不用
        標籤篩」，不是「我要 0 個人」；照 SQL 的天然語義走，畫面會顯示 0 人
        而沒人知道為什麼。為什麼也不讓它變成「全不選」的相反、把整組條件蓋掉：
        因為它只是**這一個條件**不指定，不該影響封鎖排除或品牌牆。
        （選 None 當「未指定」、()當「錯誤」的寫法也想過，但預設值就是 ()，
        「沒填」與「填了空的」在這個型別上分不出來，硬要分只會製造假的安全感。
        真正的打錯字——空字串標籤名——是擋得住的，見 _clean_slug。）
    """

    tenant_id: int
    channel: str | None = None            # None＝不限通路
    channel_account_id: int | None = None # 哪一個官方帳號（sql/026）；None＝不限
    exclude_blocked: bool = True          # 封鎖的人不該再收到訊息，預設就排除
    join_source: str | None = None        # 從哪個入口進來的
    active_within_days: int | None = None # 最近 N 天有互動
    quiet_for_days: int | None = None     # 最近 N 天都沒有互動
    has_contact: bool | None = None       # True＝留過電話或 Email
    did_event: str | None = None          # 做過某種事件
    never_did_event: str | None = None    # 從來沒做過某種事件
    has_tag: str | None = None            # 有這個標籤（用 slug）
    lacks_tag: str | None = None          # 沒有這個標籤
    any_tags: tuple[str, ...] = ()        # 這幾個標籤有任何一個就算（唯一的 OR）
    all_tags: tuple[str, ...] = ()        # 這幾個標籤全都要有
    none_tags: tuple[str, ...] = ()       # 這幾個標籤一個都不能有
    # 生日走條件而不是貼標：「今天生日的人」每年都成立，用標籤的話一年會長出
    # 365 個垃圾標籤，而且明年全錯。只認月與日——不存年份是 sql/036 的決定
    # （不持有年齡），而生日祝福本來也只關心月日。
    birth_month: int | None = None        # 生日月份（1-12）
    birth_day: int | None = None          # 生日日期（1-31）

    def validate(self) -> None:
        if not self.tenant_id:
            raise SegmentError("分眾一定要指定品牌——沒有品牌的名單會跨品牌發出去。")
        for name, value in (("active_within_days", self.active_within_days),
                            ("quiet_for_days", self.quiet_for_days)):
            if value is not None and value <= 0:
                raise SegmentError(f"{name} 要是正整數天數，收到的是 {value}。")
        # 只給月或只給日是「半個生日」：程式會照樣執行、挑出整個月的人，
        # 而使用者以為自己指定的是一天。那種錯不會報錯，只會多發一個月的訊息。
        if (self.birth_month is None) != (self.birth_day is None):
            raise SegmentError(
                "生日條件的月與日要一起給——只給一個會變成整個月的人都符合。")
        if self.birth_month is not None and not 1 <= self.birth_month <= 12:
            raise SegmentError(f"生日月份要在 1 到 12 之間，收到 {self.birth_month}。")
        if self.birth_day is not None and not 1 <= self.birth_day <= 31:
            raise SegmentError(f"生日日期要在 1 到 31 之間，收到 {self.birth_day}。")
        if self.active_within_days and self.quiet_for_days:
            # 「最近七天有互動」且「最近七天沒互動」是空集合；使用者八成是想錯了，
            # 與其送出一個永遠是 0 人的名單，不如當場說清楚。
            if self.quiet_for_days <= self.active_within_days:
                raise SegmentError(
                    f"條件互相矛盾：不可能既「{self.active_within_days} 天內有互動」"
                    f"又「{self.quiet_for_days} 天內沒互動」。")
        if self.channel_account_id is not None and self.channel_account_id < 0:
            # 0 是合法的（sql/026：「這個通路只有一個帳號」就是 0），負數不是。
            raise SegmentError(
                f"channel_account_id 不能是負數，收到的是 {self.channel_account_id}。")
        # 在這裡先跑一次標籤名的正規化，目的只是讓打錯字當場炸掉，
        # 而不是等到 _build 組完 SQL、或更糟地等到名單發出去之後。
        for name, value in (("has_tag", self.has_tag), ("lacks_tag", self.lacks_tag)):
            if value is not None:
                _clean_slug(value, name)
        for name, values in (("any_tags", self.any_tags), ("all_tags", self.all_tags),
                             ("none_tags", self.none_tags)):
            _clean_slugs(values, name)
        if self.has_tag is not None and self.lacks_tag is not None:
            # 同一個標籤既要有又要沒有是空集合，理由同上面的時間矛盾：
            # 與其送出一個永遠 0 人的名單，不如當場說清楚哪裡想錯了。
            if _clean_slug(self.has_tag, "has_tag") == _clean_slug(self.lacks_tag,
                                                                   "lacks_tag"):
                raise SegmentError(
                    f"條件互相矛盾：不可能既有標籤「{self.has_tag}」又沒有它。")


def _build(criteria: Criteria) -> tuple[str, list]:
    """組出 WHERE 子句與參數。回傳的 SQL 片段永遠以 tenant_id 等值開頭。"""
    criteria.validate()
    params: list = [criteria.tenant_id]
    # 品牌牆：這一條寫死在最前面，不是由條件決定的。
    conditions = ["m.tenant_id = $1"]

    def add(sql: str, value) -> None:
        params.append(value)
        conditions.append(sql.format(n=len(params)))

    if criteria.exclude_blocked:
        conditions.append("NOT m.is_blocked")
    if criteria.channel:
        add("m.channel = ${n}", criteria.channel)
    if criteria.channel_account_id is not None:
        # 寫 is not None 而不是 if criteria.channel_account_id 的理由：
        # 0 是合法的帳號座標，真值判斷會讓「只發給第一個官方帳號」
        # 安靜地變成「不限帳號」——同一個人在兩個 OA 底下是兩列，
        # 那一發就會有人收到兩次，而且是從他沒加的那個帳號收到。
        add("m.channel_account_id = ${n}", criteria.channel_account_id)
    if criteria.join_source:
        add("m.join_source = ${n}", criteria.join_source)
    if criteria.birth_month is not None:
        # 兩欄各自比對，不用 to_char 之類的字串運算：那會讓 sql/036 的
        # 部分索引（WHERE birth_month IS NOT NULL）用不上，而生日查詢
        # 每天都要跑一次全表。
        add("m.birth_month = ${n}", criteria.birth_month)
        add("m.birth_day = ${n}", criteria.birth_day)
    if criteria.active_within_days:
        add("m.last_seen_at >= NOW() - (${n} * INTERVAL '1 day')",
            criteria.active_within_days)
    if criteria.quiet_for_days:
        add("m.last_seen_at < NOW() - (${n} * INTERVAL '1 day')", criteria.quiet_for_days)
    if criteria.has_contact is True:
        conditions.append("(m.contact_phone IS NOT NULL OR m.contact_email IS NOT NULL)")
    elif criteria.has_contact is False:
        conditions.append("(m.contact_phone IS NULL AND m.contact_email IS NULL)")
    if criteria.did_event:
        add("EXISTS (SELECT 1 FROM member_events e"
            " WHERE e.member_id = m.id AND e.event_type = ${n})", criteria.did_event)
    if criteria.never_did_event:
        add("NOT EXISTS (SELECT 1 FROM member_events e"
            " WHERE e.member_id = m.id AND e.event_type = ${n})", criteria.never_did_event)
    if criteria.has_tag is not None:
        add(_HAS_TAG, _clean_slug(criteria.has_tag, "has_tag"))
    if criteria.lacks_tag is not None:
        add("NOT " + _HAS_TAG, _clean_slug(criteria.lacks_tag, "lacks_tag"))
    # 三個清單條件都用「空清單＝這個條件沒指定」，所以這裡是真值判斷而不是
    # is not None——理由寫在 Criteria 的 docstring 裡。
    if criteria.any_tags:
        add(_HAS_ANY_TAG, list(_clean_slugs(criteria.any_tags, "any_tags")))
    if criteria.all_tags:
        add(_HAS_ALL_TAGS, list(_clean_slugs(criteria.all_tags, "all_tags")))
    if criteria.none_tags:
        add("NOT " + _HAS_ANY_TAG, list(_clean_slugs(criteria.none_tags, "none_tags")))
    return " AND ".join(conditions), params


async def estimate(pool, criteria: Criteria) -> int:
    """這群人有幾位。發送前一定要先問這一句——配額是花在人數上的。"""
    where, params = _build(criteria)
    async with pool.acquire() as conn:
        return await conn.fetchval(
            f"SELECT count(*)::int FROM members m WHERE {where}", *params)


async def members_in(pool, criteria: Criteria, *, limit: int = MAX_PAGE,
                     offset: int = 0) -> list[dict]:
    """名單。排序用 id 而不是最近互動時間——分頁要穩定，
    而 last_seen_at 會在分頁翻到一半時被新訊息改動，造成有人被跳過或發兩次。"""
    if limit <= 0 or limit > MAX_PAGE:
        raise SegmentError(f"一次最多取 {MAX_PAGE} 人，收到 limit={limit}。")
    where, params = _build(criteria)
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"""SELECT m.id, m.channel, m.external_user_id, m.display_name,
                       m.join_source, m.last_seen_at
                  FROM members m WHERE {where}
                 ORDER BY m.id LIMIT {int(limit)} OFFSET {int(offset)}""", *params)
    return [dict(r) for r in rows]


async def preview(pool, criteria: Criteria, *, sample: int = 5) -> dict:
    """給後台看的預覽：幾個人、夠不夠發、抽幾個看看像不像。

    「夠不夠發」問的是 Narrowcast 的 50 人下限——低於它時 LINE 會先回 202
    再在實際發送時失敗，那種失敗很難查，不如在按下送出之前就講。
    """
    total = await estimate(pool, criteria)
    rows = await members_in(pool, criteria, limit=max(1, min(sample, 20)))
    return {
        "total": total,
        "sample": rows,
        "narrowcast_ready": total >= NARROWCAST_MIN_RECIPIENTS,
        "note": ("" if total >= NARROWCAST_MIN_RECIPIENTS else
                 f"這群只有 {total} 人，未達 LINE 分眾推播的 "
                 f"{NARROWCAST_MIN_RECIPIENTS} 人下限；"
                 "可以逐一推播（Push）或放寬條件。"),
    }


# ------------------------------------------------------------- 多品牌總覽
# 「近 N 天活躍」的 N。放成常數是為了讓後台與這裡講的是同一個 30 天——
# 兩個地方各寫一次數字，改了一邊就會出現兩張報表對不起來。
ACTIVE_WINDOW_DAYS = 30

_BRAND_TOTALS = """
    SELECT m.tenant_id,
           count(*)::int AS members,
           (count(*) FILTER (WHERE NOT m.is_blocked))::int AS reachable,
           (count(*) FILTER (WHERE NOT m.is_blocked
                               AND m.last_seen_at >= NOW() - ($2 * INTERVAL '1 day')
                            ))::int AS active_recent
      FROM members m
     WHERE m.tenant_id = ANY($1::int[])
     GROUP BY m.tenant_id
"""

# 各官方帳號的人數分佈（sql/026 的 channel_account_id）。
# 為什麼要分帳號而不只給品牌總數：同一個人加了同品牌的兩個 OA 是兩列，
# 品牌總數會把他算兩次。後台看到「會員 1,000」卻只發得出 600 則的時候，
# 要能當場看出人是散在哪幾個帳號，而不是懷疑數字壞了。
_BRAND_ACCOUNTS = """
    SELECT m.tenant_id, m.channel, m.channel_account_id,
           count(*)::int AS members,
           (count(*) FILTER (WHERE NOT m.is_blocked))::int AS reachable
      FROM members m
     WHERE m.tenant_id = ANY($1::int[])
     GROUP BY m.tenant_id, m.channel, m.channel_account_id
     ORDER BY m.channel, m.channel_account_id
"""


async def brand_overview(pool, tenant_ids) -> list[dict]:
    """多品牌管理頁要的數字：每個品牌的會員總數、還發得出去的人數、
    近 30 天活躍數，以及各官方帳號的人數分佈。純查詢，零寫入。

    三個數字的定義（寫在這裡是因為後台會照著標欄位名）：
        members       這個品牌有幾列會員（同一個人加了兩個 OA 就是兩列）。
        reachable     其中沒有封鎖我們的，也就是訊息還發得出去的人。
        active_recent 沒封鎖**而且**近 ACTIVE_WINDOW_DAYS 天有互動的人。
                      活躍為什麼要排除封鎖：這個數字是拿來決定「這個月要
                      發幾則」的，封鎖的人再活躍也發不出去，把他算進來
                      等於高估可用配額。

    為什麼放在分眾模組而不是讓後台自己算：
        十個品牌讓後台各呼叫一次 estimate() 就是十次來回，而且「會員數」
        「活躍」的定義會散在呼叫端，兩個頁面很快就會顯示不一樣的數字。
        這裡兩句 SQL 一次問完，定義只有一份。

    為什麼空清單回空清單，而不是照分眾其他地方的「空＝不指定」：
        品牌不是條件，是牆。在標籤那邊「沒選＝不篩」是安全的，在這裡
        「沒給品牌＝全部品牌」會讓一頁後台列出別家客戶的會員數。
        同一個「空」在兩個地方要有不同語義，因為代價不對稱。

    為什麼沒有會員的品牌也要回一列 0：
        後台是照這個回傳畫表格的。品牌整個從畫面上消失看起來像「這個品牌
        不存在」，但它其實只是還沒有人加入——那是兩件要採取不同行動的事。

    回傳順序照呼叫端給的順序，讓後台想怎麼排就怎麼給，不必再排一次。
    """
    wanted: list[int] = []
    for raw in tenant_ids or ():
        if not raw or int(raw) <= 0:
            raise SegmentError(
                f"品牌總覽收到不合法的品牌 id：{raw!r}——沒有品牌的統計會跨品牌。")
        if int(raw) not in wanted:
            wanted.append(int(raw))
    if not wanted:
        return []
    async with pool.acquire() as conn:
        totals = await conn.fetch(_BRAND_TOTALS, wanted, ACTIVE_WINDOW_DAYS)
        accounts = await conn.fetch(_BRAND_ACCOUNTS, wanted)
    by_tenant = {row["tenant_id"]: dict(row) for row in totals}
    buckets: dict[int, list[dict]] = {}
    for row in accounts:
        item = dict(row)
        buckets.setdefault(item.pop("tenant_id"), []).append(item)
    return [{
        "tenant_id": tenant_id,
        "members": by_tenant.get(tenant_id, {}).get("members", 0),
        "reachable": by_tenant.get(tenant_id, {}).get("reachable", 0),
        "active_recent": by_tenant.get(tenant_id, {}).get("active_recent", 0),
        # 把窗口天數一起回去，後台才不必自己寫死一個「30」在標題上。
        # 欄位名不寫成 active_30d 的理由：那樣改常數就會改掉鍵名，
        # 呼叫端會在完全沒有錯誤訊息的情況下讀到 None。
        "active_window_days": ACTIVE_WINDOW_DAYS,
        "accounts": buckets.get(tenant_id, []),
    } for tenant_id in wanted]
