# -*- coding: utf-8 -*-
"""選單捷徑只給它的主人：非 UT 品牌不可以拿到 UT／尋易的答案。

2026-09-11 部署探針實測：tenant=default 與 60b-news 問「產品介紹」「核心特色」，
回的是「AI 智慧定位鞋墊｜尋易／Ultra Tag」。網頁與 LINE 兩個入口對所有品牌都跑
同一份選單比對，只有 fit-notes 覆寫了一部分題目——沒覆寫的題目（防水、電池、規格…）
一樣落回 UT（Codex 異質討論指出）。

守的是：
    uttec            全部照舊（文字、選項、轉真人旗標）
    fit-notes        有覆寫的題目用自己的；沒覆寫的不走捷徑
    default／60b-news 產品類題目不走捷徑，交給自己的知識庫
    所有品牌          轉真人類題目照樣轉真人，但文字不提任何品牌
    直接呼叫 response  不該用的題目回 None，不偷偷回 UT 的內容
"""
from __future__ import annotations

import pathlib
import sys
import unittest
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import line_menu  # noqa: E402
from app.chat_core import ChatCore  # noqa: E402
from app.tenants import Tenant  # noqa: E402

UT_WORDS = ("尋易", "Ultra Tag", "UltraTag", "定位鞋墊", "UTTEC", "ultra-tag", "鞋墊")


def _tenant(slug, tid):
    # 用真的 Tenant：走知識庫那條路會讀到替身沒實作的屬性（假物件沒有意見）。
    return Tenant(id=tid, slug=slug, name=slug, default_lang="zh-TW")


UT = _tenant("uttec", 21)
DEFAULT = _tenant("default", 1)
NEWS = _tenant("60b-news", 3)
FIT = _tenant("fit-notes", 2)
PRODUCT_QUESTIONS = ("產品介紹", "核心特色", "防水嗎", "產品規格", "適用對象", "APP 功能")


class OnlyTheOwnerGetsTheMenu(unittest.TestCase):
    def test_other_brands_do_not_take_product_shortcuts(self):
        for tenant in (DEFAULT, NEWS):
            for q in PRODUCT_QUESTIONS:
                with self.subTest(brand=tenant.slug, q=q):
                    self.assertIsNone(line_menu.detect_for(tenant, q, []),
                                      f"{tenant.slug} 問「{q}」走了 UT 的選單捷徑")

    def test_uttec_keeps_every_shortcut(self):
        for q in ("產品介紹", "核心特色", "防水嗎"):
            with self.subTest(q=q):
                kind = line_menu.detect_for(UT, q, [])
                self.assertIsNotNone(kind)
                self.assertEqual(line_menu.detect(q), kind, "uttec 的判斷不能因為加了閘門而改變")

    def test_uttec_answers_are_unchanged(self):
        for kind in ("product", "product_features", "water_resistance", "contact_start"):
            with self.subTest(kind=kind):
                self.assertEqual(line_menu.REPLIES[kind][1], line_menu.response(kind, UT)[1])
        self.assertIn("尋易", line_menu.response("product", UT)[0])

    def test_fit_notes_uses_its_overrides_and_nothing_else(self):
        self.assertEqual("product", line_menu.detect_for(FIT, "產品介紹", []))
        self.assertIn("Fit-Notes", line_menu.response("product", FIT)[0])
        self.assertIsNone(line_menu.detect_for(FIT, "防水嗎", []),
                          "Fit-Notes 沒覆寫的題目落回了 UT 的鞋墊防水說明")

    def test_direct_response_never_leaks(self):
        for tenant in (DEFAULT, NEWS, FIT):
            for kind in line_menu.REPLIES:
                with self.subTest(brand=tenant.slug, kind=kind):
                    got = line_menu.response(kind, tenant)
                    if got is None:
                        continue
                    text, _options = got
                    leaked = [w for w in UT_WORDS if w in text]
                    self.assertEqual([], leaked, f"{tenant.slug}／{kind} 的答案帶了 UT 字眼")


