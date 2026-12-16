# -*- coding: utf-8 -*-
"""自動學習可人工修改（團隊 2026-09-11：「自動學習要可以人工進行修改」）。

守的是：
    改一條快取詞：問法、要接到哪個答案都能改；來源標成「人工」，重新讀檔也還是人工
    停用＝顧客講了不再命中；恢復＝回來；種子詞（跟著程式碼走的那份）也停得掉
    自動學習之後再學到同一句：人工改過的不蓋、停用的不加回來；沒人動過的照常更新
    待審建議可以「改過再啟用」，台帳記下最後上線的是什麼
    每一次人工改動都有前後對照紀錄，只增不刪
    路由：只有全域 admin 改得動；其他角色 403 而且檔案一個字沒變；
          瀏覽器出錯回中文、API 出錯回 409＋錯誤碼
    停用清單與紀錄跟 learned 檔同一個資料夾——只換掉 learned 路徑的測試不會寫進真的 data/
"""
from __future__ import annotations

import asyncio
import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock
from urllib.parse import unquote

import httpx
from fastapi import FastAPI

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import adaptive_phrases as ap, admin  # noqa: E402
from app.admin_auth import Actor  # noqa: E402

SEED = [{"phrase": "鞋墊可以洗嗎", "target_type": "menu", "target_kind": "water_resistance", "source": "seed"}]
LEARNED = [{"phrase": "運費多少", "target_type": "menu", "target_kind": "shipping", "source": "adaptive"}]
PENDING = {"phrase": "鞋子濕了怎麼辦", "target_type": "menu", "target_kind": "water_resistance",
           "reason": "跟弄濕同一件事", "suggested_answer": "先陰乾。"}


class _TempData:
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        d = pathlib.Path(self._tmp.name)
        self.seed = d / "seed.json"
        self.learned = d / "learned.json"
        self.pending = d / "pending.jsonl"
        self.decisions = d / "decisions.jsonl"
        self.seed.write_text(json.dumps({"version": 1, "aliases": SEED}, ensure_ascii=False), encoding="utf-8")
        self.learned.write_text(json.dumps({"version": 1, "aliases": LEARNED}, ensure_ascii=False), encoding="utf-8")
        self.pending.write_text(json.dumps(PENDING, ensure_ascii=False) + "\n", encoding="utf-8")
        self.decisions.write_text("", encoding="utf-8")
        self._patches = [mock.patch.object(ap, "SEED_ALIASES_PATH", self.seed),
                         mock.patch.object(ap, "ACTIVE_ALIASES_PATH", self.learned),
                         mock.patch.object(ap, "PENDING_SUGGESTIONS_PATH", self.pending),
                         mock.patch.object(ap, "REVIEW_DECISIONS_PATH", self.decisions)]
        for patch in self._patches:
            patch.start()

    def tearDown(self):
        for patch in self._patches:
            patch.stop()
        self._tmp.cleanup()

    def learned_rows(self):
        return {row["phrase"]: row for row in json.loads(self.learned.read_text(encoding="utf-8"))["aliases"]}

    def log(self):
        path = self.learned.with_name(ap.ALIAS_EDIT_LOG_NAME)
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


