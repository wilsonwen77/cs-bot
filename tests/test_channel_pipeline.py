"""共用通路管線 run_inbound 的 orchestration 測試（假 store/core、免 DB）。

驗最小正確路徑：存 user→跑 AI→存 assistant→（handoff 才）建單；含負向對照：
- 沒 handoff 不建單（移除 if result.handoff 會紅）。
- history 去尾（移除 [:-1] 會把剛存的那句也餵給 AI）。
- core.handle 一定帶 conversation_id（契約要求，否則線上用量記錄 raise）。
"""
from __future__ import annotations

import pathlib
import sys
import unittest
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.channel_pipeline import HANDOFF_NOTICE_ZH, run_inbound  # noqa: E402
from app.chat_core import Reply  # noqa: E402


class FakeStore:
    def __init__(self, history=None):
        self.messages = []          # (conv_id, role, content, meta)
        self.handoffs = []          # (conv_id, reason, lang)
        self._history = history if history is not None else [{"role": "user", "content": "剛存的這句"}]

    async def get_or_create_conversation(self, tenant_id, channel, external_user_id, channel_account_id=0):
        return {"id": 42, "tenant_id": tenant_id, "channel": channel,
                "external_user_id": external_user_id, "preferred_lang": "zh-TW", "status": "open"}

    async def save_message(self, conversation_id, role, content, **meta):
        self.messages.append((conversation_id, role, content, meta))

    async def get_context_history(self, conversation_id, limit=12):
        return list(self._history)

    async def create_handoff(self, conversation_id, reason, lang, tenant=None, send_notification=True):
        self.handoffs.append((conversation_id, reason, lang))


class FakeCore:
    def __init__(self, reply):
        self._reply = reply
        self.calls = []

    async def handle(self, text, tenant, **kw):
        self.calls.append((text, kw))
        return self._reply


TENANT = SimpleNamespace(id=1, slug="default")


class PipelineTests(unittest.IsolatedAsyncioTestCase):
    async def test_normal_reply_saves_user_then_assistant_and_no_handoff(self):
        store = FakeStore()
        core = FakeCore(Reply(text="你好，這是回覆", model_used="flash"))
        res = await run_inbound(store, core, TENANT, channel="telegram", external_user_id="u1", text="哈囉")
        self.assertEqual(res.reply_text, "你好，這是回覆")
        self.assertFalse(res.handed_off)
        self.assertEqual([m[1] for m in store.messages], ["user", "assistant"], "先存 user 再存 assistant")
        self.assertEqual(store.messages[0][2], "哈囉")
        self.assertEqual(store.handoffs, [], "沒 handoff 不建單")

    async def test_core_called_with_conversation_id(self):
        store = FakeStore()
        core = FakeCore(Reply(text="ok"))
        await run_inbound(store, core, TENANT, channel="telegram", external_user_id="u1", text="哈囉")
        self.assertEqual(core.calls[0][1]["conversation_id"], 42, "必帶 conversation_id（否則用量記錄 raise）")

    async def test_history_excludes_just_saved_user_message(self):
        store = FakeStore(history=[{"role": "user", "content": "剛存的這句"}])
        core = FakeCore(Reply(text="ok"))
        await run_inbound(store, core, TENANT, channel="telegram", external_user_id="u1", text="哈囉")
        self.assertEqual(core.calls[0][1]["history"], [], "去尾後單則歷史為空（不把剛存的餵回 AI）")

    async def test_handoff_creates_ticket_and_appends_notice(self):
        store = FakeStore()
        core = FakeCore(Reply(text="這題需要真人", handoff=True, handoff_reason="user_request"))
        res = await run_inbound(store, core, TENANT, channel="telegram", external_user_id="u1", text="我要找真人")
        self.assertTrue(res.handed_off)
        self.assertIn(HANDOFF_NOTICE_ZH, res.reply_text)
        self.assertEqual(len(store.handoffs), 1)
        self.assertEqual(store.handoffs[0][1], "user_request")

    async def test_handoff_without_reason_defaults_user_request(self):
        store = FakeStore()
        core = FakeCore(Reply(text="", handoff=True, handoff_reason=None))
        res = await run_inbound(store, core, TENANT, channel="telegram", external_user_id="u1", text="?")
        self.assertEqual(store.handoffs[0][1], "user_request", "無 reason 預設 user_request")
        self.assertEqual(res.reply_text, HANDOFF_NOTICE_ZH, "空回覆時只回轉接提示")


if __name__ == "__main__":
    import venv_guard
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
