"""轉真人即時提醒（燈號／呼吸／提示音）的行為鎖。

背景：實測 44 張未結案工單、最久的等了 26 天，提醒一次都沒響過。根因有三個——
提醒只掛在工作台那一頁、啟用狀態不記憶、觸發條件比的是總數。
這個檔案把修好之後的行為釘住，避免之後有人把它們改回去。
"""
from pathlib import Path
import re
import unittest

from app.admin import CSS, _page

ADMIN = (Path(__file__).parents[1] / "app" / "admin.py").read_text(encoding="utf-8")
PAGE = _page("測試頁", "<p>body</p>").body.decode("utf-8")


def _function_body(name: str) -> str:
    """切出一個 JS 函式的內容，切到它真正的結尾。

    別再用「函式起點 + N 個字」當視窗：2026-09-01 審查實測，
    「csbotRenderSoundToggle + 1600 字」在沒有任何變異的原檔就已經吃到隔壁的
    csbotMarkSeen，於是把前者的關鍵行整個刪掉，斷言仍然靠後者通過。
    這裡數大括號，遇到函式自己的結尾就停。
    （這些 JS 寫在 f-string 裡，所以原始碼看到的是 {{ 和 }}。）
    """
    start = ADMIN.index(f"function {name}(")
    body_start = ADMIN.index("{{", start)
    depth, i = 0, body_start
    while i < len(ADMIN) - 1:
        pair = ADMIN[i:i + 2]
        if pair == "{{":
            depth += 1
            i += 2
        elif pair == "}}":
            depth -= 1
            i += 2
            if depth == 0:
                return ADMIN[body_start:i]
        else:
            i += 1
    raise AssertionError(f"找不到 {name} 的結尾大括號")


class NavBadgeTests(unittest.TestCase):
    def test_badge_lives_in_the_shared_layout_so_every_page_shows_it(self):
        # 燈號如果只出現在工作台，客服人在報表頁時畫面上沒有任何一個像素在提醒他。
        self.assertIn('id="handoff-badge"', PAGE)
        self.assertIn("nav-badge", PAGE)

    def test_badge_is_a_number_not_only_a_colour(self):
        # 不能只靠顏色：徽章要有數字，也要有給螢幕閱讀器的文字。
        self.assertIn("aria-label", PAGE)
        self.assertIn("轉真人工單，", PAGE)
        self.assertIn("count > 99 ? '99+'", ADMIN)

    def test_badge_has_five_state_styling_including_overdue(self):
        for marker in (".nav-badge{", ".nav-badge.on{", ".nav-badge.late{", ".nav-badge.new{"):
            self.assertIn(marker, CSS)
        # 15 分鐘是「等太久」門檻，超過就轉紅。
        self.assertIn("oldest >= 15", ADMIN)


class BreathingAnimationTests(unittest.TestCase):
    def test_pulse_is_well_under_the_wcag_three_flashes_per_second_limit(self):
        # WCAG 2.3.1 的上限是每秒三閃。1.25 秒一循環＝每秒 0.8 次，只有上限的四分之一。
        self.assertIn("@keyframes csbot-breathe", CSS)
        match = re.search(r"\.nav-badge\.new\{animation:csbot-breathe ([\d.]+)s", CSS)
        self.assertIsNotNone(match, "找不到呼吸動畫的週期宣告")
        cycles_per_second = 1 / float(match.group(1))
        self.assertLess(cycles_per_second, 3)

    def test_reduced_motion_blocks_animation_not_only_transition(self):
        # 這是加動畫之前必須先補的一行：原本只擋 transition，
        # 開了「減少動態效果」的使用者會被呼吸動畫直接閃到。
        block = re.search(r"@media\(prefers-reduced-motion:reduce\)\{(.+?)\n", CSS, re.S)
        self.assertIsNotNone(block)
        self.assertIn("transition:none!important", block.group(1))
        self.assertIn("animation:none!important", block.group(1))

    def test_reduced_motion_keeps_the_signal_with_an_outline(self):
        # 動畫拿掉之後訊息強度不能跟著消失，否則就變成「照顧了無障礙、丟掉了通知」。
        self.assertIn(".nav-badge.new{outline:", CSS)

    def test_pulse_stops_once_seen_but_the_number_stays(self):
        # 「已看到」不等於「已處理」。動畫停、數字留著，
        # 否則客服掃一眼就會把 44 張未結案工單「已讀」掉。
        self.assertIn("csbot-handoff-seen-id", ADMIN)
        self.assertIn("badge.classList.remove('new')", ADMIN)
        self.assertIn("visibilitychange", ADMIN)


