# -*- coding: utf-8 -*-
"""UT 人工提醒及完整對話入口的任務回歸。"""
from __future__ import annotations

import asyncio
import pathlib
import os
import subprocess
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from app import admin, observability  # noqa: E402
from test_workbench_behaviour import FakeConn, _render_with_conn, make_row, render  # noqa: E402


def alert_js() -> str:
    page = admin._page("測試", "").body.decode("utf-8")
    start = page.index("function csbotAnnounce(")
    end = page.index("function csbotRenderSoundToggle(", start)
    js = page[start:end]
    if os.environ.get("UT_HANDOFF_TEST_VIOLATION") == "1":
        # 故意拿掉離線拒絕，應使任務測試非零；只改記憶中的測試輸入，不碰產品檔。
        js = js.replace("!csbotAlertOn() || !csbotPresenceReady",
                        "!csbotAlertOn() || false", 1)
    return js


def beep_js() -> str:
    page = admin._page("測試", "").body.decode("utf-8")
    start = page.index("function csbotBeep(")
    end = page.index("function csbotReadStamp(", start)
    return page[start:end]


def heartbeat_js() -> str:
    page = admin._page("測試", "").body.decode("utf-8")
    start = page.index("async function csbotHeartbeat(")
    end = page.index("async function csbotSuggestAnswer(", start)
    return page[start:end]


def poll_js() -> str:
    page = admin._page("測試", "").body.decode("utf-8")
    start = page.index("async function csbotAlertPoll(")
    end = page.index("function csbotSchedulePoll(", start)
    return page[start:end]


# 底下三支是 2026-09-18「401 停止輪詢」那一刀新增的切片。既有四支一個字都沒動。
#
# 為什麼要有 session_globals_js()：閂那幾個全域寫在函式外面，任何一支切片都抓不到它。
# 不單獨取出來的話，新測試就得自己在 ctx 裡塞一個假的閂——那等於用替身測替身，
# 而替身永遠不會說少了什麼。


def session_globals_js() -> str:
    """整段全域宣告，不是只有閂那一行。

    `csbotSessionExpired()` 會讀 `csbotPollTimer` 與 `csbotSeenTimer`，而它們宣告在
    隔壁那一行。只切閂那一行的話，vm 裡讀到未宣告的變數會丟 ReferenceError，
    那個例外又會被 `csbotHeartbeat` 的 catch 吃掉——畫面顯示「心跳中斷」，
    測試看到的是「過期處理好像沒生效」。實測踩過，所以整段一起切。
    """
    page = admin._page("測試", "").body.decode("utf-8")
    start = page.index("var csbotSeenId = 0, csbotPollTimer")
    end = page.index("csbotSeenTenant = null;", start) + len("csbotSeenTenant = null;")
    return page[start:end] + "\n"


def session_expired_js() -> str:
    """共用的過期處理本體。**新測試用的是這一支真的**，不是 ctx 裡的空殼。"""
    page = admin._page("測試", "").body.decode("utf-8")
    start = page.index("function csbotSessionExpired(")
    end = page.index("async function csbotHeartbeat(", start)
    return page[start:end]


def presence_boot_js() -> str:
    """開頁那段 DOMContentLoaded：選品牌、選客服狀態，以及切換時的重設。

    Grok 2026-09-18 指出：過期之後切換品牌或狀態，重設那支會把「登入已過期」
    改寫成「正在確認客服待命狀態」。它包在 DOMContentLoaded 的閉包裡，
    沒有任何一支既有切片看得到，所以單獨切。
    """
    page = admin._page("測試", "").body.decode("utf-8")
    anchor = page.index("const select = document.getElementById('agent-presence-select');")
    start = page.rindex("document.addEventListener('DOMContentLoaded'", 0, anchor)
    end = page.index("/* ---- 轉真人提醒", start)
    return page[start:end]


def schedule_poll_js() -> str:
    """輪詢排程。visibilitychange 會呼叫它，所以「過期後它還會不會重建計時器」要單獨驗。"""
    page = admin._page("測試", "").body.decode("utf-8")
    start = page.index("function csbotSchedulePoll(")
    end = page.index("document.addEventListener('visibilitychange'", start)
    return page[start:end]


