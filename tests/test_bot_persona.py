# -*- coding: utf-8 -*-
"""一個品牌可以有好幾隻機器人，差的只有設定。

團隊 2026-09-10：「都是全能機器人，ONLY 設定不一樣。」

    LINE 那支    新品介紹的行銷機器人（設定值不變，本輪不動）
    官網那支     比較全面性：「想要進一步了解我們嗎？想知道什麼服務嗎？」

**能回答的題目一模一樣、會員也是同一條。** 入口不是身分，是視角——
所以它不進 `members` 的唯一鍵，只影響「他一進來看到什麼」。

在這之前官網視窗的標題與第一句話**寫死在 `web/widget.html` 裡**，
於是 UT 官網的訪客（近 30 天 3,370 串對話）看到的是一句誰都能用的通用話，
而 LINE 那一側早就有品牌自己的歡迎詞——**同一個品牌兩個入口說不同的話，
其中一個還不是它自己的話。**

這一份守三件事：
    設定有填    → 用品牌自己的
    設定沒填    → 退回通用且**正確**的（不可以說出別的品牌的產品）
    招呼語      → **不帶快捷按鈕**（團隊：第二句之後再出現選項就行）
"""
from __future__ import annotations

import pathlib
import re
import sys
import unittest
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.channels import web_channel  # noqa: E402
from app.tenants import Tenant  # noqa: E402

WIDGET = (ROOT / "web" / "widget.html").read_text(encoding="utf-8")


def _tenant(slug="uttec", name="UTTEC 有創科技", settings=None):
    return Tenant(id=21, slug=slug, name=name, default_lang="zh-TW",
                  settings=settings or {})


class PersonaLookupTests(unittest.TestCase):
    def test_a_configured_entry_uses_its_own_words(self):
        t = _tenant(settings={"bots": {"web": {
            "name": "尋易客服小幫手",
            "greeting": "想要進一步了解我們嗎？想知道什麼服務嗎？",
        }}})
        self.assertEqual("尋易客服小幫手", t.bot_name("web"))
        self.assertEqual("想要進一步了解我們嗎？想知道什麼服務嗎？", t.bot_greeting("web"))

    def test_entries_are_independent(self):
        """LINE 那支的設定不會因為官網那支被設定而改變——反之亦然。

        團隊 明說 LINE 那支「設定值不變，保留就好」。
        """
        t = _tenant(settings={"bots": {"web": {"name": "官網小幫手",
                                               "greeting": "官網的開場"}}})
        self.assertEqual("官網小幫手", t.bot_name("web"))
        self.assertEqual("客服小幫手", t.bot_name("line"), "官網的設定漏到 LINE 去了")
        self.assertNotIn("官網的開場", t.bot_greeting("line"))

    def test_an_unconfigured_brand_says_something_generic_but_correct(self):
        """沒設定的品牌要退回通用招呼，**而且不可以講到別的品牌的產品**。

        2026-09-05 實犯：四個品牌的新好友都收到「AI 智慧定位鞋墊｜尋易」。
        通用而正確，好過具體而錯誤。
        """
        greeting = _tenant(slug="60b-news", name="60B 新聞").bot_greeting("web")
        for leaked in ("尋易", "Ultra Tag", "定位鞋墊", "UTTEC"):
            self.assertNotIn(leaked, greeting, f"通用招呼漏出了「{leaked}」")

    def test_a_broken_settings_shape_does_not_crash(self):
        """設定是自由 JSONB，後台哪天存進奇怪的形狀不該讓聊天視窗開不起來。"""
        for bad in ({"bots": "not-a-dict"}, {"bots": {"web": "not-a-dict"}}, {"bots": None}):
            with self.subTest(settings=bad):
                t = _tenant(settings=bad)
                self.assertEqual({}, t.bot_persona("web"))
                self.assertTrue(t.bot_greeting("web"), "壞設定讓開場白變成空字串")

    def test_blank_strings_count_as_unset(self):
        """後台存了空白不等於「我要空白的招呼語」。"""
        t = _tenant(settings={"bots": {"web": {"name": "   ", "greeting": ""}}})
        self.assertEqual("客服小幫手", t.bot_name("web"))
        self.assertIn("請問有什麼可以協助您的嗎", t.bot_greeting("web"))


