"""群發後台頁：把「按得到什麼」與「按不到什麼」釘住。

底層（segments／message_compose／broadcast／broadcast_sender）2026-09-05 就跑得動，
但沒有畫面——團隊 要發一檔群發得請人代跑程式。app/admin_campaigns.py 補上畫面。

這一檔要守的四件事，每一件都對應一個「錯了會很貴」的情境：

1. **送出的路徑只有一條，而且走得過去的條件寫死在畫面上。**
   2026-09-05 到 09-07 之間後台根本沒有送出鈕（團隊 保留第一則真實推播的
   收件人指定權）。09-07 他要求把鈕做出來，因為他要拿三個朋友分三組實測分眾。
   那道保留沒有消失，是搬進了介面：**送出鈕只長在預演結果頁、而且只在這次
   預演有指定收件人時才出現**，收件人空的直接擋下。所以底下守的東西換了——
   從「不准有 apply=True」變成「apply=True 只能出現在那一個端點，
   而那個端點拿到的名單只能來自表單」。
2. **每個端點自己檢查品牌。** 2026-09-01 稽核在 tenants/save 抓過同型 IDOR；
   群發外洩的是會員名單與識別碼，比設定值嚴重。
3. **取消要 confirm。** 這是這一頁唯一按下去回不來的動作。
4. **預覽一定顯示 warnings。** 那是「你以為做了按鈕，其實沒有」的唯一提示；
   訊息本身合法所以系統不會擋，不顯示就等於沒有。

測試風格比照 tests/test_gaps_page_noise_filter.py（原始碼斷言）與
tests/test_service_hours_admin.py（端點防護斷言）：這些頁面要接真的資料庫才跑得起來，
但「這一行防護在不在」不需要資料庫也證明得了，而它正是最會在改版時被順手刪掉的東西。
"""
import ast
import pathlib
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import admin_campaigns as page
from app import broadcast, segments

SOURCE_PATH = ROOT / "app" / "admin_campaigns.py"
SOURCE = SOURCE_PATH.read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)

# 用 AST 切函式而不是 regex：regex 的結尾錨點會被無關的改寫弄斷，
# 然後測試「找不到 handler」而綠掉——那是最糟的失敗方式（防護沒了，燈是綠的）。
_BODIES = {
    node.name: ast.get_source_segment(SOURCE, node)
    for node in TREE.body
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
}

# 六個會改變狀態或吐出他人資料的 POST 端點。
# send_campaign_now 是 2026-09-07 加的，也是其中唯一一個會讓顧客手機響的。
POST_ENDPOINTS = ("preview_campaign", "create_campaign", "approve_campaign",
                  "cancel_campaign", "dry_run_campaign", "send_campaign_now")
# 加上兩個 GET 頁與詳情頁＝全部九個對外端點。
ALL_ENDPOINTS = POST_ENDPOINTS + ("campaign_list", "new_campaign", "campaign_detail")


def body(name: str) -> str:
    source = _BODIES.get(name)
    assert source, f"找不到函式 {name}——端點被改名時，護欄不該安靜失效"
    return source


class RouteShapeTests(unittest.TestCase):
    def test_all_nine_endpoints_exist(self):
        got = {(r.path, tuple(sorted(r.methods))) for r in page.router.routes}
        for expected in (
            ("/admin/campaigns", ("GET",)),
            ("/admin/campaigns/new", ("GET",)),
            ("/admin/campaigns/preview", ("POST",)),
            ("/admin/campaigns/create", ("POST",)),
            ("/admin/campaigns/{campaign_id}", ("GET",)),
            ("/admin/campaigns/{campaign_id}/approve", ("POST",)),
            ("/admin/campaigns/{campaign_id}/cancel", ("POST",)),
            ("/admin/campaigns/{campaign_id}/dry-run", ("POST",)),
            ("/admin/campaigns/{campaign_id}/send", ("POST",)),
        ):
            self.assertIn(expected, got, expected)

    def test_the_static_paths_are_declared_before_the_id_path(self):
        """/new 與 /preview 必須排在 /{campaign_id} 前面。

        FastAPI 照宣告順序比對，而 campaign_id 是 int：排在後面的話
        /admin/campaigns/new 會先撞上 /{campaign_id} 然後回 422，
        使用者看到的是「建立頁壞了」而不是任何有用的訊息。
        """
        paths = [r.path for r in page.router.routes]
        self.assertLess(paths.index("/admin/campaigns/new"),
                        paths.index("/admin/campaigns/{campaign_id}"))
        self.assertLess(paths.index("/admin/campaigns/preview"),
                        paths.index("/admin/campaigns/{campaign_id}"))

    def test_it_borrows_the_existing_admin_chrome(self):
        # 版面自己重寫一套的話，後台會在切頁時看起來像換了一個產品。
        self.assertIn("from .admin import", SOURCE)
        for helper in ("_page", "_authed", "_allowed", "actor_from_token", "_forbidden"):
            self.assertIn(helper, SOURCE, helper)


