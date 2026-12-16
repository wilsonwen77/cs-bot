"""知識庫 CSV 匯出：品牌牆、BOM、欄位、兩種空狀態。

對應 .taskcard/CARD.md。匯出是純讀，骨架照抄 reports.csv。
"""
from __future__ import annotations

import asyncio
import pathlib
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import admin_knowledge_import as aki  # noqa: E402

PAGE_SOURCE = (ROOT / "app" / "admin_knowledge_import.py").read_text(encoding="utf-8")

OWN_CONTENT = "自家品牌才看得到的保固說明"
OTHER_CONTENT = "隔壁品牌的運費祕密不該外洩"
OTHER_SLUG = "other-brand-leak"


class FakeConn:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    async def fetch(self, sql, *args):
        self.calls.append((sql, args))
        tenant_ids = args[0] if args else None
        if tenant_ids is None:
            return list(self.rows)
        allowed = set(tenant_ids)
        return [r for r in self.rows if r["tenant_id"] in allowed]

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False


class FakePool:
    def __init__(self, conn):
        self._conn = conn

    def acquire(self):
        return self._conn


def _row(*, tenant_id, slug, title, chunk_index, content, document_id, chunk_id):
    return {
        "tenant_id": tenant_id,
        "document_title": title,
        "chunk_index": chunk_index,
        "content": content,
        "tenant_slug": slug,
        "document_id": document_id,
        "chunk_id": chunk_id,
    }


def _sample_rows():
    return [
        _row(tenant_id=1, slug="uttec", title="保固", chunk_index=0,
             content=OWN_CONTENT, document_id=10, chunk_id=100),
        _row(tenant_id=2, slug=OTHER_SLUG, title="運費", chunk_index=0,
             content=OTHER_CONTENT, document_id=20, chunk_id=200),
    ]


def _request(conn):
    return SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(pool=FakePool(conn))))


def _export(actor, rows=None):
    conn = FakeConn(_sample_rows() if rows is None else rows)
    with patch.object(aki, "_authed", return_value=True), \
         patch.object(aki, "actor_from_token", return_value=actor):
        response = asyncio.run(
            aki.export_knowledge_csv(_request(conn), csbot_admin="x"))
    return response, conn


class KnowledgeExportTests(unittest.TestCase):
    def test_page_has_a_visible_download_link(self):
        self.assertIn('href="/admin/knowledge-import/export.csv"', PAGE_SOURCE)

    def test_sql_never_selects_embedding(self):
        self.assertNotIn("embedding", aki.EXPORT_SQL.lower())
        self.assertNotIn("embedding", aki.EXPORT_HEADER)

    def test_admin_exports_every_brand(self):
        response, conn = _export(SimpleNamespace(role="admin", tenant_ids={1}))
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(conn.calls[0][1][0])
        body = response.body.decode("utf-8")
        self.assertIn(OWN_CONTENT, body)
        self.assertIn(OTHER_CONTENT, body)
        self.assertIn("uttec", body)
        self.assertIn(OTHER_SLUG, body)

    def test_supervisor_only_exports_own_brand(self):
        response, conn = _export(
            SimpleNamespace(role="supervisor", tenant_ids={1}))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(conn.calls[0][1][0], [1])
        body = response.body.decode("utf-8")
        self.assertIn(OWN_CONTENT, body)
        self.assertIn("uttec", body)
        self.assertNotIn(OTHER_CONTENT, body)
        self.assertNotIn(OTHER_SLUG, body)

    def test_csv_starts_with_bom_for_taiwan_excel(self):
        response, _ = _export(SimpleNamespace(role="admin", tenant_ids=set()))
        self.assertTrue(response.body.decode("utf-8").startswith("\ufeff"))

    def test_header_is_one_row_per_chunk_without_embedding(self):
        response, _ = _export(SimpleNamespace(role="admin", tenant_ids=set()))
        text = response.body.decode("utf-8").lstrip("\ufeff")
        header = text.splitlines()[0]
        self.assertEqual(header, ",".join(aki.EXPORT_HEADER))
        self.assertNotIn("embedding", header)

    def test_zero_auth_gets_empty_state_not_a_broken_file(self):
        response, conn = _export(
            SimpleNamespace(role="supervisor", tenant_ids=frozenset()))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(conn.calls, [], "零授權不該去碰資料庫")
        body = response.body.decode("utf-8")
        # 2026-09-09：文案改走 `app.admin.no_brand_empty_state`，那支用單引號屬性
        # （admin.py 的主流寫法）。這一條要守的是「有沒有給空狀態元件」，
        # 不是引號用哪一種——所以兩種都認。
        self.assertTrue('class="empty"' in body or "class='empty'" in body,
                        "零授權時沒有給空狀態元件")
        self.assertIn("請管理員", body)
        ctype = response.headers.get("content-type", "")
        self.assertNotIn("text/csv", ctype)
        self.assertFalse(body.startswith("\ufeff"), "空狀態不該是帶 BOM 的假 CSV")

    def test_authorized_but_empty_knowledge_is_a_different_empty_state(self):
        response, _ = _export(
            SimpleNamespace(role="supervisor", tenant_ids={1}), rows=[])
        body = response.body.decode("utf-8")
        self.assertIn("還沒有知識", body)
        self.assertIn("先匯入一份", body)
        self.assertNotIn("請管理員", body)
        self.assertIn("href=", body)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補

    venv_guard.refuse_foreign_interpreter()
    unittest.main()