class AlertSoundTests(unittest.TestCase):
    def test_enabled_state_survives_a_page_reload(self):
        # 舊版 enabled 只活在記憶體，每次重整都要重按一次。這是零提醒的最大單一原因。
        self.assertIn("csbot-alert-enabled", PAGE)
        self.assertIn("localStorage.setItem('csbot-alert-enabled'", ADMIN)

    def test_audio_context_is_a_singleton_that_resumes(self):
        # 每次提醒都 new 一個且從不 close，掛久了會撞上瀏覽器的數量上限，
        # 症狀是「後台開越久越不會響」。
        self.assertIn("if (!csbotAudioCtx) csbotAudioCtx = new Ctx();", ADMIN)
        self.assertIn("csbotAudioCtx.resume()", ADMIN)

    def test_audio_unlocks_on_any_click_not_only_a_dedicated_button(self):
        # 瀏覽器要的是「一次使用者手勢」，不是「按那一顆特定按鈕」。
        self.assertIn("addEventListener('pointerdown', csbotUnlockAudio", ADMIN)
        self.assertIn("{once: true}", ADMIN)

    def test_mute_toggle_is_reachable_from_every_page(self):
        self.assertIn('id="alert-sound-toggle"', PAGE)
        self.assertIn("aria-pressed", PAGE)

    def test_sound_is_throttled_so_a_burst_does_not_pile_up(self):
        """新工單和轉派分別節流，仍不能把窗口縮成零或換頁歸零。"""
        self.assertIn("newlyMine ? 'csbot-alert-last-assigned-beep' : 'csbot-alert-last-beep'", ADMIN)
        self.assertRegex(ADMIN,
            r"if \(elapsed >= 0 && elapsed < \(newlyMine \? 20000 : 60000\)\) return;")
        self.assertIn("const elapsed = now - csbotReadStamp(key);", ADMIN)
        self.assertIn("csbotWriteStamp(key, now)", ADMIN)

    def test_the_throttle_survives_a_page_change(self):
        """後台每次點導覽都是完整換頁，頁面層級變數會歸零。

        2026-09-01 實測：在報表頁把 csbotLastBeepAt 設成 999999，換一頁讀回來是 0。
        於是只要有一張沒看過的工單，每點一次選單就重響一次，實測 20 秒內響了兩次。
        節流狀態必須存在頁面之外——用 localStorage 而不是 sessionStorage，
        因為開兩個分頁時也該只響一次。
        """
        self.assertIn("csbot-alert-last-beep", ADMIN)
        self.assertNotIn("csbotLastBeepAt = now", ADMIN,
                         "頁面層級變數換頁就歸零，節流形同虛設")

    def test_speech_is_tied_to_the_batch_not_to_the_page_load(self):
        # 原本是「本次載入唸一次」，換頁就等於重新載入，於是每換一頁唸一次。
        self.assertIn("csbot-alert-spoken-id", ADMIN)
        self.assertNotIn("csbotSpokeOnce = true", ADMIN)

    def test_the_animation_can_be_stopped_from_every_page(self):
        """WCAG 2.2.2（Level A）：自動播放超過 5 秒的動態必須能暫停或停止。

        2026-09-01 實測：停在 /admin/customers 十六秒後，徽章仍是
        `nav-badge on late new`、seenId 還是 0、seenTimer 從未設定——
        呼吸動畫在工作台以外的每一頁都永遠停不下來。
        當時唯一的「機制」是 🔔（只管聲音）和 prefers-reduced-motion
        （使用者的系統設定，不是頁面提供的機制），等於沒有。

        現在兩條路都通：每一頁停留幾秒就自動停；🔔 靜音時立刻停。
        兩者都只停動畫，數字留著——看到不等於處理完。
        """
        # 停止條件不能再綁在特定路徑上
        self.assertNotIn(
            "&& location.pathname.indexOf('/admin/handoffs') === 0 && !csbotSeenTimer",
            ADMIN)
        self.assertIn("onWorkbench ? 3000 : 8000", ADMIN)

    def test_muting_also_stops_the_motion(self):
        """關掉聲音之後眼角還是一直有東西在動，而且沒有別的地方可以關它。

        原本用「函式起點 + 1600 字」當視窗，審查實測那個視窗**在沒有變異的原檔**
        就已經吃到隔壁的 csbotMarkSeen，所以把 csbotRenderSoundToggle 裡那行整個
        刪掉，斷言仍然靠隔壁函式通過。改成切到函式真正的結尾。
        """
        block = _function_body("csbotRenderSoundToggle")
        self.assertIn("badge.classList.remove('new')", block)

    def test_the_mute_survives_the_next_poll(self):
        """靜音之後下一次輪詢不可以把動畫加回來。

        審查實測：poll → new；靜音 → new 消失；再 poll 一次 → new 回來。
        因為那行 toggle 只看 unseen 不看靜音狀態，
        於是 🔔 只是「停一下下」，不是能依靠的停止開關。
        """
        block = _function_body("csbotAlertPoll")
        toggle = re.search(r"badge\.classList\.toggle\('new',([^)]*\))", block)
        self.assertIsNotNone(toggle, "找不到 new 的 toggle")
        self.assertIn("csbotAlertOn()", toggle.group(1),
                      "輪詢每 10 秒就會把靜音使用者的動畫加回來")

    def test_stopping_the_motion_never_clears_the_count(self):
        # 數字被清掉的話，那些還在等的人就真的沒有人會看見了。
        start = ADMIN.index("function csbotMarkSeen")
        block = ADMIN[start:start + 500]
        self.assertIn("classList.remove('new')", block)
        self.assertNotIn("textContent = ''", block)

    def test_muted_state_is_stated_plainly_not_hinted_at(self):
        # 「你現在聽不到任何提醒」必須講明白，一顆灰色次要按鈕不算講。
        self.assertIn("目前聽不到提醒音", ADMIN)
        self.assertIn('id="alert-muted-hint"', ADMIN)


class PollingTests(unittest.TestCase):
    def test_backend_returns_the_fields_the_badge_needs(self):
        for field in ("open_count", "max_id", "oldest_minutes"):
            self.assertIn(f'"{field}"', ADMIN)

    def test_polling_backs_off_while_the_tab_is_hidden(self):
        # 背景分頁本來就會被瀏覽器降頻，堅持 10 秒只是白白製造請求。
        self.assertIn("document.visibilityState === 'hidden' ? 30000 : 10000", ADMIN)

    def test_live_region_is_only_rewritten_when_the_text_changes(self):
        # 每 10 秒無條件重寫 aria-live 區域，螢幕閱讀器會把同一句一直重唸。
        self.assertIn("if (liveAlert.textContent.trim() !== text)", ADMIN)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
