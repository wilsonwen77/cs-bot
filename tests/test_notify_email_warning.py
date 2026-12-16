"""通知信箱留空的代價要寫在欄位旁邊（2026-09-05，另一個 session 實測後提出）。

`app/notify.py` 的 `_recipient_for` 在品牌沒填 notify_email 時，會退回全域的
`handoff_notify_to`。那封信裡有顧客的電話、Email 與整段對話逐字稿——
所以留空不是「不寄」，是「寄到別的地方去」。

畫面上原本只寫「留空則用全域設定」。那句話技術上正確，但看不出代價；
查正式庫的結果是四個品牌全部留空，顧客個資都落在同一個信箱。

這裡守三件事：警告存在、只在留空時出現、以及 notify.py 的退路行為沒有被改掉——
最後一條是關鍵：哪天有人讓它「沒填就不寄」，這段警告就會變成一句謊話。
"""
from __future__ import annotations

import pathlib
import re
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.admin import _notify_email_warning  # noqa: E402

NOTIFY = (ROOT / "app" / "notify.py").read_text(encoding="utf-8")
ADMIN = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")


class NotifyEmailWarningTests(unittest.TestCase):
    def test_an_empty_field_says_where_the_mail_actually_goes(self):
        for empty in ({}, {"notify_email": None}, {"notify_email": ""}, {"notify_email": "   "}):
            with self.subTest(value=empty):
                warning = _notify_email_warning(empty)
                self.assertIn("全域信箱", warning,
                              f"{empty} 是留空，應該要警告信會寄到全域信箱")
                self.assertIn("逐字稿", warning, "要說清楚信裡有什麼，不能只說「用全域設定」")

    def test_a_filled_field_stays_quiet(self):
        """填好了就別再唸。

        每次都出現的警告會被學會忽略，於是真正該注意的那一次也看不見。
        """
        self.assertEqual("", _notify_email_warning({"notify_email": "ops@example.com"}))

    def test_the_warning_is_attached_to_the_field_it_describes(self):
        """警告放在別的地方就不算數——要在同一個 <label> 裡。"""
        label = re.search(r"<label><span>轉真人通知收件信箱</span>.*?</label>", ADMIN, re.S)
        self.assertIsNotNone(label, "找不到通知信箱欄位，錨點過期了")
        self.assertIn("_notify_email_warning", label.group(0))

    def test_the_fallback_the_warning_describes_still_exists(self):
        """如果哪天改成「沒填就不寄」，這段警告就變成謊話。

        比對的是 notify.py 真正的退路行為，不是註解裡的說法。
        """
        recipient = re.search(r"def _recipient_for\(.*?\n\n", NOTIFY, re.S).group(0)
        self.assertIn("handoff_notify_to", recipient,
                      "退路不再是全域信箱了，品牌管理頁那句警告要跟著改")
        self.assertIn("or ", recipient, "退路不再是「空值就換全域」的形狀了")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