class HandoffAlertHistoryTests(unittest.TestCase):
    def test_online_alert_allow_and_offline_mute_deny(self):
        harness = r"""
const vm = require('node:vm');
const fs = require('node:fs');
const fn = fs.readFileSync(0, 'utf8');
let enabled = true, ready = false, beeped = 0, spoken = [];
const stamps = {};
const ctx = {
  csbotAlertOn: () => enabled,
  csbotReadStamp: k => stamps[k] || 0,
  csbotWriteStamp: (k, v) => { stamps[k] = v; },
  csbotBeep: () => { beeped++; },
  window: { speechSynthesis: true },
  speechSynthesis: { cancel() {}, speak(v) { spoken.push(v.text); } },
  SpeechSynthesisUtterance: function(text) { this.text = text; },
  Date: { now: () => 1000000 },
};
Object.defineProperty(ctx, 'csbotPresenceReady', { get: () => ready });
vm.createContext(ctx); vm.runInContext(fn, ctx);
ctx.csbotAnnounce(10, false, 0);
if (beeped !== 0) throw new Error('offline sounded');
ready = true; enabled = false; ctx.csbotAnnounce(10, false, 0);
if (beeped !== 0) throw new Error('mute sounded');
enabled = true; ctx.csbotAnnounce(10, false, 0);
if (beeped !== 1 || spoken[0] !== '您有一個顧客留言') throw new Error('online new ticket absent');
ctx.csbotAnnounce(11, false, 0);
if (beeped !== 1) throw new Error('new ticket burst was not throttled');
ctx.csbotAnnounce(10, true, 20);
if (beeped !== 2 || spoken[1] !== '有工單剛轉派給您') throw new Error('assignment absent');
ctx.csbotAnnounce(10, true, 20);
if (beeped !== 2) throw new Error('assignment duplicated');
stamps['csbot-alert-last-beep'] = 1000000 + 3600000;
ctx.csbotAnnounce(11, false, 0);
if (beeped !== 3 || spoken[2] !== '您有一個顧客留言')
  throw new Error('clock correction permanently muted new ticket');
stamps['csbot-alert-last-assigned-beep'] = 1000000 + 3600000;
ctx.csbotAnnounce(11, true, 21);
if (beeped !== 4 || spoken[3] !== '有工單剛轉派給您')
  throw new Error('clock correction permanently muted assignment');
"""
        result = subprocess.run(["node", "-e", harness], input=alert_js(), text=True, encoding="utf-8",
                                capture_output=True, timeout=20, cwd=ROOT)
        self.assertEqual(0, result.returncode, result.stderr)

    def test_three_short_beeps_and_presence_dependency(self):
        page = admin._page("測試", "").body.decode("utf-8")
        self.assertIn("[[880, 0], [660, 0.22], [880, 0.44]]", page)
        self.assertIn("csbotPresenceReady = value === 'online'", page)
        self.assertIn("csbotPresenceReady = false", page)
        self.assertIn("(freshNew || newlyMine)) csbotAnnounce", page)
        harness = r"""
const vm = require('node:vm'), fs = require('node:fs');
const fn = fs.readFileSync(0, 'utf8');
let starts = 0, freqs = [];
const gain = { setValueAtTime() {}, exponentialRampToValueAtTime() {} };
const ctx = { currentTime: 1, destination: {}, createOscillator() {
  return { frequency: { set value(v) { freqs.push(v); } }, connect() {},
           start() { starts++; }, stop() {} };
}, createGain() { return { gain, connect() {} }; } };
const sandbox = { csbotUnlockAudio: () => ctx };
vm.createContext(sandbox); vm.runInContext(fn, sandbox); sandbox.csbotBeep();
if (starts !== 3 || freqs.join(',') !== '880,660,880') throw new Error('not three tones');
"""
        result = subprocess.run(["node", "-e", harness], input=beep_js(), text=True,
                                encoding="utf-8", capture_output=True, timeout=20, cwd=ROOT)
        self.assertEqual(0, result.returncode, result.stderr)

    def test_heartbeat_makes_alert_fail_closed(self):
        harness = r"""
const vm = require('node:vm'), fs = require('node:fs');
const fn = fs.readFileSync(0, 'utf8');
let value = 'online', tenant = 'uttec', fails = false;
const state = { textContent: '', className: '' };
const ctx = { csbotPresenceReady: false, csbotClaimHint() {},
  csbotSessionOver: false, csbotSessionExpired() {},
  document: { getElementById(id) { return id === 'agent-presence-status' ? state :
    { value: id === 'agent-presence-select' ? value : tenant }; } },
  fetch: async () => fails ? { ok: false } :
    { ok: true, json: async () => ({ last_seen_at: '2026-09-15T09:00:00Z' }) },
  encodeURIComponent, Date };
vm.createContext(ctx); vm.runInContext(fn, ctx);
(async () => {
  await ctx.csbotHeartbeat(); if (!ctx.csbotPresenceReady) throw new Error('online absent');
  value = 'busy'; await ctx.csbotHeartbeat(); if (ctx.csbotPresenceReady) throw new Error('busy still ready');
  value = 'online'; fails = true; await ctx.csbotHeartbeat();
  if (ctx.csbotPresenceReady) throw new Error('failed heartbeat still ready');
  fails = false; tenant = ''; await ctx.csbotHeartbeat();
  if (ctx.csbotPresenceReady) throw new Error('missing brand still ready');
  tenant = 'uttec'; value = 'online';
  let release;
  ctx.fetch = () => new Promise(resolve => { release = resolve; });
  const stale = ctx.csbotHeartbeat();
  value = 'busy';
  release({ ok: true, json: async () => ({ last_seen_at: '2026-09-15T09:00:00Z' }) });
  await stale;
  if (ctx.csbotPresenceReady) throw new Error('stale online heartbeat overrode busy');
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-e", harness], input=heartbeat_js(), text=True,
                                encoding="utf-8", capture_output=True, timeout=20, cwd=ROOT)
        self.assertEqual(0, result.returncode, result.stderr)

    def test_ticket_has_complete_history_and_primary_action(self):
        row = make_row(0, hours_ago=1)
        row["transcript"] = "顧客：" + "很長的對話" * 400
        body = render([row])
        self.assertIn("href='/admin/conversations/500?return_to=%2Fadmin%2Fhandoffs%3Fpage%3D1%23handoff-1000'", body)
        self.assertNotIn("target='_blank'", body)
        self.assertIn("到完整對話頁 →", body)
        self.assertIn("接手後直接回覆", body)  # 2026-09-24 b987c77 按鈕改名（原「接手並回覆」）
        self.assertIn("title='接手顧客並開始服務'", body)
        self.assertNotIn(">接手顧客並開始服務</button>", body)
        self.assertNotIn("<div class='reply-guidance'>", body)
        # 2026-10-16（團隊 全 A）：逐字稿改成氣泡 UI，容器 class 仍是 handoff-transcript，
        # 內容每行分 <div class='msg msg-user/bot/agent'>。對齊「完整不截斷」契約：
        # 核心長句完整出現；不再斷言總長度相等（氣泡 UI 內嵌 <div> 標籤使字串長度大於原文）。
        bubbles_container = body.split("class='handoff-transcript'>", 1)[1].split("</details>", 1)[0]
        self.assertIn("很長的對話" * 400, bubbles_container)

    def test_history_page_keeps_tenant_filter(self):
        self.assertIn("c.tenant_id=ANY($2::int[])", observability.CONVERSATION_DETAIL_SQL)
        self.assertIn("c.tenant_id=ANY($2::int[])", admin.CONVERSATION_MESSAGES_SQL)
        self.assertIn("conversation_id, tenant_ids", pathlib.Path(admin.__file__).read_text(encoding="utf-8"))

    def test_out_of_brand_history_is_not_opened(self):
        calls = []

        class Conn:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return False

            async def fetchrow(self, sql, *args):
                calls.append((sql, args))
                return None  # DB tenant predicate denies this conversation.

        class Pool:
            def acquire(self):
                return Conn()

        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(pool=Pool())))
        with patch.object(admin, "_authed", return_value=True), \
             patch.object(admin, "actor_from_token",
                          return_value=SimpleNamespace(role="agent", tenant_ids={2})):
            with self.assertRaises(HTTPException) as err:
                asyncio.run(admin.conversation_detail(500, request, csbot_admin="x"))
        self.assertEqual(404, err.exception.status_code)
        self.assertEqual((500, [2]), calls[0][1])
        self.assertIn("c.tenant_id=ANY($2::int[])", calls[0][0])

    def test_authorized_history_executes_tenant_filter_for_messages(self):
        calls = []

        class Conn:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return False

            async def fetchrow(self, sql, *args):
                calls.append((sql, args))
                return {"id": 500, "tenant_id": 2, "channel": "web",
                        "external_user_id": "fixture", "status": "open",
                        "name": "Fit-Notes", "slug": "fit-notes"}

            async def fetch(self, sql, *args):
                calls.append((sql, args))
                return []

        class Pool:
            def acquire(self):
                return Conn()

        async def no_profiles(*_):
            return {}

        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(pool=Pool())))
        with patch.object(admin, "_authed", return_value=True), \
             patch.object(admin, "actor_from_token",
                          return_value=SimpleNamespace(role="agent", tenant_ids={2})), \
             patch.object(admin.customer_profiles, "for_conversations", side_effect=no_profiles), \
             patch.object(admin, "_customer_cell", return_value="masked"):
            response = asyncio.run(admin.conversation_detail(
                500, request, csbot_admin="x",
                return_to="/admin/handoffs?page=2&status=waiting#handoff-1020"))
            denied = asyncio.run(admin.conversation_detail(
                500, request, csbot_admin="x", return_to="/admin/members/7"))
            foreign = asyncio.run(admin.conversation_detail(
                500, request, csbot_admin="x", return_to="//example.invalid"))
        self.assertEqual((500, [2]), calls[0][1])
        self.assertEqual((500, [2]), calls[1][1])
        self.assertIn("c.tenant_id=ANY($2::int[])", calls[1][0])
        self.assertIn("page=2&amp;status=waiting#handoff-1020", response.body.decode("utf-8"))
        for forbidden in (denied, foreign):
            self.assertIn('<a href="/admin/conversations">← 回對話列表</a>',
                          forbidden.body.decode("utf-8"))

    def test_history_return_link_is_scoped_to_handoff_page(self):
        source = pathlib.Path(admin.__file__).read_text(encoding="utf-8")
        self.assertIn('urlsplit(safe_return).path == "/admin/handoffs"', source)
        self.assertIn('history_return = f"{back_to}#handoff-{int(r[\'id\'])}"', source)
        self.assertIn("← 回人工工單", source)

    def test_page_two_history_returns_to_same_ticket(self):
        body = _render_with_conn(FakeConn([make_row(i, hours_ago=1) for i in range(21)]),
                                 page="2", status="waiting")
        self.assertIn(
            "href='/admin/conversations/520?return_to=%2Fadmin%2Fhandoffs%3Fpage%3D2%26status%3Dwaiting%23handoff-1020'",
            body,
        )
        self.assertNotIn("return_to=%2Fadmin%2Fhandoffs%3Fpage%3D1%23handoff-1020", body)

    def test_new_shift_clears_brand_watermarks_but_keeps_sound_preference(self):
        script = admin._login_page().body.decode("utf-8").split("<script>", 1)[1].split("</script>", 1)[0]
        harness = r"""
