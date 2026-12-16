"""每一個後台頁面，人找不找得到。

這個專案反覆發生同一件事：功能做好、路由掛上、測試全綠，然後沒有人碰得到。
今天已經抓到三次——對帳頁被路由順序吃掉、商品卡沒有後台、中獎名單沒有按鈕。
前兩次是偶然發現的，第三次是因為我特地去數。這個檔案把「特地去數」
變成每次都會跑的一條測試。

## 為什麼要有例外清單而不是「每一頁都要有側欄連結」

有些網址本來就不該出現在側欄：

    子頁面   從它的首頁按進去（生日名單、建立群發），側欄放上去只會變長。
    內部 API 給前端輪詢用的（未接手工單數、客服在線狀態），不是給人看的頁面。
    流程頁   系統在該出現的時候自己導過去（強制改密碼）。
    下載     從它所屬的頁面按下去（知識範本）。

所以規則是「不在側欄的，必須在這張清單上，而且要寫明從哪裡進得去」。
新頁面不寫理由就進不了清單，那正是這條測試要製造的摩擦——
今天漏掉的稽核查詢頁，就是因為沒有任何東西逼人回答「這一頁從哪裡進去」。
"""
import pathlib
import re
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# 不在側欄、但有其他入口的頁面。值是「從哪裡進得去」——
# 寫出來是為了讓下一個人能驗證它，而不是只能相信這張清單。
REACHABLE_ELSEWHERE = {
    "/admin/birthdays/greetings": "生日首頁的「看祝福名單」按鈕",
    "/admin/campaigns/new": "分眾群發頁的「建立新群發」按鈕",
    "/admin/change-password": "首次登入與強制改密碼時由系統導向",
    "/admin/handoffs/open-count": "內部 API：側欄徽章輪詢用，不是頁面",
    "/admin/knowledge-import/template": "匯入知識頁的「下載範本檔」連結",
    # 同一頁的「下載知識庫 CSV」。跟範本檔同一族：它是那一頁的附屬動作，
    # 側欄多一條「匯出知識庫」只會讓人以為那是另一個地方。
    # 已知限度（2026-09-08 落地時就知道，不是後來才發現）：匯入頁的 _guard
    # 只放行 admin，所以**今天只有管理員按得到這顆鈕**。端點自己仍然照品牌牆
    # 過濾，那是防禦縱深——哪天那一頁對主管開放，權限不必跟著改一次。
    "/admin/knowledge-import/export.csv": "匯入知識頁的「下載知識庫 CSV」連結（目前只有 admin 進得了那一頁）",
    "/admin/presence/tenants": "內部 API：客服在線狀態，不是頁面",
    "/admin/logout": "側欄與頁首的登出",
    # /admin/login 的 GET 是為了「使用者把這網址收進書籤或網址列自動補全直接點」準備的：
    # 日常應從 /admin 進入，但實測有人直接 GET /admin/login，會撞 FastAPI 預設 405
    # 回 JSON，瀏覽器讀起來像服務掛了（團隊 2026-10-14 回報）。POST 契約未動。
    # 側欄不需要連過去（已登入就看不到登入頁；未登入時 /admin 本身就會吐 _login_page）。
    "/admin/login": "瀏覽器書籤或網址列直接 GET 時顯示登入表單（和 /admin 未登入時相同；POST 契約未動）",

    # 2026-09-08：側欄改成量渲染之後，這三個才被誠實地報出來——
    # 之前掃描器讀原始碼，把所有 href 都算成「側欄有」，包含頁面內的按鈕。
    # 換句話說**它們一直都不在側欄上，只是舊掃描器看不出差別**。
    "/admin/customer-summary.csv": "今日顧客摘要頁的「下載今日 CSV」按鈕（admin.py:3319、:3362）",
    "/admin/reports.csv": "日週月報表頁每個資料集旁的下載連結（admin.py:2452）",
    # 建立標籤與建立表單的唯一入口。它不在側欄上，但標籤管理頁的空狀態與
    # 「建立新標籤」按鈕都指過去（admin_members.py:728、:754、:1088、:1513）。
    # ⚠️ 這一格值得盯著：**「標籤管理」在側欄上，而它不能建標籤**；
    # 能建的這一頁不在側欄上。使用者要先走到管理頁、看到空狀態、才找得到建立的地方。
    # 那不是壞掉，但它是「入口藏在另一個頁面的空狀態裡」——
    # 空狀態一旦被改寫或那顆按鈕被拿掉，這一頁就真的沒有人找得到了，
    # 而這條例外會讓掃描器繼續說它有入口。
    "/admin/form-setup": "標籤管理頁的空狀態與「建立新標籤」按鈕（admin_members.py:728、:754）",
}


