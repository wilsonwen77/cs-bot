"""Contracts for tenant-scoped conversation and usage observability."""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
ADMIN = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")
MAIN = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
SQL = (ROOT / "sql" / "010-conversation-observability.sql").read_text(encoding="utf-8")
from app.observability import (CONVERSATION_DETAIL_SQL, CONVERSATION_LIST_SQL,
                               CONVERSATION_MESSAGES_SQL, USAGE_SQL)


def route(path: str, next_path: str) -> str:
    return ADMIN.split(path, 1)[1].split(next_path, 1)[0]


LIST = route('@router.get("/conversations"', '@router.get("/conversations/{conversation_id}"')
DETAIL = route('@router.get("/conversations/{conversation_id}"', '@router.get("/usage"')
USAGE = route('@router.get("/usage"', '@router.post("/services/create"')
AI_SUGGEST = route('@router.post("/knowledge/ai-suggest"', '@router.get("/knowledge"')


class ConversationUsageContracts(unittest.TestCase):
    def test_list_and_usage_require_auth_and_tenant_scope(self):
        for source in (LIST, USAGE):
            self.assertIn("if not _authed(csbot_admin)", source)
            self.assertIn("tenant_ids", source)
        self.assertIn("ANY($1::int[])", CONVERSATION_LIST_SQL)
        self.assertIn("ANY($1::int[])", USAGE_SQL)

    def test_detail_is_fail_closed_in_one_query_and_hides_system_rows(self):
        self.assertIn("ANY($2::int[])", CONVERSATION_DETAIL_SQL)
        self.assertIn("ANY($2::int[])", CONVERSATION_MESSAGES_SQL)
        self.assertIn("conversation is None", DETAIL)
        self.assertIn("status_code=404", DETAIL)
        self.assertIn("m.role IN ('user','assistant')", CONVERSATION_MESSAGES_SQL)
        self.assertNotIn("handoff_flow:", DETAIL)

    def test_identifiers_and_customer_content_are_safe_for_html(self):
        # 2026-09-03 顧客欄改由 _customer_cell 渲染（頭像＋名稱＋遮罩 id）；
        # 遮罩契約跟著搬：清單必須用 _customer_cell，而 _customer_cell 內部
        # 必須真的呼叫 _mask_identifier——兩段合起來才等於原本那一行。
        self.assertIn("_customer_cell", LIST)
        cell_src = ADMIN[ADMIN.index("def _customer_cell"):]
        cell_src = cell_src[:cell_src.index("\n\n\n")]
        self.assertIn("_mask_identifier", cell_src)
        self.assertIn("html.escape(picture)", cell_src)
        # 2026-12-01 收尾：明細頁重構後改用泛稱（「LINE 顧客」/「網站顧客」）＋
        # _private_page 匿名化頁首，不再用 _customer_cell 顯示顧客卡、也不把
        # external_user_id 塞進 HTML（比顯示遮罩後的 id 更安全）。遮罩契約在清單頁
        # （LIST 的 _customer_cell）仍守著；明細頁的安全核心改成「根本不外露識別碼」。
        self.assertTrue("LINE 顧客" in DETAIL or "網站顧客" in DETAIL,
                        "明細頁頁首應以泛稱標示顧客來源，不直接顯示識別碼")
        self.assertNotIn("{conversation['external_user_id']}", DETAIL)
        self.assertIn("content = message[\"content\"] or \"\"", DETAIL)
        self.assertIn("html.escape(content)", DETAIL)
        self.assertNotIn("external_user_id']}</", LIST)
        self.assertIn("_private_page", LIST)
        self.assertIn("_private_page", DETAIL)
        self.assertNotIn("first_message", LIST)
        self.assertNotIn("last_message", LIST)
        self.assertIn("列表不顯示訊息內容", LIST)

    def test_conversation_detail_can_create_prefilled_answer_revision(self):
        self.assertIn("previous_customer_text", DETAIL)
        self.assertIn("建立回答修訂", DETAIL)
        self.assertIn("/admin/knowledge?", DETAIL)
        self.assertIn("tenant_id={conversation['tenant_id']}", DETAIL)
        self.assertIn("safe_question = adaptive_phrases.redact_customer_text(previous_customer_text)[:200]", DETAIL)
        self.assertIn("safe_answer = adaptive_phrases.redact_customer_text(content)[:300]", DETAIL)
        self.assertIn("question={quote(safe_question, safe='')}", DETAIL)
        self.assertIn("answer={quote(safe_answer, safe='')}", DETAIL)
        self.assertIn("從對話 {conversation_id} 的智能客服回覆建立", DETAIL)
        self.assertIn("route != \"human-agent\"", DETAIL)
        self.assertNotIn("external_user_id", DETAIL.split("quick_href", 1)[1].split("quick_fix", 1)[0])

    def test_knowledge_page_accepts_safe_prefill_query_params(self):
        self.assertIn('request.query_params.get("tenant_id"', ADMIN)
        self.assertIn('request.query_params.get("question"', ADMIN)
        self.assertIn('request.query_params.get("answer"', ADMIN)
        self.assertIn('request.query_params.get("reason"', ADMIN)
        self.assertIn('value="{html.escape(prefill_question)}"', ADMIN)
        self.assertIn('{html.escape(prefill_answer)}</textarea>', ADMIN)
        self.assertIn('value="{html.escape(prefill_reason)}"', ADMIN)
        self.assertIn("上一句顧客問題與智能客服原回答", ADMIN)

    def test_knowledge_page_has_ai_suggestion_button_without_auto_publish(self):
        self.assertIn("AI 幫我產生建議答案", ADMIN)
        self.assertIn("csbotSuggestAnswer(this)", ADMIN)
        self.assertIn("/admin/knowledge/ai-suggest", ADMIN)
        self.assertIn("套用這一句", ADMIN)
        self.assertIn("送出待審提案", ADMIN)

    def test_ai_suggestion_endpoint_is_review_only_and_tenant_scoped(self):
        self.assertIn("if not _authed(csbot_admin)", AI_SUGGEST)
        self.assertIn("actor is None or not _allowed(actor, tenant_id)", AI_SUGGEST)
        self.assertIn("adaptive_phrases.redact_customer_text(question)", AI_SUGGEST)
        self.assertIn("adaptive_phrases.redact_customer_text(answer)", AI_SUGGEST)
        self.assertIn("UsageContext(", AI_SUGGEST)
        self.assertIn('subject_kind="admin_preview"', AI_SUGGEST)
        self.assertIn('operation="llm_rewrite"', AI_SUGGEST)
        self.assertIn("review_only_no_auto_publish", AI_SUGGEST)
        self.assertIn("JSONResponse", AI_SUGGEST)
        self.assertNotIn("knowledge_changes.propose", AI_SUGGEST)
        self.assertNotIn("knowledge_changes.approve", AI_SUGGEST)
        self.assertNotIn("line_push", AI_SUGGEST)

    def test_ai_suggestion_prompt_matches_ut_quality_rules(self):
        self.assertIn("AI_ANSWER_SUGGESTION_SYSTEM", ADMIN)
        for marker in (
            "台灣繁體中文",
            "不可出現簡體中文",
            "像真人客服",
            "對顧客多使用「您」",
            "每則最多 300 字",
            "每則最多一個 emoji",
            "不可新增未提供的價格、療效、保證",
            "醫療器材、診斷、療效、法規",
            "不自動發布",
        ):
            self.assertIn(marker, ADMIN)

    def test_ai_suggestion_parser_filters_unsafe_candidates(self):
        from app.admin import _extract_ai_answer_suggestions

        result = _extract_ai_answer_suggestions({
            "suggestions": [
                {"answer": "可以的，我先用比較貼近真人客服的方式幫您整理。您可以先說想了解產品、App 或方案，我會順著您的需求協助。", "reason": "親切承接"},
                {"answer": "请留下联系方式，我会处理。", "reason": "簡體"},
                {"answer": "qa://uttec-qa.xlsx", "reason": "內部來源"},
                {"answer": "可以的，我先用比較貼近真人客服的方式幫您整理。您可以先說想了解產品、App 或方案，我會順著您的需求協助。", "reason": "重複"},
                {"answer": "太長" * 200, "reason": "超長"},
            ]
        }, "請問貴公司的服務")
        self.assertEqual(len(result), 1)
        self.assertIn("真人客服", result[0]["answer"])
        self.assertLessEqual(len(result[0]["answer"]), 300)

    def test_sensitive_get_is_audited_without_reading_body(self):
        # 敏感 GET 的稽核判定 2026-09-26 由 main.py 內嵌重構到 admin_audit.is_sensitive_read
        # （順帶納入 /admin/media/{id}/content 看圖）；改驗行為而非舊變數名。
        self.assertIn("is_sensitive_read", MAIN)
        from app import admin_audit
        self.assertTrue(admin_audit.is_sensitive_read("GET", "/admin/conversations/7"))
        self.assertTrue(admin_audit.is_sensitive_read("GET", "/admin/media/42/content"))

    def test_sensitive_get_is_audited_without_recording_request_content(self):
        """真的打一次對話明細，看稽核那一行有沒有把查詢字串一起收進去。

        原本是 `assertNotIn("await request.body()", MAIN)`，只認得那七個字。
        這裡的風險其實更像另一種形狀：對話頁的查詢字串就是顧客資料本身
        （`?q=0912345678`），而把 `request.url.path` 手滑寫成 `request.url`
        就會整串進稽核表——那個改動一個字元都不會碰到「request.body」。

        所以斷言改成看寫進去的參數：路徑要記到，查詢字串不准跟著進去。
        """
        from fastapi.testclient import TestClient
        import audit_probe

        pool = audit_probe.RecordingPool()
        cookie, token = audit_probe.admin_session_cookie()
        client = TestClient(audit_probe.build_probe_app(pool), cookies={cookie: token})
        response = client.get(f"/admin/conversations/12?q={audit_probe.QUERY_SECRET}")

        self.assertEqual(response.status_code, 200)
        audit_probe.assert_audited_without_request_content(
            self, pool, expected_path="/admin/conversations/12",
            forbidden=(audit_probe.QUERY_SECRET,))

    def test_usage_does_not_claim_unrecorded_token_cost(self):
        self.assertIn("無法精確顯示金額", USAGE)
        self.assertIn("不會用字數猜成本", USAGE)
        self.assertNotIn("estimated_cost", USAGE)
        self.assertIn("unclassified_answers", USAGE)
        self.assertIn("latency_samples", USAGE)
        self.assertIn("不等於模型 API 呼叫次數", USAGE)

    def test_conversation_history_has_keyset_pagination_and_retention_warning(self):
        self.assertIn("before_id", LIST)
        self.assertIn("c.id<$2", CONVERSATION_LIST_SQL)
        self.assertIn("LIMIT 51", CONVERSATION_LIST_SQL)
        self.assertIn("FROM recent r ORDER BY r.id DESC", CONVERSATION_LIST_SQL)
        self.assertIn("查看更早 50 筆", LIST)
        self.assertIn("尚未建立自動保存期限", LIST)

    def test_migration_is_additive_only(self):
        upper = SQL.upper()
        self.assertIn("CREATE INDEX CONCURRENTLY IF NOT EXISTS", upper)
        self.assertIn("CONCURRENTLY", upper)
        for forbidden in ("DROP ", "DELETE ", "UPDATE ", "TRUNCATE ", "BEGIN", "COMMIT"):
            self.assertNotIn(forbidden, upper)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
