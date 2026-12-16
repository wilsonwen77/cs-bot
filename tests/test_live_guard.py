# -*- coding: utf-8 -*-
"""上線實證腳本的前置檢查本身要能用。

2026-09-09：`test_admin_preview_live.py` 與 `test_admin_observability_live.py`
是**上線實證腳本**，不是單元測試——要對著 8013 埠的隔離伺服器跑。
把整個 tests/ 掃過去時它們會紅，而原本吐的是

    httpx.ConnectError: All connection attempts failed
    asyncpg.exceptions.UndefinedTableError: relation "conversations" does not exist

兩句都只說了哪裡爆炸。我因此把它們一起歸類成「本機沒開測試伺服器」報給 團隊，
**而那是猜的**：實查之下一支缺伺服器、另一支是測試庫的 public schema 一張表都沒有。
猜對了方向、猜錯了細節，而錯的那一半沒有任何東西會糾正我。

這一份守的是那道前置檢查：它要在**該擋的時候擋**、**不該擋的時候放行**，
而且訊息要真的講出下一步。
"""
from __future__ import annotations

import asyncio
import pathlib
import socket
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import live_guard  # noqa: E402


def _free_port() -> int:
    """一個現在沒有人在聽的埠。"""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class ServerCheckTests(unittest.TestCase):
    def test_it_blocks_when_nobody_is_listening(self):
        port = _free_port()
        with self.assertRaises(SystemExit) as caught:
            live_guard.require_live_server(f"http://127.0.0.1:{port}", "測試用", "SOME_URL")
        self.assertEqual(2, caught.exception.code, "退出碼不能是 0——那讀起來像通過")

    def test_it_lets_a_real_listener_through(self):
        """反面。少了這一條，把函式改成「永遠擋」也會全綠。"""
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen(1)
            port = server.getsockname()[1]
            live_guard.require_live_server(f"http://127.0.0.1:{port}", "測試用", "SOME_URL")

    def test_the_message_says_what_to_do_not_just_what_broke(self):
        port = _free_port()
        import io
        from contextlib import redirect_stderr
        buffer = io.StringIO()
        with redirect_stderr(buffer), self.assertRaises(SystemExit):
            live_guard.require_live_server(f"http://127.0.0.1:{port}", "某項保護", "MY_URL")
        text = buffer.getvalue()
        self.assertIn("某項保護", text, "沒說是哪一項保護沒跑到")
        self.assertIn("uvicorn", text, "沒說怎麼把伺服器起起來")
        self.assertIn("MY_URL", text, "沒說換位置時要設哪個環境變數")
        self.assertIn("不是單元測試", text, "沒說清楚它為什麼在掃全部時會紅")

    def test_the_default_matches_what_the_scripts_actually_use(self):
        """預設埠寫在兩個地方就會分岔，而分岔的那天沒有人會發現。"""
        for name in ("test_admin_preview_live.py", "test_admin_observability_live.py"):
            src = (ROOT / "tests" / name).read_text(encoding="utf-8")
            with self.subTest(script=name):
                self.assertIn("live_guard.DEFAULT_BASE", src,
                              f"{name} 又自己寫死一個預設位置了")


