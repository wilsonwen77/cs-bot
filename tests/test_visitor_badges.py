"""顧客身分標注：通道徽章＋大頭照＋名稱（團隊 2026-09-03）。

L 級護欄重點：
  - 負快取：抓不到的帳號 7 天內不重敲（否則整批 404 每開頁重敲一輪）。
  - 每頁抓取上限：清單再長也最多敲 LINE 8 次。
  - 表不存在時優雅退化：顯示性資料不值得讓對話紀錄頁 500。
"""
import ast
import pathlib
import re
import sys
import unittest
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import admin
from app import customer_profiles as cp

ADMIN = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")
MIGRATION = (ROOT / "sql" / "016-customer-profiles.sql").read_text(encoding="utf-8")

NOW = datetime(2026, 9, 3, 12, 0, tzinfo=timezone.utc)


def _row(tid=1, ch="line", ext="U123"):
    return {"tenant_id": tid, "channel": ch, "external_user_id": ext}


class ParseProfileTests(unittest.TestCase):
    def test_good_response_parses(self):
        name, pic = cp.parse_profile(
            '{"displayName":"阿明","pictureUrl":"https://profile.line-scdn.net/x"}'.encode("utf-8"))
        self.assertEqual(name, "阿明")
        self.assertEqual(pic, "https://profile.line-scdn.net/x")

    def test_garbage_is_not_a_profile(self):
        self.assertEqual(cp.parse_profile(b"not json"), (None, None))
        self.assertEqual(cp.parse_profile(b"{}"), (None, None))

    def test_non_https_picture_is_dropped(self):
        # 混進 http 圖會讓後台整頁變成混合內容；名稱照收、圖不收。
        name, pic = cp.parse_profile(b'{"displayName":"A","pictureUrl":"http://evil/x"}')
        self.assertEqual(name, "A")
        self.assertIsNone(pic)


class NegativeCacheTests(unittest.TestCase):
    def test_never_fetched_needs_fetch(self):
        self.assertTrue(cp.needs_refresh(None, NOW))

    def test_fresh_failure_is_not_retried(self):
        # deny 面：昨天抓過（不論成敗），今天不重敲。
        self.assertFalse(cp.needs_refresh(NOW - timedelta(days=1), NOW))

    def test_old_entry_gets_refreshed(self):
        self.assertTrue(cp.needs_refresh(NOW - timedelta(days=8), NOW))


class PickTargetTests(unittest.TestCase):
    def test_web_rows_never_hit_line(self):
        self.assertEqual(cp.pick_fetch_targets([_row(ch="web")], {}, NOW), [])

    def test_cached_fresh_rows_are_skipped(self):
        cached = {(1, "line", "U123"): {"fetched_at": NOW - timedelta(hours=1)}}
        self.assertEqual(cp.pick_fetch_targets([_row()], cached, NOW), [])

    def test_negative_cache_is_respected(self):
        # 抓過但抓不到（display_name NULL）的列也算「抓過」——不重敲。
        cached = {(1, "line", "U123"): {"fetched_at": NOW - timedelta(days=2),
                                        "display_name": None}}
        self.assertEqual(cp.pick_fetch_targets([_row()], cached, NOW), [])

    def test_per_page_budget_is_capped(self):
        rows = [_row(ext=f"U{i}") for i in range(30)]
        self.assertEqual(len(cp.pick_fetch_targets(rows, {}, NOW)),
                         cp.MAX_FETCH_PER_PAGE)

    def test_duplicate_customers_count_once(self):
        rows = [_row(), _row()]
        self.assertEqual(len(cp.pick_fetch_targets(rows, {}, NOW)), 1)


