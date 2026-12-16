"""旅程排程器：把三條旅程接上時間，而且**預設一則都不送**。

`app/journeys.py` 已經把三條旅程做完了——挑得出人（`enroll_eligible`）、
算得出誰到期（`due_enrollments`）、送得出去（`run_journey`）。缺的只有
「有東西定時去呼叫它們」：現在那三支函式沒有任何呼叫者，所以整套旅程
實際上一則都不會發。這個檔案就是那個呼叫者。

---------------------------------------------------------------- 兩件事分開

排程器做的事刻意分成兩半，因為它們的代價完全不對稱：

    排入（enroll_eligible）  只是在資料庫記一筆「這個人到期時該收到訊息」。
                             不送訊息、不佔額度、可以 pause、可以直接刪掉。
                             所以它**自動跑**。
    送出（run_journey）      訊息出去就收不回來，被打擾到封鎖不可逆。
                             所以它**預設只做預演**。

先排再送還有一個好處：誰會收到，在真的送出之前就看得見。後台可以先看、
有問題可以先 pause，而不是等訊息出去了才知道排錯人（這也是
`enroll_eligible` 的 docstring 一開始就寫的理由）。

------------------------------------------------------------ 送出的兩道開關

真的送出去要**同時**滿足兩個條件，缺一個就退回預演（見 `_send_decision`）：

    1. `apply=True`      ——明確開啟。預設是 False。
    2. 非空的 `allow_list` ——明確列出誰可以收到。空的是拒絕，不是「發給全部」。

為什麼是兩個而不是一個：這兩個條件對應兩種不同的「忘記」。忘記開 apply 的人
以為自己送了，結果只是預演——沒有人受害。忘記給名單的人以為自己限縮了對象，
如果程式把空名單解讀成「全部」，那一輪就會把整個品牌的人都打擾一遍，
而輕用量方案每月只有 200 則、不可加購。兩種忘記的結果都必須是「不送」。

團隊 保留了「第一則真實推播的收件人由他指定」這個決定權；`run_journey` 的
`allow_list` 是那句話的機械化，這裡只是不去繞過它。

------------------------------------------------------------------ 怎麼接上

這個檔案原本刻意不把自己接到 `app/main.py`——接上去是另一個人的決定，
而「一個會自動發訊息的迴圈被順手接進啟動流程」正是最不該安靜發生的事。
**2026-09-18 W3（commit 4f9fa52）已經由 `app/main.py` 的 lifespan 接上背景迴圈**，
同日 12:30 隨 a35c2e0 上了正式站；具名的 task 放在 `app.state.journey_task`。
另一種接法是外部排程（Windows 工作排程器／cron）跑命令列：

    D:\\cs-bot\\.venv\\Scripts\\python.exe -m app.journey_runner --tenant 1

**不要兩種都接**：排入有唯一鍵擋重複，但預演與資料庫查詢會加倍。

兩條路徑都送不出任何訊息：`journey_runner_loop` 與命令列都沒有開啟送出的參數
（理由見它們各自的 docstring）。真的要送，是工程端帶著一份名單呼叫
`tick(..., apply=True, allow_list=[...])`——與群發後台留下的路徑同一個形狀
（見 `app/admin_campaigns.py` 開頭）。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from . import journeys

logger = logging.getLogger(__name__)

# 兩輪排程之間隔多久。
#
# 五分鐘是「顧客感覺得到的即時」與「不要每分鐘掃一次全庫」之間的折衷：
# 旅程的延遲以小時計（最短的歡迎旅程也是幾小時），晚五分鐘沒有人看得出來，
# 但每一輪都要替每一條啟用中的旅程跑一次分眾查詢，一分鐘一次是四十倍的
# 資料庫壓力去換一個沒有人在意的差別。
DEFAULT_INTERVAL_SECONDS = 300

# 一輪最多替幾個品牌跑。沒有這個上限的話，品牌一多，一輪就會愈跑愈久，
# 而下一輪已經在敲門了。超過的品牌會在下一輪輪到——旅程晚一輪沒有代價。
MAX_TENANTS_PER_PASS = 50

# 啟用中的旅程。排程器只碰 active 的，理由見 active_journeys。
_ACTIVE_JOURNEYS = """
    SELECT id, slug, name, kind, status, delay_hours
      FROM journeys
     WHERE tenant_id = $1 AND status = $2
     ORDER BY id
