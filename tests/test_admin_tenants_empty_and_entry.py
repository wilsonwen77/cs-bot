"""品牌管理頁：建立品牌那張卡要能用，而且不給按不動的人看。

這一刀修兩件事，第二件是修第一件的時候撞到的。

一、假出口（2026-09-07）
   今早之前  「新增品牌」表單人人看得到、**人人按得動** —— 真的權限洞。
             （test_admin_tenant_authorization.py 的 AUTHZ_EXEMPT 把 create_tenant
             列為豁免，理由寫著「由 admin 角色檢查把關」，而那個檢查當時不存在。）
   今早之後  補上 `if actor.role != "admin": return _forbidden()`。洞補好了，
             **畫面留在原地** —— 洞變成假出口：非管理員填完整張表單、按下建立，
             拿到 403。後端拒絕得對、前端印的東西也沒壞，兩邊各自都「正確」，
             所以沒有任何既有測試會紅。修一半比不修更難發現。

二、那張表單連管理員也送不出去
   `block()` 回傳的是 f-string，所以品牌卡裡的 `{service_options(r['service_id'])}`
   會展開；而建立卡是接在後面的**普通字串**，於是 `{service_options(None)}`
   被當成字面文字送到瀏覽器：`<select name="service_id" required>` 裡一個 <option>
   都沒有，而它是 required。**管理員按下「建立」也建不出品牌。**
   兩處只差一個 `f`，而壞掉的那一處看起來跟好的那一處一模一樣。

三條測試寫成三個獨立方法，不是一條裡三組斷言：斷言是循序的，第一條紅了後面
就不執行，那會讓其中一件的失敗遮住另一件的證明力。
"""
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_admin_brand_roster_wall_live import BrandRosterWallBase  # noqa: E402
from app.admin_auth import Actor  # noqa: E402

CREATE_FORM = 'action="/admin/tenants/create"'


def _card_containing(body: str, needle: str) -> str:
    """把含有 needle 的那張 <div class="card"> 挖出來。

    整頁去斷言「這裡不該有某個連結」是沒有意義的：側邊導覽列每一頁都印
    /admin/accounts、/admin/tenants 等等，所以整頁永遠含有它們。
    要問的是「**這張卡**有沒有生出那個連結」。
    """
    at = body.index(needle)
    # 這一頁兩種引號都有：品牌卡是 f-string 裡的 <div class="card">，
    # 空狀態那幾張是接在後面的字串、用單引號 <div class='card'>。
    # 只找一種會在另一種上拋 ValueError——而那個錯誤看起來像「測試壞了」，
    # 不像「我找錯了引號」。
    starts = [body.rfind(m, 0, at) for m in ('<div class="card"', "<div class='card'")]
    start = max(starts)
    if start < 0:
        raise AssertionError(f"找不到包住 {needle!r} 的那張卡片——切片方式錯了，不是頁面錯了")
    ends = [e for e in (body.find(m, at) for m in ('<div class="card"', "<div class='card'")) if e != -1]
    return body[start:min(ends) if ends else len(body)]