class HandoffStillWorksForEveryBrand(unittest.TestCase):
    def test_contact_and_medical_route_to_humans_everywhere(self):
        for tenant in (UT, DEFAULT, NEWS, FIT):
            with self.subTest(brand=tenant.slug):
                self.assertEqual("contact_start", line_menu.detect_for(tenant, "聯絡客服", []))
                self.assertEqual("medical_device", line_menu.detect_for(tenant, "這是醫療器材嗎", []))

    def test_medical_text_names_no_brand_outside_uttec(self):
        text, options = line_menu.response("medical_device", NEWS)
        self.assertIn("醫療器材", text)
        self.assertNotIn("尋易", text)
        self.assertIn("聯絡客服人員", options)
        self.assertIn("尋易", line_menu.response("medical_device", UT)[0], "uttec 的說明不該被改掉")


class LegacyCallersAreUnchanged(unittest.TestCase):
    def test_no_tenant_or_no_slug_behaves_like_before(self):
        bare = SimpleNamespace(id=21)
        for t in (None, bare):
            with self.subTest(t=t):
                self.assertEqual("product", line_menu.detect_for(t, "產品介紹", []))
                self.assertIn("尋易", line_menu.response("product", t)[0])


class _ReachedKnowledge(Exception):
    """走到「查這個品牌自己的知識庫」那一步了——選單捷徑沒有攔下它。"""


OTHERS = (DEFAULT, NEWS, FIT)

# 跟產品程式碼**獨立**的一份禁詞，大小寫不分。
# Codex 異質審查第二輪：上一版測試直接用 brand_profiles.has_ut_words 檢查，
# 產品清單漏了「XunYi」，測試也跟著漏——拿被測的東西當尺，量不出它自己的缺口。
# （不收「有創」兩個字：「這題很有創意」會誤中。收完整的「有創科技」。）
_INDEPENDENT_UT = ("尋易", "xunyi", "ultra tag", "ultratag", "ultra-tag", "uttec", "有創科技",
                   "定位鞋墊", "鞋墊", "positioning insole", "insole")


def _leaks(text: str) -> list[str]:
    low = (text or "").lower()
    return [w for w in _INDEPENDENT_UT if w in low]


def _smalltalk_kinds():
    import re
    src = (ROOT / "app" / "smalltalk.py").read_text(encoding="utf-8")
    return sorted(set(re.findall(r'^    "([a-z_]+)": \{', src, re.M)))


class SmalltalkNeverSpeaksUT(unittest.TestCase):
    """Codex 異質審查 2026-09-11：default／60b-news 的閒聊自稱「UTTEC 有創科技的尋易客服小幫手」。"""

    def test_population_is_real(self):
        self.assertGreaterEqual(len(_smalltalk_kinds()), 30, "閒聊種類量錯對象了")

    def test_every_kind_every_rotation(self):
        from app import smalltalk
        leaks = []
        for tenant in OTHERS:
            for kind in _smalltalk_kinds():
                for lang in ("zh-TW", "en"):
                    for _ in range(25):  # 輪替 20 組，多跑幾輪確保走完
                        text = smalltalk.reply_text(kind, lang, tenant=tenant)
                        if _leaks(text):
                            leaks.append(f"{tenant.slug}/{kind}/{lang}: {text[:50]}")
        self.assertEqual([], leaks[:5], f"共 {len(leaks)} 句閒聊帶了 UT 字眼")

    def test_neutral_reply_uses_the_brand_name(self):
        from app import smalltalk
        self.assertIn("60B 新聞", smalltalk.reply_text("about_bot", "zh-TW", tenant=
                      Tenant(id=3, slug="60b-news", name="60B 新聞（台灣站）")))

    def test_uttec_still_introduces_itself_as_xunyi(self):
        from app import smalltalk
        self.assertIn("尋易", smalltalk.reply_text("about_bot", "zh-TW", tenant=UT))


class ServiceRedirectNeverSpeaksUT(unittest.TestCase):
    def test_other_brands(self):
        from app.chat_core import branded_service_redirect
        for tenant in (DEFAULT, NEWS):
            for streak in (1, 2, 3, 4, 5):
                for lang in ("zh-TW", "en"):
                    with self.subTest(brand=tenant.slug, streak=streak, lang=lang):
                        self.assertEqual([], _leaks(branded_service_redirect(tenant, lang, streak)))

    def test_uttec_unchanged(self):
        from app.chat_core import branded_service_redirect
        self.assertIn("尋易", branded_service_redirect(UT, "zh-TW", 2))