"""


@dataclass
class TickReport:
    """一個品牌跑一輪的結果。

    `applied` 是「這一輪有沒有真的送出」，不是「有沒有被要求送出」——
    被拒絕的送出要求會落在 `refusals` 裡。兩者分開記，是為了讓
    「我明明開了 apply 為什麼沒發」這個問題在報告裡就答得出來，
    而不是要去翻日誌。
    """

    tenant_id: int
    applied: bool = False
    enrolled: int = 0
    planned: int = 0
    sent: int = 0
    failed: int = 0
    skipped: int = 0
    cancelled: int = 0
    quota_used: int = 0
    refusals: list[str] = field(default_factory=list)
    per_journey: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"tenant_id": self.tenant_id, "applied": self.applied,
                "enrolled": self.enrolled, "planned": self.planned,
                "sent": self.sent, "failed": self.failed, "skipped": self.skipped,
                "cancelled": self.cancelled, "quota_used": self.quota_used,
                "refusals": self.refusals, "per_journey": self.per_journey}


# ------------------------------------------------------------------ 心跳
#
# 為什麼要有：旅程每五分鐘一輪，而這幾天四個品牌都是「排入 0 人、到期 0 人」。
# 迴圈正常在跑但沒人符合，跟迴圈卡住或已經死掉，在後台看起來一模一樣——
# 以前只能去讀正式站 GBK 編碼的 err.log 才分得出來。
#
# 心跳只記在記憶體（app.state），不寫資料庫：正式站是單一行程，而寫進資料庫
# 會多一種「資料庫掛了、心跳也寫不進去」的耦合；重啟後歸零是刻意的（下一輪就補上）。
#
# 兩條門檻刻意分開，因為它們回答的是不同的問題：
#   「這一輪跑太久了」＝進行中超過 MAX_PASS_SECONDS → 卡住。
#       連線池沒有取用逾時（app/main.py 的 create_pool），pool.acquire() 可以永遠等，
#       那時 task 沒死、task.done() 是 False，跟健康時長得一樣——所以要記「這一輪何時開始」。
#   「太久沒有跑完一輪」＝上一輪完成距今超過 STALE_FACTOR × interval → 停擺。
#       門檻跟著 interval 走；深夜不放寬：迴圈本身不受 21:00–08:00 不打擾時段影響
#       （那只影響送出，而這裡一則都不送），放寬只會讓卡住在夜裡藏十一個小時。
#
# 「跑完一輪」≠「排到人」：`JourneyError` 被吞掉（見 tick）時這一輪仍算跑完，
# 四個品牌都 0 人也是 ok。把 0 人當成故障，後台每天都會亮錯燈。

MAX_PASS_SECONDS = 30 * 60
STALE_FACTOR = 3


def _now() -> datetime:
    """心跳一律用帶時區的 UTC。測試換掉這一支來凍結時間。"""
    return datetime.now(timezone.utc)


@dataclass
class Heartbeat:
    """背景迴圈留在 `app.state.journey_heartbeat` 的紀錄。"""

    interval_seconds: int = DEFAULT_INTERVAL_SECONDS
    loop_started_at: datetime | None = None
    last_pass_started_at: datetime | None = None
    last_pass_ok_at: datetime | None = None
    # 只記例外的類別名稱：原文可能帶連線字串，而且後台只需要知道「哪一類壞了」。
    last_error: str | None = None
    last_error_at: datetime | None = None
    # 上一輪（成功那一輪）的摘要：品牌數與各項人數的合計。
    last_summary: dict | None = None


@dataclass(frozen=True)
class LoopStatus:
    """給後台顯示的狀態。`state` 是機器讀的，`headline`／`detail` 是給人看的。"""

    state: str        # missing / dead / starting / running / stuck / failing / stale / ok
    headline: str
    detail: str
    # 刻意沒有「healthy」這種布林屬性：顯示層要看 state 本身。把 starting／running／ok
    # 併成一個「健康」的話，下一個人會拿它決定畫不畫，正常時那一行就又消失了（Grok r1 I8）。


def summarise_pass(reports: list[TickReport]) -> dict:
    """一輪各品牌報告的合計。放進心跳，讓後台不讀 log 也答得出「是 0 人還是沒跑」。"""
    return {
        "tenants": len(reports),
        "enrolled": sum(r.enrolled for r in reports),
        "planned": sum(r.planned for r in reports),
        "sent": sum(r.sent for r in reports),
        "applied": any(r.applied for r in reports),
    }


def _ago(now: datetime, then: datetime) -> str:
    minutes = int((now - then).total_seconds() // 60)
    return "不到 1 分鐘前" if minutes < 1 else f"{minutes} 分鐘前"


def loop_status(heartbeat: Heartbeat | None, task, *, now: datetime) -> LoopStatus:
    """旅程排程現在是什麼狀態。純函式：後台總覽與測試都呼叫這一支，不另開讀取路徑。

    `task` 是具名的 `app.state.journey_task`，不是從無名的 background_loops 串列裡
    用位置撈的——串列前面多插一個迴圈，用位置找就會看錯人。
    """
    if now.tzinfo is None:
        raise ValueError("now 必須帶時區；心跳一律用 UTC，混用沒有時區的時間會差八小時")
    if heartbeat is None and task is None:
        return LoopStatus("missing", "旅程排程沒有啟動",
                          "這個行程裡找不到旅程排程的背景工作，也沒有任何一輪的紀錄。")
    if task is not None and task.done():
        if task.cancelled():
            why = "背景工作已被取消"
        else:
            exc = task.exception()
            why = (f"背景工作因為 {type(exc).__name__} 結束了" if exc is not None
                   else "背景工作自己結束了（迴圈不該有出口）")
        return LoopStatus("dead", "旅程排程已經停止",
                          f"{why}。重啟服務才會重新開始；在那之前不會有人被排入旅程。")
    if heartbeat is None:
        return LoopStatus("starting", "旅程排程啟動中", "背景工作已經起來，還沒開始第一輪。")

    interval = heartbeat.interval_seconds
    started = heartbeat.last_pass_started_at
    ok_at = heartbeat.last_pass_ok_at
    ends = [t for t in (ok_at, heartbeat.last_error_at) if t is not None]
    last_end = max(ends) if ends else None
    in_progress = started is not None and (last_end is None or started > last_end)

    if in_progress:
        if now - started > timedelta(seconds=MAX_PASS_SECONDS):
            return LoopStatus("stuck", "旅程排程卡住了",
                              f"這一輪從 {_ago(now, started)}開始，到現在還沒跑完"
                              f"（上限 {MAX_PASS_SECONDS // 60} 分鐘）。背景工作還活著，"
                              "最常見的原因是在等資料庫連線。")
        if heartbeat.last_error:
            # 上一輪失敗、這一輪正在重試：不能寫「正常」。成功之前 last_error 不會被清掉，
            # 所以只看「這一輪進行中」的話，重試期間值班的人會看到綠字（Grok r1 Minor 1）。
            last_ok = f"上一次成功是 {_ago(now, ok_at)}" if ok_at else "開機以來還沒有成功過"
            return LoopStatus("failing", "旅程排程最近一輪失敗（正在重試）",
                              f"最近一輪因為 {heartbeat.last_error} 失敗；這一輪從 {_ago(now, started)}"
                              f"開始重試，還在跑；{last_ok}。")
        if ok_at is None:
            return LoopStatus("starting", "旅程排程啟動中",
                              f"第一輪從 {_ago(now, started)}開始，還在跑。")
        return LoopStatus("running", "旅程排程正常（這一輪進行中）",
                          f"這一輪從 {_ago(now, started)}開始；上一輪在 {_ago(now, ok_at)}完成。")

    if heartbeat.last_error:
        last_ok = f"上一次成功是 {_ago(now, ok_at)}" if ok_at else "開機以來還沒有成功過"
        return LoopStatus("failing", "旅程排程最近一輪失敗",
                          f"最近一輪因為 {heartbeat.last_error} 失敗，下一輪會自動重試；{last_ok}。")
    if ok_at is None:
        return LoopStatus("starting", "旅程排程啟動中", "還沒有完成第一輪。")
    if now - ok_at > timedelta(seconds=STALE_FACTOR * interval):
        return LoopStatus("stale", "旅程排程太久沒有跑完一輪",
                          f"上一輪在 {_ago(now, ok_at)}完成，超過 {STALE_FACTOR * interval // 60} 分鐘"
                          f"（{STALE_FACTOR} 輪）沒有新的一輪。背景工作沒有報錯，但也沒有在前進。")
    s = heartbeat.last_summary or {}
    return LoopStatus("ok", "旅程排程正常",
                      f"上一輪在 {_ago(now, ok_at)}完成：{s.get('tenants', 0)} 個品牌、"
                      f"排入 {s.get('enrolled', 0)} 人、到期 {s.get('planned', 0)} 人、"
                      f"送出 {s.get('sent', 0)} 則。0 人代表這一輪沒有人符合條件，不是故障。")


def _clean_allow_list(raw) -> tuple[str, ...]:
    """把名單收斂成「真的有內容的識別碼」。

    為什麼要做這一步：名單多半來自環境變數或設定檔，而
    `os.environ.get("JOURNEY_ALLOW", "").split(",")` 會得到 `['']`——
    那是一個**長度為 1** 的串列，`if allow_list:` 判斷會說「有名單」，
    於是「忘記填」偽裝成「填好了」通過了空名單那道鎖。
    洗掉空白之後，忘記填的結果回到它該有的樣子：空的，也就是拒絕送出。
    """
    return tuple(str(item).strip() for item in (raw or ()) if str(item).strip())


def _send_decision(apply: bool, allow: tuple[str, ...]) -> tuple[bool, str]:
    """這一輪要不要真的送。回傳 (真的送嗎, 不送的話一句人話)。

    兩個條件的檢查刻意集中在這一支，而不是散在呼叫點：散開來寫的話，
    日後新增一個進入點（另一支 CLI、另一個後台按鈕）的人只會照抄其中一半，
    而少抄的那一半永遠是比較囉唆的那一個——也就是名單。
    """
    if not apply:
        return False, ("這一輪只做預演：沒有明確開啟送出（apply 預設是 False）。"
                       "預演會把每個人會被怎麼處理算一遍，但一則都不送。")
    if not allow:
        return False, ("要求送出，但沒有給收件人名單，所以這一輪退回預演。"
                       "空名單是拒絕，不是「發給全部」——旅程是排程自動送的，"
                       "沒有人在旁邊看，猜錯的代價不可逆。")
    return True, ""


async def active_journeys(pool, tenant_id: int) -> list[dict]:
    """這個品牌有哪些旅程正在跑。

    排程器只碰 active 的，草稿與暫停中的連**排入**都不做，理由是排入是一張
    到期名單：草稿被啟用的那一刻，先前排進去的人會一起到期，而「所有人同時
    到期」是最糟的一種開場。暫停同理——暫停是「先停下來再想」，一邊想一邊
    讓待送名單長大，等於沒有停。

    （草稿仍然可以預演，走的是 `preview_journey`，那條路不寫任何一列。）

    這句 SQL 硬含 tenant_id 等值。排程器沒有人看著，品牌牆在這個專案裡是
    「每一句 SQL 自己帶」，不是「呼叫端記得帶」。
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(_ACTIVE_JOURNEYS, tenant_id, journeys.ACTIVE)
    return [dict(r) for r in rows]


