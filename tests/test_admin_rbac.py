from pathlib import Path
import unittest

ROOT = Path(__file__).parents[1]
ADMIN = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")
AUTH = (ROOT / "app" / "admin_auth.py").read_text(encoding="utf-8")
MAIN = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
SQL = (ROOT / "sql" / "006-admin-rbac.sql").read_text(encoding="utf-8")


class AdminRbacTests(unittest.TestCase):
    def test_schema_has_roles_grants_hash_and_audit_without_plaintext(self):
        for marker in ("admin_users", "admin_user_tenants", "admin_audit_logs", "password_hash"):
            self.assertIn(marker, SQL)
        self.assertNotIn("password TEXT", SQL)
        self.assertNotIn("DROP TABLE", SQL.upper())

    def test_agent_tenant_surfaces_are_filtered(self):
        self.assertIn("if actor and _allowed(actor, t.id)", ADMIN)
        self.assertIn("WHERE t.id = ANY($1::int[])", ADMIN)
        self.assertIn("not _allowed(actor, selected.id)", ADMIN)
        self.assertIn('c.tenant_id=ANY($1::int[])', ADMIN)
        # 顧客工作表的租戶過濾。原本是在全檔找 'AND t.id = ANY($1::int[])' 這個字串，
        # 2026-09-02 加搜尋功能時 WHERE 改成條件清單再 join，那個字串就消失了——
        # 但過濾本身還在。錨定到函式內比在全檔找字串更嚴：
        # 現在「別的地方剛好有這句」不會讓這條通過。
        start = ADMIN.index("async def _customer_summary_rows")
        block = ADMIN[start:ADMIN.index("LIMIT {CUSTOMER_ROW_LIMIT}", start)]
        self.assertIn('t.id = ANY($1::int[])', block,
                      "顧客工作表沒有依可存取的品牌過濾")
        self.assertIn("params: list = [allowed_ids]", block,
                      "allowed_ids 必須是第一個參數，後面的條件才對得上編號")

    def test_account_management_is_admin_only_and_emergency_login_remains(self):
        self.assertIn('actor.role != "admin"', ADMIN)
        self.assertIn("emergency-admin", ADMIN)
        self.assertIn("CANNOT_DISABLE_SELF", ADMIN)
        self.assertIn("revoke_user_sessions(request.app.state.pool, user_id)", ADMIN)

    def test_account_page_explains_brand_manager_and_single_person_authority(self):
        for marker in (
            "品牌管理人使用 supervisor 角色",
            "可把單一品牌完整授權給同一人",
            "提案 → 核准發布 → 版本紀錄 → 可撤回",
            "agent 只能服務顧客與提出回答修訂，不可發布",
            "密碼只保存雜湊，不保存明文",
            "Email 只寄入口、帳號與角色",
            "臨時密碼請用電話、當面或密碼管理器另行提供",
            "產生邀請連結",
            "邀請連結只能使用一次",
        ):
            self.assertIn(marker, ADMIN)
        self.assertIn("品牌管理人 supervisor：可審核發布", ADMIN)
        self.assertIn("/admin/accounts/{u['id']}/password", ADMIN)
        self.assertIn("placeholder='新的臨時密碼'", ADMIN)
        self.assertIn("需改密碼", ADMIN)

    def test_password_reset_is_admin_only_and_revokes_sessions(self):
        self.assertIn('@router.post("/accounts/{user_id}/password")', ADMIN)
        reset_route = ADMIN.split('@router.post("/accounts/{user_id}/password")', 1)[1].split('@router.post("/accounts/{user_id}/disable")', 1)[0]
        self.assertIn('actor.role != "admin"', reset_route)
        self.assertIn("admin_auth.reset_password", reset_route)
        self.assertIn("admin_auth.revoke_user_sessions(request.app.state.pool, user_id)", reset_route)
        self.assertIn("def reset_password(pool, user_id: int, password: str)", AUTH)
        self.assertIn("password_hash=$1", AUTH)
        self.assertNotIn("SELECT password_hash", reset_route)

    def test_invite_and_forced_password_change_routes_are_safe(self):
        self.assertIn('@router.post("/accounts/{user_id}/invite"', ADMIN)
        invite_route = ADMIN.split('@router.post("/accounts/{user_id}/invite"', 1)[1].split('@router.post("/accounts/{user_id}/disable")', 1)[0]
        self.assertIn('actor.role != "admin"', invite_route)
        self.assertIn("admin_auth.create_password_invite", invite_route)
        self.assertIn("quote(token)", invite_route)
        self.assertIn("請不要貼到公開群組", invite_route)
        self.assertIn('@router.get("/invite/{token}"', ADMIN)
        self.assertIn('@router.post("/invite/{token}"', ADMIN)
        self.assertIn('@router.get("/change-password"', ADMIN)
        self.assertIn('@router.post("/change-password"', ADMIN)
        self.assertIn('"/admin/change-password" if actor.must_change_password', ADMIN)

    def test_audit_never_reads_request_body(self):
        self.assertIn("admin_audit_trail", MAIN)
        self.assertIn('actor.role != "admin"', MAIN)
        self.assertIn('ROLE_FORBIDDEN', MAIN)
        self.assertIn("request.url.path", MAIN)
        self.assertIn("pbkdf2_hmac", AUTH)

    def test_audit_row_never_carries_the_request_body(self):
        """真的送一次 POST，看寫進稽核表的那一行裝了什麼。

        原本這裡是 `assertNotIn("await request.body()", MAIN)`：它守的是
        「原始碼裡不可以有這串字」，而不是「稽核紀錄裡不可以有顧客資料」。
        中介層的 docstring 本來就寫著「絕不讀取或保存表單內容」——那句話再改一次
        用詞，這條護欄就會永遠紅；而 `request.json()`、`request.form()`、
        `str(request.url)` 這些同樣會把顧客資料送進稽核表的寫法，它一個都攔不到。

        現在改成接住 `admin_audit_logs` 的 INSERT 參數本身。細節見
        `tests/audit_probe.py`，包含這個做法涵蓋不到的地方。
        """
        from fastapi.testclient import TestClient
        import audit_probe

        pool = audit_probe.RecordingPool()
        cookie, token = audit_probe.admin_session_cookie()
        client = TestClient(audit_probe.build_probe_app(pool), cookies={cookie: token})
        response = client.post(f"/admin/probe?q={audit_probe.QUERY_SECRET}",
                               json={"note": audit_probe.BODY_SECRET})

        self.assertEqual(response.status_code, 200)
        # 下游仍然讀得到完整內文：中介層若在 call_next 之前把 body 讀走，
        # 這裡會直接看出來（而那正是稽核要記內文時的第一步）。
        self.assertIn(audit_probe.BODY_SECRET, response.json()["body"])
        audit_probe.assert_audited_without_request_content(
            self, pool, expected_path="/admin/probe",
            forbidden=(audit_probe.BODY_SECRET, audit_probe.QUERY_SECRET))

    def test_knowledge_page_explains_process_bound_single_person_publish(self):
        for marker in (
            "回答內容管理工作台",
            "單人全權模式也必須走流程",
            "同一位品牌管理人可以提案並核准",
            "提案者、審核者、版本與可撤回紀錄",
            "AI 或客服草稿不可靜默上線",
            "admin / supervisor 才能審核發布",
        ):
            self.assertIn(marker, ADMIN)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