class HandoffFlowNeverSpeaksUT(unittest.TestCase):
    """轉真人時顧客真正看到的是 offer()／advance() 的文字，不是選單答案（Codex 異質審查）。"""

    def _walk(self, tenant, reason):
        from app import handoff_flow
        first = handoff_flow.offer(reason, tenant=tenant)
        texts, state = [first.text], first.state
        for answer in ("確認聯絡客服", "我想問一下", "0912345678", "取消留言"):
            step = handoff_flow.advance(state, answer)
            texts.append(step.text)
            state = step.state if not step.cancelled else first.state
        return first.state, texts

    def test_other_brands_never_see_ut_words(self):
        for tenant in OTHERS:
            for reason in ("medical_device", "user_request", "contact_start", "low_confidence"):
                state, texts = self._walk(tenant, reason)
                with self.subTest(brand=tenant.slug, reason=reason):
                    self.assertTrue(state.get("neutral"), "流程狀態沒有記下 neutral，後面幾步會回到 UT 文字")
                    self.assertEqual([], [t[:50] for t in texts if _leaks(t)])

    def test_uttec_flow_is_unchanged(self):
        state, texts = self._walk(UT, "medical_device")
        self.assertNotIn("neutral", state)
        self.assertIn("尋易", texts[0])
        _state, texts = self._walk(UT, "user_request")
        self.assertTrue(any("鞋墊" in t for t in texts), "uttec 的補填範例應該照舊提到鞋墊")