async def preview_journey(pool, journey_id: int, *, now: datetime | None = None,
                          push=None) -> journeys.RunReport:
    """預演一條旅程：真的送出會發生什麼事，整個算一遍，然後什麼都不做。

    名單刻意取「所有到期的人」，因為預演要回答的問題是「真的送會發給誰」，
    而不是「發給我填的這幾個人會怎樣」。這與空名單那道鎖不衝突：那道鎖擋的是
    **送出**，而這裡 apply 永遠是 False——`run_journey` 在 apply=False 時
    不送訊息、也不改任何一列。

    apply 這裡寫死成 False 而不是接參數。接參數的話，這支函式就只差一個
    參數就會變成「發給全部人」的送出鈕，而那個參數遲早會有人加
    （同樣的理由寫在 `admin_campaigns.dry_run_campaign` 裡）。

    `push` 是測試用的注入點，與 `run_journey` 同一個：餵一個會記錄呼叫次數的
    假送出函式，然後斷言那個次數是 0。不注入的話，「預演沒送」只能靠相信註解。
    """
    due = await journeys.due_enrollments(pool, journey_id, now=now)
    everyone = [row["external_user_id"] for row in due if row["external_user_id"]]
    if not everyone:
        # 一個到期的人都沒有。`run_journey` 對空名單是拒絕（那是對的），
        # 所以這裡直接回一份空報告，而不是讓「今天沒人到期」變成一個例外。
        return journeys.RunReport(journey_id=journey_id, applied=False)
    return await journeys.run_journey(pool, journey_id, allow_list=everyone,
                                      apply=False, push=push, now=now)