class BotInfoTests(unittest.TestCase):
    """來自哪一個社群官方帳號（團隊 2026-09-03 追加）。"""

    def test_bot_info_parses(self):
        name, basic = cp.parse_bot_info(
            '{"displayName":"UT 尋易","basicId":"@171uttec"}'.encode("utf-8"))
        self.assertEqual(name, "UT 尋易")
        self.assertEqual(basic, "@171uttec")

    def test_garbage_bot_info_is_nothing(self):
        self.assertEqual(cp.parse_bot_info(b"nope"), (None, None))

    def test_label_prefers_name_plus_basic_id(self):
        self.assertEqual(cp._oa_label("UT 尋易", "@171uttec"), "UT 尋易（@171uttec）")
        self.assertEqual(cp._oa_label(None, "@171uttec"), "@171uttec")
        self.assertEqual(cp._oa_label(None, None), "")


class ContactExtractionTests(unittest.TestCase):
    """顧客留的電話／email 掛檔（團隊 2026-09-03「好」核准）。

    驗證是靈魂：transcript 混著表單提示語與機器人示範文字，
    只有長得像真聯絡方式的值才准入庫。
    """

    def test_taiwan_mobile_is_extracted(self):
        self.assertEqual(cp.extract_contact("聯絡方式：0922424235"),
                         ("0922424235", None))

    def test_dashed_and_spaced_phones_normalize(self):
        self.assertEqual(cp.extract_contact("0933-455-355")[0], "0900000000")
        self.assertEqual(cp.extract_contact("0933 455 355")[0], "0900000000")

    def test_email_is_extracted(self):
        self.assertEqual(cp.extract_contact("信箱 wilson@example.com 謝謝"),
                         (None, "wilson@example.com"))

    def test_prompt_text_is_not_a_contact(self):
        # deny 面：#189 實際踩過——第一個「聯絡方式：」是表單提示語。
        self.assertEqual(cp.extract_contact("聯絡方式：電話或 Email，擇一即可"),
                         (None, None))

    def test_digits_glued_in_front_do_not_fake_a_phone(self):
        # Codex 補審 Minor：11 碼串「10922424235」不准從第 2 碼誤抓出手機。
        self.assertEqual(cp.extract_contact("單號 10922424235"), (None, None))
        self.assertEqual(cp.extract_contact("09224242356"), (None, None))

    def test_the_last_confirmed_value_wins(self):
        phone, _ = cp.extract_contact("0911111111 打錯了，改 0922222222")
        self.assertEqual(phone, "0922222222")

    def test_only_the_confirmed_block_is_read(self):
        transcript = ("機器人：範例 0900000000\n客戶：好\n"
                      "【顧客留下資訊】\n聯絡方式：0922424235")
        self.assertIn("0922424235", cp.contact_block_of(transcript))
        self.assertNotIn("0900000000", cp.contact_block_of(transcript))

    def test_no_block_means_no_contact(self):
        self.assertEqual(cp.contact_block_of("隨便聊聊沒有留資"), "")


class OrgHintTests(unittest.TestCase):
    """刀 F：市話與機構名稱只能判「機構夥伴」，要再確認身分（團隊 裁示）。"""

    def test_landline_is_detected(self):
        line, org = cp.extract_org_hints("公司電話 02-2345-6789")
        self.assertEqual(line, "0223456789")
        self.assertTrue(org)   # 「公司」也命中

    def test_org_words_alone_flag_a_partner(self):
        line, org = cp.extract_org_hints("我們是仁愛長照機構")
        self.assertIsNone(line)
        self.assertTrue(org)

    def test_a_mobile_is_not_a_landline(self):
        # 手機＝個人歸戶（自動）；市話＝機構線索（要確認）。兩條路不可混。
        line, org = cp.extract_org_hints("0922424235")
        self.assertIsNone(line)
        self.assertFalse(org)

    def test_plain_personal_text_has_no_hints(self):
        self.assertEqual(cp.extract_org_hints("我想問鞋墊怎麼洗"), (None, False))