class ExitGuardCoversEveryReply(unittest.TestCase):
    """Codex 異質審查第二輪：俏皮後備句與模型閒聊會被加上「我是尋易客服小幫手」，
    繞過閒聊那一層的防線——所以在 ChatCore 的出口統一收。"""

    def test_intro_is_rebranded(self):
        from app.brand_profiles import brand_safe_reply
        out = brand_safe_reply("我是尋易客服小幫手。這題很有創意", NEWS)
        self.assertEqual([], _leaks(out))
        self.assertIn("60b-news", out)  # 測試替身的 name 就是 slug
        # 只換自我介紹、內容要留著——不能因為開頭有品牌名就把整句話換成澄清句。
        self.assertIn("這題很有創意", out)

    def test_identity_words_turn_into_a_neutral_clarification(self):
        from app.brand_profiles import brand_safe_reply
        for lang in ("zh-TW", "en"):
            with self.subTest(lang=lang):
                out = brand_safe_reply("XunYi works with the Ultra Tag app.", NEWS, lang)
                self.assertEqual([], _leaks(out))

    def test_generic_insole_word_in_a_brand_answer_is_kept(self):
        """別的品牌的知識庫可能合法地提到鞋墊；出口只擋品牌識別字，不把整個答案換掉。"""
        from app.brand_profiles import brand_safe_reply
        text = "我們的運動鞋墊有三種尺寸，可以依鞋碼挑選。"
        self.assertEqual(text, brand_safe_reply(text, FIT))

    def test_uttec_is_untouched(self):
        from app.brand_profiles import brand_safe_reply
        text = "我是尋易客服小幫手。這題很有創意"
        self.assertEqual(text, brand_safe_reply(text, UT))
        self.assertEqual(text, brand_safe_reply(text, UT, grounded=True))

    def test_case_does_not_let_it_through(self):
        """Codex 第三輪：模型可能寫小寫的 uttec。"""
        from app.brand_profiles import brand_safe_reply, has_ut_words
        self.assertTrue(has_ut_words("I'm the uttec service assistant."))
        out = brand_safe_reply("I'm the uttec service assistant. Ask me about xunyi.", NEWS, "en")
        self.assertEqual([], _leaks(out))
        # 全大寫、而且不在自我介紹裡——只能靠「識別字不分大小寫」抓到。
        out = brand_safe_reply("Happy to chat. Ask me about ULTRA TAG anytime.", NEWS, "en")
        self.assertEqual([], _leaks(out))

    def test_grounded_answer_keeps_an_objective_mention(self):
        """Codex 第三輪：別品牌合法的知識庫答案（客觀提到尋易）不能被整段抹掉。"""
        from app.brand_profiles import brand_safe_reply
        text = "我們不販售尋易產品，退貨請提供訂單編號。"
        self.assertEqual(text, brand_safe_reply(text, NEWS, grounded=True))

    def test_grounded_answer_still_loses_the_ut_self_intro(self):
        from app.brand_profiles import brand_safe_reply
        out = brand_safe_reply("我是尋易客服小幫手。退貨請提供訂單編號。", NEWS, grounded=True)
        self.assertNotIn("我是尋易", out)
        self.assertIn("退貨請提供訂單編號", out)
        out_en = brand_safe_reply("I'm the XunYi assistant. Returns need an order number.", NEWS, "en", grounded=True)
        self.assertNotIn("XunYi", out_en)
        self.assertIn("Returns need an order number", out_en)

    def test_intro_rewrite_is_surgical(self):
        """Codex 第四輪：只換自稱那一段；客觀提到與後面的內容一個字都不能少。"""
        from app.brand_profiles import brand_safe_reply
        cases = [
            # 認得的自稱（上一版漏掉「我是 UTTEC 的客服助理」）
            ("我是 UTTEC 的客服助理。退貨請提供訂單編號。", "zh-TW", "我是60b-news的客服小幫手", "退貨請提供訂單編號"),
            ("我是 UTTEC 有創科技的「尋易」客服小幫手。訂單查詢請留編號。", "zh-TW", "我是60b-news的客服小幫手", "訂單查詢請留編號"),
            # 英文只換到 assistant 為止（上一版把後面的退貨條件一起刪掉）
            ("I'm the XunYi assistant, returns require an order number.", "en",
             "I'm the 60b-news service assistant", "returns require an order number"),
            # Codex 第五輪：中文句子裡用英文品牌名自稱，上一版兩條規則都沒認出來
            ("我是 XunYi 的客服助理，退貨請提供訂單編號。", "zh-TW", "我是60b-news的客服小幫手", "退貨請提供訂單編號"),
            ("我是Xun Yi客服小幫手。訂單查詢請留編號。", "zh-TW", "我是60b-news的客服小幫手", "訂單查詢請留編號"),
            ("I am Xun Yi's support bot. Refunds take 7 days.", "en",
             "I'm the 60b-news service assistant", "Refunds take 7 days"),
            # 引號收尾之後的自稱不是引用，照樣要換（引號區間不能吃過頭）
            ("請先按「開始」。我是尋易客服小幫手，退貨請留編號。", "zh-TW", "我是60b-news的客服小幫手", "退貨請留編號"),
            ("舊說明「未收尾\n我是尋易客服小幫手，訂單請留編號。", "zh-TW", "我是60b-news的客服小幫手", "訂單請留編號"),
        ]
        for text, lang, want_intro, want_rest in cases:
            with self.subTest(text=text):
                out = brand_safe_reply(text, NEWS, lang, grounded=True)
                self.assertIn(want_intro, out)
                self.assertIn(want_rest, out)

    def test_objective_mentions_are_not_rewritten(self):
        from app.brand_profiles import brand_safe_reply
        for text in ("文件稱它為「尋易客服小幫手」，但本品牌沒有這項服務。",
                     "我們不販售尋易產品，退貨請提供訂單編號。",
                     # Codex 第五輪：引號裡整句「我是…」是在引用，不是自稱
                     "手冊原文是『我是尋易客服小幫手』，那是另一家公司的服務。",
                     "那張截圖寫著「我是 UTTEC 的客服助理」，不是我們發的訊息。",
                     'The manual literally says "I\'m the XunYi assistant", which is another company.',
                     # Codex 第六輪：引號裡、自稱前面還有別的字
                     "手冊寫道：「您好，我是尋易客服小幫手。」本品牌沒有這個服務。",
                     'The manual says "Hello, I\'m the XunYi assistant." We are a different company.',
                     # Codex 第七輪：引號裡還有引號
                     "手冊寫道：「先選「開始」，我是尋易客服小幫手。」本品牌沒有這個服務。",
                     "截圖是『客服說：「請稍候」，我是 UTTEC 的客服助理』，那不是我們。",
                     "舊版說明「請按「下一步」再按『完成』，我是尋易客服小幫手」已停用。"):
            with self.subTest(text=text):
                self.assertEqual(text, brand_safe_reply(text, NEWS, grounded=True))

    def test_exit_marks_chitchat_as_ungrounded(self):
        """ChatCore 出口依回覆種類決定 grounded：閒聊類整句檢查、知識庫類只改自介。"""
        from app import chat_core
        for model in ("chitchat", "playful-local", "service-recovery", "service-redirect", "smalltalk"):
            self.assertIn(model, chat_core._UNGROUNDED_MODELS)
        for model in ("pro", "qwen-grounded", "cache", "local-menu"):
            self.assertNotIn(model, chat_core._UNGROUNDED_MODELS)