class TenantsPageEntryTests(BrandRosterWallBase):
    WHAT = "品牌管理頁的建立入口（表單要能用、且不給按不動的人看）"
    PREFIX = "tenantentry"

    ADMIN = Actor(1, "root", "管理員", "admin", frozenset())
    NOBODY = Actor(8, "nobody", "沒有品牌的人", "agent", frozenset())

    async def _body_as(self, actor: Actor) -> str:
        self.actor = actor
        response = await self.client.get("/admin/tenants")
        self.assertEqual(response.status_code, 200, response.text[:300])
        return response.text

    async def test_the_create_form_actually_offers_services_to_choose(self):
        """那張表單原本印出 `{service_options(None)}` 這串字，不是選項。

        select 是 required 而裡面一個 option 都沒有，所以按下建立什麼都不會發生。
        兩處只差一個 f 前綴：品牌卡那處在 f-string 裡（會展開），建立卡這處
        接在普通字串後面（不會）。**壞掉的那一處看起來跟好的那一處一模一樣。**
        """
        body = await self._body_as(self.ADMIN)

        # 正對照先跑，只守它自己那件事：這張表單真的渲染出來了。
        self.assertIn(CREATE_FORM, body, "建立表單根本沒渲染，下面的斷言不算數")

        self.assertNotIn("service_options(None)", body,
                         "服務下拉印出了程式碼字面值——那個 select 裡沒有任何選項，"
                         "而它是 required，所以管理員也建不了品牌")
        self.assertIn("<option value=", body,
                      "服務下拉一個選項都沒有，required 的欄位選不到值")

    async def test_a_non_admin_is_not_offered_a_form_that_would_refuse_them(self):
        body = await self._body_as(self.NOBODY)

        # 正對照：那一格真的渲染了。少了它，一個整頁沒出來的回應也會通過
        # 下面那句 assertNotIn。
        self.assertIn("只有管理員能建立品牌", body,
                      "那一格根本沒渲染出來，下面那句「沒有表單」不算數")

        self.assertNotIn(CREATE_FORM, body,
                         "非管理員看得到建立表單，但 create_tenant 會回 403——"
                         "看得到卻按不動的入口，比沒有入口更難查")

        # 防「補過頭」：accounts_page 開頭就是
        # `if actor.role != "admin": return _forbidden()`，把「帳號與稽核」
        # 做成連結就是在修假出口的同一段程式裡造一個新的。
        # 這句與下面「管理員仍拿得到表單」對稱：那條防刪過頭，這條防補過頭。
        #
        # 範圍限縮到那張卡，不是整頁——側邊導覽列每一頁都印
        # `<a href="/admin/accounts">帳號與稽核</a>`（admin.py 的 nav-group，
        # 沒有依角色過濾），拿整頁去斷言會**永遠紅**。
        # 導覽列本身把 admin 專屬頁列給所有人看，那是同一族的另一個案子，
        # 範圍比這一刀大得多，另案處理（B14）。
        card = _card_containing(body, "只有管理員能建立品牌")
        self.assertNotIn('href="/admin/accounts"', card,
                         "「帳號與稽核」只有管理員開得了，做成連結就是新的假出口")

    async def test_an_admin_still_gets_the_form(self):
        """防刪過頭。

        只驗「非管理員拿不到」的話，一個把整張卡片刪光的實作也會通過——
        那會讓管理員也建不了品牌，是比原本的假出口更嚴重的迴歸。
        """
        body = await self._body_as(self.ADMIN)
        self.assertIn(CREATE_FORM, body, "管理員也拿不到建立表單了")

    async def test_the_empty_state_tells_a_non_admin_why_it_is_empty(self):
        """空狀態要說出「為什麼是空的」，而兩種人的原因不同。

        非管理員的空狀態不能寫「用下面的表單建立第一個」——他沒有那張表單。
        兩種人共用一句話，會讓其中一種人去做他做不到的事。
        """
        body = await self._body_as(self.NOBODY)
        self.assertIn("還沒有被授權任何品牌", body)
        # 用「不是故障」而不是我原本寫的「不是頁面壞掉」：
        # tests/test_admin_humane_states.py 已經有一條契約，要求每個含
        # 「沒有被授權」的空狀態都出現「不是故障」這四個字。那是全站共用的詞彙，
        # 目的是讓所有權限造成的空清單講同一句話——**我的措辭沒有比較好到值得
        # 讓這一頁自成一格**。（我第一版寫成自己的講法，那條既有測試當場紅了。）
        self.assertIn("不是故障", body,
                      "空白畫面與壞掉的畫面長得一樣，要直接講出來")

        # 交叉：有品牌的管理員不該看到那句話。少了它，一個無條件印出那句話的
        # 實作也會通過上面兩句。
        admin_body = await self._body_as(self.ADMIN)
        self.assertNotIn("還沒有被授權任何品牌", admin_body)


