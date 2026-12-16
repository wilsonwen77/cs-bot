"""集中設定：所有可調參數放這裡，不要散落在程式各處。"""

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _load_project_env() -> None:
    """Load D:/cs-bot/.env for CLI, scheduled tasks and local service starts.

    `override=False` keeps production/service-level environment variables
    authoritative, while preventing ad-hoc CLI runs from silently using
    empty credentials such as the OpenAI SDK placeholder `unset`.
    """
    load_dotenv(PROJECT_ROOT / ".env", override=False)


_load_project_env()


def _env(key: str, default: str = "") -> str:
    return os.environ.get(key, default)


def _env_any(keys: tuple[str, ...], default: str = "") -> str:
    for key in keys:
        value = os.environ.get(key)
        if value:
            return value
    return default


def _env_float(key: str, default: float) -> float:
    try:
        return float(os.environ.get(key, default))
    except (TypeError, ValueError):
        return default


def _env_bool(key: str, default: bool) -> bool:
    raw = os.environ.get(key)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(key: str, default: int) -> int:
    try:
        return int(os.environ.get(key, default))
    except (TypeError, ValueError):
        return default


@dataclass
class Settings:
    # ---------- 資料庫 ----------
    database_url: str = field(default_factory=lambda: _env(
        "DATABASE_URL", "postgresql://postgres:postgres@localhost:5432/csbot"
    ))

    # ---------- LLM（DeepSeek，OpenAI 相容介面）----------
    # 繁中 + 英文的組合下，DeepSeek 的中英雙強與抗幻覺表現是最佳性價比選擇
    llm_base_url: str = field(default_factory=lambda: _env("LLM_BASE_URL", "https://api.deepseek.com"))
    llm_api_key: str = field(default_factory=lambda: _env_any(("LLM_API_KEY", "DEEPSEEK_API_KEY")))
    # 思考強度。DeepSeek 預設開啟且強度 high，2026-09-02 查台帳：
    # 92 次呼叫**全部**有 reasoning token，佔輸出的 77～88%，
    # 而顧客實際看到的回答中位數只有 43～46 字——絕大部分算力花在沒人看得到的地方。
    #
    # 實測 A/B（真正的 build_system_prompt + 七題含兩題超出知識範圍）：
    #     中位 1,655ms → 1,052ms，平均 2,275ms → 978ms
    #     JSON 解析 7/7 → 7/7，欄位齊全 7/7 → 7/7，偽造引用 0 → 0
    # 而且「你們有賣雨傘嗎」這題，有思考時回 answerable=True 並引用了鞋墊那段
    # （答非所問還附引用），關掉之後正確回 answerable=False。
    #
    # 設成空字串就是完全不傳這個參數，回到供應商預設（也就是開啟思考）。
    # 這是唯一的退路——出問題就把 LLM_REASONING_EFFORT 設成空值重啟。
    llm_reasoning_effort: str = field(
        default_factory=lambda: _env("LLM_REASONING_EFFORT", "none"))
    model_flash: str = field(default_factory=lambda: _env("MODEL_FLASH", "deepseek-v4-flash"))
    model_pro: str = field(default_factory=lambda: _env("MODEL_PRO", "deepseek-v4-pro"))

    # ---------- LLM Provider 路由 ----------
    # 預設仍走 DeepSeek / OpenAI 相容介面；只有明確設定 LLM_PROVIDER=ollama
    # 或 LLM_PROVIDER=hybrid 時，才會啟用本機 Qwen。這讓我們可以先測速、
    # 做後台學習與候選答案，不會誤切公開前台。
    llm_provider: str = field(default_factory=lambda: _env("LLM_PROVIDER", "openai-compatible"))
    ollama_base_url: str = field(default_factory=lambda: _env("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/"))
    ollama_model_flash: str = field(default_factory=lambda: _env("OLLAMA_MODEL_FLASH", "qwen2.5:3b-instruct"))
    ollama_model_pro: str = field(default_factory=lambda: _env("OLLAMA_MODEL_PRO", "qwen3:8b"))
    ollama_keep_alive: str = field(default_factory=lambda: _env("OLLAMA_KEEP_ALIVE", "30m"))
    ollama_timeout_sec: float = field(default_factory=lambda: _env_float("OLLAMA_TIMEOUT_SEC", 8.0))
    ollama_num_ctx: int = field(default_factory=lambda: _env_int("OLLAMA_NUM_CTX", 1024))
    ollama_num_predict: int = field(default_factory=lambda: _env_int("OLLAMA_NUM_PREDICT", 220))
    ollama_num_thread: int = field(default_factory=lambda: _env_int("OLLAMA_NUM_THREAD", 18))
    ollama_think: bool = field(default_factory=lambda: _env_bool("OLLAMA_THINK", False))

    # ---------- 本機 Qwen 接地改寫 ----------
    # 檢索找到資料之後，先讓本機 Qwen 把那些資料講成人話，通過品質審核才回覆；
    # 不通過或逾時就退回既有的 DeepSeek 接地生成。
    #
    # 預設關閉，而且要刻意關得很死：這條路徑用「品質審核器的錨點接地」取代了
    # DeepSeek 路徑的「引用編號驗證」（Qwen 的輸出格式沒有 cited_chunk_ids），
    # 保證強度是實質下降的。開之前要先看過 evidence 裡的實際回答。
    qwen_grounded_rewrite_enabled: bool = field(
        default_factory=lambda: _env_bool("QWEN_GROUNDED_REWRITE_ENABLED", False))
    # 4 秒：本機 Qwen 短句實測 5.8～7.3 秒，逾時退回是常態不是例外。
    # 設太長會讓顧客等兩個模型的時間相加。
    qwen_grounded_rewrite_timeout_sec: float = field(
        default_factory=lambda: _env_float("QWEN_GROUNDED_REWRITE_TIMEOUT_SEC", 4.0))
    qwen_grounded_rewrite_max_chars: int = field(
        default_factory=lambda: _env_int("QWEN_GROUNDED_REWRITE_MAX_CHARS", 220))
    qwen_grounded_rewrite_min_confidence: float = field(
        default_factory=lambda: _env_float("QWEN_GROUNDED_REWRITE_MIN_CONFIDENCE", 0.65))

    # ---------- 顧客卡本機 Qwen 判定 ----------
    # 顧客卡的「可能身份／關注方向」改由本機 Qwen 從固定清單挑，關掉就退回關鍵詞比對。
    #
    # 預設關閉，跟這個 repo 其他每一條 Qwen 路徑一樣：先看過 evidence 裡
    # 真實對話的實際判定結果再開。開了也不會影響顧客等待時間——
    # 這條路徑在背景跑（見 store.refine_customer_card_with_qwen）。
    qwen_customer_card_enabled: bool = field(
        default_factory=lambda: _env_bool("QWEN_CUSTOMER_CARD_ENABLED", False))
    # 刻意不是 ollama_model_flash（qwen2.5:3b）。2026-09-06 拿 21 場正式庫真實對話實測：
    # 3B 會編造——只有 20 個「嗨」的對話被判成「電商顧客／訂單查詢」，
    # 而且幾乎每一場都挑同一個身份；換 qwen3:4b 同一份提示詞就正確地回空陣列。
    # 這也是 ticket_summary 那條同類路徑（非即時、內部、有品質閘）already 在用的模型。
    qwen_customer_card_model: str = field(
        default_factory=lambda: _env("QWEN_CUSTOMER_CARD_MODEL",
                                     "qwen3:4b-instruct-2507-q4_K_M"))
    # 25 秒：這裡不是顧客在等，是背景工作。給得比前台的 4 秒寬得多，
    # 因為逾時的代價只是「這次沒補到卡」，而不是顧客多等一輪。
    qwen_customer_card_timeout_sec: float = field(
        default_factory=lambda: _env_float("QWEN_CUSTOMER_CARD_TIMEOUT_SEC", 25.0))
    # 只回兩個短陣列，120 個 token 綽綽有餘。給多了只是讓模型有空間多講廢話。
    qwen_customer_card_max_tokens: int = field(
        default_factory=lambda: _env_int("QWEN_CUSTOMER_CARD_MAX_TOKENS", 120))
    # 同一場對話至少隔這麼久才重算一次。顧客連打十句話會觸發十次記憶重整，
    # 但十次都送去跑模型只是把 Ollama 塞住，而那十句話判出來的結果幾乎一樣。
    qwen_customer_card_cooldown_sec: float = field(
        default_factory=lambda: _env_float("QWEN_CUSTOMER_CARD_COOLDOWN_SEC", 180.0))

    # ---------- 前台本地短答仲裁 ----------
    # 預設關閉。啟用後，只允許安全、短、非服務事實型訊息先試本地 Qwen；
    # 服務型問題仍先走本地選單、快取、ONNX/RAG 與接地生成。
    local_short_answer_enabled: bool = field(default_factory=lambda: _env_bool("LOCAL_SHORT_ANSWER_ENABLED", False))
    local_short_answer_timeout_sec: float = field(default_factory=lambda: _env_float("LOCAL_SHORT_ANSWER_TIMEOUT_SEC", 3.5))
    local_short_answer_max_chars: int = field(default_factory=lambda: _env_int("LOCAL_SHORT_ANSWER_MAX_CHARS", 80))
    local_short_answer_history_turns: int = field(default_factory=lambda: _env_int("LOCAL_SHORT_ANSWER_HISTORY_TURNS", 4))

    # ---------- Embedding ----------
    # 預設用自架 BGE-M3（1024 維，中英跨語言足夠）。
    # 若改用 API 版模型，記得同步改 sql/schema.sql 的 vector(N) 維度。
    embedding_url: str = field(default_factory=lambda: _env("EMBEDDING_URL", "http://localhost:8080/embed"))
    embedding_dim: int = 1024

    # ---------- Reranker ----------
    # 自架 BGE-reranker，量中等時比外購 API 便宜非常多
    reranker_url: str = field(default_factory=lambda: _env("RERANKER_URL", "http://localhost:8081/rerank"))

    # ---------- ONNX 內部語意引擎 ----------
    # 本地小模型只做「理解與排序」，不直接回答顧客。最後語言仍由 DeepSeek 生成。
    onnx_semantic_enabled: bool = field(default_factory=lambda: _env("ONNX_SEMANTIC_ENABLED", "1") not in {"0", "false", "False"})
    # 這一行 2026-09-08 之前指向 D:/starship/dev/node_modules/@huggingface/... 底下的
    # 同一個模型。它能動，但它把「客服答得準不準」綁在**另一個專案的套件目錄**上：
    # 星艦跑一次 `npm ci`，這個路徑就消失，而 OnnxSemanticEngine.discover() 找不到
    # 只會回 None、服務照常啟動、畫面一句話都不會說——語意檢索安靜地不見。
    # 換成自家 models/ 底下那一份是零行為變化：兩邊的 config.json、tokenizer.json、
    # tokenizer_config.json、onnx/model.onnx、onnx/model_quantized.onnx 五個檔的
    # sha256 逐一比對過，完全相同。
    onnx_model_dir: str = field(default_factory=lambda: _env(
        "ONNX_MODEL_DIR",
        str(PROJECT_ROOT / "models" / "multilingual-e5-small"),
    ))
    onnx_max_length: int = field(default_factory=lambda: _env_int("ONNX_MAX_LENGTH", 128))
    onnx_full_scan_limit: int = field(default_factory=lambda: _env_int("ONNX_FULL_SCAN_LIMIT", 800))

    # ---------- LINE ----------
    line_channel_secret: str = field(default_factory=lambda: _env("LINE_CHANNEL_SECRET"))
    line_channel_token: str = field(default_factory=lambda: _env("LINE_CHANNEL_ACCESS_TOKEN"))

    # ---------- Telegram（2026-10-03 全通路第一波）----------
    # token 由 @BotFather 取得、放 .env；一個 bot 對應一個品牌 slug；webhook secret 防偽造。
    telegram_bot_token: str = field(default_factory=lambda: _env("TELEGRAM_BOT_TOKEN"))
    telegram_webhook_secret: str = field(default_factory=lambda: _env("TELEGRAM_WEBHOOK_SECRET"))
    telegram_tenant_slug: str = field(default_factory=lambda: _env("TELEGRAM_TENANT_SLUG", "default"))

    # ---------- Meta 家族（WhatsApp／Messenger／Instagram，2026-10-03）----------
    # 三者可共用同一 Meta app；憑證全放 .env，正式站務必設 app_secret（簽章驗證）。
    meta_graph_version: str = field(default_factory=lambda: _env("META_GRAPH_VERSION", "v21.0"))
    # WhatsApp Cloud API
    whatsapp_app_secret: str = field(default_factory=lambda: _env("WHATSAPP_APP_SECRET"))
    whatsapp_verify_token: str = field(default_factory=lambda: _env("WHATSAPP_VERIFY_TOKEN"))
    whatsapp_phone_number_id: str = field(default_factory=lambda: _env("WHATSAPP_PHONE_NUMBER_ID"))
    whatsapp_access_token: str = field(default_factory=lambda: _env("WHATSAPP_ACCESS_TOKEN"))
    whatsapp_tenant_slug: str = field(default_factory=lambda: _env("WHATSAPP_TENANT_SLUG", "default"))
    # Facebook Messenger
    messenger_app_secret: str = field(default_factory=lambda: _env("MESSENGER_APP_SECRET"))
    messenger_verify_token: str = field(default_factory=lambda: _env("MESSENGER_VERIFY_TOKEN"))
    messenger_page_token: str = field(default_factory=lambda: _env("MESSENGER_PAGE_TOKEN"))
    messenger_tenant_slug: str = field(default_factory=lambda: _env("MESSENGER_TENANT_SLUG", "default"))
    # Instagram 私訊（走 Messenger 平台）
    instagram_app_secret: str = field(default_factory=lambda: _env("INSTAGRAM_APP_SECRET"))
    instagram_verify_token: str = field(default_factory=lambda: _env("INSTAGRAM_VERIFY_TOKEN"))
    instagram_page_token: str = field(default_factory=lambda: _env("INSTAGRAM_PAGE_TOKEN"))
    instagram_tenant_slug: str = field(default_factory=lambda: _env("INSTAGRAM_TENANT_SLUG", "default"))

    # ---------- Email（2026-10-03，背景輪詢 IMAP 收信＋SMTP 回信）----------
    email_enabled: bool = field(default_factory=lambda: _env_bool("EMAIL_ENABLED", False))
    email_imap_host: str = field(default_factory=lambda: _env("EMAIL_IMAP_HOST"))
    email_imap_port: int = field(default_factory=lambda: _env_int("EMAIL_IMAP_PORT", 993))
    email_imap_user: str = field(default_factory=lambda: _env("EMAIL_IMAP_USER"))
    email_imap_pass: str = field(default_factory=lambda: _env("EMAIL_IMAP_PASS"))
    email_poll_interval_sec: int = field(default_factory=lambda: _env_int("EMAIL_POLL_INTERVAL_SEC", 120))
    email_tenant_slug: str = field(default_factory=lambda: _env("EMAIL_TENANT_SLUG", "default"))

    # ---------- 顧客圖片（私有，不交給模型）----------
    media_storage_dir: str = field(default_factory=lambda: _env("MEDIA_STORAGE_DIR", "data/media"))
    media_max_bytes: int = field(default_factory=lambda: _env_int("MEDIA_MAX_BYTES", 10 * 1024 * 1024))

    # ---------- 檢索參數 ----------
    recall_top_k: int = 50        # 每一路召回數量（BM25 與向量各自）
    # 送進重排序的候選數。
    # 【實測 2026-08-14】重排序耗時與候選數成正比，但品質不成正比：
    #   20 筆 → 4.03s｜12 筆 → 2.42s｜8 筆 → 1.09s｜4 筆 → 0.62s
    #   四種候選數的**最高分完全相同（0.409）**——RRF 融合已經把對的段落排到最前面，
    #   後面那十幾筆從來沒有翻身過，純粹是讓客戶多等三秒。
    # 取 8 是留一點餘裕（前 4 進生成，多備 4 筆給重排序翻案的機會），
    # 調小之前務必跑 scripts/evaluate.py 確認命中率沒掉。
    rerank_top_k: int = 8
    context_top_k: int = 4        # 最終進生成的段落數

    # ---------- 防幻覺閘門 ----------
    # 重排序最高分低於此值 → 判定知識庫沒有這題，不進生成、直接轉真人。
    # 0.5 是起始值，上線後務必用真實測試集重新校準。
    min_relevance_score: float = field(default_factory=lambda: _env_float("MIN_RELEVANCE_SCORE", 0.5))
    # 高於此值才用便宜的 flash 模型；介於兩者之間升級成 pro
    high_confidence_score: float = field(default_factory=lambda: _env_float("HIGH_CONFIDENCE_SCORE", 0.75))

    # 連續幾輪低分就轉真人（避免客戶在同一個問題上鬼打牆）
    max_low_score_turns: int = 2

    # ---------- 轉真人通知（Email）----------
    # 機器人承諾「已為您轉接真人」，就必須真的有人收到通知，否則客戶空等。
    smtp_host: str = field(default_factory=lambda: _env("SMTP_HOST"))
    smtp_port: int = field(default_factory=lambda: _env_int("SMTP_PORT", 465))
    smtp_user: str = field(default_factory=lambda: _env("SMTP_USER"))
    smtp_pass: str = field(default_factory=lambda: _env("SMTP_PASS"))
    smtp_from: str = field(default_factory=lambda: _env("SMTP_FROM"))
    # 全域收件人。品牌可在 tenants.settings.notify_email 各自覆寫。
    handoff_notify_to: str = field(default_factory=lambda: _env("HANDOFF_NOTIFY_TO"))

    # ---------- 工單超時提醒（A，2026-10-02）----------
    # 未結轉真人工單超過這個時數＝超時，背景掃描提醒一次（per-ticket，不是每日彙總——
    # 守 團隊 2026-09-18「業務 CRIT 不每日寄」）。沿用日檢 BACKLOG_CRIT_HOURS 的 72。
    sla_reminder_hours: int = field(default_factory=lambda: _env_int("SLA_REMINDER_HOURS", 72))
    # 寄信可開關（團隊 2026-10-02：可選關閉/開啟）。預設關＝只在後台標記、不對外寄；
    # 開啟才用 cs-bot 自己的 SMTP 寄給品牌 notify_email 或全域 HANDOFF_NOTIFY_TO。
    sla_reminder_email_enabled: bool = field(default_factory=lambda: _env_bool("SLA_REMINDER_EMAIL", False))
    sla_reminder_interval_sec: int = field(default_factory=lambda: _env_int("SLA_REMINDER_INTERVAL_SEC", 1800))

    # ---------- 每月群發額度提醒（B，2026-10-02）----------
    # 每租戶每月 push 送出的軟上限；達門檻只提醒、不擋送（團隊 2026-10-02：只要提醒、額度可調）。
    monthly_push_quota: int = field(default_factory=lambda: _env_int("MONTHLY_PUSH_QUOTA", 200))
    # 達額度這個百分比就提醒（SRE 門檻告警慣例，預設 80%）。
    quota_reminder_percent: int = field(default_factory=lambda: _env_int("QUOTA_REMINDER_PERCENT", 80))
    quota_reminder_email_enabled: bool = field(default_factory=lambda: _env_bool("QUOTA_REMINDER_EMAIL", False))
    quota_reminder_interval_sec: int = field(default_factory=lambda: _env_int("QUOTA_REMINDER_INTERVAL_SEC", 3600))

    # ---------- 對外網址 ----------
    # 產生給客戶貼的嵌入碼時要用。沒設就退回 localhost，
    # 後台會標明「尚未設定」——貼著 127.0.0.1 的嵌入碼在客戶網站上必定失效，
    # 寧可讓人一眼看出還沒設定，也不要給一段看起來像對的錯東西。
    public_base_url: str = field(default_factory=lambda: _env("PUBLIC_BASE_URL").rstrip("/"))

    # ---------- 管理後台 ----------
    # 沒設就等於後台完全關閉——不允許「沒設密碼＝不用密碼」這種預設。
    admin_token: str = field(default_factory=lambda: _env("ADMIN_TOKEN"))

    # ---------- 背景工作與台帳維護 ----------
    # 這兩個間隔決定 app/main.py 起的兩個背景迴圈多久跑一輪。
    # 設成 0 或負數等於**不啟動**那一個迴圈——那是部署當下出事時唯一的退路，
    # 但代價是那件事又變回「沒有人做」，所以停用時 lifespan 會吼一行 warning，
    # 不會讓「關掉了」跟「在跑但沒事做」長成同一個樣子。
    #
    # worker 取 30 秒：租約預設 60 秒，取一半是為了讓「租約過期、被 recover_expired
    # 放回佇列」的工作最慢也在一個租約週期內被撿走。匯入知識庫沒有顧客在等，
    # 再密只是多打空轉的查詢；再疏則會讓被中斷的工作停在原地更久。
    background_worker_interval_sec: int = field(
        default_factory=lambda: _env_int("BACKGROUND_WORKER_INTERVAL_SEC", 30))
    # 租約長度。60 秒必須大於單段的供應商上限（45 秒，見 background_worker），
    # 否則心跳還沒回來租約就過期，工作會被自己的回收機制搶走。
    background_worker_lease_sec: int = field(
        default_factory=lambda: _env_int("BACKGROUND_WORKER_LEASE_SEC", 60))
    # 用量台帳回收：15 分鐘沒有結果的 pending 事件視為卡住。
    # 15 分鐘遠大於任何一次合法的呼叫（單段供應商上限 45 秒、線上 embedding 15 秒），
    # 所以不會誤殺還在飛的事件；五分鐘掃一次，最壞情況是 20 分鐘後才被標記，
    # 仍在日檢 stuck_pending 的解析度內。
    usage_reclaim_interval_sec: int = field(
        default_factory=lambda: _env_int("USAGE_RECLAIM_INTERVAL_SEC", 300))
    usage_reclaim_after_minutes: int = field(
        default_factory=lambda: _env_int("USAGE_RECLAIM_AFTER_MINUTES", 15))

    # ---------- 通道限制 ----------
    # LINE 的 reply token 約 1 分鐘失效，留安全邊際
    line_reply_deadline_sec: int = 45


