# -*- coding: utf-8 -*-
"""對話的決策狀態（次階段計畫關卡 3，規格 v3 §四刀 3）：七個欄位、一條對話一份、每輪更新。

    current_goal        顧客現在要什麼（quote／implementation／product／outdoor_safety／handoff／…）
    last_route          上一輪走了哪條路（chat_core 的 model_used，或 handoff）
    route_depth         連續停留在「服務路線」的輪數；閒聊／導回／安全回覆歸零；不認得的路不累加
    lead_maturity       browse → qualified → handoff_ready，只進不退（進了服務路線不可無故倒退）
    next_best_action    answer／ask_role／quote／collect_contact／handoff／wait_human
    handoff_readiness   0–5，沿用 conversation_state 的推估
    service_mode        bot／waiting／human（現在是誰在服務）

怎麼存：跟顧客卡、摘要、留言流程一樣，用 `messages` 表的 system message（前綴 `decision_state:`），
**不改 schema**。`Store.get_history` 只取 user／assistant，所以它永遠不會漏進模型的上下文。
每輪新增一則而不是 UPDATE——歷史留著，事後才追得出「為什麼那時候這樣路由」（Codex 2026-09-14：保留 INSERT）。

入口：`Store.record_decision_turn`（app/store.py）。這一版只做「模型＋規則＋讀寫」；
通道的每一個「已落地 assistant 回覆」出口怎麼呼叫它是步驟 2（Codex：先把出口集中，各出口帶真通道測試）。
"""
from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, replace

from .conversation_state import derive_conversation_state

logger = logging.getLogger(__name__)

PREFIX = "decision_state:"
MODEL_TAG = "decision-state"
LOCK_NAMESPACE = 4208   # advisory lock 命名空間；4207 是建單／催促（store.py），不可共用
HANDOFF_LOCK_NAMESPACE = 4207

MATURITY_ORDER = ("browse", "qualified", "handoff_ready")
SERVICE_MODES = ("bot", "waiting", "human")
ACTIONS = ("answer", "ask_role", "quote", "collect_contact", "handoff", "wait_human")
MAX_READINESS = 5

# last_route 的值就是 chat_core／通道寫進 messages.model_used 的字串（或 "handoff"）。
# 哪些算「在服務路線上」要**明列**（Codex 2026-09-14）：不認得的路一律不累加深度——
# 寧可少算一輪，不要把某個新加的閒聊變體算成服務路線。
SERVICE_ROUTES = frozenset({
    # 接地回答：chat_core 依 use_pro 寫 "pro" 或 "flash"（Codex r2 抓到 flash 漏列——字面 grep 只抓得到 "pro"）
    "local-menu", "pro", "flash", "qwen-grounded", "cache", "legacy_qa", "service-recovery",
    "handoff", "human-agent", "handoff-status", "handoff-resume-bot", "agent-takeover-notice",
    "line-support-waiting", "line-support-waiting-progress", "line-support-waiting-timeout", "line-support-offline-form",
})
OFF_ROUTES = frozenset({
    "", "smalltalk", "chitchat", "playful-local", "handoff-chitchat", "service-redirect", "safety-rule",
})


def route_label(model_used: str | None, handoff: bool = False) -> str:
    """一則回覆 → last_route：轉真人優先，其餘用 model_used。"""
    return "handoff" if handoff else str(model_used or "")


def on_service_route(route: str) -> bool:
    return route in SERVICE_ROUTES


@dataclass(frozen=True)
class DecisionState:
    current_goal: str = ""
    last_route: str = ""
    route_depth: int = 0
    lead_maturity: str = "browse"
    next_best_action: str = "answer"
    handoff_readiness: int = 0
    service_mode: str = "bot"

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, sort_keys=True)

    @classmethod
    def from_json(cls, raw: str) -> "DecisionState":
        """壞的一律退回初始狀態：舊資料、手改過的列、型別錯的值，都不能把路由帶進沒定義的狀態
        （Codex 2026-09-14：只驗兩個 enum 不夠，route_depth 是字串會在加法時炸）。"""
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            return cls()
        if not isinstance(data, dict):
            return cls()
        goal, route = data.get("current_goal", ""), data.get("last_route", "")
        depth, readiness = data.get("route_depth", 0), data.get("handoff_readiness", 0)
        maturity, action, mode = (data.get("lead_maturity", "browse"), data.get("next_best_action", "answer"),
                                  data.get("service_mode", "bot"))
        ok = (isinstance(goal, str) and isinstance(route, str)
              and type(depth) is int and depth >= 0
              and type(readiness) is int and 0 <= readiness <= MAX_READINESS
              and maturity in MATURITY_ORDER and action in ACTIONS and mode in SERVICE_MODES)
        if not ok:
            return cls()
        return cls(current_goal=goal, last_route=route, route_depth=depth, lead_maturity=maturity,
                   next_best_action=action, handoff_readiness=readiness, service_mode=mode)


