from pathlib import Path
import ast
import unittest


ROOT = Path(__file__).resolve().parents[1]


def re_compile_kb_write():
    import re
    return re.compile(
        r"\b(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+kb_(?:documents|chunks)\b",
        re.IGNORECASE,
    )


class BackgroundProviderInventory(unittest.TestCase):
    def read(self, relative: str) -> str:
        return (ROOT / relative).read_text(encoding="utf-8")

    def direct_embed_calls(self, relative: str, source: str | None = None) -> set[str]:
        source = self.read(relative) if source is None else source
        tree = ast.parse(source, filename=relative)
        retrieval_aliases = {"retrieval"}
        embed_aliases = {"embed"}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module in {
                "app.retrieval", ".retrieval", "retrieval"
            }:
                for alias in node.names:
                    if alias.name == "embed":
                        embed_aliases.add(alias.asname or alias.name)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in {"app.retrieval", "retrieval"}:
                        retrieval_aliases.add(alias.asname or alias.name.split(".")[-1])
            elif isinstance(node, ast.ImportFrom) and node.module == "app":
                for alias in node.names:
                    if alias.name == "retrieval":
                        retrieval_aliases.add(alias.asname or alias.name)

        found: set[str] = set()
        for node in ast.walk(tree):
            if not isinstance(node, ast.Await) or not isinstance(node.value, ast.Call):
                continue
            call = node.value
            if isinstance(call.func, ast.Name) and call.func.id in embed_aliases:
                found.add(f"{relative}:{call.func.id}:{node.lineno}")
            elif (isinstance(call.func, ast.Attribute)
                    and call.func.attr == "embed"
                    and isinstance(call.func.value, ast.Name)
                    and call.func.value.id in retrieval_aliases):
                found.add(f"{relative}:{call.func.value.id}.embed:{node.lineno}")
        return found

    def test_worker_success_path_uses_atomic_complete_not_legacy_save(self):
        source = self.read("app/background_worker.py")
        tree = ast.parse(source)
        imported = {
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
            for alias in node.names
        }
        called = {
            node.func.id
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        }
        self.assertIn("complete_artifact_for_job", imported)
        self.assertIn("complete_artifact_for_job", called)
        self.assertIn("WORKER_REBUILD_REQUIRES_RESET_API", source)
        self.assertNotIn("save_artifact", imported | called)
        self.assertNotIn("succeed", imported | called)

    def test_remaining_direct_embedding_import_paths_are_explicit_residuals(self):
        """Freeze known direct import bypasses before replacing them.

        This is intentionally not a pass for those paths.  It is a tripwire:
        if a new direct import embedding call appears outside this list, the
        next construction round must route it through durable jobs or explicitly
        justify it in the task evidence.
        """
        allowed_files = {
            "app/cache.py",
            "app/retrieval.py",
        }
        expected_files = {
            "app/importer.py",
            # 2026-09-04：後台知識匯入頁的資料層。它在這張清單上不是豁免，
            # 是登記：使用者按下「確認匯入」之後會等這個請求回來，所以
            # embedding 是同步算的，沒有走 durable job。目前用兩個上限
            # （512KB／400 段）把等待時間壓在可接受範圍，那是煞車不是解法。
            # 真正的解法與其他幾條一樣：改成排入工作、頁面顯示進度。
            "app/knowledge_import.py",
            "app/knowledge_changes.py",
            "scripts/ingest.py",
            "scripts/ingest_60b.py",
            "scripts/ingest_qa.py",
            "scripts/ingest_wordpress.py",
        }
        candidates = [
            path.relative_to(ROOT).as_posix()
            for base in ("app", "scripts")
            for path in (ROOT / base).rglob("*.py")
        ]
        found_files = {
            relative for relative in candidates
            if relative not in allowed_files and self.direct_embed_calls(relative)
        }
        self.assertEqual(expected_files, found_files)

    def test_remaining_direct_production_kb_writes_are_explicit_residuals(self):
        """Freeze direct live KB mutations until each path moves behind publish jobs."""
        allowed_atomic_writers = {"app/kb_publish.py"}
        expected_files = {
            "app/admin.py",
            "app/importer.py",
            # 同上：後台匯入直接寫 kb_documents / kb_chunks。整份包在一個交易裡，
            # 所以不會留下半份知識，但它確實是一條繞過發布工作的寫入路徑。
            "app/knowledge_import.py",
            "app/knowledge_changes.py",
            "scripts/ingest.py",
            "scripts/ingest_60b.py",
            "scripts/ingest_qa.py",
            "scripts/ingest_wordpress.py",
        }
        candidates = [
            path.relative_to(ROOT).as_posix()
            for base in ("app", "scripts")
            for path in (ROOT / base).rglob("*.py")
        ]
        pattern = re_compile_kb_write()
        found_files = {
            relative for relative in candidates
            if relative not in allowed_atomic_writers and pattern.search(self.read(relative))
        }
        self.assertEqual(expected_files, found_files)

    def test_direct_embedding_inventory_detects_new_alias_or_qualified_bypass(self):
        cases = {
            "app/new_importer.py": """
from app.retrieval import embed as make_vector
async def run(text):
    return await make_vector(text)
""",
            "scripts/ingest_extra.py": """
from app import retrieval as r
async def run(text):
    return await r.embed(text)
""",
            "app/other_importer.py": """
import app.retrieval as retrieval
async def run(text):
    return await retrieval.embed(text)
""",
        }
        for relative, source in cases.items():
            with self.subTest(relative=relative):
                self.assertTrue(self.direct_embed_calls(relative, source))

    def test_kb_write_inventory_detects_new_live_table_bypass(self):
        pattern = re_compile_kb_write()
        cases = {
            "app/new_admin.py": 'SQL = "DELETE FROM kb_documents WHERE tenant_id=$1"',
            "scripts/ingest_extra.py": 'SQL = """INSERT INTO kb_chunks (tenant_id) VALUES (1)"""',
            "app/other.py": 'SQL = """UPDATE kb_chunks SET content=$1"""',
        }
        for relative, source in cases.items():
            with self.subTest(relative=relative):
                self.assertRegex(source, pattern)

    def test_background_worker_has_no_hand_run_cli_entrypoint(self):
        """worker 只能由 app/main.py 的 lifespan 起，不准有可以手動跑的命令列入口。

        2026-09-07 之前這一條還多驗一件事：`background_worker.py` 裡不准有 `while`。
        那是封存期間的鎖（見 docs/ARCHIVED-BACKGROUND-IMPORT-20260901.md），
        現在迴圈已經刻意接上 lifespan，那半條鎖跟著退休——留著它只會逼下一個人
        用更難看的寫法繞過去。接上的證據改由
        tests/test_background_loops_wiring.py 與 tests/test_background_worker_loop_db.py 顧。

        命令列入口這半條**不退休**，而且理由跟以前不同了：worker 現在會真的花錢
        算向量、真的改資料。一支手動跑的 CLI 預設會讀 .env 的 DATABASE_URL，
        也就是**正式庫**——「我只是想在本機試一下」跟「在正式庫上跑了一輪 worker」
        之間就只差一個沒注意到的環境變數。要單獨跑就走測試庫的測試。
        """
        source = self.read("app/background_worker.py")
        tree = ast.parse(source)
        self.assertFalse(any(isinstance(node, ast.If) and ast.unparse(node.test) == "__name__ == '__main__'"
                             for node in ast.walk(tree)))
        imported = {
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, (ast.Import, ast.ImportFrom))
            for alias in node.names
        }
        self.assertFalse({"argparse", "click", "typer"} & imported)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
