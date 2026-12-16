"""越權存取（IDOR）防線：登入不等於有權管這個品牌。

2026-09-01 安全稽核實測發現 5 條帶 tenant_id 的後台路由只檢查「有沒有登入」，
沒檢查「這個人能不能管這個品牌」。其中 4 條可寫入別家品牌——改設定（含 LINE 憑證）、
匯入知識、刪除文件；1 條可讀別家知識庫。

這個測試檔有兩層：逐條驗證修好的路由會擋下越權者，
以及一支掃描器——以後任何新路由帶了 tenant_id 卻忘記檢查權限，這裡就會紅。
"""
from __future__ import annotations

import asyncio
import pathlib
import re
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import admin

ADMIN_SOURCE = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")

# 這些路由帶 tenant_id，但權限本來就在別處把關，或不涉及跨品牌資料。
# 要加入白名單必須寫理由——空白豁免就是下一個漏洞。
#
# 2026-09-07 補一條更硬的規矩：**理由寫「由 X 把關」，就要有一條測試證明 X 真的
# 在把關**。這一行的下場就是教訓本身——它寫著「由 admin 角色檢查把關」，而那個
# 檢查當時並不存在，掃描器讀著一句假話放它過去，於是任何登入的客服都建得了新
# 品牌。沒有那條測試的話，「豁免」跟「漏掉」在清單上長得一模一樣。
# 現在那句話由 OnlyAnAdminCreatesABrandTests 盯著（deny 面加 allow 面）。
# 白名單再長出新的一行時，照這個標準辦：理由裡的「X」要有一條測試指得出來。
# 2026-09-07 再補一層：上面那段規矩原本只是註解，而**註解沒有辦法擋下一個人**。
# 值改成 (理由, 守衛的測試類別名)，並由下面 test_every_exemption_names_a_guard_that_exists
# 去確認那個名字真的存在於這個模組。少了它，下一筆豁免可以寫「由某某把關」
# 而某某從未被寫出來——那正是這一筆當初發生的事，只是那次是自然語言騙過人眼。
AUTHZ_EXEMPT = {
    "create_tenant": ("建立新品牌時還沒有 tenant_id 可比對；由 admin 角色檢查把關",
                      "OnlyAnAdminCreatesABrandTests"),
}


def _routes_with_tenant_id():
    pattern = r'@router\.(get|post)\("([^"]+)"[^)]*\)\s*\nasync def (\w+)\(([^)]*)\)'
    matches = list(re.finditer(pattern, ADMIN_SOURCE))
    for index, match in enumerate(matches):
        method, path, name, params = match.groups()
        if "tenant_id" not in params:
            continue
        end = matches[index + 1].start() if index + 1 < len(matches) else len(ADMIN_SOURCE)
        yield method, path, name, ADMIN_SOURCE[match.end():end]


