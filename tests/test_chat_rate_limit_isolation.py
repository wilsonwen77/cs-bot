"""速率限制的計數不能跨測試互相汙染。

`web_channel._chat_hits` 是 module-level dict、整個 pytest process 共用，
key 又是來源 IP——測試替身多半沒有 client 屬性，全部擠在同一個 "unknown" 桶。
所以先跑的測試檔打完 web_chat 之後，後面的測試會收到 CHAT_RATE_LIMIT_TEXT
而不是真正的回覆：單獨跑綠、混著跑紅，看起來像功能壞了，其實是測試汙染。

這一份守兩件事：reset hook 真的清得掉，以及 conftest 的 autouse fixture
真的在每個測試開始前清過。第二條刻意依賴前一條留下的髒狀態。
"""
from __future__ import annotations

import pathlib
import sys
from types import SimpleNamespace

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.channels import web_channel  # noqa: E402

# 這兩條的證明力靠「同一個 process、先後順序」：第一條故意留下髒狀態，
# 第二條驗 autouse fixture 有沒有清。xdist 若把它們拆到不同 worker，
# 第二條會因 process 隔離空虛地通過——什麼都沒證明卻是綠的
#（2026-09-02 Codex 審查閘門並行化時抓到）。xdist_group 配 --dist loadgroup
# 保證整組進同一個 worker、依檔內順序執行，證明力才保得住。
pytestmark = pytest.mark.xdist_group("chat_rate_limit_shared_state")


def _request(ip="203.0.113.77"):
    return SimpleNamespace(headers={}, client=SimpleNamespace(host=ip))


def test_reset_hook_clears_the_counter():
    request = _request()
    for _ in range(web_channel._CHAT_MAX_PER_WINDOW):
        web_channel._chat_rate_limited(request)
    assert web_channel._chat_rate_limited(request), "吃滿配額後本來就該被擋，防線沒有被放寬"

    web_channel.reset_chat_rate_limits()
    assert not web_channel._chat_rate_limited(request), "清過之後應該重新放行"

    # 故意再吃滿一次並留在原地，交給下一條去驗 autouse fixture 有沒有清乾淨。
    for _ in range(web_channel._CHAT_MAX_PER_WINDOW):
        web_channel._chat_rate_limited(request)
    assert web_channel._chat_rate_limited(request)


def test_burnt_quota_does_not_leak_into_the_next_test():
    # 這裡不自己清，靠 conftest 的 autouse fixture。
    # 沒有那個 fixture 的話這條會紅——跟 test_web_handoff_confirmation
    # 混跑時遇到的是同一回事。
    request = _request()
    assert not web_channel._chat_rate_limited(request), "上一個測試吃掉的配額外洩到這裡了"