def _tags(markup: str, want: str) -> list[dict]:
    """把渲染出來的 HTML 解析成標籤屬性表。

    為什麼不直接在字串裡找 `referrerpolicy='no-referrer'`：那樣驗的仍然是「文字有沒有出現」，
    引號換成雙引號、屬性搬到別的標籤上都會照樣綠。這裡問的是「哪一個標籤帶了哪個屬性」。
    """

    class _Collect(HTMLParser):
        def __init__(self):
            super().__init__()
            self.found: list[dict] = []

        def handle_starttag(self, tag, attrs):
            if tag == want:
                self.found.append({k: v for k, v in attrs})

    parser = _Collect()
    parser.feed(markup)
    return parser.found


def _nodes(markup: str, want: str) -> list[dict]:
    """同 `_tags`，但把標籤裡的文字一起收下來。

    徽章與聯絡方式要驗的是「這個標籤寫了什麼字」，不是「這個檔案某處出現過那幾個字」。
    這裡假設目標標籤不會自己巢自己（`<span class='pill'>` 與 `<small>` 都是平的）；
    要驗巢狀結構請另外寫，不要硬套這支。
    """

    class _Collect(HTMLParser):
        def __init__(self):
            super().__init__()
            self.found: list[dict] = []
            self._open = False

        def handle_starttag(self, tag, attrs):
            if tag == want:
                self.found.append({"attrs": {k: v for k, v in attrs}, "text": ""})
                self._open = True

        def handle_endtag(self, tag):
            if tag == want:
                self._open = False

        def handle_data(self, data):
            if self._open and self.found:
                self.found[-1]["text"] += data

    parser = _Collect()
    parser.feed(markup)
    return parser.found


def _with_class(nodes: list[dict], wanted: str) -> list[dict]:
    return [n for n in nodes if wanted in (n["attrs"].get("class") or "")]


class CustomerCellRenderTests(unittest.TestCase):
    """顧客欄真的渲染一次，對輸出的 DOM 斷言。

    為什麼改寫（2026-09-06 缺口查證）：舊斷言是
    `assertIn("referrerpolicy='no-referrer'", ADMIN)`。那串字在 admin.py 出現兩次——
    一次在 `_customer_cell` 的 f-string（真的會進 HTML），一次在同一個函式的 docstring。
    把真的那一行整行挖掉、docstring 留著，舊斷言仍然是綠的。
    也就是說它證明的是「有人提過這件事」，不是「這件事成立」。

    掉了會怎樣：每一張顧客頭像都會把後台的完整網址當 Referer 送給 LINE 的 CDN，
    而且這是唯一守它的斷言，後面沒有任何行為測試墊背。
    """

    LINE_ROW = {"external_user_id": "U1234567890abcdef", "channel": "line"}

    def test_the_avatar_never_leaks_the_admin_url_to_line_cdn(self):
        cell = admin._customer_cell(
            self.LINE_ROW,
            {"display_name": "阿明", "picture_url": "https://profile.line-scdn.net/x"})
        imgs = _tags(cell, "img")
        self.assertEqual(len(imgs), 1, "有照片就該渲染出一張 <img>")
        self.assertEqual(imgs[0].get("src"), "https://profile.line-scdn.net/x")
        self.assertEqual(
            imgs[0].get("referrerpolicy"), "no-referrer",
            "少了 referrerpolicy，每一張頭像都會把後台完整網址當 Referer 送給 LINE CDN")

    def test_a_customer_without_a_photo_gets_a_letter_not_a_broken_image(self):
        # 沒有 picture_url 就不該生出 <img>——生了就是一張破圖，而且照樣外連。
        cell = admin._customer_cell(self.LINE_ROW, {"display_name": "阿明"})
        self.assertEqual(_tags(cell, "img"), [])
        fallbacks = [s for s in _tags(cell, "span")
                     if "avatar-fallback" in (s.get("class") or "")]
        self.assertEqual(len(fallbacks), 1)
        self.assertIn("阿", cell)

    def test_a_non_https_photo_is_dropped_rather_than_rendered(self):
        # 寫入端已擋非 https；這是資料被人工改動時的第二道，混合內容不准進後台。
        cell = admin._customer_cell(
            self.LINE_ROW, {"display_name": "阿明", "picture_url": "http://evil/x"})
        self.assertEqual(_tags(cell, "img"), [])

    def test_the_identifier_is_masked_in_the_rendered_cell(self):
        cell = admin._customer_cell(self.LINE_ROW, None)
        self.assertNotIn("U1234567890abcdef", cell)
        self.assertIn("U123…cdef", cell)


