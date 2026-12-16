"""Regression checks for the read-only, tenant-scoped cache monitor."""
import ast
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")
ROUTE = SOURCE.split('@router.get("/cache"', 1)[1].split('@router.', 1)[0]

# Execute only the pure presentation helper, without importing runtime dependencies.
tree = ast.parse(SOURCE)
health_node = next(node for node in tree.body
                   if isinstance(node, ast.FunctionDef) and node.name == "_cache_health")
namespace: dict[str, object] = {}
exec(compile(ast.Module(body=[health_node], type_ignores=[]), "admin.py", "exec"), namespace)
_cache_health = namespace["_cache_health"]


class CacheObservabilityTests(unittest.TestCase):
    def test_cache_health_labels_cover_empty_stale_partial_and_healthy(self):
        self.assertEqual(_cache_health(0, 0)[0], "尚未建立")
        self.assertEqual(_cache_health(3, 0)[0], "全部過期")
        self.assertEqual(_cache_health(3, 2)[0], "部分可用")
        self.assertEqual(_cache_health(3, 3)[0], "運作正常")

    def test_cache_route_is_authenticated_and_actor_scoped(self):
        self.assertIn("if not _authed(csbot_admin)", ROUTE)
        self.assertIn('actor.role == "admin"', ROUTE)
        self.assertIn("t.id = ANY($1::int[])", ROUTE)
        self.assertIn("tenant_ids", ROUTE)

    def test_cache_metrics_bind_rows_to_current_tenant_version(self):
        self.assertIn("LEFT JOIN kb_versions v ON v.tenant_id = t.id", ROUTE)
        self.assertIn("LEFT JOIN answer_cache a ON a.tenant_id = t.id", ROUTE)
        self.assertIn("a.kb_version = COALESCE(v.version, 0)", ROUTE)
        self.assertIn("a.kb_version <> COALESCE(v.version, 0)", ROUTE)

    def test_cache_route_remains_read_only(self):
        upper = ROUTE.upper()
        for forbidden in ("INSERT ", "UPDATE ", "DELETE ", "TRUNCATE ", "@ROUTER.POST"):
            self.assertNotIn(forbidden, upper)
        self.assertIn("此頁只顯示狀態，不會新增、清除或預熱快取", ROUTE)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
