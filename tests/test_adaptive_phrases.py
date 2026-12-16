import json
import pathlib
import tempfile
import unittest

from app import adaptive_phrases


class AdaptivePhraseTests(unittest.TestCase):
    def test_redacts_contact_data_before_provider_payload(self):
        text = "我叫王小明，電話 0933-455-355，Email test@example.com，訂單 123456789"
        redacted = adaptive_phrases.redact_customer_text(text)
        self.assertIn("[PHONE]", redacted)
        self.assertIn("[EMAIL]", redacted)
        self.assertIn("[NUMBER]", redacted)
        self.assertNotIn("0933", redacted)
        self.assertNotIn("test@example.com", redacted)
        self.assertNotIn("123456789", redacted)

    def test_provider_payload_redacts_slow_question_before_deepseek(self):
        from scripts.learn_slow_phrases import build_provider_payload
        payload = build_provider_payload([{
            "question": "電話 0933-455-355，Email test@example.com，訂單 123456789，鞋墊泡水怎麼辦？",
            "latency_ms": 9300,
            "model_used": "deepseek",
        }])
        question = payload["slow_examples"][0]["question"]
        self.assertIn("[PHONE]", question)
        self.assertIn("[EMAIL]", question)
        self.assertIn("[NUMBER]", question)
        self.assertNotIn("0933", question)
        self.assertNotIn("test@example.com", question)
        self.assertNotIn("123456789", question)

    def test_validate_alias_allows_existing_safe_intents(self):
        ok, reason, alias = adaptive_phrases.validate_alias({
            "phrase": "鞋墊泡到水怎處理",
            "target_type": "menu",
            "target_kind": "water_resistance",
            "reason": "same cleaning intent",
        })
        self.assertTrue(ok, reason)
        self.assertEqual(alias.phrase, "鞋墊泡到水怎處理")
        self.assertEqual(alias.target_kind, "water_resistance")

    def test_validate_alias_rejects_contact_handoff_and_unknown_targets(self):
        cases = [
            {"phrase": "請轉人工", "target_type": "menu", "target_kind": "product"},
            {"phrase": "0900000000", "target_type": "menu", "target_kind": "product"},
            {"phrase": "請用简体回答", "target_type": "smalltalk", "target_kind": "greeting"},
            {"phrase": "我想知道這個", "target_type": "menu", "target_kind": "made_up"},
            {"phrase": "hello", "target_type": "freeform", "target_kind": "greeting"},
        ]
        for candidate in cases:
            ok, reason, alias = adaptive_phrases.validate_alias(candidate)
            self.assertFalse(ok, candidate)
            self.assertIsNone(alias)
            self.assertTrue(reason)

    def test_merge_and_detect_active_aliases(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "aliases.json"
            result = adaptive_phrases.merge_active_aliases([
                {"phrase": "鞋墊泡到水怎處理", "target_type": "menu", "target_kind": "water_resistance"},
                {"phrase": "今天天氣很棒", "target_type": "smalltalk", "target_kind": "weather"},
            ], path=path)
            self.assertEqual(result["accepted"], 2)
            self.assertEqual(adaptive_phrases.detect_alias("鞋墊泡到水怎處理", path).target_kind,
                             "water_resistance")
            self.assertEqual(adaptive_phrases.detect_alias("今天天氣很棒", path).target_type,
                             "smalltalk")

    def test_active_alias_routes_wandering_guarantee_to_care_limit_boundary(self):
        # 這條驗的是「repo 裡那份已上線的學習檔」路由正確——資料依賴要明講。
        # 走預設路徑的話，conftest 的重導向（防測試污染 repo 檔）會讓它斷糧。
        shipped = (pathlib.Path(adaptive_phrases.__file__).resolve().parents[1]
                   / "data" / "adaptive" / "learned_fast_phrase_aliases.json")
        alias = adaptive_phrases.detect_alias("保證不會走失", shipped)
        self.assertIsNotNone(alias)
        self.assertEqual(alias.target_type, "menu")
        self.assertEqual(alias.target_kind, "care_emergency_limit")

    def test_split_provider_candidates_keeps_freeform_pending(self):
        aliases, pending = adaptive_phrases.split_provider_candidates({
            "aliases": [{"phrase": "天氣棒", "target_type": "smalltalk", "target_kind": "weather"}],
            "pending_answers": [{
                "phrase": "新問題",
                "suggested_answer": "可以的，尋易客服會先陪您把需求整理清楚，再請專人接續確認。",
            }],
        })
        self.assertEqual(len(aliases), 1)
        self.assertEqual(len(pending), 1)

    def test_pending_answer_rejects_generic_off_brand_copy(self):
        ok, reason, cleaned = adaptive_phrases.validate_pending_answer({
            "phrase": "請問貴公司的服務",
            "suggested_answer": "本公司主要提供智慧健康相關產品與服務，請問您想了解哪方面？",
        })
        self.assertFalse(ok)
        self.assertEqual(reason, "generic_off_brand_answer")
        self.assertIsNone(cleaned)

    def test_pending_answer_rejects_contact_simplified_missing_and_overlong(self):
        cases = [
            ({"phrase": "0900000000", "suggested_answer": "尋易客服收到，會協助您。"}, "contact_like_text"),
            ({"phrase": "請用简体回答", "suggested_answer": "尋易客服收到，會協助您。"}, "simplified_marker"),
            ({"phrase": "新問題", "suggested_answer": ""}, "empty_suggested_answer"),
            ({"phrase": "新問題", "suggested_answer": "尋易" + "很" * 301}, "suggested_answer_too_long"),
        ]
        for candidate, expected_reason in cases:
            ok, reason, cleaned = adaptive_phrases.validate_pending_answer(candidate)
            self.assertFalse(ok, candidate)
            self.assertEqual(reason, expected_reason)
            self.assertIsNone(cleaned)

    def test_split_provider_candidates_filters_bad_pending_answers(self):
        aliases, pending = adaptive_phrases.split_provider_candidates({
            "aliases": [],
            "pending_answers": [
                {
                    "phrase": "想了解照護",
                    "suggested_answer": "您可以先說照護對象與使用場域，尋易客服會幫您整理到適合的照護方案。",
                },
                {
                    "phrase": "請問貴公司的服務",
                    "suggested_answer": "本公司主要提供智慧健康相關產品與服務，請問您想了解哪方面？",
                },
            ],
        })
        self.assertEqual(aliases, [])
        self.assertEqual(len(pending), 1)
        self.assertIn("尋易客服", pending[0]["suggested_answer"])

    def test_rejected_pending_answers_reports_invalid_items(self):
        rejected = adaptive_phrases.rejected_pending_answers({
            "pending_answers": ["not-a-dict"],
        })
        self.assertEqual(rejected, [{"phrase": "", "reason": "invalid_pending_answer"}])

    def test_runtime_alias_integration_for_menu_and_smalltalk(self):
        from app import line_menu, smalltalk
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "aliases.json"
            adaptive_phrases.write_aliases([
                adaptive_phrases.Alias("鞋墊泡到水怎處理", "menu", "water_resistance"),
                adaptive_phrases.Alias("今天天氣很棒", "smalltalk", "weather"),
            ], path)
            original = adaptive_phrases.ACTIVE_ALIASES_PATH
            adaptive_phrases.ACTIVE_ALIASES_PATH = path
            try:
                self.assertEqual(line_menu.detect("鞋墊泡到水怎處理"), "water_resistance")
                self.assertEqual(smalltalk.detect("今天天氣很棒"), "weather")
            finally:
                adaptive_phrases.ACTIVE_ALIASES_PATH = original

    def test_script_mock_apply_writes_only_aliases(self):
        from scripts.learn_slow_phrases import summarize_candidates
        with tempfile.TemporaryDirectory() as tmp:
            active = pathlib.Path(tmp) / "active.json"
            pending = pathlib.Path(tmp) / "pending.jsonl"
            original_active = adaptive_phrases.ACTIVE_ALIASES_PATH
            original_pending = adaptive_phrases.PENDING_SUGGESTIONS_PATH
            adaptive_phrases.ACTIVE_ALIASES_PATH = active
            adaptive_phrases.PENDING_SUGGESTIONS_PATH = pending
            try:
                summary = summarize_candidates(
                    {"slow_examples": [{"question": "x"}]},
                    {
                        "aliases": [
                            {"phrase": "鞋墊泡到水怎處理", "target_type": "menu", "target_kind": "water_resistance"}
                        ],
                        "pending_answers": [
                            {
                                "phrase": "新功能問題",
                                "suggested_answer": "需要人工審核，尋易客服可以先用溫暖口吻陪顧客釐清需求。",
                            },
                            {
                                "phrase": "請問貴公司的服務",
                                "suggested_answer": "本公司主要提供智慧健康相關產品與服務，請問您想了解哪方面？",
                            },
                        ],
                    },
                    apply=True,
                )
                self.assertEqual(summary["write_result"]["accepted"], 1)
                self.assertEqual(len(summary["pending_answers"]), 1)
                self.assertEqual(summary["pending_rejected"][0]["reason"], "generic_off_brand_answer")
                active_data = json.loads(active.read_text(encoding="utf-8"))
                self.assertEqual(active_data["aliases"][0]["target_kind"], "water_resistance")
                pending_text = pending.read_text(encoding="utf-8")
                self.assertIn("需要人工審核", pending_text)
                self.assertNotIn("本公司主要提供", pending_text)
            finally:
                adaptive_phrases.ACTIVE_ALIASES_PATH = original_active
                adaptive_phrases.PENDING_SUGGESTIONS_PATH = original_pending


class RepoFilesStayCleanTests(unittest.TestCase):
    """用預設路徑寫入時，repo 裡被追蹤的資料檔一個位元組都不准動。

    金絲雀：真的呼叫 write_aliases() 不帶 path（走模組預設），
    然後比對 repo 原檔內容。conftest 的重導向 fixture 在的話，
    寫入落在暫存目錄、原檔不變；有人把 fixture 拿掉，這條當場紅
    （CS-29 實案：全套跑完 repo 多了兩條合成流量學來的別名）。
    失敗時 finally 會把原檔還原，金絲雀自己不留污染。
    """

    def test_default_path_write_never_touches_the_tracked_file(self):
        repo_file = (pathlib.Path(adaptive_phrases.__file__).resolve().parents[1]
                     / "data" / "adaptive" / "learned_fast_phrase_aliases.json")
        # 前提要先講清楚（2026-09-09）：這支金絲雀靠 conftest 的重導向 fixture，
        # **直接 `python tests/test_adaptive_phrases.py` 必然紅**——那時沒有
        # conftest，模組預設路徑就是 repo 裡的真檔，寫下去當然會不一樣。
        #
        # 原本的失敗訊息是一大段位元組差異，讀的人得先看懂那是什麼，
        # 才知道問題出在跑法而不是程式。
        # 這裡先判斷 fixture 在不在，把兩種原因分開講。
        if adaptive_phrases.ACTIVE_ALIASES_PATH == repo_file:
            self.fail("""
這支是**金絲雀**，需要 conftest 的路徑重導向 fixture 才跑得動。
現在 `ACTIVE_ALIASES_PATH` 還指著 repo 裡的真檔，代表 fixture 沒生效。

兩種可能：
  1. 你是直接跑這個檔（python tests/test_adaptive_phrases.py）——conftest 不會被載入。
     改用：./.venv/Scripts/python.exe -m pytest tests/test_adaptive_phrases.py -q
  2. 真的有人把 conftest 的重導向 fixture 拿掉了——那正是這支要抓的事
     （CS-29 實案：全套跑完 repo 多了兩條合成流量學來的別名）。
     這種情況請修 conftest，不要改這支測試。
""")
        original = repo_file.read_bytes()
        try:
            adaptive_phrases.write_aliases([
                adaptive_phrases.Alias(
                    phrase="金絲雀測試句", target_type="menu",
                    target_kind="main_menu", reason="canary", source="adaptive"),
            ])
            self.assertEqual(repo_file.read_bytes(), original,
                             "預設路徑的寫入碰到了 repo 追蹤檔——重導向 fixture 失效")
        finally:
            if repo_file.read_bytes() != original:
                repo_file.write_bytes(original)

if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
