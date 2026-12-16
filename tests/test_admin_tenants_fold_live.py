"""品牌管理頁：每張品牌卡的表單收進 <details>，只有第一張預設展開（2026-09-07，密度）。

1320×760 實測：四個品牌各一張 1072px 的卡，一屏只看得到一個品牌；整頁 4746px。
而這一頁正是「營運內容」要去填的地方（招呼語、通知信箱、LINE 接線）——
填四個品牌要捲四屏，人會填到第二個就放棄。收合之後 1903px。

守三件事，用真資料庫、真請求、全域 admin 看三個品牌：
  1. 每張卡的表單都在 <details> 裡，而且**只有第一張 open**——全部收起來的話，
     一進頁面看不到任何表單長什麼樣；全部展開等於沒收。
  2. 收起來的那幾張，欄位仍然在頁面上（LINE 的 destination、招呼語）——
     details 是收合不是省略，表單送出時每個欄位都要在。
  3. 招呼語 textarea 是兩行起跳、會自己長高（field-sizing:content）。

沿用 tests/test_admin_brand_roster_wall_live.py 的資料：三個品牌、各自獨一無二的欄位值，
所以「第二、第三張的欄位還在頁面上」驗得出是哪一家的。
"""
import pathlib
import sys
import unittest
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_admin_brand_roster_wall_live import BrandRosterWallBase  # noqa: E402
from app.admin_auth import Actor  # noqa: E402


class TenantsPageFoldTests(BrandRosterWallBase):
    WHAT = "品牌管理頁的品牌卡收合（第一張開、其餘收、欄位不丟、textarea 自動長高）"
    PREFIX = "tenantfold"

    async def _page_as_admin(self) -> str:
        # 全域 admin 才看得到三張卡；品牌牆不是這一檔要驗的東西。
        self.actor = Actor(1, "root", "管理員", "admin", frozenset())
        response = await self.client.get("/admin/tenants")
        self.assertEqual(response.status_code, 200, response.text[:300])
        return response.text

    @staticmethod
    def _cards(text: str) -> int:
        """頁面上有幾張品牌卡＝幾個存檔表單。

        不寫死 3：隔離 schema 的 schema.sql 自帶一個 `default` 品牌，admin 看到的是
        三個測試品牌加它；哪天 seed 變了這裡也不該跟著紅。母體從頁面本身取。
        """
        return len(re.findall(r'action="/admin/tenants/\d+/save"', text))

    async def test_a_only_the_first_brand_card_is_open(self):
        """⚠️ 突變要打的那條：把 `' open' if index == 0` 改成永遠 open（或永遠不 open），這裡必須紅。"""
        text = await self._page_as_admin()
        n = self._cards(text)
        self.assertGreaterEqual(n, 3, "三個測試品牌至少要有三張卡")
        folds = re.findall(r"<details class=\"ticket-log brand-fold\"( open)?>", text)
        self.assertEqual(len(folds), n, f"{n} 張品牌卡應該有 {n} 張收合區，實際 {len(folds)}")
        self.assertEqual(sum(1 for f in folds if f == " open"), 1,
                         "只有第一張該預設展開：全收看不到表單長什麼樣、全開等於沒收")
        self.assertEqual(folds[0], " open", "預設展開的要是第一張")

    async def test_b_collapsed_cards_still_carry_every_field(self):
        """收合不是省略：隔壁品牌的 LINE destination 與招呼語仍在頁面上，只是折著。"""
        text = await self._page_as_admin()
        n = self._cards(text)
        self.assertIn(self.their_line_destination, text)
        self.assertIn(self.their_welcome, text)
        self.assertEqual(text.count('name="welcome_text"'), n,
                         "每張卡都要有招呼語欄位，收合不能把欄位收掉")

    async def test_d_open_query_expands_that_card_and_folds_the_rest(self):
        """`?brand=<slug>`：總覽的「品牌設定」、上線檢查表的「去填」都這樣帶人過來。

        兩面都驗：指定那張 open，**其餘含原本預設開的第一張都 closed**。
        只驗前半的話，「全部展開」也能過。
        ⚠️ 突變要打的那條：把 `is_open` 退回 `index == 0`（忽略 open）——這裡必須紅。
        """
        self.actor = Actor(1, "root", "管理員", "admin", frozenset())
        response = await self.client.get(f"/admin/tenants?brand={self.their_slug}")
        self.assertEqual(response.status_code, 200, response.text[:300])
        text = response.text
        cards = re.findall(r'<div class="card" id="([^"]+)">.*?'
                           r'<details class="ticket-log brand-fold"( open)?>', text, re.S)
        self.assertEqual(len(cards), self._cards(text), "每張品牌卡都要配到一個收合區")
        self.assertNotEqual(cards[0][0], self.their_slug,
                            "要驗得出『預設開的第一張被收起來』，指定的不能剛好就是第一張")
        self.assertEqual([slug for slug, flag in cards if flag == " open"], [self.their_slug],
                         "只有被指名的那張該開；其他的（含第一張）都要收")

    async def test_e_unknown_open_slug_falls_back_to_first_card(self):
        """打錯 slug（或指到看不到的品牌）不該變成全收——那樣一進頁面一張表單都看不到。"""
        self.actor = Actor(1, "root", "管理員", "admin", frozenset())
        response = await self.client.get("/admin/tenants?brand=no-such-brand")
        folds = re.findall(r"<details class=\"ticket-log brand-fold\"( open)?>", response.text)
        self.assertEqual(sum(1 for f in folds if f == " open"), 1)
        self.assertEqual(folds[0], " open")

    async def test_c_welcome_textarea_starts_short_and_grows(self):
        text = await self._page_as_admin()
        n = self._cards(text)
        self.assertEqual(text.count('<textarea name="welcome_text" rows="2"'), n)
        self.assertIn("field-sizing:content", text)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
