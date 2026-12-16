"""依來源控制 auto_reply.line 閘門測試。

團隊 2026-11-18（ut-channel-auto-reply-20261118）：UTTEC 要求 LINE 進人工
客服不要 AI 回覆、網站機器人維持自動回覆。本測試覆蓋：

  - Tenant.channel_auto_reply_enabled() 的 7 個情境（含向後相容的故意違規守門）
  - line_channel._handle_event 在 auto_reply.line=False 時走 gate 分支
    （訊息 save_message、不 reply、不呼 AI）
  - 預設 True 時 gate 不干擾（會繼續走下面的流程、至少 reply/handoff 有機會被呼）
"""
from __future__ import annotations

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from app.tenants import Tenant


class TestChannelAutoReplyEnabledUnit:
    def test_missing_settings_defaults_true(self):
        t = Tenant(id=1, slug="x", name="X", settings={})
        assert t.channel_auto_reply_enabled("line") is True

    def test_auto_reply_none_defaults_true(self):
        t = Tenant(id=1, slug="x", name="X", settings={"auto_reply": None})
        assert t.channel_auto_reply_enabled("line") is True

    def test_auto_reply_empty_dict_defaults_true(self):
        t = Tenant(id=1, slug="x", name="X", settings={"auto_reply": {}})
        assert t.channel_auto_reply_enabled("line") is True

    def test_channel_true(self):
        t = Tenant(id=1, slug="x", name="X", settings={"auto_reply": {"line": True}})
        assert t.channel_auto_reply_enabled("line") is True

    def test_channel_false(self):
        t = Tenant(id=1, slug="x", name="X", settings={"auto_reply": {"line": False}})
        assert t.channel_auto_reply_enabled("line") is False

    def test_channel_isolation(self):
        """關 LINE 不影響 Web channel 判斷（這是整個 toggle 設計的核心）"""
        t = Tenant(
            id=1, slug="x", name="X",
            settings={"auto_reply": {"line": False, "web": True}},
        )
        assert t.channel_auto_reply_enabled("line") is False
        assert t.channel_auto_reply_enabled("web") is True

    def test_malformed_auto_reply_defaults_true(self):
        """settings.auto_reply 型別錯誤時保守回 True、不要讓壞設定意外關掉所有品牌"""
        t = Tenant(id=1, slug="x", name="X", settings={"auto_reply": "oops"})
        assert t.channel_auto_reply_enabled("line") is True

    def test_backward_compat_guard_intentional_violation(self):
        """故意違規實測：守住「空 auto_reply ≠ 關閉」的語意。

        如果未來有人把 default 改成 False、既有所有品牌的 LINE 會突然停止 AI
        回覆（他們的 settings 沒有 auto_reply.line、會被誤讀成 False）。
        這個 assert 擋住那條線。
        """
        t = Tenant(id=1, slug="x", name="X", settings={"auto_reply": {}})
        assert t.channel_auto_reply_enabled("line") is True, (
            "auto_reply 空時預設必須是 True（向後相容）；"
            "改成 False 會讓所有既有品牌 LINE 突然停止 AI 回覆"
        )


