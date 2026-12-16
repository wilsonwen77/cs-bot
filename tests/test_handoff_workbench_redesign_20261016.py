"""團隊 2026-10-16 全 A 四項改版的 UI 契約測試。

Q1 功能鍵折下拉（wb-more-actions）
Q2 來源平台 chip（mail-source data-ch）
Q3 右欄上半折疊（ticket-more）
Q4 氣泡 UI（msg-user / msg-bot / msg-agent）
"""
from __future__ import annotations

import pathlib
import unittest

import venv_guard  # noqa: F401

ADMIN = pathlib.Path(__file__).resolve().parents[1].joinpath("app", "admin.py").read_text(encoding="utf-8")


class HandoffWorkbenchRedesign20261016(unittest.TestCase):
    """四項改版的程式碼契約（靜態掃描，不跑 HTTP）"""

    # Q1 ---------------------------------------------------------------
    def test_q1_more_actions_details_class_exists(self):
        """次要功能鍵（轉派等）要用 wb-more-actions details 包起來。"""
        self.assertIn("wb-more-actions", ADMIN)
        self.assertIn("更多功能", ADMIN)

    def test_q1_reassign_form_folded_in_more_actions(self):
        """reassign_form 被 wb-more-actions details 包起來。"""
        # 正向斷言：wb-more-actions 字樣跟 reassign_form 在同一行拼接
        self.assertIn("wb-more-actions", ADMIN)
        # 找所有包含 wb-more-actions 的行，必有一行同時含 reassign_form
        hit = any(("wb-more-actions" in line and "reassign_form" in line)
                  for line in ADMIN.splitlines())
        self.assertTrue(hit, "wb-more-actions details 沒包 reassign_form")

    # Q2 ---------------------------------------------------------------
    def test_q2_mail_source_has_data_ch_attribute(self):
        """mail-source span 要有 data-ch 屬性讓 CSS 區分 line/web。"""
        self.assertIn("<span class='mail-source' data-ch=", ADMIN)

    def test_q2_source_chip_css_covers_line_and_web(self):
        """CSS 要給 line / web 不同底色（綠色系 / 藍色系），用專案既有 token。"""
        self.assertIn(".mail-name .mail-source[data-ch='line']", ADMIN)
        self.assertIn(".mail-name .mail-source[data-ch='web']", ADMIN)
        self.assertIn("var(--st-ok-bg)", ADMIN)  # LINE 綠底
        self.assertIn("var(--st-info-bg)", ADMIN)  # 網頁藍底

    # Q3 ---------------------------------------------------------------
    def test_q3_ticket_more_details_class_exists(self):
        """右欄上半次要資訊要折疊成 ticket-more details。"""
        self.assertIn("<details class='ticket-more'>", ADMIN)
        self.assertIn("詳細資訊", ADMIN)

    def test_q3_ticket_meta_slimmed(self):
        """ticket-meta 區塊後緊接著 ticket-more details；原本的 handled/reason/profile 搬進折疊區。"""
        # row() 的新契約：ticket-meta 緊鄰 ticket-more
        self.assertIn("{conversation_link}</div>", ADMIN)
        self.assertIn("<details class='ticket-more'><summary>詳細資訊</summary>", ADMIN)
        self.assertIn("<div class='ticket-more-pills'>", ADMIN)
        self.assertIn("{handled_html}{profile_link}</div>", ADMIN)  # 搬進 ticket-more-pills

    # Q4 ---------------------------------------------------------------
    def test_q4_bubbles_helper_exists(self):
        """_handoff_bubbles helper 要存在、並拆三種 role。"""
        self.assertIn("def _handoff_bubbles(", ADMIN)
        self.assertIn("msg-user", ADMIN)
        self.assertIn("msg-bot", ADMIN)
        self.assertIn("msg-agent", ADMIN)

    def test_q4_bubbles_recognize_prefixes(self):
        """氣泡 helper 要認得「客戶：」「機器人：」「客服：」等前綴。"""
        self.assertIn('"客戶：", "user"', ADMIN)
        self.assertIn('"機器人：", "bot"', ADMIN)
        self.assertIn('"客服：", "agent"', ADMIN)

    def test_q4_transcript_container_is_div(self):
        """transcript 容器用 div 包多個 msg 子元素。"""
        self.assertIn("<div class='handoff-transcript'>{transcript_bubbles}</div>", ADMIN)

    def test_q4_bubble_css_has_three_roles(self):
        """CSS 要定義三種氣泡樣式。"""
        self.assertIn(".handoff-transcript .msg-user", ADMIN)
        self.assertIn(".handoff-transcript .msg-bot", ADMIN)
        self.assertIn(".handoff-transcript .msg-agent", ADMIN)

    def test_q4_bubble_css_alignment_differs(self):
        """客服氣泡要靠右（align-self:flex-end）、顧客/機器人靠左（flex-start）。"""
        # 粗略斷言：三種對齊都出現
        self.assertIn("align-self:flex-end", ADMIN)
        self.assertIn("align-self:flex-start", ADMIN)

    def test_q4_bubble_helper_handles_empty_text(self):
        """空 transcript 要給 msg-sys 的 fallback、不是空字串。"""
        from app.admin import _handoff_bubbles
        self.assertIn("沒有對話內容", _handoff_bubbles(""))

    def test_q4_bubble_helper_parses_customer_line(self):
        from app.admin import _handoff_bubbles
        html = _handoff_bubbles("客戶：你好")
        self.assertIn("msg-user", html)
        self.assertIn("你好", html)

    def test_q4_bubble_helper_parses_bot_line(self):
        from app.admin import _handoff_bubbles
        html = _handoff_bubbles("機器人：我在")
        self.assertIn("msg-bot", html)
        self.assertIn("我在", html)

    def test_q4_bubble_helper_parses_agent_line(self):
        from app.admin import _handoff_bubbles
        html = _handoff_bubbles("客服：你好，我接手了")
        self.assertIn("msg-agent", html)
        self.assertIn("你好，我接手了", html)

    def test_q4_bubble_helper_escapes_html(self):
        """氣泡要 escape HTML，避免 XSS。"""
        from app.admin import _handoff_bubbles
        html = _handoff_bubbles("客戶：<script>alert(1)</script>")
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)

    # 2026-10-17 團隊 第五輪 + Codex「1 條立刻做」 ----------------------
    def test_round5_bot_label_removed_from_every_bubble(self):
        """2026-10-17 團隊：砍每則氣泡上的「🤖 智能客服」label、改分段 header。"""
        # CSS ::before { content: '🤖 智能客服' } 已經不存在
        self.assertNotIn("content:'🤖 智能客服'", ADMIN)
        # 新增 msg-section-header CSS
        self.assertIn(".handoff-transcript .msg-section-header", ADMIN)

    def test_round5_bot_section_header_inserted(self):
        """切換到 bot 區段時插入「以下由智能客服為您服務」。"""
        from app.admin import _handoff_bubbles
        html_out = _handoff_bubbles("客戶：你好\n機器人：您好、有什麼需要")
        self.assertIn("以下由智能客服為您服務", html_out)
        self.assertIn("msg-section-header", html_out)

    def test_round5_agent_section_header_inserted(self):
        """切換到 agent 區段時插入「以下由人工客服為您服務」。"""
        from app.admin import _handoff_bubbles
        html_out = _handoff_bubbles("客戶：請真人客服\n客服：您好、我是客服小美")
        self.assertIn("以下由人工客服為您服務", html_out)

    def test_round5_section_header_appears_once_per_switch(self):
        """同一角色連續訊息不應該重複插 header、只在切換時插。"""
        from app.admin import _handoff_bubbles
        html_out = _handoff_bubbles(
            "客戶：你好\n機器人：您好\n機器人：還有什麼要問\n客服：我接手了"
        )
        self.assertEqual(html_out.count("以下由智能客服為您服務"), 1)
        self.assertEqual(html_out.count("以下由人工客服為您服務"), 1)

    def test_round5_stages_no_fake_percent(self):
        """widget STAGES 砍掉假百分比 30/65/90、改自然語氣。"""
        from pathlib import Path
        widget = Path(__file__).resolve().parents[1].joinpath("web", "widget.html").read_text(encoding="utf-8")
        self.assertIn("正在整理您的問題", widget)
        self.assertIn("正在準備回覆", widget)
        self.assertIn("回覆前再確認一下", widget)
        # 舊假進度字樣移除
        self.assertNotIn("pct: 30", widget)
        self.assertNotIn("pct: 65", widget)
        self.assertNotIn("pct: 90", widget)

    def test_round5_handoff_offer_text_is_natural(self):
        """轉人工文案改自然口氣：『好、我幫您轉接真人客服、請稍等一下』。"""
        from pathlib import Path
        wc = Path(__file__).resolve().parents[1].joinpath("app", "channels", "web_channel.py").read_text(encoding="utf-8")
        self.assertIn("好，我幫您轉接真人客服，請稍等一下。", wc)
        # 舊的「正在為您聯繫客服、請稍等。」已刪除
        self.assertNotIn('"text": "正在為您聯繫客服，請稍等。"', wc)

    # 2026-10-17 團隊 第二輪精簡：砍 ①⑦ 折 ②⑥ ----------------------------
    def test_round2_banner_hidden_when_no_brand(self):
        """未選品牌時 banner fallback 空字串、CSS :empty 把它收起。"""
        self.assertIn(".workbench-alert:empty{display:none}", ADMIN)
        self.assertIn("if (!tenant) text = '';", ADMIN)

    def test_round3_sources_moved_inline_to_toolbar(self):
        """2026-10-17 團隊 第三輪：來源快選改成 inline、放進 toolbar、不再 details。"""
        self.assertIn("<span class='wb-sources-inline'>", ADMIN)
        self.assertIn(".wb-sources-inline", ADMIN)

    def test_round3_search_form_removed(self):
        """搜尋工單這一行取消、功能分到 /admin/customers 工單查詢頁。"""
        self.assertIn("wb-advanced-search", ADMIN)
        self.assertIn("進階搜尋 →", ADMIN)
        self.assertIn("href='/admin/customers'", ADMIN)

    def test_round2_view_bar_folded_into_details(self):
        """檢視下拉折進 wb-view-fold details。"""
        self.assertIn("<details class='wb-view-fold'>", ADMIN)
        self.assertIn("切換檢視", ADMIN)

    def test_round2_convo_note_removed(self):
        """convo_view 拼接時不再引用 convo_note var（已被砍除）。"""
        self.assertIn("convo_view = f\"<div class='wb-convo-view'>{view_bar}{transcript_block}", ADMIN)


if __name__ == "__main__":
    import venv_guard
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