class TenantAuthorizationScanTests(unittest.TestCase):
    def test_every_tenant_scoped_route_checks_permission(self):
        missing = [
            f"{method.upper()} {path} -> {name}"
            for method, path, name, body in _routes_with_tenant_id()
            if "_allowed(" not in body and name not in AUTHZ_EXEMPT
        ]
        self.assertEqual(
            missing, [],
            "這些路由帶 tenant_id 卻沒檢查 _allowed()，登入者可越權存取別家品牌：\n  "
            + "\n  ".join(missing),
        )

    def test_the_scanner_itself_actually_finds_routes(self):
        # 掃描器若因 regex 失效而掃到 0 條，上面那條測試會永遠是綠的假象。
        self.assertGreaterEqual(len(list(_routes_with_tenant_id())), 5)

    @staticmethod
    def _exemptions_pointing_nowhere(exemptions, module):
        """回傳「理由指向不存在的守衛」的那些豁免。

        抽成函式是為了讓正對照能餵合成清單進來。第一版的正對照寫成
        `assertIsNone(getattr(module, "AGuardNobodyEverWrote", None))`——
        **它只確認那個名字不存在，沒有執行任何檢查邏輯**，所以檢查函式
        整個壞掉它照樣綠。那是我今天反覆抓到的那種假正對照，換我自己犯。
        """
        broken = []
        for route, entry in exemptions.items():
            if not isinstance(entry, tuple) or len(entry) != 2:
                broken.append(f"{route} 的豁免不是 (理由, 守衛測試類別名)")
                continue
            reason, guard = entry
            if not str(reason).strip():
                broken.append(f"{route} 的豁免沒有寫理由")
            if not isinstance(getattr(module, guard, None), type):
                broken.append(f"{route} 的理由指向 {guard}，但這個模組裡沒有這個測試類別")
        return broken

    def test_the_check_catches_an_exemption_that_points_nowhere(self):
        """正對照，樣本自帶：合成一筆指向不存在守衛的豁免，檢查必須抓到。

        少了它，一個永遠回空清單的檢查函式會讓下面那條在任何情況下都通過——
        而空清單與「每一筆都有守衛」在輸出上一模一樣。
        """
        module = sys.modules[__name__]
        made_up = {"some_route": ("理由寫得很像一回事；由某某把關", "AGuardNobodyEverWrote")}
        self.assertEqual(len(self._exemptions_pointing_nowhere(made_up, module)), 1,
                         "檢查連寫給它看的假指標都認不出來，它自己壞了")
        # 反面：形狀正確、守衛真的存在的那一筆，不該被抓。
        real = {"some_route": ("理由", "OnlyAnAdminCreatesABrandTests")}
        self.assertEqual(self._exemptions_pointing_nowhere(real, module), [])

    def test_every_exemption_names_a_guard_that_exists(self):
        """豁免的理由必須指向一個**現在存在**的東西，不是一個打算做的東西。

        2026-09-07 實犯：`create_tenant` 的豁免理由寫「由 admin 角色檢查把關」，
        而那個檢查當時**根本沒有被寫出來**。掃描器讀著一句假話放它過去，
        於是任何登入的客服都建得了新品牌。那不是理由過期——**它寫下的當時就不成立。**

        清單上「豁免」與「漏掉」長得一模一樣，唯一的差別是那句理由，
        而理由是自然語言、沒有人去對照。這一條把那句話改成機器讀得到的指標。
        """
        self.assertTrue(AUTHZ_EXEMPT, "白名單空了——這條測試就不再量任何東西")
        broken = self._exemptions_pointing_nowhere(AUTHZ_EXEMPT, sys.modules[__name__])
        self.assertEqual(broken, [], (
            "這些豁免指向不存在的守衛——豁免與漏掉在清單上長得一樣，"
            "指標是唯一分得開的東西：\n  " + "\n  ".join(broken)))


class TenantAuthorizationBehaviourTests(unittest.TestCase):
    """實際呼叫路由，確認越權者被擋。"""

    OUTSIDER = SimpleNamespace(role="agent", tenant_ids={99}, username="outsider")

    def _request(self):
        return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))

    def _call(self, coro_factory):
        with patch.object(admin, "_authed", return_value=True), \
             patch.object(admin, "actor_from_token", return_value=self.OUTSIDER):
            return asyncio.run(coro_factory())

    def test_outsider_cannot_read_another_brands_knowledge(self):
        response = self._call(lambda: admin.tenant_content(21, self._request(), csbot_admin="x"))
        self.assertEqual(response.status_code, 403)

    def test_outsider_cannot_overwrite_another_brands_settings(self):
        response = self._call(lambda: admin.save_tenant(
            21, self._request(), name="被別人改掉的名字", service_id=1,
            csbot_admin="x",
        ))
        self.assertEqual(response.status_code, 403)

    def test_outsider_cannot_import_content_into_another_brand(self):
        response = self._call(lambda: admin.import_text_route(
            21, self._request(), text="惡意內容", title="x", csbot_admin="x",
        ))
        self.assertEqual(response.status_code, 403)

    def test_outsider_cannot_delete_another_brands_document(self):
        response = self._call(lambda: admin.delete_tenant_content(
            21, 1, self._request(), csbot_admin="x",
        ))
        self.assertEqual(response.status_code, 403)

    def test_self_learning_review_checks_tenant_for_all_three_actions(self):
        """2026-09-01 稽核抓到：租戶檢查原本只在 proposed 分支裡。

        於是「已看過」與「駁回」完全跳過授權，任一客服可以處理別家品牌的草稿。
        這裡驗證檢查已移到動作分支之前。
        """
        start = ADMIN_SOURCE.index("async def review_self_learning")
        body = ADMIN_SOURCE[start:start + 1600]
        guard_at = body.index("_self_learning_item_tenant")
        branch_at = body.index('if action == "proposed"')
        self.assertLess(guard_at, branch_at,
                        "租戶檢查必須在動作分支之前，否則 reviewed/rejected 會繞過它")

    def test_the_tenant_lookup_tolerates_manual_review_items(self):
        # 「已看過」「駁回」本來就該能處理 L3 項目，
        # 所以查品牌不能重用那個對 L3 直接 raise 的函式。
        self.assertIn("def _self_learning_item_tenant", ADMIN_SOURCE)
        start = ADMIN_SOURCE.index("def _self_learning_item_tenant")
        helper = ADMIN_SOURCE[start:start + 900]
        self.assertNotIn("build_draft_knowledge_proposal", helper,
                         "查品牌不可重用會對 L3 raise 的函式")

    def test_owner_is_not_blocked_by_the_new_check(self):
        # 防線不能誤傷正主：有權限的人必須通過權限這一關。
        owner = SimpleNamespace(role="agent", tenant_ids={21}, username="owner")
        with patch.object(admin, "_authed", return_value=True), \
             patch.object(admin, "actor_from_token", return_value=owner):
            self.assertTrue(admin._allowed(owner, 21))


