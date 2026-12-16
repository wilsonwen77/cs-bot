"""空狀態指出的下一步，必須是真的走得到的地方。

2026-09-06 抓到的：`/admin/forms` 的空狀態寫著「目前要用程式建立表單
（forms.create_form 加 add_question）」。那句話在表單設定頁做出來以前是對的，
頁面上線之後沒有人回頭改它——於是它把使用者導去寫 Python，
**而正確答案就在側欄上、兩個點擊的距離**。

## 為什麼空狀態特別容易爛掉

它只在「什麼都還沒有」的時候出現，而那正是沒有人會回頭看的狀態。
新功能上線時，所有人都在看有資料的那一頁；空的那一頁要等到下一個
新品牌、新環境、或某天資料被清空才會再現身，而那時候寫它的人已經忘了。

順帶一提，同一天還發生過另一件同型的事：盤點文件把「表單一筆都沒有」
判成「功能不存在」，因為兩者在畫面上長得一模一樣。空狀態會騙人，
騙的不只是使用者。

## 這條測試怎麼守

只問一件事：空狀態裡的連結指得到嗎。文案本身不管——那是產品的事，
而且釘住文案等於下次改一個字就紅。連結不同：它有一個可以被機械檢查的
真假值，而 link rot 正是這種文案最常見的爛法。
"""
from __future__ import annotations

import pathlib
import re
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# 空狀態區塊：<div class='empty'> 或 class="empty"，抓到該區塊結束為止。
EMPTY_BLOCK = re.compile(r"class=['\"]empty['\"](.{0,600}?)</div>", re.S)
HREF = re.compile(r"href=['\"](/[^'\"#?]*)")

# 站外或動態組出來的連結不在此列。
SKIP_PREFIXES = ("http://", "https://", "mailto:")


def _admin_sources():
    for path in sorted((ROOT / "app").glob("admin*.py")):
        yield path.name, path.read_text(encoding="utf-8")


def _empty_state_links():
    """回傳 [(檔名, 連結)]：空狀態文案裡指出去的每一個站內連結。"""
    found = []
    for name, source in _admin_sources():
        for block in EMPTY_BLOCK.findall(source):
            for href in HREF.findall(block):
                if href.startswith(SKIP_PREFIXES):
                    continue
                found.append((name, href))
    return found


class EmptyStatesPointSomewhereRealTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from app.main import app

        # 用 OpenAPI 而不是走訪 app.routes：這個版本的 FastAPI 把
        # include_router 的內容包成 _IncludedRouter 延後展開，
        # 直接數 app.routes 會數到 0，看起來像「什麼都沒掛上」。
        cls.paths = set(app.openapi()["paths"])

    def test_the_scanner_finds_some_empty_states(self):
        """掃描器失效的話，下面那條會是一句永遠成立的空話。

        後台頁面本來就有好幾個空狀態（表單、標籤、工單、群發……），
        掃到 0 個代表正則對不上現在的寫法，而不是「大家都寫得很好」。
        """
        self.assertGreaterEqual(
            len(_empty_state_links()), 3,
            "空狀態掃描器找不到任何連結，它可能已經認不得現在的寫法了")

    def test_every_empty_state_link_goes_somewhere_that_exists(self):
        """空狀態叫人去的地方，要真的在。

        指向不存在的路由，使用者按下去得到 404——而他當下正處在
        「我什麼都還沒有、不知道怎麼開始」的狀態，那一下會直接讓他放棄。
        """
        broken = [
            f"{name} → {href}"
            for name, href in _empty_state_links()
            if href not in self.paths
        ]
        self.assertEqual(broken, [], (
            "這些空狀態指向不存在的路由，使用者照著點會拿到 404：\n  "
            + "\n  ".join(broken)))


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
