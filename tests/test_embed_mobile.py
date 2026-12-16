# -*- coding: utf-8 -*-
"""手機上的客服視窗：看得到官網、找得到出口。

團隊 2026-09-10：「客服的視窗跳出來之後在手機版本會將整個視窗都蓋住，
我需要留一些些讓使用者看得到他是卡在這個官網的頁面裡面的，並且有按鈕可以縮小關閉。」

原本手機版是 100vw × 100dvh 貼齊四邊：
    - 看不到官網（以為被帶離開了）
    - 聊天視窗裡沒有關閉鍵
    - 右下角的氣泡剛好壓在「送出」上

這一份守的是：
    手機        → 上方留一段、圓角抽屜、後面有遮罩；氣泡在開著時藏起來
    點遮罩      → 收起來
    縮小鍵      → 只有我們自己的 iframe、我們自己的來源送的才算
    桌機        → 行為不變（沒有遮罩、氣泡一直在）
    widget 裡   → 嵌在官網時才顯示縮小鍵；按了送出 csbot:minimize

embed.js 用 node 在假 DOM 裡真的跑（tests/embed_js_harness.js）；
widget.html 的縮小鍵那一段也抽出來真的跑，不比對字串。
"""
from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
HARNESS = ROOT / "tests" / "embed_js_harness.js"
BASE = "https://demo.example.com/embed.js?tenant=uttec"
WIDGET = (ROOT / "web" / "widget.html").read_text(encoding="utf-8")


def _node():
    node = shutil.which("node")
    if node is None:
        raise unittest.SkipTest("這台沒有 node——量不到嵌入腳本的實際行為")
    return node