class PlayfulFallbackThroughChatCore(unittest.IsolatedAsyncioTestCase):
    async def test_other_brand_playful_fallback_has_no_ut_identity(self):
        for tenant in (DEFAULT, NEWS):
            reply = await ChatCore(NoSearch()).handle("你覺得外星人會用手機嗎", tenant, history=[])
            with self.subTest(brand=tenant.slug, model=reply.model_used):
                self.assertEqual([], _leaks(reply.text), reply.text[:120])

    async def test_exit_treats_playful_fallback_as_ungrounded(self):
        """監聽出口：閒聊類的回覆一定要以 grounded=False 送進防線。
        （只看最後文字的話，俏皮句開頭換掉後剛好沒有別的品牌字，grounded 真假都會通過。）"""
        from unittest.mock import patch
        from app import chat_core
        seen = []
        real = chat_core.brand_safe_reply

        def spy(text, tenant, lang="zh-TW", *, grounded=False):
            seen.append((grounded, text[:20]))
            return real(text, tenant, lang, grounded=grounded)
        with patch.object(chat_core, "brand_safe_reply", spy):
            reply = await ChatCore(NoSearch()).handle("你覺得外星人會用手機嗎", NEWS, history=[])
        if reply.model_used in chat_core._UNGROUNDED_MODELS:
            self.assertEqual([False], [g for g, _ in seen], seen)

    async def test_uttec_playful_fallback_still_introduces_xunyi(self):
        reply = await ChatCore(NoSearch()).handle("你覺得外星人會用手機嗎", UT, history=[])
        if reply.model_used == "playful-local":
            self.assertIn("尋易", reply.text)


class WebFastPathRespectsTheGate(unittest.TestCase):
    """網頁的「進資料庫前快速選單」不經過 ChatCore（Codex 異質審查：上一版在這裡會拿到 None 然後壞掉）。"""

    def test_other_brand_product_question_falls_through(self):
        from app.channels import web_channel
        for tenant in (DEFAULT, NEWS):
            with self.subTest(brand=tenant.slug):
                got = web_channel._fast_predb_local_reply("產品介紹", tenant=tenant, history=[])
                self.assertIsNone(got, "非 UT 品牌的「產品介紹」被快速路徑用 UT 的選單答了")

    def test_uttec_fast_path_still_answers(self):
        from app.channels import web_channel
        got = web_channel._fast_predb_local_reply("產品介紹", tenant=UT, history=[])
        self.assertIsNotNone(got)
        self.assertEqual("local-menu", got[3])


class AppDownloadLinksOnlyForUT(unittest.IsolatedAsyncioTestCase):
    async def test_fit_notes_app_download_has_no_ultratag_store_link(self):
        reply = await ChatCore(NoSearch()).handle("App 下載", FIT, history=[])
        self.assertEqual([], [s for s in (reply.sources or []) if "ultratag" in s.lower()])

    async def test_uttec_keeps_its_store_links(self):
        reply = await ChatCore(NoSearch()).handle("App 下載", UT, history=[])
        self.assertTrue(any("ultratag" in s.lower() for s in (reply.sources or [])), reply.sources)