class TheReadSideOfTheSamePagesTests(unittest.IsolatedAsyncioTestCase):
    """2026-09-01 那次稽核修的是寫入面。同樣那幾頁的讀取面留到今天。

    `/admin/self-learning` 的 POST 早就有租戶檢查（上面那組測試守著它），
    而它的 GET 在此之前只問「有沒有登入」，然後把**所有品牌**的候選逐列印出來，
    欄位包含品牌代稱與去識別化的顧客訊息。`/admin/tenants` 同型，同一天補。

    **權限檢查跟著「會不會改到資料」走，而外洩只需要「印不印得出來」。**

    這裡打真的 HTTP 進去比對回應內容，不看原始碼寫了什麼——這個檔上面那幾條
    是比對 `ADMIN_SOURCE` 的字串，那種寫法擋不住「換個寫法達到同一件事」，
    也會被註解騙。新加的一律走行為。

    這一頁不碰資料庫（資料來自 data/ 底下的 JSON 報告），所以不需要真的 PG。
    """

    MINE = "mineonly-sl"
    THEIRS = "nextdoor-sl"
    MY_TEXT = "我家獨有問句：鞋墊多久要換一次"
    THEIR_TEXT = "隔壁獨有問句：長輩手錶怎麼配對"

    def _report(self) -> dict:
        return {
            "issue_counts": {"low_confidence": 1, "model_declined": 1},
            "candidates": [
                {"id": "c-mine", "tenant": self.MINE, "issue_type": "low_confidence",
                 "risk_level": "L1", "redacted_customer_text": self.MY_TEXT,
                 "reason": "檢索低分"},
                {"id": "c-theirs", "tenant": self.THEIRS, "issue_type": "model_declined",
                 "risk_level": "L1", "redacted_customer_text": self.THEIR_TEXT,
                 "reason": "模型拒答"},
            ],
        }

    def _drafts(self) -> list[dict]:
        return [
            {"id": "d-mine", "candidate_id": "c-mine", "review_status": "pending",
             "risk_level": "L1", "revised_answer": "我家的草稿內容", "rationale": ""},
            {"id": "d-theirs", "candidate_id": "c-theirs", "review_status": "pending",
             "risk_level": "L1", "revised_answer": "隔壁的草稿內容", "rationale": ""},
        ]

    async def _body(self, actor) -> str:
        import httpx
        from fastapi import FastAPI

        app = FastAPI()
        app.include_router(admin.router)
        app.state.tenants = SimpleNamespace(all=lambda: [
            SimpleNamespace(id=1, name="我家品牌", slug=self.MINE),
            SimpleNamespace(id=2, name="隔壁品牌", slug=self.THEIRS),
        ])
        with patch.object(admin, "_authed", return_value=True), \
             patch.object(admin, "actor_from_token", return_value=actor), \
             patch.object(admin.self_learning, "load_report", self._report), \
             patch.object(admin.self_learning, "load_draft_review_items", self._drafts):
            async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://sl.test", follow_redirects=False,
                    cookies={"csbot_admin": "x"}) as client:
                response = await client.get("/admin/self-learning")
        self.assertEqual(response.status_code, 200,
                         "頁面沒回 200，後面的斷言都不算數")
        return response.text

    async def test_i_can_see_my_own_brands_candidates(self):
        """先證明這條路真的有資料，否則所有 assertNotIn 都是空話。"""
        agent = SimpleNamespace(role="agent", tenant_ids={1}, username="amy")
        body = await self._body(agent)
        self.assertIn(self.MY_TEXT, body)
        self.assertIn("我家的草稿內容", body)

    async def test_the_other_brands_customer_text_never_reaches_my_page(self):
        agent = SimpleNamespace(role="agent", tenant_ids={1}, username="amy")
        body = await self._body(agent)
        for needle in (self.THEIR_TEXT, self.THEIRS, "隔壁的草稿內容"):
            self.assertNotIn(needle, body,
                             f"隔壁品牌的「{needle}」出現在我的頁面上")

    async def test_the_counts_at_the_top_are_mine_only(self):
        """統計數字也會外洩，只是形狀比較不明顯——它把別人的營運量加進來湊。

        「模型拒答」只有隔壁那筆，所以這個標籤出現與否就是那段有沒有跟上。
        """
        agent = SimpleNamespace(role="agent", tenant_ids={1}, username="amy")
        body = await self._body(agent)
        self.assertIn("檢索低分", body)
        self.assertNotIn("模型拒答", body,
                         "我家一筆模型拒答都沒有，這個標籤只可能來自隔壁")

    async def test_a_global_admin_still_sees_everything(self):
        """放寬只給全域 admin。少了這條，牆整個垮掉時上面幾條也會過。"""
        boss = SimpleNamespace(role="admin", tenant_ids=set(), username="boss")
        body = await self._body(boss)
        self.assertIn(self.MY_TEXT, body)
        self.assertIn(self.THEIR_TEXT, body)


