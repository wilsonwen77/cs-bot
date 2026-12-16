"""離線測試：不需要資料庫、不需要 API key，純驗證邏輯正確性。

執行（要用專案 .venv 的直譯器，用錯的會當場以 97 中止）：
    Windows          .venv\\Scripts\\python.exe tests/test_offline.py
    macOS / Linux    ./.venv/bin/python tests/test_offline.py

這支刻意不走 pytest：它的用途是「還沒裝好測試框架、也還沒有資料庫時，
先確認核心邏輯沒被改壞」。所以 pytest 底下它整份 skip，別把文件改成
`pytest tests/test_offline.py`——那會把一次真的檢查換成一個安靜的 skip。
"""
from __future__ import annotations

import asyncio
import pathlib
import sys
import unittest

# 底下的結果是用 ✅／❌ 印的，而 Windows 主控台預設是 gbk，編不出這兩個字元。
# 少了這一行，這支在這台機器上會在第一項就 UnicodeEncodeError 中止——
# 文件叫人跑的指令，實際上跑不完（2026-09-07 實測）。
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # 找得到 venv_guard

# 這一支的正常用法就是直接執行（pytest 底下它反而整份 skip），而直接執行不會
# 載入 conftest.py——那道「用錯 python 就以 97 中止」的攔截因此完全沒機會跑。
# 所以這裡在模組層自己呼叫同一支拒絕，不另寫一套訊息：兩套訊息會各自漂移，
# 而漂移的那天沒有人會發現。
import venv_guard  # noqa: E402

venv_guard.refuse_foreign_interpreter()

if __name__ != "__main__":
    raise unittest.SkipTest("legacy executable smoke; run directly as tests/test_offline.py")

from app import llm  # noqa: E402
from app.chat_core import ChatCore, detect_lang  # noqa: E402
from app.prompts import localize_zh_tw  # noqa: E402
from app.retrieval import Chunk, HybridRetriever, ScoredChunk, tokenize  # noqa: E402
from app.tenants import Tenant  # noqa: E402

passed = failed = 0


def check(name: str, actual, expected) -> None:
    global passed, failed
    if actual == expected:
        passed += 1
        print(f"  ✅ {name}")
    else:
        failed += 1
        print(f"  ❌ {name}\n       預期：{expected!r}\n       實際：{actual!r}")


# ---------------------------------------------------------------
print("\n【斷詞】中英混合")
check("中文斷詞有切開", len(tokenize("退貨要怎麼申請")) > 1, True)
check("英文轉小寫切詞", tokenize("How to Return an Item"),
      ["how", "to", "return", "an", "item"])
check("空字串", tokenize("   "), [])

# ---------------------------------------------------------------
print("\n【RRF 融合】")
# 文件 2 在兩份排名都靠前 → 融合後應排第一
bm25 = [5, 2, 9]
vector = [2, 7, 5]
fused = HybridRetriever.rrf_fuse(bm25, vector)
check("兩路都靠前的文件排第一", fused[0], 2)
check("融合後無重複", len(fused), len(set(fused)))
check("只有一路有結果時仍可運作", HybridRetriever.rrf_fuse([3, 1], []), [3, 1])

# ---------------------------------------------------------------
print("\n【繁中在地化後處理】")
check("視頻→影片", localize_zh_tw("請看視頻教學"), "請看影片教學")
check("軟件→軟體", localize_zh_tw("下載軟件"), "下載軟體")
check("多詞同時替換", localize_zh_tw("用戶登錄後可查看數據"),
      "使用者登入後可查看資料")
check("英文不受影響", localize_zh_tw("Please download the software"),
      "Please download the software")

# ---------------------------------------------------------------
print("\n【語言偵測】")
check("純中文", detect_lang("請問運費多少"), "zh-TW")
check("純英文", detect_lang("How much is the shipping fee?"), "en")
check("中英夾雜判中文", detect_lang("這個 order 可以 cancel 嗎"), "zh-TW")
check("短英文維持原語言（避免亂跳）", detect_lang("ok", current="zh-TW"), "zh-TW")
check("空字串維持原語言", detect_lang("", current="en"), "en")

# ---------------------------------------------------------------
print("\n【JSON 解析容錯】")
check("純 JSON", llm.parse_json_safely('{"answerable": true}')["answerable"], True)
check("markdown 圍籬包住",
      llm.parse_json_safely('```json\n{"answerable": true}\n```')["answerable"], True)
check("前後多餘文字",
      llm.parse_json_safely('好的，這是結果：{"answerable": false} 以上')["answerable"], False)
check("完全無法解析時保守判定為不可答",
      llm.parse_json_safely("抱歉我不知道")["answerable"], False)
check("空字串保守判定", llm.parse_json_safely("")["answerable"], False)


# ---------------------------------------------------------------
# 用假的檢索器與假的 LLM 跑完整對話流程，驗證防幻覺閘門
# ---------------------------------------------------------------
class FakeRetriever:
    def __init__(self, chunks: list[ScoredChunk]):
        self._chunks = chunks
        self.seen_tenant_ids: list[int] = []

    async def search(self, query: str, tenant_id: int):
        # 記下來，讓測試可以驗證 tenant 真的有被往下傳
        self.seen_tenant_ids.append(tenant_id)
        return self._chunks


# 測試用品牌：門檻沿用全域預設，不覆寫
TEST_TENANT = Tenant(id=1, slug="test", name="測試品牌")


def make_chunks(score: float) -> list[ScoredChunk]:
    return [
        ScoredChunk(
            chunk=Chunk(id=101, content="標準運費為 60 元，滿 1000 元免運。",
                        title="運費說明", source_url="https://example.com/shipping"),
            score=score,
        )
    ]