const vm = require('node:vm'), fs = require('node:fs');
const entries = new Map([
  ['csbot-handoff-seen-id-uttec', '500'],
  ['csbot-handoff-seen-id-fit-notes', '800'],
  ['csbot-my-assigned-seen-uttec', '900'],
  ['csbot-agent-status', 'online'], ['csbot-agent-tenant', 'uttec'],
  ['csbot-alert-enabled', '1']]);
const localStorage = { get length() { return entries.size; },
  key(i) { return [...entries.keys()][i] || null; },
  removeItem(k) { entries.delete(k); } };
vm.runInNewContext(fs.readFileSync(0, 'utf8'), { localStorage });
if (entries.size !== 1 || entries.get('csbot-alert-enabled') !== '1')
  throw new Error('new operator inherited old shift or lost sound preference');
"""
        result = subprocess.run(["node", "-e", harness], input=script, text=True,
                                encoding="utf-8", capture_output=True, timeout=20, cwd=ROOT)
        self.assertEqual(0, result.returncode, result.stderr)

    def test_brand_scoped_open_count_denies_other_brand(self):
        calls = []

        class Conn:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return False

            async def fetchrow(self, sql, *args):
                calls.append(("row", sql, args))
                return {"server_now": 1000, "open_count": 2, "max_id": 12, "oldest_minutes": 10,
                        "latest_created_at": 900, "tenant_open_count": 1,
                        "tenant_max_id": 10, "tenant_oldest_minutes": 3,
                        "tenant_latest_created_at": 990}

            async def fetchval(self, sql, *args):
                calls.append(("assigned", sql, args))
                return 995

        class Pool:
            def acquire(self):
                return Conn()

        tenants = [SimpleNamespace(id=1, slug="uttec"), SimpleNamespace(id=2, slug="fit-notes")]
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
            pool=Pool(), tenants=SimpleNamespace(all=lambda: tenants))))
        with patch.object(admin, "_authed", return_value=True), \
             patch.object(admin, "actor_from_token",
                          return_value=SimpleNamespace(role="agent", tenant_ids={1})), \
             patch.object(admin, "_allowed", side_effect=lambda _actor, tid: tid == 1), \
             patch.object(admin, "_agent_session", return_value="session-1"):
            result = asyncio.run(admin.handoff_open_count(
                request, csbot_admin="x", csbot_agent_session="x", tenant="uttec"))
            with self.assertRaises(HTTPException) as err:
                asyncio.run(admin.handoff_open_count(
                    request, csbot_admin="x", csbot_agent_session="x", tenant="fit-notes"))
        self.assertEqual(404, err.exception.status_code)
        self.assertEqual(1000, result["server_now"])
        self.assertEqual(2, result["open_count"])  # 全品牌徽章仍可見。
        self.assertEqual(1, result["alert_open_count"])  # 只響待命品牌。
        self.assertEqual(10, result["alert_max_id"])
        self.assertEqual(("session-1", [1]), calls[1][2])
        self.assertIn("JOIN conversations c", calls[1][1])

    def test_first_recent_assignment_alerts_but_other_brand_does_not(self):
        harness = r"""