class OnlyOneWayToApplyTests(unittest.TestCase):
    """這一組是這一刀的靈魂：`apply=True` 只准出現在那唯一一個端點裡。

    2026-09-05 到 09-07 這裡守的是「整個檔案不准出現 apply=True」。
    09-07 送出鈕做出來之後，那條規則會永遠紅——但**不能因此把它刪掉**，
    要換成更窄的那條：apply=True 只准出現在 send_campaign_now 裡面。

    差別很重要：刪掉的話，下一個人在預演端點裡加一個 apply 參數沒有人會知道，
    而那支端點只差一個表單欄位就變成一鍵全發。
    """

    def test_apply_true_appears_only_inside_the_send_endpoint(self):
        """看 AST 而不是比對字串：任何一句解釋 apply 的註解都會騙過字串比對。
        這個 repo 兩天內被同型問題咬了七次（見 tests/test_guard_quality.py）。
        """
        allowed = "send_campaign_now"
        offenders = []
        for node in ast.walk(TREE):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for inner in ast.walk(node):
                if not isinstance(inner, ast.Call):
                    continue
                for keyword in inner.keywords:
                    if keyword.arg == "apply" and getattr(keyword.value, "value", None) is True:
                        if node.name != allowed:
                            offenders.append(f"{node.name} 第 {inner.lineno} 行")
        self.assertEqual(offenders, [], (
            f"apply=True 出現在 {allowed} 以外的地方：{offenders}。"
            "那個端點是唯一一個看過預演才按得到的入口，"
            "其餘任何一處都等於把那道關卡繞過去"))

    def test_the_send_endpoint_really_does_apply(self):
        """反面：少了這條，把 apply=True 整個拿掉也會過上面那條，
        而那時後台看起來會送、實際上一則都不送——比不能送更糟。

        **這條第一版寫成 `assertIn("apply=True", body(...))`，2026-09-07
        突變驗證當場證明它是假的**：那支函式的 docstring 裡有一句
        「只差 apply=True」，所以把真正那個呼叫改成 apply=False 之後，
        字串仍然找得到，這條照樣綠。抓到它的是旁邊那條真的發請求的行為測試。

        這正是這個 repo 花兩天在拆的那種護欄——而寫出它的是同一輪、同一個人。
        所以改成看語法樹：`send_campaign_now` 裡面要有一個**真的呼叫**
        帶著 `apply=True`，註解與 docstring 說什麼都不算。
        """
        function = next(node for node in TREE.body
                        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                        and node.name == "send_campaign_now")
        applied = [
            inner.lineno
            for inner in ast.walk(function)
            if isinstance(inner, ast.Call)
            for keyword in inner.keywords
            if keyword.arg == "apply" and getattr(keyword.value, "value", None) is True
        ]
        self.assertTrue(applied, (
            "送出端點裡沒有任何一個真的帶 apply=True 的呼叫——"
            "後台會顯示「已送出」而一則都沒發，那比按不出來更糟"))

    def test_the_dry_run_pins_apply_to_the_literal_false(self):
        # 寫死 False 而不是接參數：接參數的話這支端點只差一個表單欄位
        # 就會變成真的送出鈕，而那個欄位遲早有人加。
        self.assertIn("apply=False", body("dry_run_campaign"))

    def test_send_campaign_has_exactly_two_call_sites(self):
        """預演一個、真的送出一個。第三個出現就要重新問「那一個帶了什麼」。

        2026-09-07 之前這裡寫死 1（後台只做到預演）。團隊 那天要求把送出鈕
        做出來，理由是他要拿三個朋友分三組實測分眾，而每次都找工程師不叫快速。
        數字從 1 變 2 是刻意的，不是被改鬆的——兩個呼叫點分別是
        dry_run_campaign（apply 寫死 False）與 send_campaign_now（apply=True）。
        """
        self.assertEqual(SOURCE.count("send_campaign("), 2)

    def test_the_pages_say_what_stands_between_here_and_sending(self):
        """「按下去會發生什麼」與「我以為它只是再算一次」長得一樣，必須主動講。

        送出鈕做出來之後，這段話要講的東西換了：從「為什麼沒有鈕」變成
        「鈕在哪、按之前有哪幾道關卡」。三道關卡各講一次，缺一條就代表
        某一道被拿掉了而沒有人改這段話——說明與實際不符是這個 repo 的常見病。
        """
        notice = page._SEND_RULES_NOTICE
        self.assertIn("預演", notice)          # 一、送出鈕只在預演結果頁
        self.assertIn("留空", notice)          # 二、名單不可為空
        self.assertIn("不會再送", notice)      # 三、送過的人自動排除
        self.assertIn("收不回來", notice)

    def test_the_notice_is_on_the_list_detail_and_dry_run_pages(self):
        for name in ("campaign_list", "campaign_detail", "dry_run_campaign"):
            self.assertIn("_SEND_RULES_NOTICE", body(name), name)