class TestLineGateIntegration:
    """整合測試：_handle_event 在 auto_reply.line=False 時走 gate 分支。"""

    @pytest.mark.asyncio
    async def test_gate_blocks_reply_when_disabled(self):
        """auto_reply.line=False：
            - save_message 被 await 一次（"user" 角色、原文）
            - reply / reply_messages 都沒被呼
            - channel_auto_reply_enabled("line") 被呼恰好一次
        """
        from app.channels import line_channel as lc

        tenant = MagicMock()
        tenant.id = 7
        tenant.channel_auto_reply_enabled = MagicMock(return_value=False)

        store = MagicMock()
        store.get_or_create_conversation = AsyncMock(
            return_value={"id": 123, "status": "bot", "preferred_lang": "zh-TW"},
        )
        store.save_message = AsyncMock()

        app = MagicMock()
        app.state.store = store
        app.state.core = MagicMock()

        event = {
            "source": {"userId": "U_test"},
            "message": {"type": "text", "text": "你好"},
            "replyToken": "rt_test",
            "timestamp": 1734537000000,
        }

        with patch.object(lc, "reply", new=AsyncMock()) as mock_reply, \
             patch.object(lc, "reply_messages", new=AsyncMock()) as mock_reply_messages, \
             patch.object(lc, "_active_handoff_flow", new=AsyncMock(return_value=None)):
            await lc._handle_event(app, event, tenant, "fake_access_token")

        store.save_message.assert_awaited_once_with(123, "user", "你好")
        mock_reply.assert_not_called()
        mock_reply_messages.assert_not_called()
        tenant.channel_auto_reply_enabled.assert_called_once_with("line")

    @pytest.mark.asyncio
    async def test_gate_does_not_block_when_enabled(self):
        """auto_reply.line=True（預設）：gate 分支不走、至少 channel_auto_reply_enabled 被呼過。

        不試圖跑完整 _handle_event 下游（會呼太多模組），只斷言 gate 沒 return。
        做法：如果 gate return 了、`_active_handoff_flow` 不會被呼；gate 沒 return、
        `_active_handoff_flow` 會被呼一次。
        """
        from app.channels import line_channel as lc

        tenant = MagicMock()
        tenant.id = 7
        tenant.channel_auto_reply_enabled = MagicMock(return_value=True)

        store = MagicMock()
        store.get_or_create_conversation = AsyncMock(
            return_value={"id": 123, "status": "bot", "preferred_lang": "zh-TW"},
        )
        store.save_message = AsyncMock()
        store.set_handoff_flow = AsyncMock()
        store.get_form_flow = AsyncMock(return_value=None)

        app = MagicMock()
        app.state.store = store
        app.state.core = MagicMock()

        event = {
            "source": {"userId": "U_test"},
            "message": {"type": "text", "text": "選單"},
            "replyToken": "rt_test",
            "timestamp": 1734537000000,
        }

        with patch.object(lc, "reply", new=AsyncMock()), \
             patch.object(lc, "_active_handoff_flow", new=AsyncMock(return_value=None)) as mock_flow, \
             patch.object(lc, "welcome_message", new=MagicMock(return_value=("歡迎", ["產品"]))):
            try:
                await lc._handle_event(app, event, tenant, "fake_access_token")
            except Exception:
                # 下游 mock 不完整可能拋例外、不影響本測試的斷言目標（gate 沒擋）
                pass

        tenant.channel_auto_reply_enabled.assert_called_once_with("line")
        # 關鍵斷言：gate 沒 return、_active_handoff_flow 至少被呼一次
        mock_flow.assert_called()


class TestAdminAutoReplyRouter:
    """admin_channel_auto_reply router 契約驗證(ut-channel-auto-reply-20261118)."""

    def test_router_importable(self):
        from app.admin_channel_auto_reply import router
        assert router is not None

    def test_router_has_get_and_patch_routes(self):
        from app.admin_channel_auto_reply import router
        paths_methods = {
            (r.path, m) for r in router.routes for m in (r.methods or set())
        }
        target_path = "/admin/tenants/{tenant_id}/auto-reply"
        methods_on_target = {m for p, m in paths_methods if p == target_path}
        assert "GET" in methods_on_target, f"missing GET: {paths_methods!r}"
        assert "PATCH" in methods_on_target, f"missing PATCH: {paths_methods!r}"

    def test_payload_model_rejects_empty_after_dump(self):
        from app.admin_channel_auto_reply import AutoReplyUpdate
        m = AutoReplyUpdate()
        assert m.model_dump(exclude_none=True) == {}

    def test_payload_model_accepts_line_false(self):
        from app.admin_channel_auto_reply import AutoReplyUpdate
        m = AutoReplyUpdate(line=False)
        assert m.model_dump(exclude_none=True) == {"line": False}

    def test_payload_model_accepts_both_channels(self):
        from app.admin_channel_auto_reply import AutoReplyUpdate
        m = AutoReplyUpdate(line=False, web=True)
        assert m.model_dump(exclude_none=True) == {"line": False, "web": True}
