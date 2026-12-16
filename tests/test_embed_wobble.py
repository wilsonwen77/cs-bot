# -*- coding: utf-8 -*-
"""官網客服氣泡：不定時小小晃一下，但只在該晃的時候晃。

團隊 2026-09-10：
    「官網版客服圖示設成每 30 秒晃動一次。」
    「那個圖標要每 10 到 30 秒不定時的小小晃動一下，讓人家知道他是有用的。」

`web/embed.js` 服務所有品牌，所以這一份守的是：
    沒帶 wobble        → 完全不動（別的品牌沒有要求）
    wobble=10-30       → 每次隔 10～30 秒之間隨機一個時間，每晃完一次重新抽
    wobble=30          → 固定每 30 秒（舊寫法照樣可用）
    太小／亂填         → 下限 10 秒；整個亂填就不動
    小小晃動           → 角度不超過 8°、0.6 秒結束
    減少動態效果       → 不動（無障礙設定，不是偏好）
    視窗開著／分頁在背景 → 不晃，但計時繼續（關起來之後還會再提醒）
    lang               → 要往下傳到聊天視窗

用 node 在假 DOM 裡真的執行那支檔案（tests/embed_js_harness.js），
Math.random 由測試指定，才量得到「最短」與「最長」兩端。
"""
from __future__ import annotations

import json
import pathlib
import shutil
import subprocess
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
HARNESS = ROOT / "tests" / "embed_js_harness.js"
BASE = "https://demo.example.com/embed.js?tenant=uttec"


def _run(src, **opts):
    node = shutil.which("node")
    if node is None:
        raise unittest.SkipTest("這台沒有 node——這支測試量不到 embed.js 的實際行為")
    p = subprocess.run([node, str(HARNESS), json.dumps({"src": src, **opts})],
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    if p.returncode != 0:
        raise AssertionError(f"embed.js 在假 DOM 裡跑壞了：{p.stderr[-600:]}")
    return json.loads(p.stdout)


class WobbleIsOptIn(unittest.TestCase):
    def test_no_param_means_no_timer(self):
        self.assertEqual([], _run(BASE)["wobbleDelays"], "沒要求晃動的品牌網站多了一個計時器")

    def test_garbage_is_ignored(self):
        for value in ("abc", "", "-", "x-30"):
            with self.subTest(wobble=value):
                self.assertEqual([], _run(BASE + "&wobble=" + value)["wobbleDelays"])


class TenToThirtySecondsAtRandom(unittest.TestCase):
    def test_shortest_draw_is_ten_seconds(self):
        out = _run(BASE + "&wobble=10-30", random=[0])
        self.assertEqual([10000], out["wobbleDelays"])

    def test_longest_draw_is_thirty_seconds(self):
        out = _run(BASE + "&wobble=10-30", random=[0.99999])
        self.assertEqual([30000], out["wobbleDelays"])

    def test_every_wobble_draws_a_new_gap(self):
        """不定時：晃完要重新抽下一次，不是固定節拍。"""
        out = _run(BASE + "&wobble=10-30", random=[0, 0.5])
        self.assertTrue(out["rescheduled"], "晃一次之後就不再晃了")
        self.assertEqual(10000, out["wobbleDelays"][0])
        self.assertEqual(20000, out["nextDelay"], "第二次沒有重新抽間隔")
        self.assertEqual(1, out["ticksClosed"], "時間到了卻沒有晃")

    def test_fixed_value_still_works(self):
        out = _run(BASE + "&wobble=30", random=[0.7])
        self.assertEqual([30000], out["wobbleDelays"])

    def test_floor_is_ten_seconds(self):
        self.assertEqual([], _run(BASE + "&wobble=5")["wobbleDelays"])
        self.assertEqual([], _run(BASE + "&wobble=5-30")["wobbleDelays"],
                         "下限低於 10 秒時整個不啟用，免得變成干擾")

    def test_reversed_range_collapses_to_the_minimum(self):
        out = _run(BASE + "&wobble=30-10", random=[0.9])
        self.assertEqual([30000], out["wobbleDelays"])


class ItIsASmallWobble(unittest.TestCase):
    def test_angle_and_duration_are_small(self):
        out = _run(BASE + "&wobble=10-30", random=[0, 0])
        self.assertLessEqual(out["maxDeg"], 8, "晃太大了，團隊 要的是「小小」晃動")
        self.assertGreater(out["maxDeg"], 0)
        self.assertLessEqual(out["duration"], 700)


class WobbleKnowsWhenToStayStill(unittest.TestCase):
    def test_reduced_motion_means_no_timer(self):
        self.assertEqual([], _run(BASE + "&wobble=10-30", reduceMotion=True)["wobbleDelays"])

    def test_no_wobble_while_the_chat_is_open(self):
        out = _run(BASE + "&wobble=10-30")
        self.assertEqual(0, out["ticksOpen"], "人已經在聊了，氣泡還在晃")

    def test_no_wobble_in_a_background_tab_but_it_keeps_counting(self):
        out = _run(BASE + "&wobble=10-30", hidden=True)
        self.assertEqual(0, out["ticksClosed"])
        self.assertTrue(out["rescheduled"], "分頁回到前景之後就再也不會晃了")

    def test_old_browsers_without_animate_do_not_break(self):
        out = _run(BASE + "&wobble=10-30", noAnimate=True)
        self.assertEqual([], out["wobbleDelays"])
        self.assertIsNotNone(out["frameSrc"], "沒有 animate 的瀏覽器連聊天視窗都掛不上去")


class LangReachesTheChatWindow(unittest.TestCase):
    def test_lang_is_forwarded(self):
        out = _run(BASE + "&lang=en&wobble=10-30")
        self.assertTrue(out["frameSrc"].startswith("https://demo.example.com/widget?tenant=uttec&lang=en&v="),
                        out["frameSrc"])

    def test_no_lang_means_no_lang(self):
        src = _run(BASE)["frameSrc"]
        self.assertTrue(src.startswith("https://demo.example.com/widget?tenant=uttec&v="), src)
        self.assertNotIn("lang=", src)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