async def tick(pool, *, tenant_id: int, allow_list=(), apply: bool = False,
               push=None, access_token: str = "",
               now: datetime | None = None) -> TickReport:
    """一個品牌跑一輪：先把符合條件的人排進來，再處理到期的。

    順序是固定的「先排入、後處理」，不是隨手排的：排入是可逆的（一列 pending
    紀錄，隨時可以 pause 或刪），處理是不可逆的（訊息送出去收不回來）。
    先做可逆的那一半，代表就算後半段因為缺名單而被拒絕、或整個排程被砍掉，
    「誰到期時該收到什麼」這件事仍然被記下來了，下一輪接得上。

    一條旅程炸掉不會讓其他旅程跟著停：旅程之間彼此獨立，而「有一條的條件寫壞了」
    不該變成「這個品牌所有旅程都停擺」。被跳過的旅程會留在 `refusals` 裡。
    """
    allow = _clean_allow_list(allow_list)
    sending, refusal = _send_decision(apply, allow)
    report = TickReport(tenant_id=tenant_id, applied=sending)
    if refusal:
        report.refusals.append(refusal)
    if apply and not sending:
        # 「我開了 apply 但什麼都沒發生」要在日誌裡看得見。降級成預演是安全的
        # 選擇，但安靜地降級會讓人以為訊息送出去了。
        logger.warning("旅程排程要求送出但被拒絕 tenant=%s：%s", tenant_id, refusal)

    for row in await active_journeys(pool, tenant_id):
        journey_id = row["id"]
        try:
            report.enrolled += await journeys.enroll_eligible(pool, journey_id, now)
            if sending:
                run = await journeys.run_journey(
                    pool, journey_id, allow_list=list(allow), apply=True,
                    push=push, access_token=access_token, now=now)
            else:
                run = await preview_journey(pool, journey_id, now=now, push=push)
        except journeys.JourneyError as exc:
            report.refusals.append(f"{row['slug']}：{exc}")
            logger.warning("旅程這一輪跳過 journey=%s slug=%s：%s",
                           journey_id, row["slug"], exc)
            continue

        report.planned += run.planned
        report.sent += run.sent
        report.failed += run.failed
        report.skipped += run.skipped
        report.cancelled += run.cancelled
        report.quota_used += run.quota_used
        report.per_journey.append({
            "journey_id": journey_id, "slug": row["slug"], "kind": row["kind"],
            "planned": run.planned, "sent": run.sent, "failed": run.failed,
            "skipped": run.skipped, "cancelled": run.cancelled,
        })

    logger.info("旅程排程一輪 tenant=%s 排入 %s 人、到期 %s 人、送出 %s（真的送＝%s）",
                tenant_id, report.enrolled, report.planned, report.sent, report.applied)
    return report


