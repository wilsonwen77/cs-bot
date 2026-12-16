"""後台的顏色對比與選擇器涵蓋範圍。

2026-09-01 用瀏覽器實際渲染後量出來的（不是查表推估，是取 getComputedStyle
再套 WCAG 相對亮度公式算的）：

    導覽燈號（琥珀 #d97706 配白字）   3.17:1   未達 AA 的 4.5
    導覽燈號（紅色 #dc2626 配白字）   4.83:1   通過
    主色藍  #2563eb 配白字            5.17:1   通過
    青色    #0891B2 配白字            3.68:1   未達 AA —— 所以沒有換成它

琥珀那顆是全站最需要被看見的元件（它就是在喊「有顧客在等」），卻是全站最看不清的一個。
另外 `button.ghost{}` 這個選擇器漏掉了 `<a class="ghost">`，登出連結因此完全沒有樣式。
"""
from __future__ import annotations

import pathlib
import re
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

ADMIN = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")


def relative_luminance(hex_colour: str) -> float:
    """WCAG 2.x 相對亮度。抄公式不抄結論——數字要能自己算出來。"""
    parts = [int(hex_colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    linear = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
              for c in parts]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def contrast(fg: str, bg: str) -> float:
    a, b = relative_luminance(fg), relative_luminance(bg)
    lighter, darker = max(a, b), min(a, b)
    return (lighter + 0.05) / (darker + 0.05)


class ContrastFormulaTests(unittest.TestCase):
    """先證明計算本身是對的，再拿它去判定產品的顏色。"""

    def test_black_on_white_is_the_maximum(self):
        self.assertAlmostEqual(contrast("#000000", "#ffffff"), 21.0, places=1)

    def test_the_same_colour_has_no_contrast(self):
        self.assertAlmostEqual(contrast("#2563eb", "#2563eb"), 1.0, places=2)


class NavBadgeContrastTests(unittest.TestCase):
    AA = 4.5

    def test_the_badge_colour_in_the_source_passes_aa(self):
        rule = re.search(r"\.nav-badge\{.*?\}", ADMIN, re.S)
        self.assertIsNotNone(rule, "找不到 .nav-badge 樣式")
        background = re.search(r"background:(#[0-9a-fA-F]{6})", rule.group(0))
        self.assertIsNotNone(background, ".nav-badge 的底色應該寫成明確色碼，才能被算出來")
        ratio = contrast("#ffffff", background.group(1))
        self.assertGreaterEqual(
            round(ratio, 2), self.AA,
            f"燈號底色 {background.group(1)} 配白字只有 {ratio:.2f}:1，"
            f"看不清楚的警示等於沒有警示")

    def test_the_old_amber_that_failed_is_not_used_here(self):
        rule = re.search(r"\.nav-badge\{.*?\}", ADMIN, re.S).group(0)
        self.assertNotIn("var(--st-wait)", rule,
                         "--st-wait 是 #d97706，配白字只有 3.17:1")
        self.assertLess(contrast("#ffffff", "#d97706"), 4.5,
                        "這個斷言在說明為什麼不能用它——若哪天它通過了，這條可以刪")


class BrandColourTests(unittest.TestCase):
    """識別色 = 業務系統 accent.cyan 原色 #0891B2（團隊 2026-09-03「直接使用」）。

    已知取捨：白字對它是 3.68:1，不到內文 AA 的 4.5——業務系統原樣如此，
    團隊 明確拍板視覺一致性優先。按鈕字重同步加到 600（大而粗的 UI 元件
    走 3:1 門檻），所以底線改成 3.0；哪天業務系統換色，這裡跟著換。
    """

    def _resolved_brand(self):
        raw = re.search(r"--brand:\s*([^;]+);", ADMIN).group(1).strip()
        m = re.match(r"var\((--[\w-]+)\)", raw)
        if m:
            raw = re.search(rf"{m.group(1)}:\s*(#[0-9a-fA-F]{{6}})", ADMIN).group(1)
        return raw

    def test_the_brand_colour_is_the_business_system_cyan(self):
        self.assertEqual(self._resolved_brand().lower(), "#0891b2")

    def test_white_text_still_clears_the_component_floor(self):
        # 3:1 是 WCAG 對「大字/UI 元件」的門檻；跌破它就是真的看不清，
        # 不再是取捨而是缺陷。
        self.assertGreaterEqual(round(contrast("#ffffff", self._resolved_brand()), 2), 3.0)

    def test_the_documented_tradeoff_is_still_real(self):
        # 若哪天 #0891b2 對白字算出來 ≥4.5，上面的取捨說明就過時了，刪掉重寫。
        self.assertLess(contrast("#ffffff", "#0891b2"), 4.5)


class VisualWeightTests(unittest.TestCase):
    """向 團隊 的長青業務系統（demo.example.com）看齊的四項。

    2026-09-01 用瀏覽器量它的實際樣式，再量 cs-bot 的同一批元素：

        主要按鈕     長青 16px / 600、48px 高      cs-bot 13px / 400、44px
        卡片陰影     兩層柔和陰影                   cs-bot 單層 1px
        字型         "Noto Sans TC" 排第一          cs-bot -apple-system 排第一
        背景         品牌色 10% 徑向漸層            cs-bot 純色

    大部分其實本來就一致（輸入框的圓角、內距、高度三項完全相同），
    差別集中在「份量」——按鈕字太細太小、卡片沒有層次。
    主色沒有跟進：長青的 #0891B2 配白字只有 3.68:1，達不到 AA。
    """

    def test_primary_buttons_carry_visual_weight(self):
        rule = re.search(r"\nbutton,a\.ghost\{.*?\}", ADMIN, re.S).group(0)
        self.assertIn("font-weight:600", rule)
        self.assertIn("font-size:var(--fs-md)", rule)
        self.assertNotIn("font-size:var(--fs-sm)", rule, "13px 是原本那個太小的值")

    def test_the_ghost_link_cannot_drift_from_the_button(self):
        """尺寸只能寫一次。

        2026-09-01 同一天壞了兩次：先是 a.ghost 完全吃不到 button 的盒子樣式，
        補上之後我用「抄一份當時的值」，九分鐘後把 button 調成 15px/600，
        a.ghost 留在 13px/400——強制改密碼頁唯一的出口變成 97×36.8，
        旁邊的主按鈕是 122×40。

        所以這裡不驗「兩邊各自有值」（那正是上一版通過而畫面壞掉的原因），
        而是驗「a.ghost 根本沒有自己的尺寸宣告」。
        """
        own = re.search(r"\na\.ghost\{([^}]*)\}", ADMIN).group(1)
        for prop in ("font-size", "font-weight", "padding", "border-radius"):
            self.assertNotIn(prop, own,
                             f"a.ghost 自己寫了 {prop}，遲早會跟 button 分岔")
        shared = re.search(r"\nbutton,a\.ghost\{", ADMIN)
        self.assertIsNotNone(shared, "尺寸要放在 button 與 a.ghost 共用的那條規則裡")

    def test_cards_have_layered_shadow(self):
        token = re.search(r"--sh-1:([^;]+);", ADMIN).group(1)
        self.assertEqual(token.count("rgba"), 2, "單層陰影讓卡片貼在背景上、沒有層次")

    def test_chinese_font_comes_first(self):
        rule = re.search(r"body\{font-family:([^;]+);", ADMIN).group(1)
        self.assertTrue(rule.strip().startswith('"Noto Sans TC"'),
                        "-apple-system 在前時 Windows 會用 Segoe UI 描中文字")

    def test_the_background_is_not_flat(self):
        # 2026-09-03 起直接抄業務系統 tailwind.config.js 的 mist 三層漸層。
        self.assertIn("radial-gradient(ellipse 80% 50% at 50% -20%", ADMIN)
        self.assertIn("background-attachment:fixed", ADMIN)


class GhostSelectorTests(unittest.TestCase):
    def test_anchors_styled_as_ghost_buttons_actually_get_the_style(self):
        """登出是 <a class="ghost">，原本的 button.ghost 選不到它。"""
        self.assertIn("button.ghost,a.ghost{", ADMIN)

    def test_no_rule_targets_ghost_buttons_alone_any_more(self):
        self.assertNotIn("\nbutton.ghost{", ADMIN)


class NavTargetSizeTests(unittest.TestCase):
    """導覽連結要點得到。

    2026-09-01 瀏覽器實測：16 個導覽連結的點擊區**全部**只有 18px 高——那是文字行高，
    因為連結身上沒有任何 padding。WCAG 2.5.8（AA）的最小目標尺寸是 24px。
    加上 5px 上下內距之後量到 28–29px，16 個全數達標；代價是導覽列從 113px 變 160px，
    第一張顧客卡片從 705px 移到 752px，仍在首屏（視窗 900px）之內。
    """

    def test_nav_links_have_their_own_padding(self):
        rule = re.search(r"\.nav-group a\{[^}]*\}", ADMIN)
        self.assertIsNotNone(rule, "找不到 .nav-group a 樣式")
        self.assertIn("display:block", rule.group(0),
                      "inline 元素的上下 padding 不會撐開點擊區")
        pad = re.search(r"padding:(\d+)px", rule.group(0))
        self.assertIsNotNone(pad, "連結沒有自己的 padding")
        self.assertGreaterEqual(int(pad.group(1)), 5,
                                "上下內距至少 5px 才撐得出 24px 點擊區（WCAG 2.5.8）")

    def test_the_active_marker_does_not_shift_the_text(self):
        """原本用 border-left 標示目前頁面，那會把文字往右推，看起來像版面壞掉。

        2026-09-03 起改成業務系統的藥丸樣式（cyan-soft 底 + 青字）：
        background 不佔版面，一樣不會推動文字；斷言改盯「沒有會推字的屬性」。
        """
        for m in re.finditer(r"\.nav-group a\.active[^{]*\{[^}]*\}", ADMIN):
            rule = m.group(0)
            self.assertNotIn("border-left", rule)
            self.assertNotIn("padding", rule,
                             "active 態改 padding 會讓文字跳動")
        pill = re.search(r"\.nav-group a\.active\{[^}]*\}", ADMIN).group(0)
        self.assertIn("background:var(--hover-tint)", pill)


class CopyButtonFeedbackTests(unittest.TestCase):
    """按下複製鈕一定要有回饋——成功、後備成功、或誠實說失敗。

    2026-09-03 按鈕稽核實測：瀏覽器拒絕 clipboard 權限時，畫面毫無反應。
    根因：csbotCopy 只掛 .then()，rejected promise 直接蒸發。
    """

    def test_copy_failure_path_exists(self):
        self.assertIn(".catch(fallback)", ADMIN)
        self.assertIn("execCommand('copy')", ADMIN)
        self.assertIn("複製失敗，請手動選取", ADMIN)

    def test_missing_clipboard_api_still_gets_the_fallback(self):
        self.assertIn("navigator.clipboard && navigator.clipboard.writeText", ADMIN)


class LightTopbarTokenTests(unittest.TestCase):
    """頂列改白之後，深色時代的代幣不能再用。

    2026-09-03 實測：鈴鐺是 slate-300 配白底（1.5:1、近乎隱形），
    hover 還把字變純白＝完全隱形。與「連結退回預設藍」「active 標記掃 header」
    同一家族：搬家沒搬乾淨。
    """

    def test_topbar_ink_reads_on_white(self):
        raw = re.search(r"--topbar-ink:\s*([^;]+);", ADMIN).group(1).strip()
        m = re.match(r"var\((--[\w-]+)\)", raw)
        if m:
            raw = re.search(rf"{m.group(1)}:\s*(#[0-9a-fA-F]{{6}})", ADMIN).group(1)
        self.assertGreaterEqual(round(contrast("#ffffff", raw), 2), 4.5)

    def test_no_white_on_white_hover_remains(self):
        self.assertNotIn("header a:hover{color:var(--on-brand)}", ADMIN)
        self.assertNotIn(
            "#alert-sound-toggle:hover{background:rgba(255,255,255,.12);color:var(--on-brand)}",
            ADMIN)


class StickyHeaderTests(unittest.TestCase):
    """頂列要釘住（團隊 2026-09-03）：捲動時品牌選擇與客服狀態不離場。"""

    def test_the_header_is_sticky_glass(self):
        rule = re.search(r"\nheader\{[^}]*\}", ADMIN).group(0)
        self.assertIn("position:sticky", rule)
        self.assertIn("top:0", rule)
        self.assertIn("backdrop-filter", rule)
        self.assertIn("z-index", rule)


class PreviewCompactTests(unittest.TestCase):
    """試問頁精簡（團隊：畫面容不下、資訊都太大）。

    改前：結果區四顆 18px h2＋兩個巨型空狀態盒＝一次試問捲三個螢幕。
    """

    def test_result_sections_use_small_subheads_not_h2(self):
        block = re.search(r"result_html = f\"\"\".*?\"\"\"", ADMIN, re.S).group(0)
        self.assertNotIn("<h2>顧客會看到的回答</h2>", block)
        self.assertIn("class='sub'", block)

    def test_diagnostics_became_inline_chips(self):
        self.assertIn("meta-chips", ADMIN)
        self.assertIn("相關度 {result.top_score:.3f}", ADMIN)

    def test_sources_are_collapsed_with_a_count(self):
        self.assertIn("回答依據（{len(public_sources)} 個來源）", ADMIN)

    def test_empty_states_shrank_to_one_line_with_a_link(self):
        self.assertNotIn("這次回答沒有可公開顯示的來源</b>", ADMIN)
        self.assertIn("沒有可公開顯示的來源", ADMIN)


class ActiveMarkerScriptTests(unittest.TestCase):
    """標記「目前在哪一頁」的 script 要掃側邊欄，不是 header。

    2026-09-03 視覺 QA：/admin 上量不到任何 .active——script 還在掃
    header a[href^="/admin"]，但導覽 09-01 就搬進側邊欄了，於是整站
    永遠沒有選中態。跟「連結色只給了 header a」是同一家族的病：
    搬家時選擇器沒跟著搬。
    """

    def test_the_script_scans_the_nav_links_only(self):
        # 品牌塊也是 <a href="/admin">：掃整個 .sidebar 會讓總覽頁把 active
        # 發給品牌塊（同路徑、先到先贏），總覽連結反而沒有選中態。
        self.assertIn(
            """querySelectorAll('.sidebar a.nav-home, .nav-group a[href^="/admin"]')""",
            ADMIN)

    def test_the_script_no_longer_scans_the_header(self):
        self.assertNotIn("""querySelectorAll('header a[href^="/admin"]')""", ADMIN)


class MobileNavTests(unittest.TestCase):
    """手機上導覽列不能吃掉三分之一螢幕。

    2026-09-01 實測（375×812）：導覽列 274px、頁首總高 501px，
    第一張顧客卡片被推到 1,595px——要捲快兩個螢幕才看得到今天要做的事。
    收合之後頁首 203px、第一張 1,307px。（仍未進首屏，那是 KPI 與三塊提示的高度，另案。）
    """

    def test_the_menu_button_exists_with_proper_aria(self):
        self.assertIn('class="nav-toggle" id="nav-toggle"', ADMIN)
        self.assertIn('aria-expanded="true"', ADMIN)
        self.assertIn('aria-controls="admin-nav"', ADMIN)

    def test_the_menu_starts_expanded_in_the_markup(self):
        """預設展開，所以沒有 JavaScript 時是「選單一直開著」而不是「選單打不開」。

        2026-09-01：導覽搬進側邊欄，收合目標從 .nav-groups 換成 .sidebar，
        所以要收合的是整條側邊欄而不是裡面那段 nav。
        """
        self.assertIn('<aside class="sidebar" id="admin-nav">', ADMIN)
        self.assertNotIn('id="admin-nav" data-collapsed', ADMIN,
                         "HTML 不該直接送出收合狀態，那樣沒有 JS 就打不開了")
        self.assertIn('.sidebar[data-collapsed="1"]{display:none}', ADMIN)

    def test_the_toggle_is_visible_against_the_top_bar(self):
        """2026-09-01 導覽搬進側邊欄、頂列從深色改成淺色之後量到的：
        這顆按鈕還留著為深色列設計的白字白底，對比度 **1.00**——完全隱形。
        而手機上側邊欄預設是收起來的，所以導覽整個消失、沒有任何辦法打開。
        改顏色的時候要順便看「站在這個底色上的東西」還讀不讀得到。
        """
        rule = re.search(r"\.nav-toggle\{[^}]*\}", ADMIN).group(0)
        self.assertNotIn("color:var(--on-brand)", rule,
                         "on-brand 是白色，站在淺色頂列上會看不見")
        self.assertNotIn("rgba(255,255,255", rule)
        header = re.search(r"\nheader\{[^}]*\}", ADMIN).group(0)
        # 2026-09-03 頂列改 sticky 玻璃白（85% 白＋blur）——仍是亮底，
        # 深字按鈕的對比前提不變；護欄跟著釘新值。
        self.assertIn("background:rgba(255,255,255,.85)", header,
                      "頂列若改回深色，這顆按鈕的顏色也要跟著改回去")

    def test_the_toggle_only_appears_on_small_screens(self):
        # 桌機的導覽列本來就攤得開，收合只會多一次點擊。
        self.assertIn(".nav-toggle{display:none", ADMIN)
        self.assertIn(".nav-toggle{display:inline-block}", ADMIN)

    def test_the_script_waits_for_the_dom(self):
        """script 在 <head>，直接 getElementById 會拿到 null——第一版就是這樣沒生效。"""
        self.assertIn("document.readyState === 'loading'", ADMIN)
        self.assertIn("DOMContentLoaded', initNavToggle", ADMIN)


class TabularNumberTests(unittest.TestCase):
    def test_numbers_in_tables_line_up(self):
        """預設字型的 1 比 0 窄，上下兩列位數對不齊，要一位一位數才知道誰大。"""
        self.assertIn("font-variant-numeric:tabular-nums", ADMIN)


class LinkColourCoverageTests(unittest.TestCase):
    """所有 <a> 都要有著色規則——缺了就退回瀏覽器預設藍。

    2026-09-03 視覺 QA 實抓：全站只有 header a 著過色，側欄改版把導覽搬離
    header 後，側欄與內文連結整整兩天以 rgb(0,0,238) 的預設藍跑在線上。
    這裡守「規則存在且指向設計代幣」；計算樣式層級由視覺 QA 抽查。
    """

    def test_main_content_links_use_the_brand_token(self):
        self.assertIn("main a{color:var(--brand)}", ADMIN)

    def test_sidebar_nav_links_use_the_topbar_ink(self):
        self.assertIn(".nav-group a{color:var(--ink-2);display:block;", ADMIN)

if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
