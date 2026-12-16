"""空狀態叫人去的地方，要真的建得出那個東西（2026-09-06，B）。

`test_empty_state_links.py` 守的是「連結指得到嗎」（不是 404）。這裡再往前一步：
**指到的頁面能不能建東西。** 「請洽工程師」「用程式建立」那類話的實質內容就是
「這一頁只能看、不能建」——文案怎麼換句話說都一樣，所以不比對文案，看路由：
那個連結的前綴底下要有至少一條 POST。

為什麼不做成文案比對：`test_guard_quality` 會擋，而且該擋——下一個人把「用程式建立」
改成「請洽工程師」就繞過去了，而使用者拿到的還是同一個死路。

掃描器沿用 `test_empty_state_links._empty_state_links()`，不另寫一份：兩份正則遲早漂移，
到時候一份說有空狀態、一份說沒有，沒有人知道該信哪個。
"""
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_empty_state_links import _empty_state_links  # noqa: E402

# 這些頁面本來就只是「去看」而不是「去建」，空狀態指過去是對的：
# 「這裡沒資料，去那裡看看」跟「這裡還沒建，去那裡建」是兩種空狀態，只有後者要能建。
# 加一項要能講出為什麼那一頁不需要建立能力——這跟 REACHABLE_ELSEWHERE 是同一種紀律：
# 登記本身逼人想一次，而不是讓一個新的唯讀死路安靜地混進來。
VIEW_ONLY_OK = {
    "/admin": "總覽，本來就是看的",
    "/admin/reports": "報表：看營運數字，沒有東西可建",
    "/admin/usage": "使用量：看額度與成本",
    "/admin/customer-summary": "今日顧客摘要：看留言彙總，資料來自顧客",
    # 2026-10-19 團隊：/admin/conversations/{id}/reply 加入後、對話頁已能
    # 回覆並隱式建工單、不再是「唯讀頁」。移出白名單。
    "/admin/customers": "顧客工作表：看留言並接手，資料來自顧客",
    "/admin/gaps": "知識缺口：看答不出的問題；補答案在回答修訂那一頁",
}


def _prefix_of(href: str) -> str:
    """去填的頁若是 `/xxx/new` 這種建立頁，建立的 POST 在它上一層。"""
    return href.rsplit("/", 1)[0] if href.endswith("/new") else href


class EmptyStatesLeadSomewhereYouCanCreateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from app.main import app

        # 同 test_empty_state_links：用 OpenAPI，這版 FastAPI 的 app.routes 看不到掛進來的 router。
        cls.paths = app.openapi()["paths"]

    def _can_create_under(self, prefix: str) -> bool:
        return any(path.startswith(prefix + "/") and "post" in methods
                   for path, methods in self.paths.items())

    def test_the_scanner_still_finds_links(self):
        # 掃描器對不上寫法時，下面那條會變成一句永遠成立的空話。
        self.assertGreaterEqual(len(_empty_state_links()), 3)

    def test_every_empty_state_link_lands_where_something_can_be_created(self):
        """⚠️ 突變要打的那條：把某個空狀態的連結改指到一個唯讀頁（例如 /admin/usage），這裡必須紅。"""
        dead_ends = []
        for name, href in _empty_state_links():
            if href in VIEW_ONLY_OK:
                continue
            prefix = _prefix_of(href)
            if not self._can_create_under(prefix):
                dead_ends.append(f"{name} → {href}（{prefix}/ 底下沒有任何 POST）")
        self.assertEqual(dead_ends, [], (
            "這些空狀態把人導去一個只能看、不能建的頁面——那跟「請洽工程師」是同一件事：\n  "
            + "\n  ".join(dead_ends)))

    def test_view_only_whitelist_really_has_nothing_to_create(self):
        """反向斷言：登記成「只是去看」的頁，底下真的沒有東西可建。

        沒有這條，白名單就是一張任何人都能把死路塞進去的通行證——把 /admin/tenants
        加進去、再把空狀態連過去，上面那條就不看它了。
        ⚠️ 突變要打的那條：把一個建得出東西的頁（例如 /admin/tenants）加進 VIEW_ONLY_OK，
        這裡必須紅。

        根 `/admin` 另判：整個後台都掛在 /admin/ 底下，用「前綴底下有沒有 POST」判它
        永遠會紅——那不是根能建東西，是所有能建東西的頁都在它底下。根真正該守的是
        它自己這條路徑只有 GET。
        """
        wrongly_listed = []
        for href in VIEW_ONLY_OK:
            if href == "/admin":
                if "post" in self.paths.get("/admin", {}):
                    wrongly_listed.append("/admin（根本身收 POST）")
                continue
            if self._can_create_under(href):
                wrongly_listed.append(f"{href}（{href}/ 底下有 POST，不是唯讀頁）")
        self.assertEqual(wrongly_listed, [], (
            "這些頁登記成「只是去看」，可是底下建得出東西——白名單登記錯了，"
            "空狀態指過去到底該不該能建，要重新想：\n  " + "\n  ".join(wrongly_listed)))

    # 刻意**沒有**一條「每個空狀態都要有出口」的測試。
    #
    # 2026-09-06 差點寫了一條：「你還沒有被授權任何品牌」這一類空狀態都要給
    # 「帳號與稽核」的連結。查了才發現 /admin/accounts 只有 admin 開得了
    # （admin.py: `if actor.role != "admin": return _forbidden()`），而看到那句話的人
    # **正是沒被授權的人**——連結按下去是 403。那是假出口，比沒有出口更糟：
    # 它把「你要等管理員」變成「你按錯了」。
    #
    # 所以判準只有一條：**有連結的話，它指到的地方要建得出東西**；
    # 沒有連結是合法的，前提是那一格說得出為什麼（「請管理員…」就是理由）。
    # 逼每個空狀態長出一個連結，製造出來的會是假出口。


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