def _sidebar_links() -> set[str]:
    """後台原始碼裡寫死的 /admin 連結。

    排除路徑含有 `{` 的：那些是 f-string 樣板（`/admin/media/{row['id']}`），
    在原始碼裡看起來像網址，實際上要等到執行時才知道指向哪裡。
    把它們當成連結來比對，得到的是「側欄連到 /admin/media/{row[」這種
    看不懂的結論——而看不懂的失敗訊息會被當成雜訊忽略，
    然後這條測試就失去意義了。

    **2026-09-06 這條掃描器漏掉了一個真的存在的入口。** 報表匯出鈕寫成
    `href='/admin/reports.csv?dataset={dataset}&period={period}'`，於是被
    漏掉兩次：單引號沒被認、問號後面的查詢字串把 `{` 帶進了比對。
    結果測試說「這一頁沒有人找得到」，而畫面上那顆按鈕就在那裡。

    掃描器誤報一次，下一個人就學會不信它。所以現在：兩種引號都認，
    先切掉查詢字串再判斷樣板——因為決定「進不進得去」的是路徑，
    不是後面帶了什麼參數。

    2026-09-08：**它第二次誤報了，原因是新的。**側欄從一段寫死的 HTML 改成由
    `_nav_html()` 依資料結構產生，於是 `admin.py` 的原始碼裡再也沒有那些 href，
    掃描器一口氣把 22 個頁面報成「沒有人找得到」——**而它們全都在側欄上**。

    所以改掃**渲染結果**。上面那段講的是「誤報一次就沒人信它」，
    而讓它誤報的根本原因一直是同一個：**它問的是原始碼長什麼樣，
    不是使用者看得到什麼。**換掉問法之後，重構側欄不會再讓它假紅。
    """
    from sidebar_render import sidebar_html
    nav = sidebar_html()
    paths = (raw.split("?")[0]
             for raw in re.findall(r"""href=["']([^"'#]*)""", nav))
    return {
        link for link in paths
        if link.startswith("/admin") and "{" not in link
    }


def _admin_pages() -> set[str]:
    from app.main import app
    return {
        path for path, spec in app.openapi()["paths"].items()
        if path.startswith("/admin") and "get" in spec and "{" not in path
    }


class ReachabilityTests(unittest.TestCase):
    def test_every_admin_page_can_be_found(self):
        """在側欄，或在例外清單上並寫明從哪裡進去。兩者皆非就是找不到。

        2026-09-08 起還有第三種：**依產品決定刻意隱藏**（`admin.HIDDEN_HREFS`）。
        那不是「找不到」，是「現在不給看」——團隊 指示行銷功能暫時不開放。

        為什麼扣掉它們而不是列進 REACHABLE_ELSEWHERE：那份清單要寫「從哪裡進得去」，
        而這十頁的答案是「哪裡都進不去，這是刻意的」。硬寫一個入口進去會是假的。

        **扣掉之後這條測試對它們就完全沉默了**，所以隱藏本身要另一條測試看著——
        `test_member_ops_wiring::test_marketing_pages_are_hidden_on_purpose_not_lost`
        釘住「它們仍在 ADMIN_FEATURES 裡」，因為**「藏起來」和「刪掉」在畫面上一模一樣**，
        側欄都沒有那條連結。清空 HIDDEN_HREFS 就全部回來，不必找回被刪掉的碼。
        """
        from app import admin
        unreachable = sorted(
            _admin_pages() - _sidebar_links() - set(REACHABLE_ELSEWHERE)
            - set(admin.HIDDEN_HREFS))
        self.assertEqual(unreachable, [], (
            "這幾頁沒有任何入口——掛上了但沒有人找得到。"
            "請加側欄連結，或加進 REACHABLE_ELSEWHERE 並寫明從哪裡進得去："
            f"{unreachable}"))

    def test_the_exception_list_has_no_stale_entries(self):
        """清單上的頁面若已經不存在，那一行就變成一句沒有人會驗證的話。

        比「漏掉一頁」輕，但同一種病：說明與實際不符，而說明看起來很有信心。
        """
        pages = _admin_pages()
        stale = sorted(p for p in REACHABLE_ELSEWHERE if p not in pages)
        self.assertEqual(stale, [], f"例外清單上有已經不存在的頁面：{stale}")

    def test_every_exception_says_where_to_find_it(self):
        for path, where in REACHABLE_ELSEWHERE.items():
            self.assertTrue(where.strip(),
                            f"{path} 在例外清單上卻沒寫從哪裡進去")

    def test_the_sidebar_has_no_links_to_nowhere(self):
        """反面：側欄連到不存在的頁面。

        點下去會是 404，而使用者會合理地認為是系統壞了——
        比沒有連結糟，因為它承諾了一個不存在的東西。
        """
        from app.main import app
        # 側欄也會連到 POST 端點以外的東西（例如錨點），所以比對的是
        # 「所有註冊過的 /admin 路徑」而不是只有 GET 頁面。
        registered = {p for p in app.openapi()["paths"] if p.startswith("/admin")}
        # 帶參數的路徑（/admin/members/{id}）不會出現在側欄，不必比對。
        dangling = sorted(
            link for link in _sidebar_links()
            if link not in registered and link != "/admin")
        self.assertEqual(dangling, [], f"側欄連到不存在的頁面：{dangling}")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
