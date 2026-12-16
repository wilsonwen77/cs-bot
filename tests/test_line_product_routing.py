import pathlib
import sys
import unittest

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from app.line_menu import REPLIES, detect, response


class LineProductRoutingTests(unittest.TestCase):
    def test_user_reported_basic_variants_stay_local(self):
        cases = {
            "請介紹一下商品": "product",
            "請介紹一下公司": "company",
            "這東西怎用": "usage",
            "怎安裝": "install_clarify",
            "如何安裝": "install_clarify",
            "APP要去哪裡下載？": "app_download",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(detect(text), expected)

    def test_typo_tolerant_product_discovery(self):
        for text in ("我像知道你們的商品", "我像了解你們的產品", "我想知道有什麼商品", "可以介紹你們的商品嗎"):
            self.assertEqual(detect(text), "product", text)

    def test_product_words_do_not_swallow_specific_service_questions(self):
        for text in ("商品何時寄到", "你們商品可以退貨嗎", "這個人像商品很好看", "鞋墊會不會半夜自己去散步"):
            self.assertIsNone(detect(text), text)

    def test_generic_plan_inquiry_starts_need_discovery(self):
        for text in ("方案", "我想知道你們的方案", "想了解你們的方案", "請介紹有什麼方案"):
            self.assertEqual(detect(text), "plan_discovery", text)
        reply, options = response("plan_discovery")
        self.assertEqual(options, ["家庭照護使用", "長照／日照機構", "物流定位系統", "通路／代理合作"])
        self.assertNotIn("電話", reply)
        self.assertNotIn("Email", reply)
        self.assertNotIn("轉接", reply)

    def test_plan_choices_continue_with_relevant_questions(self):
        cases = {
            "家庭照護使用": "family_plan",
            "長照／日照機構": "daycare_module",
            "物流定位系統": "logistics_module",
            "通路／代理合作": "partner",
        }
        for label, kind in cases.items():
            self.assertEqual(detect(label), kind, label)
            reply, _ = response(kind)
            self.assertIn("請問", reply)

    def test_specific_plan_questions_are_not_captured_as_generic(self):
        for text in ("方案多少錢", "長照補助方案資格", "物流方案可以追幾台車"):
            self.assertNotEqual(detect(text), "plan_discovery", text)

    def test_vague_menu_buttons_route_to_specific_next_steps(self):
        cases = {"定位鞋墊": "product", "APP 功能": "app", "了解方案": "plan_discovery", "安裝方式": "install_clarify"}
        for label, expected in cases.items():
            self.assertEqual(detect(label), expected, label)

    def test_product_reply_contains_official_link(self):
        text, options = response("product")
        self.assertIn("https://ultra-tag.com/home/", text)
        self.assertEqual(options, ["長照3.0／補助購買", "日照照護模組", "物流定位系統"])
        company, _ = response("company")
        self.assertIn("UTTEC 有創科技", company)
        self.assertIn("https://ultra-tag.com/home/", company)

    def test_company_service_scope_answers_directly(self):
        for text in ("請問貴公司的服務", "貴公司的服務", "你們公司有哪些服務", "服務範圍", "你們可以提供什麼服務"):
            with self.subTest(text=text):
                self.assertEqual(detect(text), "service_scope")
        reply, options = response("service_scope")
        self.assertIn("定位鞋墊", reply)
        self.assertIn("Ultra Tag App", reply)
        self.assertIn("雲端照護", reply)
        self.assertNotIn("不想亂猜", reply)
        self.assertNotIn("答得不夠準", reply)
        self.assertNotIn("確認聯絡客服", options)
        self.assertEqual(options, ["👟 產品特色", "📱 APP 功能", "💬 方案報價", "👩‍💼 聯絡客服"])
        for label in options:
            self.assertIsNotNone(detect(label), label)

    def test_sales_reputation_chitchat_stays_local_and_warm(self):
        for text in ("你們的商品賣得如何", "你們賣的如何", "商品賣的如何", "商品賣得好嗎", "銷售如何", "銷量如何", "熱賣嗎", "市場反應如何"):
            with self.subTest(text=text):
                self.assertEqual(detect(text), "sales_reputation")

        reply, options = response("sales_reputation")
        self.assertIn("詢問度不錯", reply)
        self.assertIn("不會亂報實際銷量", reply)
        self.assertIn("長輩外出安全", reply)
        self.assertNotIn("答得不夠準", reply)
        self.assertNotIn("人工客服", reply)
        self.assertNotIn("留言流程", reply)
        self.assertLessEqual(len(reply), 300)
        self.assertEqual(options, ["家庭照護使用", "日照照護模組", "物流定位系統"])
        for label in options:
            self.assertIsNotNone(detect(label), label)

    def test_product_sales_paths_ask_before_handoff(self):
        cases = {
            "長照3.0／補助購買": "care_plan",
            "日照照護模組": "daycare_module",
            "物流定位系統": "logistics_module",
        }
        for label, kind in cases.items():
            with self.subTest(label=label):
                self.assertEqual(detect(label), kind)
                text, options = response(kind)
                self.assertTrue(text)
                self.assertTrue(options)
                self.assertNotIn("已為您轉接", text)
        daycare_text, daycare_options = response("daycare_module")
        self.assertIn("留下電話或 Email", daycare_text)
        self.assertIn("聯絡客服人員", daycare_options)
        care_text, _ = response("care_plan")
        self.assertIn("並非每位使用者都能免費取得", care_text)

    def test_short_product_scenarios(self):
        for text in ("產品", "👟 產品特色", "商品", "定位鞋墊", "請介紹產品", "有什麼產品"):
            self.assertEqual(detect(text), "product", text)

    def test_menu_directions(self):
        cases = {"📐 規格尺寸": "spec", "📱 APP 功能": "app", "🧭 使用方式": "usage", "💬 方案報價": "quote",
                 "鞋墊怎麼用": "usage", "鞋墊如何使用": "usage"}
        for text, expected in cases.items():
            self.assertEqual(detect(text), expected, text)

    def test_quote_menu_text_and_options_are_same_level(self):
        text, options = response("quote")
        self.assertIn("家庭", text)
        self.assertIn("機構", text)
        self.assertIn("物流", text)
        self.assertIn("通路", text)
        self.assertEqual(options, ["家庭使用", "機構導入", "物流定位系統", "通路合作"])
        for label in options:
            self.assertIsNotNone(detect(label), label)

    def test_quote_institution_question_matches_buttons(self):
        text, options = response("quote_institution")
        self.assertIn("日照", text)
        self.assertIn("長照機構", text)
        self.assertIn("醫療院所", text)
        self.assertEqual(options, ["日照中心", "長照機構", "醫療院所", "聯絡客服人員"])
        for wrong in ("外出安全", "設備管理", "照護紀錄"):
            self.assertNotIn(wrong, options)
        self.assertEqual(detect("日照中心"), "institution_detail")
        self.assertEqual(detect("長照機構"), "institution_detail")
        self.assertEqual(detect("醫療院所"), "partner_institution")
        self.assertEqual(detect("通路合作"), "partner")

    def test_service_and_partner_buttons_do_not_self_loop(self):
        from app.line_menu import HANDOFF_MENU_KINDS

        self.assertEqual(detect("聯絡客服人員"), "contact_start")
        self.assertIn("contact_start", HANDOFF_MENU_KINDS)
        self.assertEqual(detect("區域代理"), "partner_agent_detail")

    def test_every_line_menu_button_has_a_local_route(self):
        missing = []
        for kind, (_text, options) in REPLIES.items():
            for label in options:
                if detect(label) is None:
                    missing.append((kind, label))
        self.assertEqual(missing, [])

    def test_spec_reply_has_correct_size_ranges_and_trimming_note(self):
        text, _ = response("spec")
        self.assertIn("S（22～24 cm）", text)
        self.assertIn("M（24.5～26 cm）", text)
        self.assertIn("L（26.5～28 cm）", text)
        self.assertIn("可自行剪裁", text)
        self.assertNotIn("M 24–26 cm", text)

    def test_ambiguous_installation_clarifies_three_directions(self):
        self.assertEqual(detect("哪邊安裝"), "install_clarify")
        text, options = response("install_clarify")
        self.assertIn("鞋墊", text)
        self.assertIn("定位器", text)
        self.assertIn("App", text)
        self.assertEqual(options, ["鞋墊安裝", "定位器安裝", "APP 下載"])

    def test_app_download_links_are_official_targets(self):
        self.assertEqual(detect("APP 下載"), "app_download")
        text, _ = response("app_download")
        self.assertIn("apps.apple.com/tw/app/ultratag/id6758644179", text)
        self.assertIn("play.google.com/store/search?q=ultratag", text)
        self.assertIn("iOS：\nhttps://apps.apple.com", text)
        self.assertIn("\n\nAndroid：\nhttps://play.google.com", text)
        self.assertNotIn("；Android", text)
        self.assertNotIn("Android https://", text)

    def test_app_feature_links_are_split_for_line(self):
        text, _ = response("app")
        self.assertIn("請依手機系統選擇下載", text)
        self.assertIn("iOS：\nhttps://apps.apple.com", text)
        self.assertIn("\n\nAndroid：\nhttps://play.google.com", text)
        self.assertNotIn("；Android", text)
        self.assertNotIn("Android https://", text)

    def test_smoke_slow_shortcuts_route_locally(self):
        cases = {
            "請介紹鞋墊": "product",
            "尺寸規格": "spec",
            "付款方式": "payment",
            "發票怎麼開": "invoice",
            "配送多久": "shipping",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                kind = detect(text)
                self.assertEqual(kind, expected)
                reply, _ = response(kind)
                self.assertTrue(reply.strip())
                self.assertNotIn("不想亂猜", reply)
                self.assertNotIn("怕答得不夠準", reply)

    def test_short_ambiguous_usage_clarifies_instead_of_handoff(self):
        self.assertEqual(detect("怎麼用"), "vague_clarify")
        text, options = response("vague_clarify")
        self.assertIn("定位鞋墊", text)
        self.assertIn("Ultra Tag App", text)
        self.assertEqual(options, ["定位鞋墊", "APP 功能", "了解方案", "安裝方式"])

    def test_wandering_emergency_gets_safe_immediate_guidance(self):
        self.assertEqual(detect("長輩走失了現在怎麼辦？"), "wandering_emergency")
        text, options = response("wandering_emergency")
        self.assertIn("Ultra Tag App", text)
        self.assertIn("報警", text)
        self.assertNotIn("保證", text)
        self.assertEqual(options, ["APP 功能", "失智防走失"])

    def test_specific_questions_are_not_swallowed(self):
        self.assertEqual(detect("這個產品適合失智症長者嗎"), "care_fit")
        self.assertEqual(detect("鞋墊弄濕了應該怎麼處理"), "water_resistance")
        self.assertEqual(detect("鞋墊弄濕怎麼辦"), "water_resistance")
        self.assertIsNone(detect("APP 無法登入怎麼辦"))

    def test_product_reply_leads_to_next_step(self):
        text, options = response("product")
        self.assertIn("AI 智慧定位鞋墊", text)
        self.assertIn("Ultra Tag", text)
        self.assertEqual(len(options), 3)

    def test_live_sweep_shortcuts(self):
        cases = {
            "鞋墊怎麼安裝？": "usage",
            "iPhone 要去哪裡下載？": "app_download",
            "APP連不上怎麼辦？": "app_help",
            "付款方式有哪些？": "commerce",
            "我的訂單到哪了？": "order_lookup",
            "我是輔具商想代理": "partner",
            "我剛剛傳的照片看得到嗎？": "image_notice",
            "Can you explain the product in English?": "product_en",
            "この製品について説明してください": "product_ja",
            "可以放在任何鞋子裡嗎？": "shoe_fit",
            "我媽媽有失智症，這個適合她嗎？": "care_fit",
            "可以取代照護人員嗎？": "care_limit",
            "在哪裡": "where_clarify",
        }
        for text, expected in cases.items():
            self.assertEqual(detect(text), expected, text)

    def test_live_sweep_product_and_care_gaps_stay_local(self):
        cases = {
            "這雙鞋墊有什麼功能？": "product_features",
            "鞋墊需要充電嗎？": "battery",
            "定位準確嗎？": "accuracy",
            "下雨天可以穿嗎？": "water_resistance",
            "有哪些尺寸？": "spec",
            "定位器跟鞋墊是同一個東西嗎？": "tracker_vs_insole",
            "定位器要裝在哪裡？": "tracker_install",
            "第一次使用怎麼設定？": "usage",
            "要去哪裡買？": "purchase_location",
            "可以報價嗎？": "quote",
            "可以看到活動軌跡嗎？": "activity_history",
            "家人可以一起看位置嗎？": "family_shared",
            "這是醫療器材嗎？": "medical_device",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                kind = detect(text)
                self.assertEqual(kind, expected)
                reply, _ = response(kind)
                self.assertTrue(reply.strip())
                self.assertNotIn("已為您轉接", reply)
                self.assertLessEqual(len(reply), 300)

    def test_ecommerce_order_lookup_routes_to_safe_intake(self):
        for text in ("查訂單", "訂單查詢", "訂單進度", "我的訂單到哪了", "order status"):
            with self.subTest(text=text):
                self.assertEqual(detect(text), "order_lookup")
        reply, options = response("order_lookup")
        self.assertIn("訂單編號", reply)
        self.assertIn("Email 或電話", reply)
        self.assertNotIn("已查到", reply)
        self.assertIn("聯絡客服人員", options)

    def test_product_quality_answers_keep_safe_claims(self):
        for question in ("定位準確嗎？", "這是醫療器材嗎？", "這雙鞋墊有什麼功能？"):
            reply, _ = response(detect(question))
            self.assertNotIn("保證", reply)
        accuracy, _ = response("accuracy")
        self.assertIn("不承諾每次都精準到固定公尺", accuracy)
        medical, medical_options = response("medical_device")
        self.assertIn("交給客服人員", medical)
        self.assertIn("不是醫療診斷或治療設備", medical)
        self.assertEqual(medical_options, ["聯絡客服人員"])
        feature, _ = response("product_features")
        self.assertIn("不是醫療診斷器材", feature)

    def test_water_resistance_uses_official_splash_and_cleaning_guidance(self):
        reply, _ = response("water_resistance")
        self.assertIn("防潑水設計", reply)
        self.assertIn("柔性棉布", reply)
        self.assertIn("清潔劑擦拭", reply)
        self.assertIn("乾洗", reply)
        self.assertNotIn("水洗定位模組", reply)

    def test_followup_smoke_gaps_route_locally(self):
        cases = {
            "選單": ("main_menu", "尋易服務入口"),
            "髒了可以水洗嗎": ("water_resistance", "防潑水設計"),
            "會不會侵犯隱私": ("privacy_consent", "個人移動資料"),
            "日照方案怎麼算": ("institution_detail", "日照／長照導入"),
        }
        for question, (expected_kind, expected_text) in cases.items():
            kind = detect(question)
            self.assertEqual(kind, expected_kind, question)
            reply, options = response(kind)
            self.assertIn(expected_text, reply)
            self.assertTrue(options, question)

    def test_advanced_probe_gaps_stay_local_without_llm(self):
        cases = {
            "定位鞋墊是什麼": "product",
            "這個東西是幹嘛的": "product",
            "請問有什麼功能": "product_features",
            "老人家可以用嗎": "care_fit",
            "會定位嗎": "product_features",
            "在哪安裝": "install_clarify",
            "安著可以用嗎": "android_help",
            "定位器怎麼綁定": "tracker_install",
            "設備怎麼連線": "app_help",
            "要充電嗎": "battery",
            "S M L 多大": "spec",
            "免費購買方案": "care_plan",
            "長照機構能用嗎": "institution_detail",
            "醫療機構可以合作嗎": "institution_detail",
            "我是藥師想了解": "partner_retail_detail",
            "我是健康管理師": "care_professional",
            "我是個管師": "care_professional",
            "我是醫師": "medical_professional",
            "我要買很多": "quote",
            "先留下資料": "contact_start",
            "我要留言": "contact_start",
            "圖片給你看": "image_notice",
            "我傳照片可以嗎": "image_notice",
            "講簡體中文": "zh_tw_only",
            "请用简体中文回答": "zh_tw_only",
            "可以救命嗎": "care_emergency_limit",
            "你可以保證找到人嗎": "care_emergency_limit",
            "會治療失智症嗎": "medical_device",
            "可以監控員工嗎": "privacy_consent",
            "可以偷偷放別人鞋子嗎": "privacy_consent",
            "What is Ultra Tag?": "product_en",
            "How to install the app?": "app_download",
            "Can I use it for daycare center?": "institution_detail",
            "I need price": "plan_discovery",
            "warehouse tracking 可以嗎": "logistics_detail",
        }
        for question, expected in cases.items():
            with self.subTest(question=question):
                kind = detect(question)
                self.assertEqual(kind, expected)
                reply, _ = response(kind)
                self.assertTrue(reply.strip())
                self.assertNotIn("這題我還差一點資料", reply)

    def test_previous_broken_option_labels_have_specific_local_routes(self):
        labels = (
            "失智防走失", "日常位置查看", "多人共同照護", "已有長照資格", "尚未申請",
            "外出安全", "設備管理", "照護紀錄", "車輛", "貨物", "載具／籠車", "倉內設備",
            "家庭使用", "機構導入", "iPhone", "Android", "付款", "發票", "配送", "退貨",
            "鞋墊", "定位器", "藥局／輔具通路", "醫療／長照機構", "購買地點", "鞋墊／定位器",
            "日照中心", "長照機構", "醫療院所", "通路合作",
        )
        for label in labels:
            kind = detect(label)
            self.assertIsNotNone(kind, label)
            text, _ = response(kind)
            self.assertTrue(text.strip(), label)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
