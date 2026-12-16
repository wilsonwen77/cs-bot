import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.self_learning import (
    ConversationTurn,
    LegacyQAItem,
    analyze_turn,
    analyze_turns,
    analyze_legacy_qa,
    build_draft_prompt_payload,
    build_draft_knowledge_proposal,
    build_provider_payload,
    draft_suggestion_report,
    engine_contract,
    load_legacy_qa_from_json,
    load_draft_review_items,
    mark_draft_review_item,
    parse_draft_suggestions,
)


class SelfLearningAnalyzerTests(unittest.TestCase):
    def test_detects_slow_cold_context_and_handoff_candidates(self):
        turn = ConversationTurn(
            conversation_id="c1",
            tenant="uttec",
            customer_text="都有",
            assistant_text="我是尋易客服小幫手。先給您幾個入口：定位鞋墊、Ultra Tag App、尺寸規格。",
            latency_ms=9300,
        )

        issues = {candidate.issue_type for candidate in analyze_turn(turn)}

        self.assertIn("slow_reply", issues)
        self.assertIn("context_break", issues)

    def test_basic_product_question_to_handoff_is_marked_premature(self):
        turn = ConversationTurn(
            conversation_id="c2",
            tenant="uttec",
            customer_text="你們的商品賣得如何",
            assistant_text="這題我怕答得不夠準確，請留下電話或 Email，我會轉交專人。",
        )

        issues = {candidate.issue_type for candidate in analyze_turn(turn)}

        self.assertIn("cold_canned_reply", issues)
        self.assertIn("premature_handoff", issues)

    def test_high_risk_medical_cannot_auto_apply(self):
        turn = ConversationTurn(
            conversation_id="c3",
            tenant="uttec",
            customer_text="這是醫療器材嗎，可以保證不會走失嗎",
            assistant_text="請客服人員協助。",
        )

        candidates = analyze_turn(turn)
        safety = [item for item in candidates if item.issue_type == "safety_or_medical_review"][0]

        self.assertEqual(safety.risk_level, "L3")
        self.assertFalse(safety.can_auto_apply)

    def test_provider_payload_has_policy_and_redacted_candidates(self):
        turn = ConversationTurn(
            conversation_id="c4",
            tenant="uttec",
            customer_text="我電話 0912345678，LINE U1234567890abcdef1234567890abcdef，想問方案",
            assistant_text="留下電話或 Email 給客服。",
            latency_ms=8500,
        )

        payload = build_provider_payload(analyze_turns([turn]))
        serialized = json.dumps(payload, ensure_ascii=False)

        self.assertIn("Traditional Chinese only", serialized)
        self.assertIn("[PHONE]", serialized)
        self.assertIn("[LINE_USER_ID]", serialized)
        self.assertNotIn("0912345678", serialized)
        self.assertNotIn("U1234567890abcdef1234567890abcdef", serialized)

    def test_navigation_loss_detects_route_reset_after_context_choice(self):
        turn = ConversationTurn(
            conversation_id="nav1",
            tenant="uttec",
            previous_customer_text="外出安全",
            customer_text="都有",
            assistant_text="我是尋易客服小幫手。可以，我先給您幾個入口：定位鞋墊、Ultra Tag App、尺寸規格。",
        )

        candidates = analyze_turn(turn)
        issues = {candidate.issue_type for candidate in candidates}
        nav = [candidate for candidate in candidates if candidate.issue_type == "navigation_loss"][0]

        self.assertIn("navigation_loss", issues)
        self.assertIn("高德式導航", nav.journey_guidance)

    def test_purchase_intent_missed_detects_unhandled_quote_intent(self):
        turn = ConversationTurn(
            conversation_id="sales1",
            tenant="uttec",
            customer_text="我想了解大量採購報價",
            assistant_text="您可以看看產品介紹，之後再回來問我。",
        )

        candidates = analyze_turn(turn)
        purchase = [candidate for candidate in candidates if candidate.issue_type == "purchase_intent_missed"][0]

        self.assertEqual(purchase.risk_level, "L2")
        self.assertIn("淘寶式導購", purchase.journey_guidance)
        self.assertFalse(purchase.can_auto_apply)

    def test_after_sales_missing_detects_ecommerce_gap(self):
        turn = ConversationTurn(
            conversation_id="after1",
            tenant="uttec",
            customer_text="我的發票和配送狀態怎麼查",
            assistant_text="您好，可以先了解定位鞋墊、App 或照護方案。",
        )

        issues = {candidate.issue_type for candidate in analyze_turn(turn)}

        self.assertIn("after_sales_missing", issues)

    def test_service_completion_gap_detects_warm_but_unfinished_task(self):
        turn = ConversationTurn(
            conversation_id="completion1",
            tenant="uttec",
            customer_text="我是日照中心，想了解導入報價",
            assistant_text="了解，照護服務很重要，我們會用溫暖的方式陪您慢慢看看適合什麼。",
        )

        candidates = analyze_turn(turn)
        gap = [candidate for candidate in candidates if candidate.issue_type == "service_completion_gap"][0]

        self.assertEqual(gap.risk_level, "L2")
        self.assertIn("任務完成", gap.journey_guidance)
        self.assertIn("taobao-service", gap.tags)

    def test_over_questioning_and_unclear_next_step_are_detected(self):
        turn = ConversationTurn(
            conversation_id="ask1",
            tenant="uttec",
            customer_text="我想知道方案",
            assistant_text="您是家庭嗎？還是機構？大約幾人？方便說場域嗎？我們服務有很多方向。",
        )

        issues = {candidate.issue_type for candidate in analyze_turn(turn)}

        self.assertIn("over_questioning", issues)

    def test_next_step_unclear_and_warmth_low_are_detected(self):
        turn = ConversationTurn(
            conversation_id="warm1",
            tenant="uttec",
            customer_text="請介紹商品",
            assistant_text="AI 智慧定位鞋墊搭配 Ultra Tag App，可查看定位資訊、活動軌跡與設備狀態。"
        )

        issues = {candidate.issue_type for candidate in analyze_turn(turn)}

        self.assertIn("next_step_unclear", issues)
        self.assertIn("human_warmth_low", issues)

    def test_brand_voice_gap_detects_plain_feature_list(self):
        turn = ConversationTurn(
            conversation_id="brand1",
            tenant="uttec",
            customer_text="定位鞋墊可以幫長輩什麼",
            assistant_text="本產品支援藍牙連線、位置查看、活動紀錄、設備狀態與通知設定。",
        )

        candidates = analyze_turn(turn)
        brand = [candidate for candidate in candidates if candidate.issue_type == "brand_voice_gap"][0]

        self.assertIn("尋易", brand.suggested_next_step)
        self.assertIn("brand-voice", brand.tags)

    def test_over_polished_copy_without_progress_is_detected(self):
        turn = ConversationTurn(
            conversation_id="brand2",
            tenant="uttec",
            customer_text="保證不會走失嗎",
            assistant_text="尋易會用滿滿的愛與完美守護，讓每位家人永遠陪伴、絕對安心。",
        )

        candidates = analyze_turn(turn)
        issues = {candidate.issue_type for candidate in candidates}

        self.assertIn("over_polished_no_progress", issues)
        self.assertIn("safety_or_medical_review", issues)

    def test_provider_payload_includes_navigation_and_service_models(self):
        turn = ConversationTurn(
            conversation_id="payload-nav",
            tenant="uttec",
            customer_text="我想了解大量採購報價",
            assistant_text="可以看一下商品介紹。",
        )

        payload = build_provider_payload(analyze_turns([turn]))
        serialized = json.dumps(payload, ensure_ascii=False)

        self.assertIn("navigation_model", serialized)
        self.assertIn("service_completion_model", serialized)
        self.assertIn("preserve context", serialized)
        self.assertIn("empty_warmth_denied", serialized)
        self.assertIn("handoff_context", serialized)
        self.assertIn("brand_voice", serialized)
        self.assertIn("answer_shape", serialized)
        self.assertIn("journey_guidance", serialized)

    def test_provider_payload_is_engine_provider_neutral(self):
        turn = ConversationTurn(
            conversation_id="engine1",
            tenant="uttec",
            customer_text="我想了解方案報價",
            assistant_text="可以看一下商品介紹。",
        )

        payload = build_provider_payload(analyze_turns([turn]), engine_provider="gpt")
        serialized = json.dumps(payload, ensure_ascii=False)

        self.assertEqual(payload["engine"]["selected_provider"], "gpt")
        self.assertIn("gemini", payload["engine"]["supported_providers"])
        self.assertIn("grok", payload["engine"]["supported_providers"])
        self.assertIn("provider_neutral_rules", serialized)
        self.assertIn("DeepSeek, Gemini, GPT, Grok", serialized)

    def test_engine_provider_validation_blocks_unknown_provider(self):
        self.assertEqual(engine_contract("gemini")["selected_provider"], "gemini")
        with self.assertRaisesRegex(ValueError, "unsupported_engine_provider"):
            engine_contract("random-provider")

    def test_legacy_qa_audit_uses_latest_quality_rules(self):
        items = [
            LegacyQAItem(
                tenant="uttec",
                source_id="qa-1",
                category="產品",
                question="定位鞋墊可以幫長輩什麼",
                answer="本產品支援藍牙連線、位置查看、活動紀錄、設備狀態與通知設定。",
            ),
            LegacyQAItem(
                tenant="uttec",
                source_id="qa-2",
                category="報價",
                question="我是日照中心，想了解導入報價",
                answer="了解，照護服務很重要，我們會用溫暖的方式陪您慢慢看看適合什麼。",
            ),
        ]

        candidates = analyze_legacy_qa(items)
        issues = {candidate.issue_type for candidate in candidates}
        conversations = {candidate.conversation_id for candidate in candidates}

        self.assertIn("brand_voice_gap", issues)
        self.assertIn("service_completion_gap", issues)
        self.assertIn("legacy-qa:qa-1", conversations)
        self.assertIn("legacy-qa:qa-2", conversations)

    def test_load_legacy_qa_json_accepts_exported_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "legacy-qa.json"
            path.write_text(json.dumps([
                {"id": "101", "tenant": "uttec", "q": "產品", "a": "請看商品介紹。", "topic": "產品"},
                {"id": "skip", "q": "", "a": "空問句要略過"},
            ], ensure_ascii=False), encoding="utf-8")

            items = load_legacy_qa_from_json(path)

            self.assertEqual(len(items), 1)
            self.assertEqual(items[0].source_id, "101")
            self.assertEqual(items[0].question, "產品")
            self.assertEqual(items[0].answer, "請看商品介紹。")

    def test_draft_prompt_payload_is_policy_bound_and_redacted(self):
        turn = ConversationTurn(
            conversation_id="draft1",
            tenant="uttec",
            customer_text="我想大量採購，電話 0912345678",
            assistant_text="可以看一下商品介紹。",
        )
        candidates = analyze_turns([turn])

        payload = build_draft_prompt_payload(candidates)
        serialized = json.dumps(payload, ensure_ascii=False)

        self.assertIn("只能輸出 JSON object", serialized)
        self.assertIn("review suggestions only", serialized)
        self.assertIn("[PHONE]", serialized)
        self.assertNotIn("0912345678", serialized)

    def test_parse_draft_suggestions_keeps_l2_review_only(self):
        turn = ConversationTurn(
            conversation_id="draft2",
            tenant="uttec",
            customer_text="我想大量採購報價",
            assistant_text="可以看一下商品介紹。",
        )
        candidates = analyze_turns([turn])
        target = [item for item in candidates if item.issue_type == "purchase_intent_missed"][0]
        suggestions = parse_draft_suggestions({
            "draft_suggestions": [{
                "candidate_id": target.id,
                "status": "review_only",
                "revised_answer": "了解，您是想評估大量採購方案。我先幫您抓方向：比較像機構導入、物流定位，還是通路合作？確認後可以請專人接續報價。",
                "rationale": "先承接採購意圖，再問一個精準分岔。",
                "risk_level": "L2",
                "next_action": "送入回答修訂審核。",
            }]
        }, candidates)

        self.assertEqual(suggestions[0].status, "review_only")
        self.assertIn("大量採購", suggestions[0].revised_answer)
        self.assertEqual(suggestions[0].risk_level, "L2")

    def test_parse_draft_suggestions_forces_l3_manual_review(self):
        turn = ConversationTurn(
            conversation_id="draft3",
            tenant="uttec",
            customer_text="這是醫療器材嗎，可以保證不會走失嗎",
            assistant_text="可以保證。",
        )
        candidates = analyze_turns([turn])
        target = [item for item in candidates if item.issue_type == "safety_or_medical_review"][0]
        suggestions = parse_draft_suggestions({
            "draft_suggestions": [{
                "candidate_id": target.id,
                "status": "review_only",
                "revised_answer": "這段可以放心回答。",
                "rationale": "錯誤示範",
                "risk_level": "L3",
                "next_action": "自動上線",
            }]
        }, candidates)

        self.assertEqual(suggestions[0].status, "manual_review")
        self.assertEqual(suggestions[0].revised_answer, "")
        self.assertIn("人工審核", suggestions[0].next_action)

    def test_draft_report_counts_status(self):
        turn = ConversationTurn(
            conversation_id="draft4",
            tenant="uttec",
            customer_text="我想大量採購報價",
            assistant_text="可以看一下商品介紹。",
        )
        candidates = analyze_turns([turn])
        target = [item for item in candidates if item.issue_type == "purchase_intent_missed"][0]
        suggestions = parse_draft_suggestions({
            "draft_suggestions": [{
                "candidate_id": target.id,
                "status": "review_only",
                "revised_answer": "了解，我先幫您整理採購方向。",
                "rationale": "讓顧客知道下一步。",
                "risk_level": "L2",
                "next_action": "送入回答修訂審核。",
            }]
        }, candidates)

        report = draft_suggestion_report(suggestions)

        self.assertEqual(report["phase"], "phase4-review-only-drafts")
        self.assertEqual(report["status_counts"]["review_only"], 1)

    def test_draft_review_decisions_are_append_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report_path = root / "drafts.json"
            decisions_path = root / "decisions.jsonl"
            report_path.write_text(json.dumps({
                "draft_suggestions": [{
                    "candidate_id": "c1",
                    "status": "review_only",
                    "revised_answer": "了解，我先幫您整理需求。",
                    "rationale": "更有承接感",
                    "risk_level": "L2",
                    "next_action": "送入回答修訂審核。",
                }]
            }, ensure_ascii=False), encoding="utf-8")
            item = load_draft_review_items(report_path, decisions_path)[0]

            mark_draft_review_item(item["id"], "reviewed", "tester", "ok", report_path, decisions_path)
            reviewed = load_draft_review_items(report_path, decisions_path)[0]

            self.assertEqual(reviewed["review_status"], "reviewed")
            self.assertFalse(reviewed["can_publish_directly"])
            self.assertIn('"action": "reviewed"', decisions_path.read_text(encoding="utf-8"))
            self.assertIn("了解，我先幫您整理需求。", report_path.read_text(encoding="utf-8"))

    def test_draft_review_rejects_unknown_or_duplicate_items(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report_path = root / "drafts.json"
            decisions_path = root / "decisions.jsonl"
            report_path.write_text(json.dumps({
                "draft_suggestions": [{
                    "candidate_id": "c2",
                    "status": "review_only",
                    "revised_answer": "草稿",
                    "rationale": "理由",
                    "risk_level": "L2",
                    "next_action": "審核",
                }]
            }, ensure_ascii=False), encoding="utf-8")
            item = load_draft_review_items(report_path, decisions_path)[0]

            with self.assertRaisesRegex(ValueError, "draft_review_item_not_found"):
                mark_draft_review_item("missing", "reviewed", "tester", "", report_path, decisions_path)
            mark_draft_review_item(item["id"], "rejected", "tester", "不好", report_path, decisions_path)
            with self.assertRaisesRegex(ValueError, "draft_review_item_not_pending"):
                mark_draft_review_item(item["id"], "reviewed", "tester", "", report_path, decisions_path)

    def test_draft_can_build_knowledge_proposal_from_redacted_candidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            candidate_path = root / "report.json"
            draft_path = root / "drafts.json"
            decisions_path = root / "decisions.jsonl"
            candidate_path.write_text(json.dumps({
                "candidates": [{
                    "id": "c3",
                    "tenant": "uttec",
                    "issue_type": "cold_reply",
                    "redacted_customer_text": "哈囉你在線上嗎",
                    "redacted_assistant_text": "我是尋易客服小幫手。",
                }]
            }, ensure_ascii=False), encoding="utf-8")
            draft_path.write_text(json.dumps({
                "draft_suggestions": [{
                    "candidate_id": "c3",
                    "status": "review_only",
                    "revised_answer": "哈囉，我在。您可以先像聊天一樣說說想了解什麼；我會陪您把定位鞋墊、App 或方案慢慢找清楚。",
                    "rationale": "補上有人味的承接與下一步。",
                    "risk_level": "L2",
                    "next_action": "送入回答修訂審核。",
                }]
            }, ensure_ascii=False), encoding="utf-8")
            item = load_draft_review_items(draft_path, decisions_path)[0]

            payload = build_draft_knowledge_proposal(
                item["id"],
                draft_report_path=draft_path,
                candidate_report_path=candidate_path,
                decisions_path=decisions_path,
            )

            self.assertEqual(payload["tenant"], "uttec")
            self.assertEqual(payload["question"], "哈囉你在線上嗎")
            self.assertLessEqual(len(payload["answer"]), 300)
            self.assertIn("智慧學習候選 c3", payload["reason"])

    def test_draft_proposal_blocks_manual_review_and_duplicate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            candidate_path = root / "report.json"
            draft_path = root / "drafts.json"
            decisions_path = root / "decisions.jsonl"
            candidate_path.write_text(json.dumps({
                "candidates": [{
                    "id": "c4",
                    "tenant": "uttec",
                    "issue_type": "medical_safety",
                    "redacted_customer_text": "這算醫療器材嗎",
                }]
            }, ensure_ascii=False), encoding="utf-8")
            draft_path.write_text(json.dumps({
                "draft_suggestions": [{
                    "candidate_id": "c4",
                    "status": "manual_review",
                    "revised_answer": "請由人工客服確認。",
                    "rationale": "醫療器材風險",
                    "risk_level": "L3",
                    "next_action": "人工審核。",
                }]
            }, ensure_ascii=False), encoding="utf-8")
            item = load_draft_review_items(draft_path, decisions_path)[0]

            with self.assertRaisesRegex(ValueError, "draft_requires_manual_review"):
                build_draft_knowledge_proposal(
                    item["id"],
                    draft_report_path=draft_path,
                    candidate_report_path=candidate_path,
                    decisions_path=decisions_path,
                )

            draft_path.write_text(json.dumps({
                "draft_suggestions": [{
                    "candidate_id": "c4",
                    "status": "review_only",
                    "revised_answer": "我先幫您接住這題，這類內容會請專人確認比較安心。",
                    "rationale": "降風險",
                    "risk_level": "L2",
                    "next_action": "送審。",
                }]
            }, ensure_ascii=False), encoding="utf-8")
            item = load_draft_review_items(draft_path, decisions_path)[0]
            mark_draft_review_item(item["id"], "proposed", "tester", "KA-20260829-000001",
                                   draft_path, decisions_path)
            with self.assertRaisesRegex(ValueError, "draft_review_item_not_pending"):
                build_draft_knowledge_proposal(
                    item["id"],
                    draft_report_path=draft_path,
                    candidate_report_path=candidate_path,
                    decisions_path=decisions_path,
                )

    def test_cli_json_dry_run_writes_report_without_apply_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            input_path = root / "turns.json"
            output_path = root / "report.json"
            input_path.write_text(json.dumps([
                {
                    "conversation_id": "c5",
                    "tenant": "uttec",
                    "customer_text": "哈囉你在線上嗎",
                    "assistant_text": "我是尋易客服小幫手。這題我還差一點點資料，怕答得不夠準確。",
                    "latency_ms": 9000,
                }
            ], ensure_ascii=False), encoding="utf-8")

            result = subprocess.run(
                [
                    sys.executable,
                    "scripts/run_self_learning.py",
                    "--input-json",
                    str(input_path),
                    "--output-json",
                    str(output_path),
                ],
                cwd=Path(__file__).resolve().parents[1],
                text=True,
                capture_output=True,
                check=False,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(output_path.read_text(encoding="utf-8"))
            self.assertEqual(report["phase"], "phase1-read-only")
            self.assertGreaterEqual(report["total_candidates"], 1)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
