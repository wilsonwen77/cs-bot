"""Contracts for the cost-bounded admin preview."""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.admin_preview import PreviewInputError, question_hash, validate_question

ADMIN = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")
PREVIEW = (ROOT / "app" / "admin_preview.py").read_text(encoding="utf-8")
SQL = (ROOT / "sql" / "011-admin-preview.sql").read_text(encoding="utf-8")
ROUTE = ADMIN.split('@router.post("/preview"', 1)[1].split('@router.post("/services/create"', 1)[0]


class PreviewContracts(unittest.TestCase):
    def test_valid_question_and_hash_do_not_preserve_plaintext(self):
        question = validate_question("鞋墊要怎麼安裝？")
        self.assertEqual(question, "鞋墊要怎麼安裝？")
        self.assertEqual(len(question_hash(question)), 64)
        self.assertNotIn(question, question_hash(question))

    def test_sensitive_or_invalid_question_is_rejected(self):
        samples = ("", "a" * 501, "請寄到 a@example.com", "電話 0912345678",
                   "卡號 4111 1111 1111 1111", "我的密碼 abc123", "身分 A123456789",
                   "Bearer abcdefghijklmnop", "LINE Uf29be4ffcdf21abefaeeda9eb514d844")
        for sample in samples:
            with self.assertRaises(PreviewInputError, msg=sample):
                validate_question(sample)

    def test_route_checks_auth_tenant_origin_and_validation_before_quota(self):
        self.assertIn("if not _authed(csbot_admin)", ROUTE)
        self.assertIn("not _allowed(actor, tenant_id)", ROUTE)
        self.assertIn("status_code=404", ROUTE)
        self.assertLess(ROUTE.index("validate_question"), ROUTE.index("admin_preview.reserve"))
        self.assertLess(ROUTE.index("admin_preview.reserve"), ROUTE.index("core.handle"))
        self.assertIn("ADMIN_ORIGIN_FORBIDDEN", ROUTE)
        # 2026-09-13：Origin 檢查改共用 admin.same_origin（可信來源含 PUBLIC_BASE_URL），不再內嵌 `if not origin`
        self.assertIn("if not same_origin(request)", ROUTE)

    def test_preview_core_has_no_business_store_or_channel_calls(self):
        self.assertIn("ChatCore(request.app.state.retriever, pool=None,", ROUTE)
        self.assertIn("usage_pool=request.app.state.pool", ROUTE)
        self.assertIn("use_embedding_memo=False", ROUTE)
        self.assertIn('subject_kind="admin_preview"', ROUTE)
        self.assertIn("history=[]", ROUTE)
        for forbidden in ("save_message", "create_handoff", "line_push", "notify", "cache.store"):
            self.assertNotIn(forbidden, ROUTE)

    def test_internal_sources_and_question_are_not_persisted_or_rendered(self):
        self.assertIn("_safe_public_source", ADMIN)
        self.assertNotIn("question TEXT", SQL)
        self.assertIn("question_hash", SQL)
        self.assertNotIn("qa://", ROUTE)
        self.assertIn("_private_page", ADMIN)

    def test_quota_is_locked_and_fail_closed(self):
        self.assertIn("pg_advisory_xact_lock", PREVIEW)
        self.assertIn("ACTOR_HOURLY_LIMIT = 20", PREVIEW)
        self.assertIn("TENANT_DAILY_LIMIT = 100", PREVIEW)
        self.assertIn("TENANT_IN_FLIGHT_LIMIT = 3", PREVIEW)
        self.assertIn('"tenant_busy": "120"', ROUTE)
        self.assertIn("except Exception", ROUTE)
        self.assertIn("為避免費用失控", ROUTE)

    def test_preview_adapts_menu_and_handoff_without_creating_ticket(self):
        # 2026-09-11：試問必須帶品牌——不帶的話，預覽 60b-news 會看到 UT 的選單答案，
        # 跟顧客實際拿到的不一樣（tests/test_menu_brand_scope.py）。
        self.assertIn("detect_menu_for(tenant, clean_question)", ROUTE)
        self.assertIn("menu_response(menu_kind, tenant=tenant)", ROUTE)
        self.assertIn("proposal = offer", ROUTE)
        self.assertIn("result_options = proposal.options", ROUTE)
        self.assertNotIn("create_handoff", ROUTE)

    def test_schema_is_additive_and_does_not_store_answer_text(self):
        upper = SQL.upper()
        self.assertIn("CREATE TABLE IF NOT EXISTS", upper)
        self.assertNotIn("DROP ", upper)
        self.assertNotIn("ANSWER TEXT", upper)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