class ChannelBadgeRenderTests(unittest.TestCase):
    """通道徽章真的渲染一次，對輸出的 DOM 斷言。

    為什麼改寫（2026-09-07 普查）：舊斷言是 `assertIn("LINE 顧客", ADMIN)` 與
    `assertIn("網站顧客", ADMIN)`。這兩串字在 admin.py 的**真程式碼**裡各出現 4 次
    （`CHANNEL_BADGES` 對照表、`_customer_cell` 的替身名稱、兩份篩選列），
    所以把 `CHANNEL_BADGES` 整張表刪掉、讓每一個徽章都退化成「未知來源」，
    舊斷言仍然是綠的——它證明的是「這個檔案某處提過這四個字」，
    不是「LINE 來的顧客會被標成 LINE 顧客」。
    """

    def test_a_line_conversation_is_labelled_as_a_line_customer(self):
        pills = _nodes(admin._channel_badge("line"), "span")
        self.assertEqual(len(pills), 1)
        self.assertEqual(pills[0]["text"], "LINE 顧客")
        self.assertIn("ch-line", pills[0]["attrs"].get("class", ""))

    def test_a_web_conversation_is_labelled_as_a_web_customer(self):
        pills = _nodes(admin._channel_badge("web"), "span")
        self.assertEqual(len(pills), 1)
        self.assertEqual(pills[0]["text"], "網站顧客")
        self.assertIn("ch-web", pills[0]["attrs"].get("class", ""))

    def test_an_unrecognised_channel_is_not_quietly_called_line(self):
        # deny 面：認不得的通道要照實說，不能挑一個看起來合理的頂上去。
        pills = _nodes(admin._channel_badge("sms"), "span")
        self.assertEqual(pills[0]["text"], "sms")
        self.assertNotIn("ch-line", pills[0]["attrs"].get("class", ""))
        self.assertEqual(_nodes(admin._channel_badge(""), "span")[0]["text"], "未知來源")

    def test_a_line_badge_names_the_official_account_it_came_from(self):
        # 舊斷言是 `assertIn("oa-label", ADMIN)`——真程式碼命中 2 次
        # （一條 CSS 規則、一次 f-string），把 f-string 那行刪掉還剩 CSS，照樣綠。
        labels = _with_class(
            _nodes(admin._channel_badge("line", "門市帳號（@ut-store）"), "small"), "oa-label")
        self.assertEqual(len(labels), 1)
        self.assertIn("門市帳號（@ut-store）", labels[0]["text"])

    def test_a_web_badge_never_claims_to_come_from_an_official_account(self):
        # deny 面：網站顧客不屬於任何官方帳號，掛一個上去就是假資訊。
        self.assertEqual(_nodes(admin._channel_badge("web", "門市帳號"), "small"), [])
        self.assertEqual(_nodes(admin._channel_badge("line", ""), "small"), [])