settings = Settings()


# ---------- 對外網址的安全檢查（Codex 2026-09-13 C1 r2） ----------
# PUBLIC_BASE_URL 同時決定三件事：嵌入碼、後台 cookie 的 Secure、CSRF 閘接受的來源。
# 設成 http://（非 loopback）等於把三件事一起放鬆：cookie 走明文、跨站閘多信一個 http 來源。
# 所以正式部署只接受 https；http 只准 loopback（本機開發）。壞設定在啟動時就擋（app/main.py lifespan），不等出事。
# urlsplit("http://[::1]:8000").hostname 是 "::1"（沒有中括號）——Codex r3 抓到寫成 "[::1]" 會讓 IPv6 loopback 被誤拒。
_LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")


def public_base_url_problem(url: str) -> str | None:
    """回 None 表示可接受；否則回一句能直接印出來的錯誤。空字串視為「未設定」，可接受（後台會標示未設定）。"""
    if not url:
        return None
    from urllib.parse import urlsplit
    parts = urlsplit(url)
    if parts.scheme == "https" and parts.netloc:
        return None
    if parts.scheme == "http" and parts.hostname in _LOOPBACK_HOSTS:
        return None
    return (f"PUBLIC_BASE_URL={url!r} 不是 https：正式部署的公開網址必須是 https://…，"
            f"本機開發只准 http://localhost 或 http://127.0.0.1。這個值會決定後台 cookie 的 Secure 與跨站寫入閘的可信來源，不能放鬆。")


