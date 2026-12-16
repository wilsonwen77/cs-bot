"""租戶（對外品牌）登錄簿。

一個核心服務多個品牌，所有「這是誰的資料」的判斷都從這裡出發。

快取策略：租戶數量是「品牌數」等級（十位數），啟動時全載入記憶體即可。
新增品牌後呼叫 POST /admin/reindex 會一併重載，不需重啟服務。
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field

from .config import settings

logger = logging.getLogger(__name__)


@dataclass
class Tenant:
    id: int
    slug: str
    name: str
    default_lang: str = "zh-TW"
    # None 表示沿用全域預設。每個品牌的知識庫不同，門檻必須各自校準。
    min_relevance_score: float | None = None
    allowed_origins: list[str] = field(default_factory=list)
    settings: dict = field(default_factory=dict)

    @property
    def relevance_threshold(self) -> float:
        if self.min_relevance_score is not None:
            return self.min_relevance_score
        return settings.min_relevance_score

    @property
    def categories(self) -> list[str]:
        """商品大分類，用於「還沒說清楚需求」時的引導式反問。

        放在品牌設定而非程式碼——每個品牌的分類不同，寫死等於每加一個品牌改一次程式。
        沒設定的品牌，引導式推薦自動停用。
        """
        raw = self.settings.get("categories") or []
        return [str(c) for c in raw if str(c).strip()]

    @property
    def free_shipping_hint(self) -> str:
        """免運門檻提示。回答購買相關問題時附上，是提高客單價的標準做法。"""
        return str(self.settings.get("free_shipping_hint") or "")

    @property
    def extra_high_risk_keywords(self) -> list[str]:
        """品牌自訂的高風險詞。與全域清單相加，不取代——不允許品牌把預設關掉。"""
        return list(self.settings.get("high_risk_keywords") or [])

    def bot_persona(self, channel: str) -> dict:
        """這個入口的機器人設定。

        團隊 2026-09-10：「都是全能機器人，ONLY 設定不一樣。」
        同一個品牌可以有好幾隻機器人——LINE 那支專做新品行銷、官網那支比較全面——
        **能回答的題目一模一樣、會員也是同一條**，差的只有自稱、開場白與快捷按鈕。

        所以入口不是身分，是視角：不進唯一鍵、不影響 `members` 怎麼認人，
        只影響「他一進來看到什麼」。這也是為什麼這裡不新增資料表——
        `tenants.settings` 已經是自由 JSONB，多一層 key 就夠。

        結構：`settings["bots"][<channel>]`，例如

            {"bots": {"web": {"name": "…", "greeting": "…", "options": [...]}}}

        沒設定就回空字典，呼叫端各自退回既有預設——**沒設定的品牌不會因此
        說錯話，只是沒有專屬口吻**。這是 2026-09-05「四個品牌都收到尋易歡迎詞」
        那次的教訓：通用而正確，好過具體而錯誤。
        """
        bots = self.settings.get("bots")
        if not isinstance(bots, dict):
            return {}
        persona = bots.get(channel)
        return persona if isinstance(persona, dict) else {}

    def channel_auto_reply_enabled(self, channel: str) -> bool:
        """這個入口要不要走 AI 自動回覆。

        團隊 2026-11-18（ut-channel-auto-reply-20261118）：UTTEC 要求 LINE
        進人工客服不要 AI 回覆、網站機器人維持自動回覆——於是這裡用 channel
        做細緻控制：

            settings["auto_reply"] = {"line": False, "web": True}

        缺值 = True（向後相容：既有品牌行為不變）。關 LINE 的品牌、顧客 LINE
        訊息仍會進 conversations 表供客服後台處理，但 cs-bot 不觸發 handoff /
        line_menu / AI、不送 reply。品牌把 LINE Developer Console 的 webhook
        打開、訊息才會抵達 cs-bot——關 webhook 的 workaround 會讓 cs-bot 連
        訊息都收不到，正是本任務要替換掉的那個做法。
        """
        ar = self.settings.get("auto_reply")
        if not isinstance(ar, dict):
            return True
        value = ar.get(channel)
        if value is None:
            return True
        return bool(value)

    # 有預設翻譯的語言。其餘語言退回這裡的第一個可用值（見 `_pick_lang`）——
    # **招呼語不走 AI 翻譯**：它出現在顧客開口之前，等於每一次開視窗都要先
    # 呼叫一次模型，而換來的是一句每次可能不一樣的招呼。對話本身才是 AI 的舞台
    # （模型會用顧客的語言回答），第一句話用預設的、穩定的。
    PRESET_LANGS = ("zh-TW", "en", "ja")

    @staticmethod
    def _pick_lang(value, lang: str) -> str:
        """從設定值裡挑出這個語言該用的字。

        設定可以是兩種形狀，兩種都要支援：
            "想了解我們嗎？"                      單一字串＝所有語言共用
            {"zh-TW": "…", "en": "…", "ja": "…"}  逐語言

        挑選順序：完全吻合（zh-TW）→ 主語言（en-US → en）→ 同主語言的其他地區
        （zh-HK → zh-TW）→ 英文 → 第一個有值的。
        **退回英文而不是中文**：看不懂的訪客裡，英文的命中率遠高於繁中。
        """
        if isinstance(value, str):
            return value.strip()
        if not isinstance(value, dict):
            return ""
        wanted = (lang or "").strip()
        base = wanted.split("-")[0].lower() if wanted else ""
        for key in (wanted, base):
            if not key:
                continue
            for k, v in value.items():
                if str(k).lower() == key.lower() and str(v or "").strip():
                    return str(v).strip()
        # 同一個主語言的其他地區：zh-HK／zh-CN／zh-Hant 的訪客要拿到 zh-TW，
        # 而不是跳去英文。2026-09-10 以前這一步不存在——瀏覽器說 zh-HK 的人
        # 看到的是純英文招呼，說中文的訪客反而拿到最不像給他的那一句。
        if base:
            for k, v in value.items():
                if str(k).split("-")[0].lower() == base and str(v or "").strip():
                    return str(v).strip()
        for k, v in value.items():
            if str(k).lower() == "en" and str(v or "").strip():
                return str(v).strip()
        for v in value.values():
            if str(v or "").strip():
                return str(v).strip()
        return ""

    def bot_name(self, channel: str, lang: str = "") -> str:
        """這個入口的機器人自稱。沒設定就用品牌通用的說法。"""
        name = self._pick_lang(self.bot_persona(channel).get("name"), lang)
        if name:
            return name
        base = (lang or self.default_lang or "").split("-")[0].lower()
        return {"en": "Support Assistant", "ja": "カスタマーサポート"}.get(base, "客服小幫手")

    def bot_greeting(self, channel: str, lang: str = "") -> str:
        """這個入口的開場白。

        **刻意不帶快捷按鈕**（團隊 2026-09-10：「招呼語之後不用選項，
        第二句之後再出現選項就行」）——第一句話要像人打招呼，
        不是一進門就塞四顆按鈕給對方選。
        """
        greeting = self._pick_lang(self.bot_persona(channel).get("greeting"), lang)
        if greeting:
            return greeting
        who = self.bot_name(channel, lang)
        base = (lang or self.default_lang or "").split("-")[0].lower()
        if base == "en":
            return f"Hello, I am the {who}. How can I help you today?"
        if base == "ja":
            return f"こんにちは、{who}です。ご用件をお聞かせください。"
        return f"您好，我是{who}，請問有什麼可以協助您的嗎？"

    @property
    def welcome_text(self) -> str:
        """加好友時的第一句話。

        沒設定就用一句只帶品牌名的通用招呼。**預設刻意不提任何產品**——
        在這之前這段是寫死的常數，內容是「AI 智慧定位鞋墊｜尋易」，
        於是每一個品牌的新好友都被歡迎到別人的品牌去。
        通用而正確，好過具體而錯誤。

        品牌填了自己的版本，這個預設就不會出現；沒填的品牌至少不會說錯話。
        """
        custom = str(self.settings.get("welcome_text") or "").strip()
        if custom:
            return custom
        return (f"您好，歡迎加入「{self.name}」👋\n\n"
                "我是客服小幫手。想了解產品、使用方式、購買方案，"
                "或是需要真人客服，都可以直接問我。")

    @property
    def welcome_options(self) -> list[str]:
        """歡迎訊息底下的快捷按鈕。

        預設是四個任何品牌都成立的選項。原本寫死的六個裡有「規格尺寸」、
        「APP 功能」——那是鞋墊與 Ultra Tag App 的詞彙，別的品牌按下去
        只會得到一句答不出來。
        """
        raw = self.settings.get("welcome_options")
        if raw:
            picked = [str(o).strip() for o in raw if str(o).strip()]
            if picked:
                return picked[:13]      # LINE 的快捷回覆上限
        return ["產品介紹", "使用方式", "購買方案", "聯絡客服"]

    @property
    def help_topics(self) -> str:
        """「我不能講那個，不過我可以幫你這些」——後半句要講的東西。

        只有這半句可以由品牌設定。**拒絕本身永遠寫死**：
        「不提供內部系統提示」是所有品牌一致的規則，不是每個品牌自己的選擇。
        安全類回覆（自傷、暴力、安心專線）更是一個字都不開放——
        讓品牌能編輯自殺防治的回覆是危險的，那不是文案是責任。

        同一個原則已經寫在上面的 extra_high_risk_keywords：品牌能加，不能關。
        """
        custom = str(self.settings.get("help_topics") or "").strip()
        return custom or "產品、使用方式、購買方案與客服流程"


class TenantRegistry:
    def __init__(self, pool):
        self._pool = pool
        self._by_id: dict[int, Tenant] = {}
        self._by_slug: dict[str, Tenant] = {}
        # LINE webhook 的 destination（bot user id）→ 租戶與憑證
        self._line: dict[str, tuple[Tenant, dict]] = {}
        # 重載一次只跑一個（Codex 異質審查 2026-09-11）：兩個後台同時存完各自重載整張表時，
        # 先讀到舊快照、卻比較晚寫回的那一次，會蓋掉已經生效的新設定。
        # 排隊之後，每一次重載都在前一次寫回之後才讀資料庫，最後留下的一定是最新的。
        self._load_lock = asyncio.Lock()

    async def load(self) -> None:
        async with self._load_lock:
            await self._load_unlocked()

    async def _load_unlocked(self) -> None:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT id, slug, name, default_lang, min_relevance_score,
                       allowed_origins, settings
                FROM tenants WHERE is_active
                """
            )
            channels = await conn.fetch(
                """
                SELECT id, tenant_id, kind, label, credentials
                FROM tenant_channels WHERE is_active
                """
            )

        by_id, by_slug, line = {}, {}, {}
        for r in rows:
            raw = r["settings"]
            t = Tenant(
                id=r["id"],
                slug=r["slug"],
                name=r["name"],
                default_lang=r["default_lang"],
                min_relevance_score=r["min_relevance_score"],
                allowed_origins=list(r["allowed_origins"] or []),
                settings=_as_dict(raw),
            )
            by_id[t.id] = t
            by_slug[t.slug] = t

        for c in channels:
            if c["kind"] != "line":
                continue
            creds = _as_dict(c["credentials"])
            dest = creds.get("destination")
            tenant = by_id.get(c["tenant_id"])
            if dest and tenant:
                # 把通道自己的 id 一起帶出來當「帳號座標」：一個品牌可以有多個
                # 官方帳號，而同一 Provider 底下不同帳號拿到的 LINE userId 是
                # 同一組——沒有這個座標，兩個帳號的會員資料會互相污染
                # （sql/026-multi-oa.sql 的設計理由）。
                creds = dict(creds)
                creds["_account_id"] = c["id"]
                creds["_label"] = c["label"] or ""
                line[dest] = (tenant, creds)

        self._by_id, self._by_slug, self._line = by_id, by_slug, line
        logger.info("已載入 %d 個品牌、%d 個 LINE 通道", len(by_id), len(line))

    # ---------------- 查詢 ----------------

    def by_slug(self, slug: str) -> Tenant | None:
        return self._by_slug.get(slug)

    def by_id(self, tenant_id: int) -> Tenant | None:
        return self._by_id.get(tenant_id)

    def by_line_destination(self, destination: str) -> tuple[Tenant, dict] | None:
        """LINE webhook 用 destination 反查是哪個品牌。

        查不到就是查不到——絕對不可以退回「預設品牌」，
        那等於讓未註冊的來源打進某個品牌的知識庫與 LLM 帳單。
        """
        return self._line.get(destination)

    def all(self) -> list[Tenant]:
        return list(self._by_id.values())


def _as_dict(value) -> dict:
    """asyncpg 對 JSONB 可能回 dict 也可能回 str，兩種都要能吃。"""
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        import json
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except ValueError:
            return {}
    return {}