class EndpointGuardTests(unittest.TestCase):
    """IDOR：沒有這一關，任何登入者都看得到別家品牌的活動與會員名單。"""

    def test_every_endpoint_requires_a_login(self):
        for name in ALL_ENDPOINTS:
            text = body(name)
            self.assertTrue("_authed(" in text or ("_guard_view(" in text or "_guard_act(" in text),
                            f"{name} 沒有登入檢查")

    def test_every_post_endpoint_checks_tenant_ownership(self):
        for name in POST_ENDPOINTS:
            text = body(name)
            self.assertTrue("_allowed(" in text or ("_guard_view(" in text or "_guard_act(" in text),
                            f"{name} 沒有品牌歸屬檢查（IDOR）")

    def test_every_post_endpoint_can_answer_forbidden(self):
        for name in POST_ENDPOINTS:
            text = body(name)
            self.assertTrue("_forbidden()" in text or ("_guard_view(" in text or "_guard_act(" in text),
                            f"{name} 擋下越權後沒有回 403")

    def test_the_shared_guard_really_checks_the_tenant(self):
        """三個帶 id 的端點共用 _guard，所以 _guard 自己必須是真的關卡。

        少了這一條，上面兩個測試會被「呼叫了 _guard」滿足，
        而 _guard 裡其實什麼都沒檢查——那是最貴的假綠燈。
        """
        text = body("_guard_view")
        self.assertIn('_allowed(actor, row["tenant_id"])', text)
        self.assertIn("_forbidden()", text)
        self.assertIn("_authed(token)", text)

    def test_viewing_and_acting_use_different_guards(self):
        """看與做分兩支守衛，而且每個端點拿到的是對的那一支（2026-09-06 T-2）。

        合成一支加參數的話，下一個人新增端點時預設拿到哪一種？分成兩支，
        他必須選一個，而選擇會逼他想一次「這個端點是看還是做」。
        這裡逐一釘住：詳情頁是看、其餘三個是做——詳情頁若被角色擋住，
        一般客服連查都查不了，那比少一道檢查更直接地擋住工作。
        """
        self.assertIn("_guard_view(", body("campaign_detail"))
        self.assertNotIn("_guard_act(", body("campaign_detail"))
        for name in ("approve_campaign", "cancel_campaign", "dry_run_campaign"):
            self.assertIn("_guard_act(", body(name), name)
            self.assertNotIn("_guard_view(", body(name), name)

    def test_the_act_guard_really_checks_the_role(self):
        # 跟 knowledge_changes.approve 同一組角色。少了這條，上面那條會被
        # 「呼叫了 _guard_act」滿足，而 _guard_act 裡其實沒查角色。
        text = body("_guard_act")
        self.assertIn("actor.role not in _ACT_ROLES", text)
        self.assertIn("_forbidden()", text)
        self.assertEqual(page._ACT_ROLES, frozenset({"admin", "supervisor"}))

    def test_the_guard_does_not_leak_existence(self):
        # 「找不到」與「不是你的」回同一種結果，否則這支端點就變成
        # 用編號掃出別家品牌有哪些活動的工具。
        text = body("_guard_view")
        self.assertIn('if row is None or not _allowed(actor, row["tenant_id"]):', text)

    def test_preview_and_create_check_ownership_themselves(self):
        # 這兩支的品牌來自表單而不是資料庫，所以要自己驗；
        # 而且 create 不能只靠「前一頁預覽時檢查過了」——直接送表單的人不經過前一頁。
        for name in ("preview_campaign", "create_campaign"):
            text = body(name)
            self.assertIn('_allowed(actor, int(raw["tenant_id"]))', text, name)
            self.assertIn("return _forbidden()", text, name)

    def test_create_rechecks_after_parsing_the_form(self):
        # 解析後的 tenant_id 才是真的會被寫進資料庫的那一個。
        self.assertIn("if not _allowed(actor, tenant_id):", body("create_campaign"))

    def test_the_emergency_admin_cannot_approve(self):
        """審核的全部價值是「查得到是誰按的」，而緊急權杖的稽核 user_id 是 NULL。
        比照 admin.py 對知識發布與班表的處置：救援可以看，不可以背書。"""
        text = body("approve_campaign")
        self.assertIn("is_emergency_admin(actor)", text)
        self.assertIn("return _forbidden()", text)


