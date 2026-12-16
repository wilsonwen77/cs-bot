import ast
import json
import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).parents[1]
# 2026-09-08：這個檔底下有 `__main__` 區塊，寫著「直接執行不經過 conftest.py，
# 這道拒絕得自己補」——**但直接執行會在下一行 import 就 ModuleNotFoundError**，
# 根本走不到那道拒絕。宣告自己可直接執行、實際上跑不起來，
# 而 test_venv_guard 是靜態看 `__main__` 區塊的，所以它一直說這個檔有護欄。
# 補上根目錄，讓那句宣告變成真的。
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import adaptive_phrases  # noqa: E402  （要在 sys.path 補好之後才 import）


ADMIN_SOURCE = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")


class AdaptiveLearningAdminSourceTests(unittest.TestCase):
    def test_admin_nav_exposes_adaptive_learning_page(self):
        # 2026-09-08：側欄改由 `_nav_html()` 產生，連結不再是 admin.py 的字面字串。
        from sidebar_render import sidebar_html
        self.assertIn('href="/admin/adaptive-learning">自動學習</a>', sidebar_html())

    def test_adaptive_learning_page_requires_login(self):
        start = ADMIN_SOURCE.index('async def adaptive_learning_page')
        end = ADMIN_SOURCE.index('@router.post("/adaptive-learning/{item_id}/approve")')
        route = ADMIN_SOURCE[start:end]
        self.assertIn("if not _authed(csbot_admin)", route)
        self.assertIn("return _login_page()", route)

    def test_adaptive_review_is_limited_to_a_global_admin(self):
        """審核台限定全域 admin（2026-09-07 團隊 裁定，見 _adaptive_review_actor）。

        這條原本寫成 `assertIn('actor.role not in {"admin", "supervisor"}',
        ADMIN_SOURCE)`——**在整個四千行的檔案裡找一句字串**。改成 admin-only 之後
        它仍然是綠的，因為 app/admin.py 裡還有別的地方（智慧學習的審核關卡）
        長著一模一樣的那句話。也就是說它從來沒有真的盯著這一段。

        所以改成用語法樹只看 `_adaptive_review_actor` 這一支函式的比對常數。
        真正的行為（誰進得去、誰被 403、admin 按下去有沒有生效）在
        tests/test_adaptive_learning_admin_only.py 打真的 HTTP 請求驗。
        """
        tree = ast.parse(ADMIN_SOURCE)
        func = next((node for node in ast.walk(tree)
                     if isinstance(node, ast.FunctionDef)
                     and node.name == "_adaptive_review_actor"), None)
        self.assertIsNotNone(func, "_adaptive_review_actor 不見了")
        # 只看 if 判斷式裡的字串常數，不看 docstring——docstring 本來就會提到
        # supervisor（它在解釋為什麼不放行），拿整段原始碼比對會被自己的說明騙。
        roles = {node.value
                 for stmt in func.body if isinstance(stmt, ast.If)
                 for node in ast.walk(stmt.test)
                 if isinstance(node, ast.Constant) and isinstance(node.value, str)}
        self.assertEqual(roles, {"admin"}, (
            f"自動學習審核台的角色比對是 {sorted(roles)}——這一頁列的是所有品牌的"
            "候選、含去識別化過的顧客原句，只有全域 admin 該進得來"))

    def test_freeform_answer_guides_to_knowledge_not_auto_publish(self):
        self.assertIn("新的自由回答不會自動發布", ADMIN_SOURCE)
        self.assertIn("href='/admin/knowledge'", ADMIN_SOURCE)
        self.assertNotIn("knowledge_changes.approve", ADMIN_SOURCE[
            ADMIN_SOURCE.index('async def adaptive_learning_page'):
            ADMIN_SOURCE.index('@router.get("/knowledge"')
        ])


class AdaptiveLearningReviewFlowTests(unittest.TestCase):
    def test_approve_only_allowlisted_alias_and_records_decision(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            pending = root / "pending.jsonl"
            decisions = root / "decisions.jsonl"
            active = root / "learned.json"
            alias_candidate = {
                "phrase": "鞋墊泡水怎處理",
                "target_type": "menu",
                "target_kind": "water_resistance",
                "reason": "安全映射到既有清潔保養回答",
            }
            pending.write_text(json.dumps(alias_candidate, ensure_ascii=False) + "\n", encoding="utf-8")
            item_id = adaptive_phrases.review_item_id(alias_candidate)

            result = adaptive_phrases.approve_review_item(
                item_id, "tester", "ok", pending_path=pending,
                decisions_path=decisions, active_path=active,
            )

            self.assertEqual(result["accepted"], 1)
            active_data = json.loads(active.read_text(encoding="utf-8"))
            self.assertEqual(active_data["aliases"][0]["target_kind"], "water_resistance")
            self.assertIn('"action": "approved"', decisions.read_text(encoding="utf-8"))

    def test_freeform_pending_answer_cannot_be_approved_into_aliases(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            pending = root / "pending.jsonl"
            decisions = root / "decisions.jsonl"
            active = root / "learned.json"
            answer_candidate = {
                "phrase": "可以幫我整合新的醫療報表嗎",
                "suggested_answer": "這題需要人工審核後再決定是否新增正式回答。",
                "reason": "新答案不可自動上線",
            }
            pending.write_text(json.dumps(answer_candidate, ensure_ascii=False) + "\n", encoding="utf-8")
            item_id = adaptive_phrases.review_item_id(answer_candidate)

            with self.assertRaisesRegex(ValueError, "review_item_not_alias"):
                adaptive_phrases.approve_review_item(
                    item_id, "tester", pending_path=pending,
                    decisions_path=decisions, active_path=active,
                )

            self.assertFalse(active.exists())
            self.assertFalse(decisions.exists())

    def test_reject_and_review_are_append_only_and_do_not_delete_suggestion(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            pending = root / "pending.jsonl"
            decisions = root / "decisions.jsonl"
            item = {
                "phrase": "新功能問題",
                "suggested_answer": "需要人工審核的新答案",
            }
            pending.write_text(json.dumps(item, ensure_ascii=False) + "\n", encoding="utf-8")
            item_id = adaptive_phrases.review_item_id(item)

            adaptive_phrases.mark_review_item(
                item_id, "rejected", "tester", "資料不足",
                pending_path=pending, decisions_path=decisions,
            )

            self.assertIn("新功能問題", pending.read_text(encoding="utf-8"))
            self.assertIn('"action": "rejected"', decisions.read_text(encoding="utf-8"))
            reviewed = adaptive_phrases.load_review_items(pending, decisions)[0]
            self.assertEqual(reviewed["status"], "rejected")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
