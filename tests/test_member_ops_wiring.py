"""接線測試：新蓋的東西有沒有真的接到系統上。

會員、分眾、群發、表單這幾個模組各自都有完整測試，而且全綠。但那些測試
證明的是「模組本身是對的」，不是「模組有被用到」。這兩件事差很遠——
一個沒有人呼叫的正確函式，跟一段不存在的程式碼，對顧客來說一模一樣。

這個檔案專門測後者，而且刻意只測「接線」這一件事：

    路由掛上去了嗎？側欄找得到嗎？寫入端點有沒有被緊急權杖繞過？
    postback 有沒有真的被處理？表單送出有沒有真的寫進事件流？

會有這個檔案，是因為 2026-09-04 這一輪的代理群交付了七個模組、上百個
綠燈測試，而其中三個函式的呼叫端數量是 0。測試全綠而功能不存在，
是這個專案最容易發生也最難察覺的那種假完成。
"""
from __future__ import annotations

import ast
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import sidebar_render  # noqa: E402  側欄的渲染結果，不是原始碼字串
from app import admin  # noqa: E402

LINE_SOURCE = (ROOT / "app" / "channels" / "line_channel.py").read_text(encoding="utf-8")
FORMS_SOURCE = (ROOT / "app" / "forms.py").read_text(encoding="utf-8")


class RoutesAreActuallyMountedTests(unittest.TestCase):
    """頁面寫好了不等於進得去。這裡問的是 FastAPI 認不認得這些網址。"""

    @classmethod
    def setUpClass(cls):
        from app.main import app

        # 用 OpenAPI 而不是走訪 app.routes：這個版本的 FastAPI 把 include_router
        # 的內容包成 _IncludedRouter 延後展開，直接數 app.routes 會數到 0，
        # 看起來像「沒掛上」——我自己就先被騙過一次。
        cls.paths = set(app.openapi()["paths"])

    def test_the_member_pages_are_reachable(self):
        for path in ("/admin/members", "/admin/members/{member_id}",
                     "/admin/brands", "/admin/forms"):
            self.assertIn(path, self.paths, f"{path} 沒掛上，後台點不到")

    def test_the_campaign_pages_are_reachable(self):
        for path in ("/admin/campaigns", "/admin/campaigns/new",
                     "/admin/campaigns/{campaign_id}",
                     "/admin/campaigns/{campaign_id}/approve",
                     "/admin/campaigns/{campaign_id}/dry-run"):
            self.assertIn(path, self.paths, f"{path} 沒掛上，群發流程會斷在這裡")

    def test_the_existing_pages_still_answer(self):
        # 新路由與舊路由共用 /admin 前綴。掛載順序錯了會蓋掉既有頁面，
        # 而那是「原本會動的東西壞掉」，比新功能沒接上嚴重得多。
        for path in ("/admin/handoffs", "/admin/knowledge", "/admin/customers",
                     "/admin/conversations", "/admin/tenants"):
            self.assertIn(path, self.paths, f"{path} 不見了——新路由蓋掉了舊頁面")


class NavigationTests(unittest.TestCase):
    """做得到不等於找得到。沒有側欄入口的頁面，等於只有我知道它存在。

    2026-09-08 這一組原本比對 `app/admin.py` 的原始碼字串。側欄改由
    `_nav_html()` 依資料結構產生之後，那種問法鎖住的變成「側欄用哪種寫法」，
    於是十條同時假紅、而側欄本身好好的。改成問渲染結果（`sidebar_render`）。

    **同一次改動裡，這個檔有一條會從假紅變成真紅**：原本的必須清單包含
    campaigns 與 forms，而它們是 團隊 2026-09-08「行銷功能暫時不開放」
    指示下被藏起來的。照同一個模子改它會變綠，**而那個綠是錯的**——
    它會把「十個頁面被刻意藏起來」這件事一起蓋掉。所以拆成兩條：
    該在的要在，被藏的要證明它是「藏」不是「掉了」。
    """

    def test_the_sidebar_offers_the_new_pages(self):
        nav = sidebar_render.sidebar_html()
        for href in ("/admin/members", "/admin/brands"):
            self.assertIn(f'href="{href}"', nav,
                          f"側欄沒有 {href} 的入口，使用者只能用背網址的方式進去")

    def test_marketing_pages_are_hidden_on_purpose_not_lost(self):
        """行銷功能暫不列出——但必須是「藏起來」，不是「接線掉了」。

        這兩件事在畫面上一模一樣：側欄都沒有那個連結。分辨它們的唯一方式
        是看那些頁還在不在功能表裡。所以這條同時斷言兩件事：

          1. 它們確實不在側欄  → 產品決定真的生效了
          2. 它們仍在 ADMIN_FEATURES 裡 → 是藏，不是刪

        第 2 點就是復原保證：清空 `HIDDEN_HREFS` 全部回來，不必找回被刪掉的碼。
        少了第 2 點，把整個 ADMIN_FEATURES 刪光也會讓第 1 點通過。
        """
        hidden = admin.HIDDEN_HREFS
        self.assertTrue(hidden, "沒有任何隱藏項時這條是空斷言，先確認母體")
        known = {h for _g, items in admin.ADMIN_FEATURES for _n, _d, h, _r in items}
        nav = sidebar_render.sidebar_html()
        # 原本只抽兩個樣本（campaigns、forms）。2026-09-18 forms 依 E-8 放出（入口測試在 test_admin_feature_map），
        # 只剩一個樣本太薄（Grok 階段 3 審 Minor），改成逐一檢查目前每一個隱藏項。
        for href in sorted(hidden):
            with self.subTest(href=href):
                self.assertIn(href, hidden,
                              f"{href} 不在 HIDDEN_HREFS——這條測試的前提變了")
                self.assertNotIn(f'href="{href}"', nav,
                                 f"{href} 說要藏卻仍出現在側欄")
                self.assertIn(href, known,
                              f"{href} 從功能表整個消失了——那是刪掉不是藏起來，"
                              f"復原時找不回來")