class DangerousActionTests(unittest.TestCase):
    def test_cancel_asks_for_confirmation(self):
        # 取消是這一頁唯一按下去回不來的動作：已審核的活動被取消掉，
        # 一份寫好的內容要重寫一次。
        text = body("campaign_detail")
        self.assertIn("onsubmit=\\\"return confirm(", text)
        self.assertIn("確定取消這一檔群發", text)
        self.assertIn("class='danger'", text)

    def test_the_confirm_sits_on_the_cancel_form(self):
        # confirm 掛在別的表單上等於沒有。用「取消端點的 action 與 confirm
        # 出現在同一段」來釘住位置。
        text = body("campaign_detail")
        cancel_at = text.index("/cancel'")
        confirm_at = text.index("return confirm(")
        self.assertLess(cancel_at, confirm_at)
        self.assertLess(confirm_at - cancel_at, 200)

    def test_approve_is_not_a_send(self):
        # 審核完的提示要說清楚「這樣還沒發出去」，否則審核鈕會被當成送出鈕。
        self.assertIn("審核不會送出任何訊息", body("approve_campaign"))


class WarningVisibilityTests(unittest.TestCase):
    """compose 的 warnings 是「你以為做了按鈕其實沒有」的唯一提示。"""

    def test_the_preview_renders_the_compose_warnings(self):
        text = body("_build_preview")
        self.assertIn("message_compose.compose(", text)
        self.assertIn("_warning_block(warnings)", text)

    def test_the_warning_block_shows_every_warning(self):
        rendered = page._warning_block(["粗體（**文字**）在 LINE 不會生效。",
                                        "第 2 段湊不出圖文框，已降級成純文字。"])
        self.assertIn("內容警告（2）", rendered)
        self.assertIn("粗體", rendered)
        self.assertIn("降級成純文字", rendered)
        # 用危險色而不是灰色小字：它要贏過旁邊的「幾人、幾則」。
        self.assertIn("--st-danger", rendered)

    def test_no_warning_says_so_instead_of_going_blank(self):
        # 空白會被讀成「這個區塊壞了」。要說「檢查過了，沒有問題」。
        rendered = page._warning_block([])
        self.assertIn("沒有需要注意", rendered)

    def test_warning_text_is_escaped(self):
        rendered = page._warning_block(["<img src=x onerror=alert(1)>"])
        self.assertNotIn("<img src=x", rendered)
        self.assertIn("&lt;img", rendered)

    def test_the_quota_warnings_are_shown_separately(self):
        # 「超過單次上限」「未達 50 人」是額度問題，與內容警告混在一起的話，
        # 「粗體不會生效」會被夾在數字中間滑過去。
        self.assertIn("estimate.warnings", body("_build_preview"))