class LanguagePickingTests(unittest.TestCase):
    """官網訪客的瀏覽器語言五花八門，招呼語要挑到最像給他的那一句。

    2026-09-10 抓到：瀏覽器說 zh-HK／zh-CN／zh 的訪客，因為設定裡只有 zh-TW，
    挑選順序直接跳到英文——**說中文的人拿到純英文招呼**。
    """
    UT = {"bots": {"web": {"greeting": {
        "zh-TW": "想要進一步了解我們嗎？\nWould you like to know more about us?",
        "en": "Would you like to know more about us?\n想要進一步了解我們嗎？",
        "ja": "私たちについてもっと知りたいですか？",
    }}}}

    def test_other_chinese_regions_get_the_chinese_version(self):
        t = _tenant(settings=self.UT)
        for lang in ("zh-TW", "zh-HK", "zh-CN", "zh", "zh-Hant-TW", "ZH-hk"):
            with self.subTest(lang=lang):
                self.assertTrue(t.bot_greeting("web", lang).startswith("想要進一步了解我們嗎"))

    def test_unknown_languages_fall_back_to_english(self):
        t = _tenant(settings=self.UT)
        for lang in ("fr-FR", "ko", "de"):
            with self.subTest(lang=lang):
                self.assertTrue(t.bot_greeting("web", lang).startswith("Would you like"))

    def test_english_and_japanese_get_their_own(self):
        t = _tenant(settings=self.UT)
        self.assertTrue(t.bot_greeting("web", "en-US").startswith("Would you like"))
        self.assertTrue(t.bot_greeting("web", "ja-JP").startswith("私たち"))


class TheIntroEndpointTests(unittest.IsolatedAsyncioTestCase):
    def _request(self, settings=None):
        t = _tenant(settings=settings)
        return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
            tenants=SimpleNamespace(by_slug=lambda s: t if s == "uttec" else None))))

    async def test_it_serves_the_configured_persona(self):
        result = await web_channel.web_chat_intro(
            self._request({"bots": {"web": {"name": "尋易客服小幫手",
                                            "greeting": "想要進一步了解我們嗎？"}}}),
            tenant="uttec")
        self.assertEqual("尋易客服小幫手", result["name"])
        self.assertEqual("想要進一步了解我們嗎？", result["greeting"])

    async def test_the_greeting_carries_no_buttons(self):
        """招呼語不帶選項——團隊：第二句之後再出現選項就行。

        端點只回 name 與 greeting 兩個鍵。多回一個 options，
        前端就會有人拿去渲染，招呼語底下又長出四顆按鈕。
        """
        result = await web_channel.web_chat_intro(self._request(), tenant="uttec")
        self.assertEqual({"name", "greeting"}, set(result))

    async def test_an_unknown_brand_is_404_not_someone_elses_greeting(self):
        from fastapi import HTTPException
        with self.assertRaises(HTTPException) as caught:
            await web_channel.web_chat_intro(self._request(), tenant="不存在的品牌")
        self.assertEqual(404, caught.exception.status_code)


class TheWidgetAsksInsteadOfHardcodingTests(unittest.TestCase):
    def _without_comments(self, source):
        no_line = re.sub(r"^\s*//.*$", "", source, flags=re.M)
        return re.sub(r"<!--.*?-->", "", no_line, flags=re.S)

    def test_the_widget_asks_the_backend(self):
        self.assertIn("/api/chat/intro", WIDGET)
        self.assertIn("loadIntro", WIDGET)

    def test_there_are_anchors_to_write_into(self):
        """抓到了卻沒有地方可以寫，等於沒抓。"""
        self.assertIn('id="bot-name"', WIDGET)
        self.assertIn('id="greeting"', WIDGET)

    def test_the_hardcoded_line_survives_as_a_fallback(self):
        """網路不通不該讓聊天視窗開不起來——HTML 裡那句通用招呼要留著。
        2026-10-18 團隊：改回純中文、但要告知顧客英文也可以。"""
        body = self._without_comments(WIDGET)
        self.assertIn("UT 智能客服", body)
        self.assertIn("有任何問題都可以直接問我", body)

    def test_the_fallback_mentions_english_support(self):
        """2026-10-18 團隊：招呼語改純中文、但必須告知顧客英文也可以發問。
        （前身 test_the_fallback_is_bilingual 的中英並列已被 團隊 2026-10-18 推翻）"""
        m = re.search(r'<div class="msg bot" id="greeting">(.*?)</div>', WIDGET, re.S)
        self.assertIsNotNone(m)
        self.assertIn("UT 智能客服", m.group(1))
        self.assertIn("英文", m.group(1))

    def test_the_fallback_names_no_brand(self):
        """後備那句不可以寫死某一個品牌的產品——那正是 09-05 的實犯。"""
        body = self._without_comments(WIDGET)
        for leaked in ("尋易", "Ultra Tag", "定位鞋墊"):
            self.assertNotIn(leaked, body, f"後備招呼寫死了「{leaked}」")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
