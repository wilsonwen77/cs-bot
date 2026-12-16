"""自動學習審核台限定全域 admin：真的送 HTTP 請求，兩面都驗。

## 為什麼有這一檔（2026-09-07）

`/admin/adaptive-learning` 原本只問「有沒有登入」，然後把**所有品牌**的待審
候選印在同一張表上，裡面帶著去識別化過的顧客原句。三個 POST（啟用／駁回／
標記已看過）只問角色是不是 `admin|supervisor`，沒有任何品牌比對。

這不是「漏加品牌牆」，是加不上去——實查過三件事：

    收集端知道品牌      scripts/learn_slow_phrases.py 的 SQL 帶 `t.slug = $1`
    寫檔時把品牌丟掉    輸出只有 phrase／suggested_answer／reason
    模組沒有品牌概念    app/adaptive_phrases.py 全檔沒有一個 tenant

團隊 2026-09-07 裁定：快取詞共用是對的（它對應的是罐頭選單與閒聊，不是品牌
知識），資料格式不改。所以修法縮小成一件事：**這一頁只有全域 admin 開得了**，
比照 accounts_page 的先例走角色閘門。

## 為什麼一定要送真的請求

同一天的教訓：有人寫過 `assertIn("apply=True", 函式原始碼)`，而那支函式的
docstring 剛好有那句話——真正的呼叫被改掉之後測試照樣綠。比對原始碼字串
證明不了行為，所以這裡起一個真的 ASGI app、帶 cookie 打真的網址。

## 為什麼 allow 面跟 deny 面一樣重要

只驗 403 的話，把整頁鎖死（連 admin 都進不去）也會全綠，而那是比少一道檢查
更直接擋住工作的壞法。所以每一條路由都問兩次：不該進的人被擋，該進的人
真的做到事——POST 的「做到事」看的是決策檔案真的多了一行，不是狀態碼。

deny 面同理照 tests/test_admin_campaigns_role_live.py 的標準：只看 403 不夠，
「擋了」與「擋了但還是寫進去了」在狀態碼上一模一樣，檔案也要一個字沒變。

走 httpx 的 ASGI transport 而不是 TestClient，跟這個 repo 其他即時測試一致。
這一組路由不碰資料庫（候選存在 data/adaptive 的 JSON／JSONL 裡），
所以整檔用臨時目錄跑，不會動到真的資料檔。
"""
from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

import httpx
from fastapi import FastAPI

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import adaptive_phrases, admin  # noqa: E402
from app.admin_auth import Actor  # noqa: E402

# 一筆「慢句 → 既有安全意圖」的候選，而且驗證要過（can_activate_alias 為真），
# 否則畫面上不會出現「啟用快取詞」按鈕，allow 面就變成驗一個不存在的東西。
# target_type/target_kind 取自 data/adaptive/fast_phrase_aliases.json 的實例。
PENDING_CANDIDATE = {
    "created_at": 1788000000,
    "phrase": "鞋墊碰到水要怎麼弄",
    "target_type": "menu",
    "target_kind": "water_resistance",
    "reason": "與鞋墊弄濕、清潔保養同一件事，可重用既有回答。",
    "source": "test-slow-phrase",
    "suggested_answer": "先陰乾再依防潑水說明清潔即可。",
}