class EscapingTests(unittest.TestCase):
    XSS = "<script>csbot-xss</script>"

    def test_every_field_goes_through_the_escaper(self):
        self.assertIn("html.escape", body("_e"))

    def test_criteria_summary_escapes_tag_names(self):
        rendered = page._criteria_summary({"has_tag": self.XSS, "join_source": self.XSS})
        self.assertNotIn(self.XSS, rendered)
        self.assertIn("&lt;script&gt;", rendered)

    def test_the_form_page_escapes_everything_it_echoes_back(self):
        raw = {key: "" for key in page._FIELDS}
        for key in ("name", "join_source", "has_tag", "lacks_tag", "markup"):
            raw[key] = self.XSS
        html_body = page._new_page([], raw, error=self.XSS).body.decode("utf-8")
        self.assertNotIn(self.XSS, html_body)
        self.assertIn("&lt;script&gt;csbot-xss&lt;/script&gt;", html_body)

    def test_the_form_page_still_renders_the_values_back(self):
        # escape 不能變成「把使用者打的字弄丟」——那樣他會重打一次然後放棄預覽。
        raw = {key: "" for key in page._FIELDS}
        raw["name"] = "九月保養提醒"
        raw["active_within_days"] = "30"
        html_body = page._new_page([], raw).body.decode("utf-8")
        self.assertIn("九月保養提醒", html_body)
        self.assertIn('value="30"', html_body)


class CriteriaFormTests(unittest.TestCase):
    def base(self, **over):
        raw = {key: "" for key in page._FIELDS}
        raw.update({"tenant_id": "7", "name": "測試", "markup": "哈囉"})
        raw.update(over)
        return raw

    def test_a_normal_form_becomes_a_criteria(self):
        tenant_id, criteria = page._criteria_from_form(
            self.base(active_within_days="30", has_contact="yes", has_tag="VIP",
                      join_source="qr"))
        self.assertEqual(tenant_id, 7)
        self.assertEqual(criteria.tenant_id, 7)
        self.assertEqual(criteria.active_within_days, 30)
        self.assertIs(criteria.has_contact, True)
        self.assertEqual(criteria.has_tag, "VIP")
        self.assertEqual(criteria.join_source, "qr")

    def test_blank_fields_mean_unfiltered_not_zero_people(self):
        _, criteria = page._criteria_from_form(self.base())
        self.assertIsNone(criteria.active_within_days)
        self.assertIsNone(criteria.has_tag)
        self.assertIsNone(criteria.has_contact)

    def test_blocked_members_are_excluded_unless_explicitly_unchecked(self):
        # 封鎖是顧客明確說「不要再發給我」。預設值站在他那邊。
        _, criteria = page._criteria_from_form(self.base())
        self.assertTrue(criteria.exclude_blocked)
        _, criteria = page._criteria_from_form(self.base(exclude_blocked="off"))
        self.assertFalse(criteria.exclude_blocked)

    def test_a_missing_brand_is_rejected(self):
        for value in ("", "0", "abc"):
            with self.assertRaises(broadcast.BroadcastError, msg=value):
                page._criteria_from_form(self.base(tenant_id=value))

    def test_a_non_number_day_is_rejected_not_silently_ignored(self):
        # 「七天」被當成沒填的話，使用者以為自己有在篩選，然後對全體發出去。
        for value in ("七天", "-3", "0", "30天"):
            with self.assertRaises(broadcast.BroadcastError, msg=value):
                page._criteria_from_form(self.base(active_within_days=value))

    def test_contradictory_conditions_are_rejected_at_the_form(self):
        # 既「7 天內有互動」又「7 天內沒互動」＝空集合。等到預覽顯示 0 人時，
        # 使用者會以為是資料有問題而不是條件寫錯。
        with self.assertRaises(segments.SegmentError):
            page._criteria_from_form(
                self.base(active_within_days="7", quiet_for_days="7"))

    def test_the_same_tag_cannot_be_required_and_forbidden(self):
        with self.assertRaises(segments.SegmentError):
            page._criteria_from_form(self.base(has_tag="vip", lacks_tag="VIP"))

    def test_the_form_field_list_has_a_single_definition(self):
        # preview 與 create 收的必須是同一組欄位；分兩份宣告的話，
        # 「預覽看到的」與「真的建立的」會是兩份條件——那正是預覽最該防的事。
        self.assertIn("_raw_form(await request.form())", body("preview_campaign"))
        self.assertIn("_raw_form(await request.form())", body("create_campaign"))