const vm = require('node:vm'), fs = require('node:fs');
const fn = fs.readFileSync(0, 'utf8');
const now = Math.floor(Date.now() / 1000);
let data = { open_count: 2, alert_open_count: 1, alert_max_id: 10,
  oldest_minutes: 10, alert_oldest_minutes: 3, alert_latest_created_at: now - 500,
  my_assigned_at: now - 10, server_now: now };
let calls = [], urls = [], tenant = 'uttec';
const badge = { textContent: '', newOn: false,
  classList: { toggle(k, v) { if (k === 'new') badge.newOn = v; }, remove() {} },
  setAttribute() {} };
const live = { textContent: '' };
const ctx = { csbotSeenId: 10, csbotSeenAssigned: 0, csbotSeenTenant: 'uttec',
  csbotSessionOver: false, csbotSessionExpired() {},
  csbotPresenceReady: true, csbotSeenTimer: null, csbotAlertOn: () => true,
  csbotAnnounce: (...args) => calls.push(args), csbotLoadSeenTenant() {},
  csbotMarkSeen() {}, localStorage: { setItem() {} },
  document: { visibilityState: 'hidden', getElementById(id) {
    if (id === 'handoff-badge') return badge;
    if (id === 'handoff-live-alert') return live;
    return { value: tenant };
  } }, location: { pathname: '/admin/handoffs' }, Date, Math,
  fetch: async url => { urls.push(url); return { ok: true, json: async () => data }; } };