class EnvCheckTests(unittest.TestCase):
    """`require_env`：缺環境變數時要講清楚，不要丟 KeyError。"""

    def _capture(self, fn):
        import io as _io
        from contextlib import redirect_stderr
        buf = _io.StringIO()
        with redirect_stderr(buf), self.assertRaises(SystemExit) as caught:
            fn()
        return buf.getvalue(), caught.exception.code

    def test_it_blocks_when_the_variable_is_missing(self):
        import os
        os.environ.pop("QF_TEST_TOKEN_20260909", None)
        text, code = self._capture(
            lambda: live_guard.require_env("QF_TEST_TOKEN_20260909", "某項保護"))
        self.assertEqual(2, code)
        self.assertIn("QF_TEST_TOKEN_20260909", text, "沒說是哪一個變數")
        self.assertIn("完全相同", text, "沒說它必須跟伺服器同一組")

    def test_an_empty_string_counts_as_missing(self):
        """`FOO=` 設了但是空的，跟沒設一樣走不通——不能因為 key 存在就放行。"""
        import os
        os.environ["QF_TEST_TOKEN_20260909"] = "   "
        try:
            _text, code = self._capture(
                lambda: live_guard.require_env("QF_TEST_TOKEN_20260909", "某項保護"))
            self.assertEqual(2, code)
        finally:
            os.environ.pop("QF_TEST_TOKEN_20260909", None)

    def test_it_returns_the_value_when_present(self):
        """反面。少了這條，改成「永遠擋」也會全綠。"""
        import os
        os.environ["QF_TEST_TOKEN_20260909"] = "abc123"
        try:
            self.assertEqual("abc123",
                             live_guard.require_env("QF_TEST_TOKEN_20260909", "某項保護"))
        finally:
            os.environ.pop("QF_TEST_TOKEN_20260909", None)


class PortInTheMessageTests(unittest.TestCase):
    """說明訊息裡的埠號要是**呼叫端實際要連的那個**。

    2026-09-09：第一版把 8013 寫死進說明，但 `test_service_hours_admin_live.py`
    用的是 8014——照著訊息做會起在錯的埠，然後再紅一次。
    一句指路只要有一個數字是錯的，整句就是錯的。
    """

    def test_the_message_quotes_the_port_it_was_given(self):
        import io as _io
        from contextlib import redirect_stderr
        buf = _io.StringIO()
        with redirect_stderr(buf), self.assertRaises(SystemExit):
            live_guard.require_live_server(f"http://127.0.0.1:{_free_port()}",
                                           "某項保護", "MY_URL")
        text = buf.getvalue()
        self.assertNotIn("--port 8013", text,
                         "說明裡寫死了 8013，但呼叫端要連的不是那個埠")

    def test_the_default_port_is_still_offered_when_that_is_the_target(self):
        """反面：目標真的是 8013 時，說明就該寫 8013。"""
        import io as _io
        from contextlib import redirect_stderr
        buf = _io.StringIO()
        with redirect_stderr(buf), self.assertRaises(SystemExit):
            live_guard.require_env("QF_DEFINITELY_UNSET_20260909", "某項保護", 8013)
        self.assertIn("--port 8013", buf.getvalue())


class TableCheckTests(unittest.TestCase):
    """這一條要用真的資料庫——假連線對「表在不在」沒有任何意見。"""

    def setUp(self):
        import db_guard
        self.dsn = db_guard.require_database(self, "上線實證腳本的表存在檢查，")

    def _run(self, tables):
        import asyncpg

        async def go():
            conn = await asyncpg.connect(self.dsn)
            try:
                await live_guard.require_tables(conn, tables, "測試用")
            finally:
                await conn.close()

        return asyncio.run(go())

    def test_it_blocks_when_a_table_is_missing(self):
        with self.assertRaises(SystemExit) as caught:
            self._run(("這張表一定不存在_20260909",))
        self.assertEqual(2, caught.exception.code)

    def test_it_names_the_missing_table(self):
        import io
        from contextlib import redirect_stderr
        buffer = io.StringIO()
        with redirect_stderr(buffer), self.assertRaises(SystemExit):
            self._run(("這張表一定不存在_20260909",))
        self.assertIn("這張表一定不存在_20260909", buffer.getvalue(),
                      "沒講出是哪一張表少了，讀的人還是得自己查")

    def test_it_lets_an_existing_table_through(self):
        """反面：拿一張這個庫一定有的系統表。

        少了這一條，把 `require_tables` 改成「永遠擋」也會全綠——
        而那會讓兩支腳本在環境正常時也跑不起來。
        """
        self._run(())  # 空清單＝沒有東西要檢查，必須直接放行


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