def cookie_secure_for(url: str) -> bool:
    """後台 cookie 要不要加 Secure：只有明確設成 loopback http 的本機開發才不加；沒設也算正式（fail-closed）。"""
    from urllib.parse import urlsplit
    parts = urlsplit(url or "")
    return not (parts.scheme == "http" and parts.hostname in _LOOPBACK_HOSTS)

# 這些是「有金錢或法律後果」的主題，一律不讓 AI 生成，直接轉真人。
# 用架構排除風險，比叫模型自律可靠得多。
HIGH_RISK_KEYWORDS = [
    # 繁中
    "退款", "退費", "賠償", "求償", "索賠", "訴訟", "律師", "法院",
    # 個資相關看「動作」不看「話題」：
    #   「你們怎麼保護個人資料」= 隱私權政策問答，網站有寫，該回答（實測分數 0.952）
    #   「刪除我的個人資料」= 個資法／GDPR 權利請求，有法律時限，必須轉真人
    # 原本把「個資」「個人資料」整個列為高風險，會把每一題隱私權 FAQ 都擋掉。
    "刪除個資", "刪除個人資料", "移除個人資料", "個資外洩", "個資外流",
    "調閱個人資料", "索取個人資料", "更正個人資料", "個資法",
    "delete my data", "delete my personal", "erase my data", "data breach",
    "契約", "合約條款", "解約", "違約金",
    "報稅", "診斷", "副作用",
    # English
    "refund", "chargeback", "compensation", "lawsuit", "attorney", "legal action",
    "cancel my contract", "terminate the contract", "penalty fee", "gdpr",
]

# 客戶明確要求真人
HUMAN_REQUEST_KEYWORDS = [
    "真人", "專員", "客服人員", "聯絡客服", "人工客服", "轉人工", "轉接", "找人", "有人在嗎", "我要找",
    "human", "real person", "agent", "representative", "talk to someone",
]