vm.createContext(ctx); vm.runInContext(fn, ctx);
(async () => {
  await ctx.csbotAlertPoll();
  if (calls.length !== 1 || calls[0][1] !== true) throw new Error('first assignment missed');
  if (badge.textContent !== '2' || !urls[0].includes('?tenant=uttec'))
    throw new Error('global badge or scoped query absent');
  calls = []; ctx.csbotSeenAssigned = 0;
  data = { ...data, alert_open_count: 0, alert_max_id: 0, my_assigned_at: 0 };
  await ctx.csbotAlertPoll();
  if (calls.length) throw new Error('other brand sounded');
  data = { ...data, alert_open_count: 1, alert_max_id: 10, my_assigned_at: now - 500 };
  await ctx.csbotAlertPoll();
  if (calls.length) throw new Error('old first assignment sounded');
  ctx.csbotSeenAssigned = now - 900; ctx.csbotSeenId = 9;
  data = { ...data, alert_max_id: 10, alert_latest_created_at: now - 500,
    my_assigned_at: now - 500 };
  await ctx.csbotAlertPoll();
  if (calls.length) throw new Error('offline backlog sounded after old watermark');
  ctx.csbotSeenId = 0;
  await ctx.csbotAlertPoll();
  if (calls.length || !badge.newOn || !live.textContent.includes('接班提醒'))
    throw new Error('shift backlog did not stay quiet but visible');
  ctx.csbotSeenId = 10; ctx.csbotSeenAssigned = 0;
  data = { ...data, my_assigned_at: now + 1, server_now: now };
  await ctx.csbotAlertPoll();
  if (calls.length || ctx.csbotSeenAssigned !== 0)
    throw new Error('future assignment was incorrectly marked seen');
  data = { ...data, server_now: now + 2 };
  await ctx.csbotAlertPoll();
  if (calls.length !== 1 || ctx.csbotSeenAssigned !== now + 1)
    throw new Error('assignment between SQL queries was permanently missed');
  calls = [];
  ctx.csbotSeenId = 10; ctx.csbotSeenAssigned = now - 500;
  ctx.Date = { now: () => Date.now() + 3600000 };
  data = { ...data, alert_max_id: 11, alert_latest_created_at: now - 10,
    my_assigned_at: now - 5, server_now: now };
  await ctx.csbotAlertPoll();
  if (calls.length !== 1) throw new Error('skewed workstation clock muted server-recent event');
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-e", harness], input=poll_js(), text=True,
                                encoding="utf-8", capture_output=True, timeout=20, cwd=ROOT)
        self.assertEqual(0, result.returncode, result.stderr)


class AdminSessionExpiryTests(unittest.TestCase):
    """後台登入過期：停止輪詢、不留舊數字、不自動導向。

    這一族的病：session 過期之後，心跳每 10 秒照打一次 401（09-17 實際發生 240 次），
    畫面上寫「心跳中斷，顧客端將視為離線」——於是值班的人去查網路，查不到東西。
    徽章更糟：它靜默 return，數字停在過期前那一刻，**「7 張等著」與「我看不到了」
    長得一模一樣**，而人會相信前者。

    這裡全部用 node:vm 跑**真的**那幾段 JS，不比對原始碼字串：註解與說明文字會把
    字串比對騙成永遠綠（見 tests/test_guard_quality.py 的教訓）。
    """

    # 新測試一律把「閂的宣告 ＋ 真的 csbotSessionExpired ＋ 受測那一支」串起來跑，
    # 不在 ctx 注入 csbotSessionExpired。注入空殼的話，測到的是替身不是實作。
    def _bundle(self, *slices) -> str:
        return session_globals_js() + session_expired_js() + "".join(slices)

    def _node(self, harness: str, js: str):
        result = subprocess.run(["node", "-e", harness], input=js, text=True,
                                encoding="utf-8", capture_output=True, timeout=20, cwd=ROOT)
        self.assertEqual(0, result.returncode, result.stderr)

    def test_the_slices_this_knife_uses_are_not_empty(self):
        """T2-9：每一段切片都要含自己的標記、而且長度超過下限。

        切片的邊界是 `page.index(marker)`。新函式放錯位置的話切片會安靜變短，
        而**切片裡的每一條斷言都會在「什麼都沒有」上面通過**。所以先問切片本身。
        下限取當前長度的一半左右：能抓到「整段掉了」，又不會因為正常增修就誤報。
        """
        for name, js, marker, floor in (
                ("heartbeat_js", heartbeat_js(), "/admin/presence/heartbeat", 600),
                ("poll_js", poll_js(), "/admin/handoffs/open-count", 1500),
                ("session_expired_js", session_expired_js(), "handoff-badge", 500),
                ("schedule_poll_js", schedule_poll_js(), "clearInterval", 150),
                ("session_globals_js", session_globals_js(), "csbotSessionOver", 120),
                ("presence_boot_js", presence_boot_js(), "csbotResetSelectedPresence", 500)):
            with self.subTest(slice=name):
                self.assertIn(marker, js, f"{name} 切到的東西裡沒有 {marker}："
                                          "切片邊界被改動過，裡面的斷言正在對空氣說話")
                self.assertGreater(len(js), floor, f"{name} 只剩 {len(js)} 個字元，太短了")

    def test_a_401_heartbeat_stops_the_beat_and_says_the_session_expired(self):
        """T2-1／T2-4／T2-6：401 之後心跳不再打、不導向、狀態改成過期。"""
        harness = r"""
const vm = require('node:vm'), fs = require('node:fs');
const fn = fs.readFileSync(0, 'utf8');
let unauthorized = true, fetches = 0, cleared = [];
const status = { textContent: '', className: '' };
const badge = { textContent: '7', cls: ['on', 'late'],
  classList: { remove(...k) { badge.cls = badge.cls.filter(c => !k.includes(c)); } },
  setAttribute() {} };
const notice = { hidden: true };
const location = { href: '/admin/handoffs', assigned: 0, assign() { location.assigned++; } };
const ctx = {
  csbotClaimHint() {},
  document: { getElementById(id) {
    if (id === 'agent-presence-status') return status;
    if (id === 'handoff-badge') return badge;
    if (id === 'csbot-session-expired') return notice;
    if (id === 'handoff-live-alert') return null;
    return { value: id === 'agent-presence-select' ? 'online' : 'uttec' };
  } },
  fetch: async () => { fetches++; return unauthorized
    ? { ok: false, status: 401, json: async () => ({ code: 'ADMIN_UNAUTHORIZED' }) }
    : { ok: true, status: 200, json: async () => ({ last_seen_at: '2026-09-18T02:00:00Z' }) }; },
  clearInterval: id => cleared.push(id), clearTimeout: () => {},
  location, encodeURIComponent, Date };
vm.createContext(ctx); vm.runInContext(fn, ctx);
(async () => {
  // 先確認我們拿到的是真的實作，不是空殼：呼叫之前提示是藏著的。
  if (typeof ctx.csbotSessionExpired !== 'function') throw new Error('shared handler missing');
  if (notice.hidden !== true) throw new Error('fixture wrong');
  ctx.csbotHeartbeatTimer = 42;   // 真頁面上這是 DOMContentLoaded 建的那個計時器
  await ctx.csbotHeartbeat();
  if (!cleared.includes(42))
    throw new Error('the heartbeat timer was never cleared; it will keep firing 401s');
  if (fetches !== 1) throw new Error('first beat did not happen');
  if (ctx.csbotSessionOver !== true) throw new Error('401 did not latch');
  if (status.textContent !== '登入已過期') throw new Error('status still says something else: ' + status.textContent);
  if (notice.hidden !== false) throw new Error('expiry notice stayed hidden -> we ran a stub, not the real handler');
  if (location.href !== '/admin/handoffs' || location.assigned !== 0)
    throw new Error('it redirected: ' + location.href);
  // 閂上之後再叫一次：不准再打。
  await ctx.csbotHeartbeat();
  if (fetches !== 1) throw new Error('heartbeat kept polling after 401: ' + fetches);
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
        self._node(harness, self._bundle(heartbeat_js()))

    def test_all_three_real_401_bodies_count_as_expired(self):
        """T2-5：判準是 status，不是回應內容。

        心跳回 `{code: ADMIN_UNAUTHORIZED}`，換一個 session 失效回 `{code: AGENT_SESSION_INVALID}`，
        工單數那支回 `{detail: unauthorized}`——三種形狀不同，是同一件事。
        照字串判斷的話，任何一邊改字就會安靜地變回「繼續輪詢」。
        """
        harness = r"""
const vm = require('node:vm'), fs = require('node:fs');
const fn = fs.readFileSync(0, 'utf8');
const bodies = [{ code: 'ADMIN_UNAUTHORIZED' }, { code: 'AGENT_SESSION_INVALID' },
                { detail: 'unauthorized' }];
(async () => {
  for (const body of bodies) {
    const status = { textContent: '', className: '' };
    const notice = { hidden: true };
    const ctx = { csbotClaimHint() {},
      document: { getElementById(id) {
        if (id === 'agent-presence-status') return status;
        if (id === 'csbot-session-expired') return notice;
        // 導覽列徽章不一定存在（某些角色看不到工單頁），回 null 才是真實的形狀。
        if (id === 'handoff-badge' || id === 'handoff-live-alert') return null;
        return { value: 'uttec' };
      } },
      fetch: async () => ({ ok: false, status: 401, json: async () => body }),
      clearInterval: () => {}, clearTimeout: () => {}, encodeURIComponent, Date };
    vm.createContext(ctx); vm.runInContext(fn, ctx);
    await ctx.csbotHeartbeat();
    if (ctx.csbotSessionOver !== true || notice.hidden !== false)
      throw new Error('this 401 body was not treated as expired: ' + JSON.stringify(body));
  }
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
        self._node(harness, self._bundle(heartbeat_js()))

    def test_a_401_clears_the_badge_instead_of_leaving_yesterdays_number(self):
        """T2-3／T2-6：徽章不准留舊數字，on／late 也要拿掉。"""
        harness = r"""
const vm = require('node:vm'), fs = require('node:fs');
const fn = fs.readFileSync(0, 'utf8');
let unauthorized = false, fetches = 0;
const cleared = [];
const cls = new Set();
const badge = { textContent: '', setAttribute() {},
  classList: { toggle(k, v) { v ? cls.add(k) : cls.delete(k); },
               remove(...k) { k.forEach(x => cls.delete(x)); } } };
const notice = { hidden: true };
const ctx = { csbotSeenId: 0, csbotSeenAssigned: 0, csbotSeenTenant: 'uttec',
  csbotPresenceReady: true, csbotSeenTimer: null, csbotAlertOn: () => false,
  csbotAnnounce() {}, csbotLoadSeenTenant() {}, csbotMarkSeen() {},
  csbotReadStamp: () => 0, csbotWriteStamp() {}, localStorage: { setItem() {} },
  document: { visibilityState: 'visible', getElementById(id) {
    if (id === 'handoff-badge') return badge;
    if (id === 'csbot-session-expired') return notice;
    if (id === 'handoff-live-alert') return null;
    if (id === 'agent-presence-status') return null;
    return { value: 'uttec' };
  } },
  location: { pathname: '/admin' }, Date, Math,
  clearInterval: id => cleared.push(id), clearTimeout: () => {},
  fetch: async () => { fetches++; return unauthorized
    ? { ok: false, status: 401, json: async () => ({ detail: 'unauthorized' }) }
    : { ok: true, status: 200, json: async () => ({ open_count: 7, alert_open_count: 7,
        alert_max_id: 3, oldest_minutes: 40, alert_oldest_minutes: 40,
        server_now: Math.floor(Date.now() / 1000) }) }; } };
vm.createContext(ctx); vm.runInContext(fn, ctx);
(async () => {
  await ctx.csbotAlertPoll();
  if (badge.textContent !== '7') throw new Error('fixture wrong: badge is ' + badge.textContent);
  if (!cls.has('on') || !cls.has('late')) throw new Error('fixture wrong: classes ' + [...cls]);
  unauthorized = true;
  ctx.csbotPollTimer = 7;         // 真頁面上這是 csbotSchedulePoll 建的那個計時器
  await ctx.csbotAlertPoll();
  if (!cleared.includes(7))
    throw new Error('the poll timer was never cleared; the badge keeps requesting');
  if (badge.textContent === '7')
    throw new Error('badge kept the number from before the session expired');
  // 只禁止「還是 7」不夠：改成 '0' 的話，「0 張等著」與「我看不到了」又長得一樣。
  if (badge.textContent !== '—')
    throw new Error('badge must say it cannot count, not show a number: ' + badge.textContent);
  if (cls.has('on') || cls.has('late')) throw new Error('badge kept its classes: ' + [...cls]);
  if (notice.hidden !== false) throw new Error('ran a stub, not the real handler');
  const before = fetches;
  await ctx.csbotAlertPoll();
  if (fetches !== before) throw new Error('badge kept polling after 401');
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
        self._node(harness, self._bundle(poll_js()))

    def test_switching_tabs_does_not_bring_the_polling_back(self):
        """T2-2：`visibilitychange` 會呼叫 `csbotSchedulePoll()`，它會**重建**計時器。

        所以「過期時 clearInterval」不夠：使用者切個分頁再回來，輪詢就自己復活，
        401 繼續每 10 秒打一次。閂要在這一支裡也看一次。
        """
        harness = r"""
const vm = require('node:vm'), fs = require('node:fs');
const fn = fs.readFileSync(0, 'utf8');
let intervals = 0;
const ctx = { document: { visibilityState: 'visible', getElementById: () => null },
  // 這一支只把 csbotAlertPoll 當成回呼交給 setInterval，從來不呼叫它；
  // 這裡要測的是「還會不會產生計時器」，不是輪詢本身做了什麼。
  csbotAlertPoll: () => {},
  setInterval: () => { intervals++; return 99; },
  clearInterval: () => {}, clearTimeout: () => {} };
vm.createContext(ctx); vm.runInContext(fn, ctx);
ctx.csbotSchedulePoll();
if (intervals !== 1) throw new Error('fixture wrong: schedule did not start a timer');
ctx.csbotSessionExpired();
ctx.csbotSchedulePoll();        // 這就是切分頁回來會發生的事
if (intervals !== 1) throw new Error('polling came back after the session expired: ' + intervals);
if (ctx.csbotPollTimer !== null) throw new Error('a live timer handle was left behind');
"""
        self._node(harness, self._bundle(schedule_poll_js()))

    def test_a_500_is_not_an_expired_session(self):
        """T2-7：非 401 的錯誤行為不變——下一輪照樣重試，不准被當成過期。

        判準放寬成 `!resp.ok` 的話，一次 500 就會讓整頁停止輪詢，而且畫面會說
        「登入已過期」——那是另一種騙人的訊息。
        """
        harness = r"""
const vm = require('node:vm'), fs = require('node:fs');
const fn = fs.readFileSync(0, 'utf8');
let mode = '500', fetches = 0;
const status = { textContent: '', className: '' };
const notice = { hidden: true };
const ctx = { csbotClaimHint() {},
  document: { getElementById(id) {
    if (id === 'agent-presence-status') return status;
    if (id === 'csbot-session-expired') return notice;
    return { value: 'uttec' };
  } },
  fetch: async () => { fetches++;
    if (mode === 'boom') throw new Error('network down');
    return { ok: false, status: 500, json: async () => ({}) }; },
  clearInterval: () => {}, clearTimeout: () => {}, encodeURIComponent, Date };
vm.createContext(ctx); vm.runInContext(fn, ctx);
(async () => {
  await ctx.csbotHeartbeat();
  if (ctx.csbotSessionOver === true) throw new Error('a 500 was treated as an expired session');
  if (notice.hidden !== true) throw new Error('a 500 showed the login-expired notice');
  mode = 'boom';
  await ctx.csbotHeartbeat();
  if (ctx.csbotSessionOver === true) throw new Error('a network failure was treated as expired');
  if (fetches !== 2) throw new Error('it stopped retrying after a non-401 failure');
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
        self._node(harness, self._bundle(heartbeat_js()))

    def test_a_500_on_the_badge_poll_is_not_an_expired_session_either(self):
        """T2-7 的徽章那一半（Grok 2026-09-18 M4）。

        原本那條只跑心跳；只把徽章輪詢放寬成 `!resp.ok` 的話，它仍然綠，
        而畫面會對一次 500 亮出「登入已過期」並停止輪詢。
        """
        harness = r"""
const vm = require('node:vm'), fs = require('node:fs');
const fn = fs.readFileSync(0, 'utf8');
let fetches = 0;
const notice = { hidden: true };
const badge = { textContent: '3', setAttribute() {},
  classList: { toggle() {}, remove() {} } };
const ctx = { csbotAlertOn: () => false, csbotAnnounce() {}, csbotLoadSeenTenant() {},
  csbotMarkSeen() {}, csbotReadStamp: () => 0, csbotWriteStamp() {},
  localStorage: { setItem() {} },
  document: { visibilityState: 'visible', getElementById(id) {
    if (id === 'handoff-badge') return badge;
    if (id === 'csbot-session-expired') return notice;
    if (id === 'handoff-live-alert' || id === 'agent-presence-status') return null;
    return { value: 'uttec' };
  } },
  location: { pathname: '/admin' }, Date, Math,
  clearInterval: () => {}, clearTimeout: () => {},
  fetch: async () => { fetches++; return { ok: false, status: 500, json: async () => ({}) }; } };
vm.createContext(ctx); vm.runInContext(fn, ctx);
(async () => {
  await ctx.csbotAlertPoll();
  if (ctx.csbotSessionOver === true) throw new Error('a 500 on the badge poll was treated as expired');
  if (notice.hidden !== true) throw new Error('a 500 on the badge poll showed the login-expired notice');
  await ctx.csbotAlertPoll();
  if (fetches !== 2) throw new Error('the badge stopped retrying after a 500');
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
        self._node(harness, self._bundle(poll_js()))

    def test_switching_brand_after_expiry_does_not_overwrite_the_message(self):
        """過期之後切換品牌或客服狀態，不准把「登入已過期」改寫成「正在確認…」（Grok M1）。

        那一行是 aria-live：螢幕報讀會把過期這件事唸成「正在確認」，而它永遠確認不完。
        開頁那段（`presence_boot_js`）與過期處理用的是切片裡真的那兩支；心跳與徽章輪詢
        則是只數呼叫次數的替身——這一條要測的正是「重設會不會再起一次心跳」。
        塞真的心跳反而會假綠：它開頭就看閂，「有再起、但立刻 return」量不出來。
        """
        harness = r"""
const vm = require('node:vm'), fs = require('node:fs');
const fn = fs.readFileSync(0, 'utf8');
const handlers = {}, listeners = {}, saved = {};
let beats = 0;
const live = { textContent: '' };
const select = { value: 'online', addEventListener(ev, f) { listeners.status = f; } };
const tenantSelect = { value: 'uttec', appendChild() {},
  addEventListener(ev, f) { listeners.tenant = f; } };
const ctx = {
  document: { addEventListener(ev, f) { handlers[ev] = f; },
    getElementById(id) {
      if (id === 'agent-presence-select') return select;
      if (id === 'agent-tenant-select') return tenantSelect;
      if (id === 'handoff-live-alert') return live;
      return null;
    } },
  localStorage: { getItem: () => null, setItem(k, v) { saved[k] = v; } },
  fetch: async () => ({ json: async () => ({ tenants: [] }) }),
  csbotHeartbeat: () => { beats++; return Promise.resolve(); },
  csbotAlertPoll: () => {},
  setInterval: () => 1, clearInterval: () => {}, clearTimeout: () => {} };
vm.createContext(ctx); vm.runInContext(fn, ctx);
(async () => {
  handlers.DOMContentLoaded();
  for (let i = 0; i < 5; i++) await Promise.resolve();
  if (!listeners.status || !listeners.tenant) throw new Error('fixture wrong: listeners not bound');
  ctx.csbotSessionExpired();                     // 真的那一支
  if (live.textContent !== '登入已過期，新單提醒已停止。')
    throw new Error('the real expiry handler did not run: ' + live.textContent);
  const before = beats;
  tenantSelect.value = 'other'; listeners.tenant();
  select.value = 'busy'; listeners.status();
  if (live.textContent !== '登入已過期，新單提醒已停止。')
    throw new Error('switching after expiry overwrote the message: ' + live.textContent);
  if (beats !== before) throw new Error('switching after expiry started another heartbeat');
  if (saved['csbot-agent-tenant'] !== 'other')
    throw new Error('the choice itself should still be remembered for after re-login');
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
        self._node(harness, self._bundle(presence_boot_js()))

    def test_the_page_offers_a_login_link_and_never_jumps_there(self):
        """T2-8：文案與可點的連結都在共用版型裡，而且預設藏著。

        不自動導向是刻意的：整頁跳走會把正在填的表單弄不見。所以給連結，不給跳轉。
        """
        page = admin._page("測試", "").body.decode("utf-8")
        self.assertIn('id="csbot-session-expired"', page)
        self.assertIn("登入已過期", page)
        self.assertIn('<a href="/admin/login">', page)
        # 用 HTML 解析取屬性，不用子字串：`aria-hidden="true"` 也含 hidden 這串字，
        # 但它不會把元素藏起來——`.notice{display:block}` 會讓黃條每一頁都亮。
        # （Grok 2026-09-18 實測：只把 hidden 換成 aria-hidden，舊寫法仍然綠。）
        from html.parser import HTMLParser

        class _Find(HTMLParser):
            attrs = None

            def handle_starttag(self, tag, attrs):
                if dict(attrs).get("id") == "csbot-session-expired":
                    type(self).attrs = dict(attrs)

        _Find().feed(page)
        self.assertIsNotNone(_Find.attrs, "找不到過期提示元素")
        self.assertIn("hidden", _Find.attrs,
                      f"過期提示沒有 HTML 的 hidden 屬性，等於每個人一進來就看到它：{_Find.attrs}")
        self.assertIn("停止自動更新", page)
        self.assertNotIn("location.href = '/admin/login'", page)
        self.assertNotIn('location.replace', page)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