class StatusAndEmptyStateTests(unittest.TestCase):
    def test_every_lifecycle_status_has_a_colour_and_a_chinese_label(self):
        for status in (broadcast.DRAFT, broadcast.APPROVED, broadcast.SENDING,
                       broadcast.SENT, broadcast.FAILED, broadcast.CANCELLED):
            self.assertIn(status, page._STATUS, status)
            label, css = page._STATUS[status]
            self.assertTrue(label.strip())
            self.assertTrue(css.startswith("pill"))

    def test_the_colours_carry_the_intended_meaning(self):
        # 草稿與已取消都是「不會發生任何事」＝灰；送出中黃、完成綠、失敗紅。
        # 已審核刻意不是綠：綠會被讀成「已經送完了」，但它的意思是
        # 「隨時可能被送出去」——那是要注意，不是可以放心。
        self.assertEqual(page._STATUS[broadcast.DRAFT][1], "pill idle")
        self.assertEqual(page._STATUS[broadcast.CANCELLED][1], "pill idle")
        self.assertEqual(page._STATUS[broadcast.SENDING][1], "pill wait")
        self.assertEqual(page._STATUS[broadcast.SENT][1], "pill ok")
        self.assertEqual(page._STATUS[broadcast.FAILED][1], "pill warn")
        self.assertEqual(page._STATUS[broadcast.APPROVED][1], "pill")

    def test_the_empty_state_points_at_the_next_step(self):
        # 比照 admin.py 既有空狀態：說「接下來做什麼」，不是只說「目前沒有」。
        text = body("campaign_list")
        self.assertIn("還沒有任何群發活動", text)
        self.assertIn("/admin/campaigns/new", text)
        self.assertIn("不會發出任何訊息", text)

    def test_the_list_does_not_guess_stale_audience_numbers(self):
        # 已送出的活動看的是「當時真的送出幾筆」，不是「現在符合的有幾人」；
        # 而算不出來時要說算不出來，顯示 0 會被當成「這一檔沒有人」而被誤刪。
        text = body("campaign_list")
        self.assertIn("_LIST_ESTIMATE_LIMIT", SOURCE)
        self.assertIn("開啟查看", text)


class DryRunTests(unittest.TestCase):
    def test_the_dry_run_says_nothing_was_sent(self):
        text = body("dry_run_campaign")
        self.assertIn("沒有送出任何訊息", text)
        self.assertIn("沒有扣任何額度", text)

    def test_the_dry_run_shows_who_gets_it_who_is_skipped_and_the_cost(self):
        text = body("dry_run_campaign")
        self.assertIn("會收到", text)
        self.assertIn("會被跳過", text)
        self.assertIn("report.planned", text)
        self.assertIn("report.skipped", text)

    def test_the_dry_run_accepts_an_explicit_recipient_list(self):
        """指定收件人有兩個來源，勾選是主要的那個。

        原本這條釘的是 `form.get("allow_list"`——那時只有一個貼識別碼的欄位。
        2026-09-07 團隊 說「我截圖給你他們的暱稱」，那句話本身就是缺陷報告：
        **推播要的是 userId，而人記得住的是暱稱。** 要人手貼機器識別碼，
        等於把翻譯工作丟給使用者，而他會拿一個翻不出來的東西來試。

        所以主要入口變成勾選（看到暱稱、值是 userId），貼上降級為次要。
        這條跟著改成守兩個來源都在——只守其中一個，另一個被拿掉不會有人知道。
        """
        text = body("dry_run_campaign")
        self.assertIn('form.getlist("pick")', text,
                      "勾選這條路不見了——那是唯一不必碰識別碼的入口")
        self.assertIn('form.get("allow_list_typed"', text,
                      "貼上識別碼那條路不見了——名單很長時複製貼上仍然是最快的")

    def test_identifiers_are_masked_on_screen(self):
        # 完整的 LINE userId 沒有必要攤在後台畫面上；頭尾四碼足夠確認是不是同一個人。
        self.assertIn("_mask_identifier", body("dry_run_campaign"))
        self.assertIn("_mask_identifier", body("_build_preview"))


