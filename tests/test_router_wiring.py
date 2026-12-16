"""路由接線實證：模組存在 ≠ 系統會用它。

2026-09-01 的封存紀錄裡有一個 818 行、真產線呼叫 0 次的功能——
「程式寫好不等於系統會用它，就像買了家電沒插插頭」。短網址就是最容易
重演那件事的東西：模組寫好了、測試全綠了、但 /r/{code} 這個網址不存在，
而沒有人會發現，因為沒有任何測試在問「它掛上去了嗎」。

這個檔案就是問那一句。刻意不啟動整個 app（那要資料庫與模型），
只檢查路由表——路由是靜態宣告，值得用最便宜的方式守住。
"""
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

MAIN_SOURCE = (ROOT / "app" / "main.py").read_text(encoding="utf-8")


class RouterWiringTests(unittest.TestCase):
    def test_the_short_link_router_is_mounted(self):
        """短碼會被印在包裝與傳單上。沒掛路由的話那些紙全部指向 404。"""
        self.assertIn("link_channel", MAIN_SOURCE, "link_channel 沒有被 import")
        self.assertIn("app.include_router(link_channel.router)", MAIN_SOURCE,
                      "link_channel 有 import 但沒有掛上去——家電入庫沒插電")

    def test_every_imported_channel_is_actually_mounted(self):
        """避免下一個通道重演同一件事：import 了卻忘記 include_router。"""
        import re
        imported = re.search(r"from \.channels import ([^\n]+)", MAIN_SOURCE)
        self.assertIsNotNone(imported, "找不到 channels 的 import")
        for name in [n.strip() for n in imported.group(1).split(",")]:
            self.assertIn(f"app.include_router({name}.router)", MAIN_SOURCE,
                          f"{name} 被 import 了卻沒有掛上路由")

    def test_the_short_link_path_is_the_short_one(self):
        """短網址的價值就在短。/r/{code} 之外的任何前綴都會讓它失去意義。"""
        source = (ROOT / "app" / "channels" / "link_channel.py").read_text(encoding="utf-8")
        self.assertIn('"/r/{code}"', source,
                      "短網址路徑不是 /r/{code}——印出去的紙就對不上了")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