async def scheduled_pass(app, *, now: datetime | None = None,
                         push=None) -> list[TickReport]:
    """排程的一輪：每個品牌各跑一次 `tick`。

    **這支函式沒有開啟送出的參數，而且刻意不接受。** 它是被排程呼叫的那一支，
    也就是唯一一支「沒有人在旁邊看」的進入點；只要它能被說服送出訊息，
    前面兩道鎖就等於只剩下設定檔的一行。真的要送是人帶著名單呼叫 `tick`。

    `push` 存在的唯一理由是測試要證明這條路徑真的沒送（斷言假送出函式被呼叫
    0 次），與 `run_journey` 的注入點同一個用意。
    """
    reports: list[TickReport] = []
    for tenant in list(app.state.tenants.all())[:MAX_TENANTS_PER_PASS]:
        reports.append(await tick(app.state.pool, tenant_id=tenant.id,
                                  now=now, push=push))
    return reports


async def journey_runner_loop(app, sleep_seconds: int = DEFAULT_INTERVAL_SECONDS) -> None:
    """背景迴圈。由 `app/main.py` 的 lifespan 啟動（W3，2026-09-18）。

    任何一輪炸掉只記 log、下一輪重來（照 `annual_sync_loop` 與
    `opening_summary_loop` 的哲學）。光這樣的話，排程停掉沒有人會發現：
    旅程停掉的症狀是「都沒有人收到訊息」，跟「這個月沒有人符合條件」一模一樣。
    所以每一輪都在 `app.state.journey_heartbeat` 留下心跳，後台總覽用 `loop_status` 讀。

    寫入順序是這一支的全部重點：
      開始前寫 `last_pass_started_at` → 跑 → **返回之後**才寫 `last_pass_ok_at`。
    在開頭就寫「完成」的話，卡在 pool.acquire 的那一輪會看起來剛剛才跑完。
    `CancelledError` 是關機，不是故障，不寫進 `last_error`。
    """
    heartbeat = Heartbeat(interval_seconds=sleep_seconds, loop_started_at=_now())
    app.state.journey_heartbeat = heartbeat
    while True:
        heartbeat.last_pass_started_at = _now()
        try:
            reports = await scheduled_pass(app)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            heartbeat.last_error = type(exc).__name__
            heartbeat.last_error_at = _now()
            logger.exception("旅程排程背景迴圈失敗，下一輪自動重試")
        else:
            heartbeat.last_pass_ok_at = _now()
            heartbeat.last_error = None
            heartbeat.last_error_at = None
            heartbeat.last_summary = summarise_pass(reports)
        await asyncio.sleep(sleep_seconds)