class KnowledgePageEntryTests(BrandRosterWallBase):
    """回答修訂頁：同一族的第二處（app/admin.py:3627），2026-09-07 由另一個 session 掃出來。

    住在這個檔而不是自己開一支，理由是**同一組 fixture、同一個零授權 actor**：
    那個人是這一族所有頁面的共同輸入。分成兩支要各起一次 schema，而這個 repo
    起一次要三到五分鐘。檔名寫的是 tenants，這一點在下面的 WHAT 補上。

    它補的是那個 session 明說沒做的一步：他是讀原始碼推論出 3627 會壞
    （3548 的 allowed、3570 的 options、進頁只有 _authed），**沒有用零授權帳號
    真的打開過那一頁**。原始碼推論說得出「應該會這樣」，說不出「真的這樣」。
    """

    WHAT = "回答修訂頁不給零授權的人一張填不了的必填下拉"
    PREFIX = "knowledgeentry"

    # 這一頁會讀 knowledge_change_requests，而核心遷移清單裡沒有 sql/009。
    # 加在這裡而不是加進 CORE_MIGRATIONS：schema 是每一條測試各建一次，
    # 而全庫有 51 支檔用同一個 base——加進核心等於讓那 51 支的每一條測試
    # 都多建一張與它們無關的表。用 EXTRA_MIGRATIONS 的代價只有這個類別付。
    # （db_isolated_schema.py:144 的說明拿來當例子的正是這一支。）
    EXTRA_MIGRATIONS = ("009-knowledge-change-workflow.sql",)

    NOBODY = Actor(9, "nobody2", "沒有品牌的人", "agent", frozenset())

    async def test_a_person_authorised_for_nothing_gets_an_empty_state_not_a_dead_form(self):
        self.actor = self.NOBODY
        response = await self.client.get("/admin/knowledge")
        self.assertEqual(response.status_code, 200, response.text[:300])
        body = response.text

        # 正對照先跑，只守它自己那件事：這一頁真的渲染了那張空狀態卡。
        self.assertIn("還沒有被授權任何品牌", body,
                      "空狀態沒渲染出來，下面那句「沒有表單」不算數")
        self.assertIn("不是故障", body)

        # 真正要擋的：一個 required 卻沒有任何 option 的下拉。
        self.assertNotIn('name="tenant_id" required', body,
                         "零授權的人還是拿到那個必填品牌下拉——它一個選項都沒有，"
                         "瀏覽器會擋在送出之前，所以連錯誤訊息都不會有")
        self.assertNotIn('action="/admin/knowledge/propose"', body,
                         "整張提案表單還在——送出去 propose 的 _allowed 也會回 403")

    async def test_someone_with_a_brand_still_gets_the_form(self):
        """防刪過頭：只驗「零授權的人拿不到」的話，把整張表單刪掉也會通過。"""
        self.actor = Actor(1, "root", "管理員", "admin", frozenset())
        response = await self.client.get("/admin/knowledge")
        self.assertEqual(response.status_code, 200, response.text[:300])
        self.assertIn('action="/admin/knowledge/propose"', response.text,
                      "有品牌的人也拿不到提案表單了")


# 沒有測試涵蓋的一格（刻意留白，不用假物件補）：
#
#   「管理員但一個品牌都沒有」的空狀態（「還沒有任何品牌」那句）。
#
# 這個 base 在 setUp 就建了三個品牌，而管理員的 scope 是 None（看得到全部），
# 所以在這組 fixture 裡管理員永遠不會是零品牌。要驗它得另外準備一個空 schema，
# 或把 conn.fetch 換成回空清單的假物件——後者只會證明那一行程式跑得起來，
# 不會證明那一頁在真的沒有品牌時長什麼樣。
#
# 所以這一格是**已知未驗**，不是已驗通過。它的實際風險低（只有全新安裝會遇到），
# 但風險低不等於驗過了。


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