class CustomerContactRenderTests(unittest.TestCase):
    """聯絡方式真的渲染出來，而不是「admin.py 裡出現過 cust-contact 這個字」。

    為什麼改寫（2026-09-07 普查）：舊斷言是 `assertIn("cust-contact", ADMIN)` 與
    `assertIn("contact_phone", ADMIN)`，兩者在真程式碼裡各命中 2 次
    （前者是 CSS 規則＋f-string，後者是取值＋輸出），
    把輸出那一處整段刪掉、聯絡方式從此不再顯示，舊斷言兩條都還是綠的。
    """

    ROW = {"external_user_id": "U1234567890abcdef", "channel": "line"}

    def test_a_phone_number_reaches_the_contact_line(self):
        cell = admin._customer_cell(
            self.ROW, {"display_name": "阿明", "contact_phone": "0912345678"})
        contacts = _with_class(_nodes(cell, "small"), "cust-contact")
        self.assertEqual(len(contacts), 1, "有電話就該渲染出一行聯絡方式")
        self.assertIn("0912345678", contacts[0]["text"])

    def test_an_email_reaches_the_contact_line_too(self):
        cell = admin._customer_cell(
            self.ROW, {"display_name": "阿明", "contact_email": "ming@example.com"})
        contacts = _with_class(_nodes(cell, "small"), "cust-contact")
        self.assertEqual(len(contacts), 1)
        self.assertIn("ming@example.com", contacts[0]["text"])

    def test_a_customer_with_no_contact_gets_no_empty_contact_line(self):
        # deny 面：沒抓到聯絡方式就不該生出一行空的小字——那會讓客服以為抓到了什麼。
        cell = admin._customer_cell(self.ROW, {"display_name": "阿明"})
        self.assertEqual(_with_class(_nodes(cell, "small"), "cust-contact"), [])