def stub_llm(payload: dict):
    async def _fake(system, messages, **kwargs):
        return payload
    llm.complete_json = _fake

    async def _fake_text(system, messages, **kwargs):
        return messages[-1]["content"][:100]
    llm.complete = _fake_text


async def run_core_tests() -> None:
    print("\n【防幻覺閘門】")

    good = {"answerable": True, "answer": "標準運費為 60 元 [chunk:101]。",
            "cited_chunk_ids": [101], "confidence": 0.9}

    # 1. 正常回答
    stub_llm(good)
    core = ChatCore(FakeRetriever(make_chunks(0.85)))
    r = await core.handle("運費多少", TEST_TENANT, lang="zh-TW")
    check("高分正常回答不轉真人", r.handoff, False)
    check("引用標記已從客戶可見文字移除", "[chunk:" in r.text, False)
    check("有回傳來源網址", r.sources, ["https://example.com/shipping"])
    check("高分用便宜模型", r.model_used, "flash")

    # 2. 分數普通 → 升級 pro
    core = ChatCore(FakeRetriever(make_chunks(0.6)))
    r = await core.handle("運費多少", TEST_TENANT, lang="zh-TW")
    check("分數普通時升級 pro 模型", r.model_used, "pro")

    # 3. 相關度不足 → 不再直接轉真人
    # 2026-08-29 新客服政策：一般低分/模糊題先嘗試服務修復、閒聊承接或提供選擇；
    # 只有高風險、明確真人要求、偽造引用、未接地長答案等才硬轉人工。
    core = ChatCore(FakeRetriever(make_chunks(0.2)))
    r = await core.handle("運費多少", TEST_TENANT, lang="zh-TW")
    check("低分不直接轉真人", r.handoff, False)
    check("低分改走服務修復或寒暄承接", r.model_used in {"service-recovery", "chitchat"}, True)

    # 4. 完全檢索不到 → 仍先溫暖承接，不把一般問題硬丟人工
    core = ChatCore(FakeRetriever([]))
    r = await core.handle("你們老闆是誰", TEST_TENANT, lang="zh-TW")
    check("無檢索結果不直接轉真人", r.handoff, False)
    check("無檢索結果有替代承接", r.model_used in {"service-recovery", "chitchat"}, True)

    # 5. 偽造引用 → 攔截（最關鍵的一道）
    stub_llm({"answerable": True, "answer": "運費 60 元 [chunk:999]。",
              "cited_chunk_ids": [999], "confidence": 0.95})
    core = ChatCore(FakeRetriever(make_chunks(0.85)))
    r = await core.handle("運費多少", TEST_TENANT, lang="zh-TW")
    check("偽造引用被攔截", r.handoff, True)
    check("偽造引用原因正確", r.handoff_reason, "fabricated_citation")

    # 6. 長答案但完全沒引用 → 判定未接地
    stub_llm({"answerable": True,
              "answer": "關於運費的部分，我們有非常多元的計算方式，會依照您所在的地區、"
                        "商品的重量以及當期的促銷活動綜合判斷後決定最終金額。",
              "cited_chunk_ids": [], "confidence": 0.9})
    core = ChatCore(FakeRetriever(make_chunks(0.85)))
    r = await core.handle("運費多少", TEST_TENANT, lang="zh-TW")
    check("未接地的長答案被攔截", r.handoff_reason, "ungrounded")

    # 7. 模型自評信心過低
    stub_llm({"answerable": True, "answer": "應該是 60 元 [chunk:101]。",
              "cited_chunk_ids": [101], "confidence": 0.2})
    core = ChatCore(FakeRetriever(make_chunks(0.85)))
    r = await core.handle("運費多少", TEST_TENANT, lang="zh-TW")
    check("自評信心低轉真人", r.handoff_reason, "self_low_confidence")

    # 8. 模型自己說答不出來 → 新政策先承接或修復，不把一般問題直接丟人工
    stub_llm({"answerable": False, "answer": "", "cited_chunk_ids": [], "confidence": 0.1})
    core = ChatCore(FakeRetriever(make_chunks(0.85)))
    r = await core.handle("運費多少", TEST_TENANT, lang="zh-TW")
    check("模型主動拒答不直接轉真人", r.handoff, False)
    check("模型主動拒答有替代承接", r.model_used in {"service-recovery", "chitchat"}, True)

    print("\n【高風險與真人請求攔截】")
    stub_llm(good)
    core = ChatCore(FakeRetriever(make_chunks(0.95)))

    r = await core.handle("我要退款", TEST_TENANT, lang="zh-TW")
    check("退款直接轉真人（不生成）", r.handoff_reason, "high_risk")

    r = await core.handle("I want a refund for this order", TEST_TENANT, lang="en")
    check("英文 refund 也攔截", r.handoff_reason, "high_risk")

    r = await core.handle("我要找真人客服", TEST_TENANT, lang="zh-TW")
    check("要求真人立即轉接", r.handoff_reason, "user_request")

    r = await core.handle("can I talk to someone please", TEST_TENANT, lang="en")
    check("英文要求真人也攔截", r.handoff_reason, "user_request")

    print("\n【多語回覆】")
    r = await core.handle("我要找真人", TEST_TENANT, lang="zh-TW")
    check("中文轉接語為繁中", not any(c in r.text for c in ("请", "为", "这", "会", "联", "资", "讯", "里", "后")), True)
    check("中文轉接語保留客服語意", "客服" in r.text, True)
    r = await core.handle("talk to someone", TEST_TENANT, lang="en")
    check("英文轉接語為英文", "human agent" in r.text, True)


asyncio.run(run_core_tests())

print("\n" + "=" * 60)
print(f"測試結果：{passed} 通過，{failed} 失敗")
print("=" * 60)
sys.exit(1 if failed else 0)