# ------------------------------------------------------------------ 命令列

def _build_parser() -> argparse.ArgumentParser:
    """命令列**沒有** `--apply`，這是刻意的。

    這一支是要被貼進 Windows 工作排程器、然後兩年沒有人再看一眼的那一行指令。
    只要它有一個開關可以變成真的送出，那個開關遲早會被加進那一行，
    而排程器不會問任何人。所以命令列的天花板是「排入 ＋ 預演」，
    真的送出留在需要有人打字帶名單的 Python 呼叫上。
    """
    parser = argparse.ArgumentParser(
        prog="python -m app.journey_runner",
        description="旅程排程器：把符合條件的人排進旅程，並預演到期的那些。一則都不送。")
    parser.add_argument("--tenant", type=int, action="append", required=True,
                        metavar="ID", help="要跑的品牌編號，可以重複指定")
    parser.add_argument("--json", action="store_true",
                        help="輸出完整報告的 JSON（預設只印一行摘要）")
    return parser


async def _run_cli(argv=None) -> int:
    import asyncpg

    from .config import settings

    args = _build_parser().parse_args(argv)
    pool = await asyncpg.create_pool(settings.database_url, min_size=1, max_size=2)
    try:
        for tenant_id in args.tenant:
            report = await tick(pool, tenant_id=tenant_id)
            if args.json:
                print(json.dumps(report.as_dict(), ensure_ascii=False, indent=2))
            else:
                print(f"品牌 {tenant_id}：新排入 {report.enrolled} 人、"
                      f"到期 {report.planned} 人、"
                      f"預演會跳過 {report.skipped} 人／取消 {report.cancelled} 人"
                      f"（真的送出：否）")
    finally:
        await pool.close()
    return 0


if __name__ == "__main__":  # pragma: no cover - 由排程器呼叫，不在測試裡跑
    raise SystemExit(asyncio.run(_run_cli()))