class AdaptiveLearningIsAdminOnly(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        data_dir = pathlib.Path(self._tmp.name)
        self.pending_path = data_dir / "pending.jsonl"
        self.decisions_path = data_dir / "decisions.jsonl"
        self.learned_path = data_dir / "learned.json"
        self.seed_path = data_dir / "seed.json"

        self.pending_path.write_text(
            json.dumps(PENDING_CANDIDATE, ensure_ascii=False) + "\n", encoding="utf-8")
        self.decisions_path.write_text("", encoding="utf-8")
        for path in (self.learned_path, self.seed_path):
            path.write_text(json.dumps({"version": 1, "aliases": []}), encoding="utf-8")

        # 三個人只差在角色。品牌歸屬刻意都給滿，紅了才能確定紅在角色、
        # 不是紅在別的地方——這一頁本來就沒有品牌可以比對。
        self.admin = Actor(1, "boss", "老闆", "admin", frozenset({1, 2}))
        self.supervisor = Actor(2, "sup", "品牌管理人", "supervisor", frozenset({1, 2}))
        self.agent = Actor(3, "amy", "小美", "agent", frozenset({1, 2}))
        self.actor = self.agent

        self._patches = [
            # 登入本身不是這一檔要驗的東西（_authed 還會看 ADMIN_TOKEN 有沒有設），
            # 把它固定成「已登入」，剩下的差別就只有角色。
            mock.patch.object(admin, "_authed", lambda token: True),
            mock.patch.object(admin, "actor_from_token", lambda token: self.actor),
            mock.patch.object(adaptive_phrases, "PENDING_SUGGESTIONS_PATH", self.pending_path),
            mock.patch.object(adaptive_phrases, "REVIEW_DECISIONS_PATH", self.decisions_path),
            mock.patch.object(adaptive_phrases, "ACTIVE_ALIASES_PATH", self.learned_path),
            mock.patch.object(adaptive_phrases, "SEED_ALIASES_PATH", self.seed_path),
        ]
        for patch in self._patches:
            patch.start()

        app = FastAPI()
        app.include_router(admin.router)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://adaptive.test", follow_redirects=False,
            cookies={"csbot_admin": "x"},
            # 2026-09-11 起四個寫入動作要求 Origin 等於本站（admin.same_origin）；
            # 瀏覽器送表單一定帶它。這裡要驗的是角色，所以來源給對的。
            headers={"origin": "http://adaptive.test"})

        self.item_id = adaptive_phrases.load_review_items()[0]["id"]

    async def asyncTearDown(self):
        await self.client.aclose()
        for patch in self._patches:
            patch.stop()
        self._tmp.cleanup()

    def _decisions(self) -> list[dict]:
        raw = self.decisions_path.read_text(encoding="utf-8").strip()
        return [json.loads(line) for line in raw.splitlines() if line]

    # ------------------------------------------------------------- allow 面
    async def test_admin_can_open_the_page_and_see_the_pending_candidate(self):
        """先驗 allow：整頁鎖死也會讓 deny 那幾條全綠，那不是修好。"""
        self.actor = self.admin
        response = await self.client.get("/admin/adaptive-learning")
        self.assertEqual(response.status_code, 200, response.text[:300])
        self.assertIn(PENDING_CANDIDATE["phrase"], response.text,
                      "admin 打得開頁面卻看不到待審候選，等於審核台是空的")
        self.assertIn("啟用快取詞", response.text,
                      "admin 看得到候選卻沒有啟用按鈕——角色閘門把動作也一起擋掉了")

    async def test_admin_approve_really_writes_the_decision(self):
        """303 不等於做到事。看決策檔真的多了一行 approved，快取詞真的進表。"""
        self.actor = self.admin
        response = await self.client.post(
            f"/admin/adaptive-learning/{self.item_id}/approve", data={"note": "測試啟用"})
        self.assertEqual(response.status_code, 303, response.text[:300])

        decisions = self._decisions()
        self.assertEqual([d["action"] for d in decisions], ["approved"], decisions)
        self.assertEqual(decisions[0]["actor"], "boss")
        learned = adaptive_phrases.load_aliases(self.learned_path)
        self.assertIn(PENDING_CANDIDATE["phrase"], learned,
                      "核准成功了，但快取詞沒有真的寫進 learned 表")

    async def test_admin_reject_and_review_really_write_the_decision(self):
        for action, expected in (("reject", "rejected"), ("review", "reviewed")):
            with self.subTest(action=action):
                self.decisions_path.write_text("", encoding="utf-8")
                self.actor = self.admin
                response = await self.client.post(
                    f"/admin/adaptive-learning/{self.item_id}/{action}",
                    data={"note": "測試備註"})
                self.assertEqual(response.status_code, 303, response.text[:300])
                self.assertEqual([d["action"] for d in self._decisions()], [expected])

    # -------------------------------------------------------------- deny 面
    async def test_an_agent_cannot_open_the_page(self):
        self.actor = self.agent
        response = await self.client.get("/admin/adaptive-learning")
        self.assertEqual(response.status_code, 403, response.text[:300])
        self.assertNotIn(PENDING_CANDIDATE["phrase"], response.text,
                         "被擋下了，但顧客原句還是印在回應裡")

    async def test_a_supervisor_cannot_open_the_page_either(self):
        """單一品牌的 supervisor 也不行——這正是原本那道閘門放行的人。

        審核台上是所有品牌的候選，而 supervisor 通常只被授權一個品牌。
        放他進來就是讓 A 品牌的管理人看到 B 品牌的顧客怎麼問。
        """
        self.actor = self.supervisor
        response = await self.client.get("/admin/adaptive-learning")
        self.assertEqual(response.status_code, 403, response.text[:300])
        self.assertNotIn(PENDING_CANDIDATE["phrase"], response.text)

    async def test_non_admins_cannot_act_and_nothing_gets_written(self):
        """「擋了」跟「擋了但還是寫進去了」在狀態碼上一模一樣，所以要看檔案。"""
        for role, actor in (("supervisor", self.supervisor), ("agent", self.agent)):
            for action in ("approve", "reject", "review"):
                with self.subTest(role=role, action=action):
                    self.actor = actor
                    response = await self.client.post(
                        f"/admin/adaptive-learning/{self.item_id}/{action}",
                        data={"note": "不該生效"})
                    self.assertEqual(response.status_code, 403, response.text[:300])
                    self.assertEqual(self._decisions(), [],
                                     f"{role} 被回了 403，但 {action} 還是寫進了決策檔")
        self.assertEqual(adaptive_phrases.load_aliases(self.learned_path), {},
                         "非 admin 被擋下了，快取詞表卻多了東西")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