def _run(**opts):
    opts.setdefault("src", BASE)
    p = subprocess.run([_node(), str(HARNESS), json.dumps(opts)],
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    if p.returncode != 0:
        raise AssertionError(f"embed.js 在假 DOM 裡跑壞了：{p.stderr[-600:]}")
    return json.loads(p.stdout)


class PhoneShowsTheSiteBehind(unittest.TestCase):
    def setUp(self):
        self.out = _run(width=390)

    def test_top_of_the_site_stays_visible(self):
        opened = self.out["opened"]
        self.assertTrue(opened["open"])
        # 上方 72px 看得到官網
        self.assertIn("- 72px", opened["frameHeight"], "手機版又蓋滿整個畫面了")
        self.assertNotIn(opened["frameHeight"], ("100dvh", "100vh"))
        self.assertIn("- 72px", opened["frameMaxHeight"])
        self.assertEqual("16px 0 0 0", opened["frameRadius"], "朝向官網的上角要圓，貼齊螢幕的邊不用")

    def test_only_the_left_shows_the_site(self):
        """團隊 2026-09-11：「左右的寬度再窄一點」→「只要露左邊就好。」"""
        opened = self.out["opened"]
        self.assertEqual("calc(100vw - 32px)", opened["frameWidth"], "左邊要留 32px 看得到官網")
        self.assertEqual("0", opened.get("frameRight"), "右邊要貼齊螢幕")
        self.assertEqual("0", opened.get("frameBottom"), "底部要貼齊螢幕")

    def test_left_side_setting_mirrors(self):
        """氣泡在左邊的品牌：卡片貼左、露右邊。"""
        opened = _run(src=BASE + "&side=left", width=390)["opened"]
        self.assertEqual("0", opened.get("frameLeft"))
        self.assertEqual("0 16px 0 0", opened["frameRadius"])

    def test_shade_is_shown_behind_the_drawer(self):
        self.assertTrue(self.out["hasShade"])
        self.assertEqual("block", self.out["opened"]["shadeDisplay"])

    def test_bubble_does_not_sit_on_the_send_button(self):
        self.assertEqual("none", self.out["opened"]["btnDisplay"])

    def test_tapping_the_shade_closes_and_brings_the_bubble_back(self):
        after = self.out["afterShadeClick"]
        self.assertFalse(after["open"])
        self.assertEqual("flex", after["btnDisplay"], "收起來之後要有東西可以再打開")

    def test_turning_to_desktop_width_while_open(self):
        out = _run(width=390, resizeTo=1280)
        after = out["afterResize"]
        self.assertTrue(after["open"])
        self.assertEqual("none", after["shadeDisplay"], "桌機寬度不該留著遮罩")
        self.assertEqual("flex", after["btnDisplay"])
        self.assertEqual("580px", after["frameHeight"])


class MinimizeOnlyFromOurOwnFrame(unittest.TestCase):
    def setUp(self):
        self.out = _run(width=390)

    def test_the_real_minimize_message_closes(self):
        self.assertFalse(self.out["afterMinimize"]["open"])
        self.assertEqual("flex", self.out["afterMinimize"]["btnDisplay"])

    def test_other_frames_on_the_site_cannot_close_it(self):
        self.assertTrue(self.out["afterForeignSource"], "官網上別的 iframe 送一句話就把客服關掉了")

    def test_wrong_origin_cannot_close_it(self):
        self.assertTrue(self.out["afterForeignOrigin"])

    def test_other_message_types_are_ignored(self):
        self.assertTrue(self.out["afterOtherType"])


class DesktopUnchanged(unittest.TestCase):
    def test_desktop_has_no_shade_and_keeps_the_bubble(self):
        out = _run(width=1280)
        opened = out["opened"]
        self.assertEqual("none", opened["shadeDisplay"])
        self.assertEqual("flex", opened["btnDisplay"])
        self.assertEqual("580px", opened["frameHeight"])

    def test_minimize_works_on_desktop_too(self):
        self.assertFalse(_run(width=1280)["afterMinimize"]["open"])


class TheChatWindowIsNeverServedStale(unittest.TestCase):
    """2026-09-11 實犯：伺服器早就是新版，團隊 的手機卻一直開舊的聊天視窗。

    存取紀錄裡他的裝置**一次都沒來要 /widget**——瀏覽器依 Last-Modified 自己推算
    「還新鮮」，舊版沒有縮小鍵、招呼語也寫死中文。兩道都要：
        伺服器  /widget 回 Cache-Control: no-cache（每次用前都要問）
        嵌入碼  iframe 網址帶版本號（網址一換，快取裡就不可能有它）
    """

    def _get(self, path):
        import asyncio
        import httpx
        sys_path = str(ROOT)
        import sys as _sys
        if sys_path not in _sys.path:
            _sys.path.insert(0, sys_path)
        from app import main as app_main

        async def go():
            transport = httpx.ASGITransport(app=app_main.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
                return await c.get(path)
        return asyncio.run(go())

    def test_widget_must_be_revalidated(self):
        r = self._get("/widget?tenant=uttec")
        self.assertEqual(200, r.status_code)
        self.assertIn("no-cache", r.headers.get("cache-control", ""),
                      "聊天視窗沒有 Cache-Control，瀏覽器會自己決定要快取多久")

    def test_embed_script_is_not_cached_for_hours(self):
        r = self._get("/embed.js?tenant=uttec")
        cc = r.headers.get("cache-control", "")
        m = re.search(r"max-age=(\d+)", cc)
        self.assertIsNotNone(m, cc)
        self.assertLessEqual(int(m.group(1)), 600, "改版後訪客要等太久才拿到新版")

    def test_iframe_url_carries_the_build(self):
        src = _run(width=390)["frameSrc"]
        build = re.search(r"var BUILD = '([^']+)'", (ROOT / "web" / "embed.js").read_text(encoding="utf-8"))
        self.assertIsNotNone(build)
        self.assertTrue(src.endswith("&v=" + build.group(1)), src)


class PhoneInputDoesNotZoom(unittest.TestCase):
    """iOS Safari 對 16px 以下的輸入框會在聚焦時放大整頁（Codex 異質審查 2026-09-10）。"""

    def test_phone_width_inputs_are_16px(self):
        css = re.sub(r"/\*.*?\*/", "", WIDGET, flags=re.S)
        m = re.search(r"@media \(max-width: 480px\) \{([^{}]*\{[^{}]*\})\s*\}", css)
        self.assertIsNotNone(m, "手機寬度沒有輸入框字級的規則")
        self.assertRegex(m.group(1), r"\binput\b")
        self.assertIn("font-size: 16px", m.group(1))


class WidgetHasAMinimizeButton(unittest.TestCase):
    """widget.html 裡那一段縮小鍵的程式，抽出來真的執行。"""

    SCRIPT = re.search(r'<script id="csbot-minimize">(.*?)</script>', WIDGET, re.S)

    def _exec(self, embedded):
        self.assertIsNotNone(self.SCRIPT, "widget.html 裡找不到縮小鍵的程式——量錯對象了")
        program = """
const vm = require('vm');
const posted = [];
const btn = { hidden: true, listeners: {}, addEventListener(e, f) { (this.listeners[e] = this.listeners[e] || []).push(f); } };
const parent = { postMessage(msg, target) { posted.push({ msg, target }); } };
const win = {};
win.parent = %s ? parent : win;
const ctx = { window: win, document: { getElementById: (id) => id === 'minimize' ? btn : null } };
vm.createContext(ctx);
vm.runInContext(%s, ctx);
(btn.listeners.click || []).forEach((f) => f());
process.stdout.write(JSON.stringify({ hidden: btn.hidden, posted }));
""" % ("true" if embedded else "false", json.dumps(self.SCRIPT.group(1)))
        p = subprocess.run([_node(), "-"], input=program, capture_output=True,
                           text=True, encoding="utf-8", timeout=60)
        if p.returncode != 0:
            raise AssertionError(p.stderr[-600:])
        return json.loads(p.stdout)

    def test_button_is_in_the_header(self):
        header = WIDGET[WIDGET.index("<header>"):WIDGET.index("</header>")]
        self.assertIn('id="minimize"', header)
        self.assertIn("縮小", header)

    def test_embedded_shows_it_and_asks_the_parent_to_minimize(self):
        out = self._exec(embedded=True)
        self.assertFalse(out["hidden"])
        self.assertEqual([{"msg": {"type": "csbot:minimize"}, "target": "*"}], out["posted"])

    def test_opened_directly_it_stays_hidden(self):
        out = self._exec(embedded=False)
        self.assertTrue(out["hidden"], "沒有外層可以收的時候，不該放一個按了沒反應的鍵")
        self.assertEqual([], out["posted"])


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