class SourceGuardTests(unittest.TestCase):
    """只留真的沒辦法用行為驗的護欄。

    2026-09-07 普查：這個類原本 16 條比對原始碼文字的斷言裡，有 6 條的 needle
    在真程式碼命中 2 次以上（刪掉被守的那一處仍然是綠）、1 條命中 0 次
    （查的是一個檔案裡根本不存在的字串）。能渲染的都搬去上面兩個 *RenderTests，
    留在這裡的每一條都寫明「為什麼只能守在原始碼層」。
    """

    def test_the_conversation_list_wires_the_badge_into_each_row(self):
        # 只能守在原始碼層：這行長在 `conversation_list` 裡，要真的渲染得先有
        # 資料庫、登入 cookie 與一整頁假資料。徽章本身的行為由 ChannelBadgeRenderTests 驗。
        # needle 在真程式碼只命中 1 次，改掉那一處就會紅。
        self.assertIn("_channel_badge(row['channel'], oa.get(", ADMIN)

    def test_the_conversation_list_actually_calls_the_customer_cell(self):
        # 這條只證明「清單有接上顧客欄」；顧客欄長什麼樣由 CustomerCellRenderTests 真的渲染來驗。
        self.assertIn("_customer_cell(row, prof)", ADMIN)

    def test_the_detail_page_names_the_customer_too(self):
        self.assertIn("_customer_cell(conversation, profile)", ADMIN)

    def test_the_list_names_the_source_official_account(self):
        # 通道欄要說「來自哪一個 OA」。徽章的渲染由 ChannelBadgeRenderTests 驗，
        # 這裡只守清單有把 OA 名稱傳進去，以及快取查詢真的撈得到它。
        self.assertIn("oa.get(row['tenant_id'], '')", ADMIN)
        cpsrc = (ROOT / "app" / "customer_profiles.py").read_text(encoding="utf-8")
        self.assertIn("jsonb_build_object('bot_display_name'", cpsrc)

    def test_the_oa_cache_write_only_ever_adds_bot_fields(self):
        """OA 名稱快取寫回 `credentials` 時只准加 `bot_*` 鍵——那一欄裡還放著 channel_token。

        只能守在原始碼層：這是一段 SQL 字串，要真的執行得有一個帶憑證的品牌
        加一次對 LINE 的呼叫。但改成從 AST 取出那段 SQL、再解出它寫了哪些鍵，
        不再比對文字。

        舊寫法是
        `assertNotIn("'channel_token',", cpsrc.split("jsonb_build_object")[1][:200])`：
        這個 needle 在整個 customer_profiles.py 裡命中 **0 次**，
        而且它框出來的 200 字視窗只要 SQL 換行改一下就會滑到別的地方去——
        滑掉之後它是綠的，滑對了它也是綠的，兩種情況都不代表任何事。
        """
        fn = next(n for n in ast.walk(ast.parse(
            (ROOT / "app" / "customer_profiles.py").read_text(encoding="utf-8")))
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
            and n.name == "oa_labels")
        sql = [n.value for n in ast.walk(fn)
               if isinstance(n, ast.Constant) and isinstance(n.value, str)
               and "jsonb_build_object" in n.value]
        self.assertEqual(len(sql), 1, "oa_labels 裡的 jsonb_build_object 不只一段，這個掃描沒掃準")
        written = sql[0][sql[0].index("jsonb_build_object"):]
        keys = re.findall(r"'([^']+)'\s*,\s*\$\d+", written)
        self.assertTrue(keys, "解不出 jsonb_build_object 的鍵名，這個掃描沒掃到")
        self.assertTrue(all(k.startswith("bot_") for k in keys),
                        f"OA 名稱快取寫回了 bot_ 以外的鍵，憑證欄有被覆寫的風險：{keys}")

    def test_contact_is_persisted_by_the_store(self):
        # 聯絡方式的渲染由 CustomerContactRenderTests 驗；這裡只守「有人把它寫進去」。
        store_src = (ROOT / "app" / "store.py").read_text(encoding="utf-8")
        self.assertIn("customer_profiles.save_contact", store_src)

    def test_conversations_page_has_channel_filters(self):
        """兩個視圖（顧客視圖／逐場對話）都要有 LINE 與網站的篩選連結。

        只能守在原始碼層：這兩份篩選列長在 `conversation_list` 裡面的巢狀 `_f`，
        要真的渲染得先有資料庫、登入 cookie 與一整頁假資料。但改成用 AST 數呼叫，
        不再比對文字：舊寫法 `assertIn('_f("line", "LINE 顧客")', ADMIN)`
        在真程式碼命中 2 次（兩個視圖各一），刪掉其中一個視圖的篩選列照樣是綠的。
        """
        page = next(n for n in ast.walk(ast.parse(ADMIN))
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and n.name == "conversation_list")
        views = [n for n in ast.walk(page)
                 if isinstance(n, ast.FunctionDef) and n.name == "_f"]
        self.assertEqual(len(views), 2, "定義篩選列的視圖數變了，這個掃描沒掃準")

        def filters_for(key):
            return [c for c in ast.walk(page)
                    if isinstance(c, ast.Call) and getattr(c.func, "id", "") == "_f"
                    and c.args and isinstance(c.args[0], ast.Constant)
                    and c.args[0].value == key]

        self.assertEqual(len(filters_for("line")), len(views), "有視圖漏掉 LINE 篩選")
        self.assertEqual(len(filters_for("web")), len(views), "有視圖漏掉網站顧客篩選")
        self.assertIn("c.channel=$3",
                      (ROOT / "app" / "observability.py").read_text(encoding="utf-8"))

    def test_household_matching_is_brand_walled_in_sql(self):
        # 刀 F：同戶偵測必須在 SQL 硬含 tenant 等值；品牌牆絕對。
        cpsrc = (ROOT / "app" / "customer_profiles.py").read_text(encoding="utf-8")
        self.assertIn("b.tenant_id = a.tenant_id", cpsrc)
        self.assertIn("household_matches", cpsrc)

    def test_org_partner_prompts_the_agent_to_confirm(self):
        self.assertIn("機構夥伴・待確認身分", ADMIN)

    def test_migration_has_the_dedupe_key(self):
        self.assertIn("PRIMARY KEY (tenant_id, channel, external_user_id)", MIGRATION)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