class EmergencyTokenCannotSendTests(unittest.TestCase):
    """緊急權杖是救援鑰匙，不是行銷工具。

    群發送出去收不回來，而輕用量方案每月 200 則不可加購；貼標則等同在
    編輯下一次群發的收件人。這兩件事都必須由具名帳號做，出事才追得到人。
    """

    def test_sending_and_tagging_are_denied(self):
        probes = (
            "/admin/campaigns/12/approve",
            "/admin/campaigns/12/dry-run",
            "/admin/campaigns/create",
            "/admin/members/8/tags",
            "/admin/members/8/tags/vip/remove",
        )
        for path in probes:
            self.assertTrue(
                path.startswith(admin.EMERGENCY_ADMIN_DENIED),
                f"{path} 竟然允許緊急權杖操作——那把鑰匙就能用它發訊息給顧客了",
            )

    def test_looking_is_still_allowed(self):
        # 中介層只擋 POST，所以看得到；救援時看不到現況就修不了東西。
        # 這裡順便釘住「列表頁沒有被前綴誤傷」——/admin/members 不帶斜線。
        for path in ("/admin/members", "/admin/campaigns", "/admin/brands"):
            self.assertFalse(path.startswith(admin.EMERGENCY_ADMIN_DENIED),
                             f"{path} 是唯讀頁面，不該被擋")


class EventsHaveCallersTests(unittest.TestCase):
    """三個事件函式的呼叫端數量必須大於 0。

    這是代理自己標出來的紅字殘留：函式寫好了、測試全綠了，但零呼叫端，
    所以實際事件產生量是 0。用讀原始碼的方式釘住，是因為「有沒有人呼叫」
    這件事沒辦法用單元測試證明——單元測試正是那個唯一的呼叫端。
    """

    def test_line_postback_is_handled_at_all(self):
        """在這之前 postback 是靜默的：事件到了、迴圈略過、訊號丟掉。

        **第一版有洞，實測抓到的。** 它只檢查 `record_menu_click` 這個字
        有沒有出現在檔案裡——而那個字也出現在 `_record_menu_click` 這個
        輔助函式的定義上。把真正的呼叫換成別的事件型別，測試照樣全綠：
        選單點擊被記成了表單送出，而分眾條件從此挑錯人。

        現在看的是 `_record_menu_click` 這支輔助函式**自己呼叫了什麼**——
        它是 postback 唯一的處理路徑，記錯型別就會在這裡現形。
        """
        self.assertIn('event.get("type") == "postback"', LINE_SOURCE,
                      "圖文選單與卡片按鈕的點擊仍然被丟掉")

        helper = next(
            (node for node in ast.walk(ast.parse(LINE_SOURCE))
             if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
             and node.name == "_record_menu_click"),
            None)
        self.assertIsNotNone(helper, "postback 的處理函式不見了")

        called = {
            node.func.attr
            for node in ast.walk(helper)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        }
        self.assertIn("record_menu_click", called,
                      f"postback 記成了別的事件型別，實際呼叫的是：{sorted(called)}")

    def test_form_submission_writes_a_member_event(self):
        self.assertIn("record_form_submit", FORMS_SOURCE,
                      "表單填完了，會員時間軸上卻什麼都沒有")

    def test_the_push_event_is_written_when_a_campaign_sends(self):
        sender = (ROOT / "app" / "broadcast_sender.py").read_text(encoding="utf-8")
        self.assertIn("members.PUSH", sender,
                      "推播沒有留下事件，疲勞控制之後會看不到自己發過什麼")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