def _maturity_max(a: str, b: str) -> str:
    return max((a, b), key=lambda m: MATURITY_ORDER.index(m) if m in MATURITY_ORDER else -1)


def advance(prev: DecisionState | None, *, message: str, history: list[dict] | None,
            route: str, service_mode: str = "bot") -> DecisionState:
    """純函式：上一輪狀態＋這一輪（訊息、歷史、實際走的路、誰在服務）→ 這一輪狀態。

    只有這裡會寫規則，所以規則有一個地方可以被測、被改：
    - 目標只在推估認得出來時更新，認不出來就沿用（一句「都有」不該把目標洗掉）
    - 成熟度只進不退
    - 服務路線連續停留 → 深度累加；離開（閒聊／導回）→ 歸零；不認得的路 → 歸零（不猜）
    - 真人在服務或排隊中 → 下一步一律 wait_human，機器人不搶話
    """
    prev = prev or DecisionState()
    derived = derive_conversation_state(message, history or [])
    goal = derived.intent_guess if derived.intent_guess != "unknown" else prev.current_goal
    depth = prev.route_depth + 1 if on_service_route(route) else 0
    maturity = _maturity_max(prev.lead_maturity, derived.lead_stage)
    mode = service_mode if service_mode in SERVICE_MODES else "bot"
    if mode != "bot":
        action = "wait_human"
    elif route == "handoff" or goal == "handoff":
        action = "handoff"
    elif derived.handoff_readiness >= 4 or maturity == "handoff_ready":
        action = "collect_contact"
    elif goal in {"quote", "implementation"}:
        action = "quote"
    elif derived.role_guess == "unknown" and depth >= 2:
        action = "ask_role"
    else:
        action = "answer"
    return replace(prev, current_goal=goal, last_route=route, route_depth=depth, lead_maturity=maturity,
                   next_best_action=action, handoff_readiness=derived.handoff_readiness, service_mode=mode)


async def _service_mode(conn, conversation_id: int, *, strict: bool = False) -> str:
    """現在是誰在服務：有未結案工單且已指派 → human；未指派 → waiting；沒有工單 → bot。

    不用 Store.get_handoff_assignment：它把「沒有工單」和「有工單但沒人接」都回 waiting，
    而這兩件事對機器人的意思完全相反（一個該正常回答，一個該讓路）。
    欄位不在（005／041 沒套）→ 記 log、當 bot：這是部署前置條件，缺了要看得見（Codex 2026-09-14）。"""
    try:
        # 巢狀 transaction ＝ savepoint：查詢失敗只回滾這一小段，外層交易還活著、狀態照樣寫得進去。
        # 沒有這一層的話，PostgreSQL 會把整個交易標成 aborted，後面的讀寫全部跟著死。
        async with conn.transaction():
            row = await conn.fetchrow(
                "SELECT assigned_session_id IS NOT NULL AS assigned FROM handoffs"
                " WHERE conversation_id = $1 AND resolved_at IS NULL ORDER BY created_at DESC LIMIT 1", conversation_id)
    except Exception as exc:   # asyncpg.UndefinedColumnError 等：schema 不齊
        logger.error("決策狀態讀不到工單欄位（005／041 未套？），先當 bot：%s", exc)
        if strict:
            # 記狀態時「不確定」可以當 bot（只是少記一輪）；但要拿它來**改變這一輪的回答**時，
            # 「不確定」必須等於「不調整」——查不到工單就不能說真人沒接手
            # （Codex D3 2b r1 Major：吞掉錯誤會讓舊的高意圖狀態繼續生效）。
            raise
        return "bot"
    if row is None:
        return "bot"
    return "human" if row["assigned"] else "waiting"