class TheOnlyPathToACustomersPhoneTests(unittest.IsolatedAsyncioTestCase):
    """真的送出這條路，打真的 HTTP 走一遍。

    上面那些斷言看的是原始碼裡有沒有某一行。那種寫法擋不住「換個寫法達到
    同一件事」，也會被註解騙——這個 repo 花了兩天在拆那種護欄。
    送出是唯一會讓顧客手機響的動作，所以它要用行為證明，不是用字串。

    `_guard_act` 在這裡被換掉：它自己有一組測試（上面的 IDOR 那幾條），
    而這裡要問的是「過了那一關之後會發生什麼」。
    """

    ROW = {"id": 7, "tenant_id": 21, "name": "媽媽族試發", "status": broadcast.APPROVED}
    ACTOR = SimpleNamespace(role="supervisor", tenant_ids={21}, username="wilson")

    async def _post(self, allow_list: str, *, token: str = "TOKEN", sender=None):
        import httpx
        from fastapi import FastAPI

        app = FastAPI()
        app.include_router(page.router)
        app.state.pool = object()
        sent: list[dict] = []

        async def fake_send(pool, campaign_id, **kw):
            sent.append({"campaign_id": campaign_id, **kw})
            return page.broadcast_sender.SendReport(
                campaign_id=campaign_id, applied=kw.get("apply", False),
                planned=len(kw.get("allow_list") or []))

        async def fake_guard(request, cookie, campaign_id):
            return self.ACTOR, dict(self.ROW)

        async def fake_token(pool, tenant_id):
            return token

        with patch.object(page, "_guard_act", fake_guard), \
             patch.object(page, "_line_token_for", fake_token), \
             patch.object(page.broadcast_sender, "send_campaign",
                          sender or fake_send):
            async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://c.test", follow_redirects=False,
                    cookies={"csbot_admin": "x"}) as client:
                response = await client.post("/admin/campaigns/7/send",
                                             data={"allow_list": allow_list})
        return response, sent

    async def test_an_empty_recipient_list_sends_nothing(self):
        """空名單不是「發給全部」。這一條擋掉的是整個月的額度。"""
        response, sent = await self._post("   \n  \n")
        self.assertEqual(sent, [], "名單是空的卻還是呼叫了送出")
        self.assertEqual(response.status_code, 303)
        self.assertIn("error=", str(response.headers.get("location", "")))

    async def test_it_sends_exactly_the_people_that_were_typed(self):
        response, sent = await self._post("Uaaa\nUbbb\n\nUccc")
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["allow_list"], ["Uaaa", "Ubbb", "Uccc"],
                         "送出的名單必須就是表單上那幾行，不多不少")
        self.assertTrue(sent[0]["apply"], "這個端點就是要真的送，apply 必須是 True")
        self.assertEqual(response.status_code, 200)

    async def test_without_credentials_it_refuses_instead_of_trying(self):
        """憑證沒設定時要說人話，不是讓底層丟一個 LINE API 錯誤。"""
        response, sent = await self._post("Uaaa", token="")
        self.assertEqual(sent, [])
        self.assertEqual(response.status_code, 303)
        self.assertIn("error=", str(response.headers.get("location", "")))

    async def test_a_refusal_from_the_sender_does_not_become_a_500(self):
        """底層擋下來（例如活動狀態不對）時，人要看到那句話而不是錯誤頁。"""
        async def refuse(pool, campaign_id, **kw):
            raise broadcast.BroadcastError("這一檔目前是「完成」，送不出去。")

        response, _ = await self._post("Uaaa", sender=refuse)
        self.assertEqual(response.status_code, 303)
        self.assertIn("error=", str(response.headers.get("location", "")))


class TheSendButtonOnlyExistsWhereThePlanWasSeenTests(unittest.TestCase):
    """送出鈕只長在預演結果頁，而且只在那次預演有指定收件人時。

    為什麼不是「永遠顯示」：預演可以不指定收件人（那時對整組分眾算），
    而那份計畫**不是**按下去會送的那份。永遠顯示一顆鈕，就會出現
    「看完 300 人的預演、按下去卻是另一回事」——或更糟，哪天有人讓它
    預設帶整組，那顆鈕就變成一鍵發給所有人。
    """

    def test_the_button_is_built_only_inside_the_typed_branch(self):
        source = body("dry_run_campaign")
        self.assertIn("if typed:", source,
                      "送出鈕沒有綁在「這次有指定收件人」上")
        self.assertIn("/send", source)

    def test_no_other_page_offers_it(self):
        for name in ("campaign_list", "campaign_detail", "new_campaign"):
            self.assertNotIn("/send", body(name),
                             f"{name} 出現了送出路徑——那一頁的人沒看過預演")

    def test_the_send_endpoint_takes_its_list_only_from_the_form(self):
        """名單只能來自表單。任何「拿分眾結果當預設」的寫法都是一鍵全發。"""
        source = body("send_campaign_now")
        self.assertIn('form.get("allow_list"', source)
        self.assertNotIn("recipients_for", source,
                         "送出端點不該自己去撈分眾名單——那就等於預設發給全部")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