class AliasEditingTests(_TempData, unittest.TestCase):
    def test_population(self):
        self.assertEqual({"鞋墊可以洗嗎", "運費多少"}, set(ap.load_aliases()), "種子＋學到的沒有讀進來——量錯對象了")

    def test_edit_target_marks_manual_and_survives_reload(self):
        ap.set_alias("運費多少", "運費多少", "menu", "commerce", "boss", "改接售後分流")
        row = self.learned_rows()["運費多少"]
        self.assertEqual(("commerce", "manual"), (row["target_kind"], row["source"]))
        reloaded = ap.load_aliases(self.learned)["運費多少"]
        self.assertEqual("manual", reloaded.source, "重新讀檔後「人工」不見了，自動學習會以為沒人動過")
        self.assertEqual("commerce", ap.detect_alias("運費多少").target_kind)
        entry = self.log()[-1]
        self.assertEqual(("edit", "boss"), (entry["action"], entry["actor"]))
        self.assertEqual("shipping", entry["before"]["target_kind"])
        self.assertEqual("commerce", entry["after"]["target_kind"])

    def test_learner_cannot_overwrite_a_manual_edit_or_readd_a_disabled_one(self):
        ap.set_alias("運費多少", "運費多少", "menu", "commerce", "boss")
        ap.disable_alias("鞋墊可以洗嗎", "boss", "先關掉")
        result = ap.merge_active_aliases([
            {"phrase": "運費多少", "target_type": "menu", "target_kind": "shipping"},
            {"phrase": "鞋墊可以洗嗎", "target_type": "menu", "target_kind": "water_resistance"},
            {"phrase": "發票怎麼開", "target_type": "menu", "target_kind": "invoice"},
        ])
        reasons = {r["phrase"]: r["reason"] for r in result["rejected"]}
        self.assertEqual({"運費多少": "manual_alias_kept", "鞋墊可以洗嗎": "disabled_by_admin"}, reasons)
        self.assertEqual(1, result["accepted"], "沒人動過的新句子要照常學進來")
        self.assertEqual("commerce", self.learned_rows()["運費多少"]["target_kind"])
        self.assertIsNone(ap.detect_alias("鞋墊可以洗嗎"))
        self.assertEqual("invoice", ap.detect_alias("發票怎麼開").target_kind)

    def test_learner_still_updates_what_nobody_touched(self):
        result = ap.merge_active_aliases([{"phrase": "運費多少", "target_type": "menu", "target_kind": "commerce"}])
        self.assertEqual(1, result["accepted"])
        self.assertEqual("commerce", self.learned_rows()["運費多少"]["target_kind"])

    def test_disable_and_enable_a_seed_alias(self):
        self.assertIsNotNone(ap.detect_alias("鞋墊可以洗嗎"))
        ap.disable_alias("鞋墊可以洗嗎", "boss", "講法太寬")
        self.assertIsNone(ap.detect_alias("鞋墊可以洗嗎"), "停用後顧客講這句還是命中")
        self.assertIn("鞋墊可以洗嗎", json.loads(self.seed.read_text(encoding="utf-8"))["aliases"][0]["phrase"],
                      "種子檔跟著程式碼走，停用不能改它")
        ap.enable_alias("鞋墊可以洗嗎", "boss")
        self.assertIsNotNone(ap.detect_alias("鞋墊可以洗嗎"))
        self.assertEqual(["disable", "enable"], [e["action"] for e in self.log()])

    def test_rename_a_seed_phrase_hides_the_old_one(self):
        ap.set_alias("鞋墊可以洗嗎", "鞋墊能不能水洗", "menu", "water_resistance", "boss")
        self.assertIsNone(ap.detect_alias("鞋墊可以洗嗎"))
        self.assertEqual("manual", ap.detect_alias("鞋墊能不能水洗").source)

    def test_add_new_and_refusals(self):
        ap.set_alias("", "App 當掉了", "menu", "app_help", "boss")
        self.assertEqual("app_help", ap.detect_alias("app當掉了").target_kind)
        for args, code in (
                (("", "運費多少", "menu", "shipping"), "phrase_already_exists"),
                (("不存在的句子", "新句子", "menu", "shipping"), "alias_not_found"),
                (("", "我要轉人工", "menu", "shipping"), "handoff_phrase_blocked"),
                (("", "新句子", "menu", "rm_rf"), "target_kind_not_allowed"),
                (("", "新句子", "evil", "shipping"), "target_type_not_allowed")):
            with self.subTest(code=code):
                with self.assertRaises(ValueError) as caught:
                    ap.set_alias(*args, "boss")
                self.assertEqual(code, str(caught.exception))
                self.assertIn(code, admin._ALIAS_ERROR_TEXT, "錯誤碼要有給人看的話")

    def test_approve_with_edits_records_what_went_live(self):
        item_id = ap.load_review_items()[0]["id"]
        result = ap.approve_review_item(item_id, "boss", "", edits={
            "phrase": "鞋子弄濕了", "target_type": "menu", "target_kind": "care_fit"})
        self.assertTrue(result["edited"])
        row = self.learned_rows()["鞋子弄濕了"]
        self.assertEqual(("care_fit", "manual"), (row["target_kind"], row["source"]))
        self.assertNotIn("鞋子濕了怎麼辦", self.learned_rows(), "原建議的問法不該也被啟用")
        decision = json.loads(self.decisions.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual({"phrase": "鞋子弄濕了", "target_kind": "care_fit"}, decision["edited"])
        self.assertEqual("approve_edited", self.log()[-1]["action"])

    def test_approve_without_edits_behaves_as_before(self):
        item_id = ap.load_review_items()[0]["id"]
        result = ap.approve_review_item(item_id, "boss")
        self.assertFalse(result["edited"])
        self.assertEqual("water_resistance", self.learned_rows()["鞋子濕了怎麼辦"]["target_kind"])
        self.assertNotIn("edited", json.loads(self.decisions.read_text(encoding="utf-8").splitlines()[-1]))

    def test_side_files_follow_the_learned_file(self):
        """只換掉 learned 路徑的測試（例如 test_adaptive_learning_admin_only）不能寫進真的 data/。"""
        real_log = ap.DATA_DIR / ap.ALIAS_EDIT_LOG_NAME
        real_disabled = ap.DATA_DIR / ap.DISABLED_PHRASES_NAME
        before = (real_log.exists() and real_log.stat().st_mtime, real_disabled.exists() and real_disabled.stat().st_mtime)
        ap.disable_alias("運費多少", "boss")
        self.assertTrue(self.learned.with_name(ap.DISABLED_PHRASES_NAME).exists())
        self.assertTrue(self.learned.with_name(ap.ALIAS_EDIT_LOG_NAME).exists())
        after = (real_log.exists() and real_log.stat().st_mtime, real_disabled.exists() and real_disabled.stat().st_mtime)
        self.assertEqual(before, after, "寫進真的 data/adaptive 了")

    def test_every_target_has_a_label(self):
        for target_type, kinds in ap.ALLOWLIST.items():
            with self.subTest(target_type=target_type):
                self.assertEqual(set(kinds), set(admin._ALIAS_TARGET_LABELS.get(target_type, {})),
                                 "意圖白名單跟畫面上的中文名稱對不上")


class AliasRouteTests(_TempData, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        _TempData.setUp(self)
        self.actor = Actor(1, "boss", "老闆", "admin", frozenset({1}))
        self._route_patches = [mock.patch.object(admin, "_authed", lambda token: True),
                               mock.patch.object(admin, "actor_from_token", lambda token: self.actor)]
        for patch in self._route_patches:
            patch.start()
        app = FastAPI()
        app.include_router(admin.router)
        # 瀏覽器送表單一定帶 Origin；寫入路由要求它等於本站（見 admin.same_origin）。
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://a.test",
                                        follow_redirects=False, cookies={"csbot_admin": "x"},
                                        headers={"origin": "http://a.test"})

    async def asyncTearDown(self):
        await self.client.aclose()
        for patch in self._route_patches:
            patch.stop()
        _TempData.tearDown(self)

    def setUp(self):  # IsolatedAsyncioTestCase 會呼叫；真正的準備在 asyncSetUp
        pass

    def tearDown(self):
        pass

    async def _post(self, data, accept="text/html"):
        return await self.client.post("/admin/adaptive-learning/aliases", data=data, headers={"accept": accept})

    async def test_admin_edits_through_the_page(self):
        response = await self._post({"action": "save", "old_phrase": "運費多少", "phrase": "運費多少",
                                     "target": "menu.commerce", "note": "改"})
        self.assertEqual(303, response.status_code, response.text[:300])
        self.assertIn("已儲存", unquote(response.headers["location"]))
        self.assertEqual("commerce", self.learned_rows()["運費多少"]["target_kind"])
        page = await self.client.get("/admin/adaptive-learning")
        self.assertEqual(200, page.status_code)
        for word in ("修改", "停用", "新增一條快取詞", "售後分流", "人工", "最近的人工改動"):
            self.assertIn(word, page.text)

    async def test_disable_then_page_offers_restore(self):
        await self._post({"action": "disable", "phrase": "鞋墊可以洗嗎"})
        page = (await self.client.get("/admin/adaptive-learning")).text
        self.assertIn("已停用（1）", page)
        self.assertIn("恢復", page)
        await self._post({"action": "enable", "phrase": "鞋墊可以洗嗎"})
        self.assertIsNotNone(ap.detect_alias("鞋墊可以洗嗎"))

    async def test_pending_item_can_be_edited_before_approval(self):
        page = (await self.client.get("/admin/adaptive-learning")).text
        self.assertIn("value='menu.water_resistance' selected", page, "待審建議要預先選好系統建議的答案")
        item_id = ap.load_review_items()[0]["id"]
        response = await self.client.post(f"/admin/adaptive-learning/{item_id}/approve",
                                          data={"phrase": "鞋子弄濕了", "target": "menu.care_fit", "note": ""},
                                          headers={"accept": "text/html"})
        self.assertEqual(303, response.status_code)
        self.assertIn("已改過並啟用", unquote(response.headers["location"]))
        self.assertEqual("care_fit", self.learned_rows()["鞋子弄濕了"]["target_kind"])

    async def test_browser_error_is_chinese_api_error_is_code(self):
        bad = {"action": "save", "old_phrase": "", "phrase": "我要轉人工", "target": "menu.shipping"}
        browser = await self._post(bad)
        self.assertEqual(303, browser.status_code)
        self.assertIn("不能做成快取詞", unquote(browser.headers["location"]))
        api = await self._post(bad, accept="application/json")
        self.assertEqual((409, {"code": "handoff_phrase_blocked"}), (api.status_code, api.json()))

    async def test_non_admins_are_refused_and_nothing_changes(self):
        before = (self.learned.read_bytes(), self.learned.with_name(ap.DISABLED_PHRASES_NAME).exists())
        for role in ("supervisor", "agent"):
            self.actor = Actor(2, "sup", "主管", role, frozenset({1}))
            for data in ({"action": "save", "old_phrase": "運費多少", "phrase": "運費多少", "target": "menu.commerce"},
                         {"action": "disable", "phrase": "運費多少"}):
                with self.subTest(role=role, action=data["action"]):
                    response = await self._post(data, accept="application/json")
                    self.assertEqual(403, response.status_code, response.text[:200])
        self.assertEqual(before, (self.learned.read_bytes(), self.learned.with_name(ap.DISABLED_PHRASES_NAME).exists()),
                         "擋了但還是寫進去了")
        self.assertEqual([], self.log())

    async def test_unknown_action_is_rejected(self):
        response = await self._post({"action": "drop_table", "phrase": "運費多少"})
        self.assertEqual(422, response.status_code)

    async def test_waiting_for_the_lock_does_not_freeze_the_event_loop(self):
        """Codex r6 Major：等鎖是同步 sleep，直接在 async 路由裡跑會讓顧客的對話一起停住。"""
        import threading
        import time as _time
        held, release = threading.Event(), threading.Event()

        def holder():
            with ap._store_lock(self.learned):
                held.set()
                release.wait(5)

        worker = threading.Thread(target=holder)
        worker.start()
        self.assertTrue(held.wait(5))
        ticks = 0

        async def heartbeat():
            nonlocal ticks
            while True:
                await asyncio.sleep(0.05)
                ticks += 1

        beat = asyncio.create_task(heartbeat())
        try:
            with mock.patch.object(ap, "LOCK_TIMEOUT_S", 1.0):
                started = _time.monotonic()
                response = await self._post({"action": "disable", "phrase": "運費多少"})
                waited = _time.monotonic() - started
        finally:
            release.set()
            beat.cancel()
            worker.join(5)
        self.assertEqual(303, response.status_code)
        self.assertIn("請幾秒後再按一次", unquote(response.headers["location"]))
        self.assertGreaterEqual(waited, 0.9, "前提：路由真的等了鎖")
        self.assertGreaterEqual(ticks, 10, f"等鎖的 {waited:.1f} 秒裡事件迴圈只跑了 {ticks} 次——被卡住了")

    async def test_cross_origin_writes_are_refused(self):
        """Codex r5 Major：同站不同源的頁面冒用 admin 的瀏覽器送出。"""
        before = self.learned.read_bytes()
        item_id = ap.load_review_items()[0]["id"]
        cases = [("/admin/adaptive-learning/aliases", {"action": "disable", "phrase": "運費多少"}),
                 ("/admin/adaptive-learning/aliases", {"action": "save", "old_phrase": "", "phrase": "新句子",
                                                       "target": "menu.shipping"}),
                 (f"/admin/adaptive-learning/{item_id}/approve", {"phrase": "偷改", "target": "menu.shipping"}),
                 (f"/admin/adaptive-learning/{item_id}/reject", {"note": "x"}),
                 (f"/admin/adaptive-learning/{item_id}/review", {"note": "x"})]
        for origin in (None, "null", "https://evil.a.test", "https://a.test"):
            for path, data in cases:
                with self.subTest(origin=origin, path=path):
                    headers = {"accept": "application/json"}
                    request = self.client.build_request("POST", path, data=data, headers=headers)
                    if origin is None:
                        del request.headers["origin"]
                    else:
                        request.headers["origin"] = origin
                    response = await self.client.send(request)
                    self.assertEqual((403, {"code": "ADMIN_ORIGIN_FORBIDDEN"}), (response.status_code, response.json()))
        self.assertEqual(before, self.learned.read_bytes())
        self.assertEqual([], self.log())
        self.assertEqual("", self.decisions.read_text(encoding="utf-8"))


class R5DataTests(_TempData, unittest.TestCase):
    def test_renamed_learned_phrase_is_not_relearned(self):
        """Codex r5 Major：只在學到的檔裡的問法改名後，自動學習不能把舊問法學回來。"""
        ap.set_alias("運費多少", "運費怎麼算", "menu", "shipping", "boss")
        result = ap.merge_active_aliases([{"phrase": "運費多少", "target_type": "menu", "target_kind": "shipping"}])
        self.assertEqual([{"phrase": "運費多少", "reason": "disabled_by_admin"}], result["rejected"])
        self.assertIsNone(ap.detect_alias("運費多少"))
        self.assertEqual("shipping", ap.detect_alias("運費怎麼算").target_kind)

    def _break_disabled_list(self):
        self.learned.with_name(ap.DISABLED_PHRASES_NAME).write_text("{ 壞掉了", encoding="utf-8")

    def test_broken_list_turns_shortcuts_off(self):
        """Codex r6：不用本程序的舊快照——另一個程序可能剛停用了一句，快照證明不了自己是最新的。"""
        ap.disable_alias("運費多少", "boss")
        self.assertIsNotNone(ap.detect_alias("鞋墊可以洗嗎"), "前提：沒停用的照常能用")
        self._break_disabled_list()
        self.assertEqual({}, ap.load_aliases(), "停用清單讀不到時不能當成「沒有停用」，也不能拿舊快照")

    def test_a_single_bad_row_makes_the_whole_list_unreadable(self):
        """Codex r6 Major：壞列被略過＝那一句停用悄悄解除，下一次存檔還會把壞資料蓋掉。"""
        path = self.learned.with_name(ap.DISABLED_PHRASES_NAME)
        for rows in ([{}], ["運費多少"], [{"phrase": ""}], [{"phrase": 123}],
                     [{"phrase": "鞋墊可以洗嗎"}, {"note": "沒有問法"}]):
            with self.subTest(rows=rows):
                path.write_text(json.dumps({"version": 1, "phrases": rows}, ensure_ascii=False), encoding="utf-8")
                with self.assertRaises(ValueError):
                    ap.load_disabled()
                self.assertEqual({}, ap.load_aliases())
                with self.assertRaises(ValueError):
                    ap.disable_alias("運費多少", "boss")
        path.write_text(json.dumps({"version": 1, "phrases": [{"phrase": "鞋墊可以洗嗎"}]}), encoding="utf-8")
        self.assertEqual({"鞋墊可以洗嗎"}, set(ap.load_disabled()), "好的清單照常讀得到")

    def test_rename_writes_the_disable_before_touching_learned(self):
        """Codex r6 Major：兩個檔之間失敗時，舊問法不能變成沒人記、會被學回來的狀態。"""
        real_write = ap.write_aliases

        def failing_write(*args, **kwargs):
            raise OSError("disk full")

        with mock.patch.object(ap, "write_aliases", failing_write):
            with self.assertRaises(OSError):
                ap.set_alias("運費多少", "運費怎麼算", "menu", "shipping", "boss")
        self.assertIn("運費多少", ap.load_disabled(), "learned 寫失敗之前，舊問法的停用紀錄就該在了")
        result = ap.merge_active_aliases([{"phrase": "運費多少", "target_type": "menu", "target_kind": "shipping"}])
        self.assertEqual("disabled_by_admin", result["rejected"][0]["reason"])
        with mock.patch.object(ap, "write_aliases", real_write):
            ap.set_alias("運費多少", "運費怎麼算", "menu", "shipping", "boss")
        self.assertEqual("shipping", ap.detect_alias("運費怎麼算").target_kind, "重按一次就能完成")

    def test_reject_takes_the_same_lock_as_approve(self):
        """Codex r7 Major：駁回沒上鎖時，可以跟核准交錯成「決議是駁回、快取詞卻已啟用」。"""
        import threading
        held, release = threading.Event(), threading.Event()

        def holder():
            with ap._store_lock(self.learned):
                held.set()
                release.wait(5)

        worker = threading.Thread(target=holder)
        worker.start()
        try:
            self.assertTrue(held.wait(5))
            item_id = ap.load_review_items()[0]["id"]
            with mock.patch.object(ap, "LOCK_TIMEOUT_S", 0.3):
                for action in ("rejected", "reviewed"):
                    with self.subTest(action=action):
                        with self.assertRaises(ValueError) as caught:
                            ap.mark_review_item(item_id, action, "boss", "x")
                        self.assertEqual("alias_store_busy", str(caught.exception))
            self.assertEqual("", self.decisions.read_text(encoding="utf-8"), "沒拿到鎖卻寫了決議")
        finally:
            release.set()
            worker.join(5)
        ap.approve_review_item(item_id, "boss")
        with self.assertRaises(ValueError) as caught:
            ap.mark_review_item(item_id, "rejected", "boss", "晚了")
        self.assertEqual("review_item_not_pending", str(caught.exception))

    def test_a_half_done_rename_can_be_finished_by_pressing_again(self):
        """Codex r7 Minor：最後一步（解除新問法的停用）失敗後，重按原表單要能完成，不能回「找不到」。"""
        path = self.learned.with_name(ap.DISABLED_PHRASES_NAME)
        path.write_text(json.dumps({"version": 1, "phrases": [{"phrase": "運費怎麼算", "note": "先前停用"}]},
                                   ensure_ascii=False), encoding="utf-8")
        real = ap._write_disabled
        calls = []

        def fail_second(disabled, target):
            calls.append(1)
            if len(calls) == 2:
                raise OSError("disk full")
            real(disabled, target)

        with mock.patch.object(ap, "_write_disabled", fail_second):
            with self.assertRaises(OSError):
                ap.set_alias("運費多少", "運費怎麼算", "menu", "shipping", "boss")
        self.assertIsNone(ap.detect_alias("運費多少"))
        self.assertIsNone(ap.detect_alias("運費怎麼算"), "前提：做到一半，新問法還停用著")
        ap.set_alias("運費多少", "運費怎麼算", "menu", "shipping", "boss")
        self.assertEqual("shipping", ap.detect_alias("運費怎麼算").target_kind)
        self.assertIsNone(ap.detect_alias("運費多少"))
        with self.assertRaises(ValueError) as caught:
            ap.set_alias("從來沒有這句", "運費怎麼算", "menu", "shipping", "boss")
        self.assertEqual("alias_not_found", str(caught.exception), "只放行「改名做到一半」這一種，不是所有找不到")

    def test_the_deadline_covers_waiting_for_the_thread_lock(self):
        """Codex r6 Minor：同程序另一個執行緒拿著鎖時，也要在時限內放棄。"""
        import threading
        import time as _time
        held, release = threading.Event(), threading.Event()

        def holder():
            with ap._store_lock(self.learned):
                held.set()
                release.wait(5)

        worker = threading.Thread(target=holder)
        worker.start()
        try:
            self.assertTrue(held.wait(5))
            with mock.patch.object(ap, "LOCK_TIMEOUT_S", 0.3):
                started = _time.monotonic()
                with self.assertRaises(ValueError) as caught:
                    ap.set_alias("", "新句子", "menu", "shipping", "boss")
                self.assertEqual("alias_store_busy", str(caught.exception))
                self.assertLess(_time.monotonic() - started, 2.0)
        finally:
            release.set()
            worker.join(5)

    def test_writers_refuse_to_overwrite_a_broken_list(self):
        self._break_disabled_list()
        broken = self.learned.with_name(ap.DISABLED_PHRASES_NAME).read_bytes()
        before = self.learned.read_bytes()
        for call in (lambda: ap.set_alias("", "新句子", "menu", "shipping", "boss"),
                     lambda: ap.disable_alias("運費多少", "boss"),
                     lambda: ap.merge_active_aliases([{"phrase": "新句子", "target_type": "menu",
                                                       "target_kind": "shipping"}])):
            with self.subTest(call=call):
                with self.assertRaises(ValueError) as caught:
                    call()
                self.assertEqual("disabled_list_unreadable", str(caught.exception))
        self.assertEqual(broken, self.learned.with_name(ap.DISABLED_PHRASES_NAME).read_bytes(), "壞檔被蓋掉了")
        self.assertEqual(before, self.learned.read_bytes())

    def test_another_process_holding_the_lock_blocks_writers(self):
        """Codex r5 Major：排程腳本與後台是兩個程序，執行緒鎖擋不住。這裡真的開一個程序拿著鎖。"""
        import subprocess
        import time as _time
        child = subprocess.Popen(
            [sys.executable, "-c",
             "import sys, time, pathlib; sys.path.insert(0, sys.argv[1]);"
             "from app import adaptive_phrases as ap;"
             "cm = ap._store_lock(pathlib.Path(sys.argv[2])); cm.__enter__();"
             "print('locked', flush=True); time.sleep(3); cm.__exit__(None, None, None)",
             str(ROOT), str(self.learned)],
            stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual("locked", child.stdout.readline().strip())
            with mock.patch.object(ap, "LOCK_TIMEOUT_S", 0.3):
                started = _time.monotonic()
                with self.assertRaises(ValueError) as caught:
                    ap.set_alias("", "新句子", "menu", "shipping", "boss")
                self.assertEqual("alias_store_busy", str(caught.exception))
                self.assertLess(_time.monotonic() - started, 2.5)
            self.assertNotIn("新句子", self.learned_rows(), "拿不到鎖卻還是寫了")
        finally:
            child.wait(timeout=10)
        ap.set_alias("", "新句子", "menu", "shipping", "boss")
        self.assertIn("新句子", self.learned_rows(), "鎖放掉之後要寫得進去")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