async def _load(conn, conversation_id: int) -> DecisionState:
    raw = await conn.fetchval(
        "SELECT content FROM messages WHERE conversation_id = $1 AND role = 'system'"
        " AND content LIKE $2 ORDER BY id DESC LIMIT 1", conversation_id, PREFIX + "%")
    return DecisionState.from_json(raw.removeprefix(PREFIX)) if raw else DecisionState()


async def load(pool, conversation_id: int) -> DecisionState:
    """最新一則 decision_state 的 system message；沒有就是初始狀態。"""
    async with pool.acquire() as conn:
        return await _load(conn, conversation_id)


async def _recent_dialogue(conn, conversation_id: int, limit: int = 6) -> tuple[str, list[dict]]:
    """交易內撈：最後一句顧客訊息＋最近幾則 user/assistant（推估目標與身分用）。"""
    rows = await conn.fetch(
        "SELECT role, content FROM messages WHERE conversation_id = $1 AND role IN ('user', 'assistant')"
        " ORDER BY id DESC LIMIT $2", conversation_id, limit)
    history = [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]
    message = next((m["content"] for m in reversed(history) if m["role"] == "user"), "")
    return message, history


async def lock(conn, conversation_id: int) -> None:
    """這條對話的 advisory lock（交易結束自動釋放）。存 assistant 回覆與推進狀態都在這把鎖裡，
    所以「哪一則回覆是最新的」和「狀態指向哪一則」永遠一致。

    鍵用「命名空間＋對話 id」雙 int4，跟建單／催促鎖（store.py 的 4207）同型、不同命名空間：
    不經 hashtext，所以不同對話絕不會撞鍵互等（Codex 2a r2 Minor：hashtext 是 32 位元雜湊）；
    命名空間不同，所以跟建單鎖不互擋、也不會構成循環等待。int4 上限與 4207 那把相同。"""
    await conn.execute("SELECT pg_advisory_xact_lock($1, $2)", LOCK_NAMESPACE, conversation_id)


async def record_turn_locked(conn, conversation_id: int, *, route: str, message: str | None = None,
                             history: list[dict] | None = None, service_mode: str | None = None) -> DecisionState:
    """呼叫者已在交易內、已持有 lock()：讀 → 推進 → 存。

    整段包在 savepoint 裡：任何失敗只回滾這一小段、記 log、回初始狀態，**外層交易裡已落地的顧客回覆不受影響**
    （Codex 2026-09-14 2a：狀態失敗不能回滾回覆）。message／history 沒給就在交易內從 messages 撈。"""
    try:
        async with conn.transaction():
            if message is None:
                message, fetched = await _recent_dialogue(conn, conversation_id)
                history = fetched if history is None else history
            mode = service_mode if service_mode is not None else await _service_mode(conn, conversation_id)
            prev = await _load(conn, conversation_id)
            state = advance(prev, message=message, history=history, route=route, service_mode=mode)
            await conn.execute(
                "INSERT INTO messages (conversation_id, role, content, model_used) VALUES ($1, 'system', $2, $3)",
                conversation_id, PREFIX + state.to_json(), MODEL_TAG)
            return state
    except Exception:
        logger.exception("決策狀態更新失敗 conversation_id=%s", conversation_id)
        return DecisionState()


async def record_turn(pool, conversation_id: int, *, route: str, message: str | None = None,
                      history: list[dict] | None = None, service_mode: str | None = None) -> DecisionState:
    """獨立一輪（不附帶存回覆）：自己開交易、取鎖，再走 record_turn_locked。
    Codex 2026-09-14 r1：三次連線沒鎖，同一 session 兩則訊息並發會用同一個前態算、後寫者蓋掉前者的深度。
    任何失敗只記 log、回初始狀態——這是掛在顧客訊息流程上的旁路，不能讓顧客收不到回覆。"""
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                await lock(conn, conversation_id)
                return await record_turn_locked(conn, conversation_id, route=route, message=message,
                                                history=history, service_mode=service_mode)
    except Exception:
        logger.exception("決策狀態更新失敗 conversation_id=%s", conversation_id)
        return DecisionState()