class OnlyAnAdminCreatesABrandTests(unittest.IsolatedAsyncioTestCase):
    """建品牌是全域動作，不是品牌內的動作。

    **AUTHZ_EXEMPT 把 create_tenant 列為豁免，理由寫著「由 admin 角色檢查把關」，
    而在 2026-09-07 之前那個檢查並不存在。** 掃描器讀著一句假話放它過去，
    於是任何一個登入的客服都能建立新品牌——而建品牌決定的是「之後誰管得到什麼」。

    這一組的存在是為了讓那句豁免理由變成可以被驗證的東西：
    白名單上寫「由 X 把關」，就要有一條測試證明 X 真的在把關，
    否則下一次沒有人分得出「豁免」與「漏掉」。
    """

    def _app(self, actor):
        from fastapi import FastAPI

        app = FastAPI()
        app.include_router(admin.router)

        class _Pool:
            def acquire(self):  # pragma: no cover - 不該被走到
                raise AssertionError("被擋下的請求不該碰到資料庫")

        app.state.pool = _Pool()
        app.state.tenants = SimpleNamespace(all=lambda: [], load=lambda: None)
        return app

    async def _post(self, actor) -> int:
        import httpx

        app = self._app(actor)
        with patch.object(admin, "_authed", return_value=True), \
             patch.object(admin, "actor_from_token", return_value=actor):
            async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://ct.test", follow_redirects=False,
                    cookies={"csbot_admin": "x"}) as client:
                response = await client.post("/admin/tenants/create", data={
                    "slug": "brandnew", "name": "新品牌", "service_id": "1"})
        return response.status_code

    async def test_an_agent_cannot_create_a_brand(self):
        agent = SimpleNamespace(role="agent", tenant_ids={1}, username="amy")
        status = await self._post(agent)
        self.assertIn(status, (403, 401), (
            f"一般客服建品牌拿到 {status}——建品牌決定之後誰管得到什麼，"
            "不該是任何登入者都能做的事"))

    async def test_an_admin_gets_past_the_role_check(self):
        """反面：擋的是角色不是所有人。

        真的建立會走到資料庫，這裡的假 pool 會 raise AssertionError；
        走到那裡就證明角色這一關放行了——那正是這條要證明的事。
        """
        boss = SimpleNamespace(role="admin", tenant_ids=set(), username="boss")
        with self.assertRaises(AssertionError):
            await self._post(boss)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