class LineChannelUsesTheSameGate(unittest.TestCase):
    """LINE 入口不可以繞過 detect_for 自己組比對——兩處各自判斷一定會分岔。

    用 AST 讀真正的呼叫節點；註解或字串裡提到 detect_menu 不算。
    """

    def test_no_raw_menu_detection_calls(self):
        """網頁與 LINE 兩個通道：呼叫未過濾比對的函式，必須在同一個函式裡經過 menu_serves。

        （2026-09-11 Codex 異質審查：上一版只查 LINE，網頁三個入口漏掉。）
        """
        import ast
        raw = {"detect_menu", "detect_contextual_menu"}
        offenders = []
        for rel in ("app/channels/line_channel.py", "app/channels/web_channel.py"):
            tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
            for fn_node in ast.walk(tree):
                if not isinstance(fn_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                names = {n.id for n in ast.walk(fn_node) if isinstance(n, ast.Name)}
                gated = "menu_serves" in names
                for node in ast.walk(fn_node):
                    if not isinstance(node, ast.Call):
                        continue
                    fn = node.func
                    if isinstance(fn, ast.Name) and fn.id in raw and not gated \
                            and fn_node.name != "_fast_predb_menu_kind":
                        offenders.append(f"{rel}:{node.lineno} {fn_node.name}() 直接呼叫 {fn.id}() 卻沒過品牌閘")
                    for kw in node.keywords:
                        if isinstance(kw.value, ast.Name) and kw.value.id in raw:
                            offenders.append(f"{rel}:{node.lineno} 把 {kw.value.id} 當參數傳進去")
        self.assertEqual([], offenders)

    def test_fast_predb_helper_is_only_used_behind_the_gate(self):
        """`_fast_predb_menu_kind` 自己不過閘（它只負責「哪些題目可以快速回」），
        所以它的每一個呼叫者都必須經過 menu_serves。"""
        import ast
        tree = ast.parse((ROOT / "app/channels/web_channel.py").read_text(encoding="utf-8"))
        callers = []
        for fn_node in ast.walk(tree):
            if isinstance(fn_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                calls = [n for n in ast.walk(fn_node) if isinstance(n, ast.Call)
                         and isinstance(n.func, ast.Name) and n.func.id == "_fast_predb_menu_kind"]
                if calls:
                    names = {n.id for n in ast.walk(fn_node) if isinstance(n, ast.Name)}
                    callers.append((fn_node.name, "menu_serves" in names))
        self.assertTrue(callers, "找不到呼叫者——量錯對象了")
        self.assertEqual([], [name for name, gated in callers if not gated])

    def test_line_casual_fallback_passes_the_exit_guard(self):
        """LINE 轉人工後的閒聊不經過 ChatCore 的出口，自己要過 brand_safe_reply（Codex 第二輪）。"""
        import ast
        tree = ast.parse((ROOT / "app/channels/line_channel.py").read_text(encoding="utf-8"))
        callers = []
        for fn_node in ast.walk(tree):
            if isinstance(fn_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                calls = [n for n in ast.walk(fn_node) if isinstance(n, ast.Call)
                         and isinstance(n.func, ast.Name) and n.func.id == "safe_casual_fallback"]
                if calls:
                    names = {n.id for n in ast.walk(fn_node) if isinstance(n, ast.Name)}
                    callers.append((fn_node.name, "brand_safe_reply" in names))
        self.assertTrue(callers, "找不到呼叫者——量錯對象了")
        self.assertEqual([], [name for name, guarded in callers if not guarded])

    def test_line_imports_the_gate(self):
        from app.channels import line_channel
        self.assertIs(line_channel.detect_menu_for, line_menu.detect_for)


class NoSearch:
    def __init__(self, stop_at_search=False):
        self.called = 0
        self.stop_at_search = stop_at_search

    async def search(self, *_a, **_k):
        self.called += 1
        if self.stop_at_search:
            # 單元測試不叫模型：走進知識庫查詢就足以證明沒走選單。
            raise _ReachedKnowledge
        return []


class ThroughTheRealChatCore(unittest.IsolatedAsyncioTestCase):
    """經過 ChatCore（網頁入口的判斷就在這裡），不只測 line_menu 的函式。"""

    async def test_other_brand_product_question_goes_to_its_own_knowledge(self):
        for tenant in (DEFAULT, NEWS):
            # 搜尋一被呼叫就中止——ChatCore 會接住並回後備句，不會去叫模型。
            search = NoSearch(stop_at_search=True)
            reply = await ChatCore(search).handle("產品介紹", tenant, history=[])
            with self.subTest(brand=tenant.slug):
                self.assertEqual(1, search.called,
                                 f"{tenant.slug} 的「產品介紹」被選單捷徑攔下，沒去查自己的知識庫")
                self.assertNotEqual("local-menu", reply.model_used)
                self.assertEqual([], [w for w in UT_WORDS if w in reply.text], reply.text[:120])

    async def test_uttec_still_answers_from_the_menu(self):
        search = NoSearch()
        reply = await ChatCore(search).handle("產品介紹", UT, history=[])
        self.assertEqual("local-menu", reply.model_used)
        self.assertIn("尋易", reply.text)
        self.assertEqual(0, search.called)

    async def test_other_brand_medical_question_hands_off_without_brand_words(self):
        reply = await ChatCore(NoSearch()).handle("這是醫療器材嗎？", NEWS)
        self.assertTrue(reply.handoff)
        self.assertEqual("medical_device", reply.handoff_reason)
        self.assertNotIn("尋易", reply.text)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
