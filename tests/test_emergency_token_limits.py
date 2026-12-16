"""ADMIN_TOKEN 緊急管理員的界線。

2026-09-01 稽核發現：`ADMIN_TOKEN` 是一把永不過期、無法從介面撤銷、
稽核紀錄 user_id 寫 NULL 的萬用鑰匙。它存在的理由是救援——
「還沒有任何帳號」或「所有帳號都進不去」時要有辦法進得去。

所以不能拿掉它（會有鎖死風險），但要把它限縮成救援工具：
可以登入、可以看、可以管帳號；不能做破壞性或影響顧客的操作，
那些必須由具名帳號執行，稽核才追得到人。
"""
from __future__ import annotations

import pathlib
import sys
import unittest
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import admin

MAIN_SOURCE = (ROOT / "app" / "main.py").read_text(encoding="utf-8")


def _emergency():
    return admin.admin_auth.Actor(None, admin.EMERGENCY_ADMIN, "緊急管理員",
                                  "admin", frozenset(), True)


def _named_admin():
    return admin.admin_auth.Actor(7, "wilson", "團隊", "admin", frozenset())


class EmergencyIdentificationTests(unittest.TestCase):
    def test_the_token_actor_is_recognisable(self):
        self.assertTrue(admin.is_emergency_admin(_emergency()))

    def test_a_named_admin_is_not_mistaken_for_the_emergency_one(self):
        # 認錯人會把正常管理員也擋掉，比不擋還糟。
        self.assertFalse(admin.is_emergency_admin(_named_admin()))
        self.assertFalse(admin.is_emergency_admin(
            admin.admin_auth.Actor(3, "agent", "客服", "agent", frozenset({21}))))

    def test_nobody_is_not_an_emergency_admin(self):
        self.assertFalse(admin.is_emergency_admin(None))

    def test_an_account_that_merely_shares_the_name_still_needs_null_user_id(self):
        # 具名帳號就算取名叫 emergency-admin，也不該被當成那把權杖。
        impostor = admin.admin_auth.Actor(9, admin.EMERGENCY_ADMIN, "冒名",
                                          "admin", frozenset())
        self.assertFalse(admin.is_emergency_admin(impostor))


class EmergencyScopeTests(unittest.TestCase):
    def test_destructive_paths_are_listed(self):
        denied = admin.EMERGENCY_ADMIN_DENIED
        for path in ("/admin/knowledge/", "/admin/reindex", "/admin/tenants/"):
            self.assertIn(path, denied, f"{path} 應該禁止緊急管理員操作")

    def test_account_management_stays_open_so_recovery_is_possible(self):
        # 全部鎖死等於把自己鎖在門外——救援路徑必須留著。
        for path in ("/admin/accounts", "/admin/accounts/1/invite",
                     "/admin/login", "/admin/logout"):
            self.assertFalse(
                path.startswith(admin.EMERGENCY_ADMIN_DENIED),
                f"{path} 是救援路徑，不可禁止，否則帳號全壞時進不去",
            )

    def test_the_middleware_blocks_and_logs(self):
        # 這兩件事缺一不可：擋下來，而且留下痕跡。
        self.assertIn("is_emergency_admin(actor)", MAIN_SOURCE)
        self.assertIn("EMERGENCY_TOKEN_FORBIDDEN", MAIN_SOURCE)
        self.assertIn("緊急管理員權杖使用中", MAIN_SOURCE,
                      "每次使用都要留下 log，否則沒人知道那把鑰匙被動過")

    def test_only_post_is_blocked_so_viewing_still_works(self):
        # 救援時要看得到現況才知道要修什麼。
        start = MAIN_SOURCE.index("is_emergency_admin(actor)")
        block = MAIN_SOURCE[start:start + 700]
        self.assertIn('request.method == "POST"', block,
                      "只擋寫入動作；唯讀查看要留著")


class EmergencyDeniedPathProbeTests(unittest.TestCase):
    """蓄意違規：逐一確認每個禁止路徑真的會被前綴比對攔下。

    **2026-09-08 發現這張表原本是可以漏人的。**那天加了
    `/admin/short-links/` 到 `EMERGENCY_ADMIN_DENIED`，全套 2625 條沒有一條
    覆蓋它——把那一行刪掉，什麼都不會紅。原因是下面 `probes` 是**手寫的**，
    而清單是另外一份：清單長出新的一項，這裡不會有任何東西提醒你補。

    所以現在有兩條：一條照樣逐一實測（手寫的探針比自動生成的更能表達
    「這條路徑真的存在」），另一條檢查覆蓋率——**清單上每一項都必須至少
    被一個探針打到**，漏了就紅在補探針的人臉上，而不是等到有人濫用那把權杖。
    """

    # 每個禁止前綴至少要有一個「應該被擋」的探針落在它底下。
    PROBES = {
        "/admin/knowledge/12/approve": True,
        "/admin/self-learning/abc/review": True,
        "/admin/adaptive-learning/x/reject": True,
        "/admin/reindex": True,
        "/admin/tenants/3/save": True,
        "/admin/service-hours/2/save": True,
        "/admin/campaigns/7/send": True,
        "/admin/members/9/tags": True,
        # 短碼＝用我們的網域名義把人導去任何地方，所以建立要擋。
        "/admin/short-links/create": True,
        "/admin/tag-rules/1/run": True,
        "/admin/form-setup/3/delete": True,
        # 官網機器人的自稱與歡迎詞＝顧客打開聊天視窗看到的第一句話（2026-09-11 新頁）。
        "/admin/web-bots/21/save": True,
        # 下面六項是這條覆蓋率測試第一次跑就抓出來的：它們在清單上待了
        # 好一陣子，但一個探針都沒有——刪掉任何一項，全套都不會紅。
        "/admin/knowledge-import/upload": True,
        "/admin/journeys/4/simulate": True,
        "/admin/rich-menus/2/publish": True,
        "/admin/lottery/5/draw": True,
        "/admin/birthdays/greetings/send": True,
        "/admin/catalog/8/save": True,
        # 這些必須放行
        "/admin/accounts/create": False,
        "/admin/handoffs/5/claim": False,
        "/admin/login": False,
        # 唯讀查看要留著：救援時得先看得到現況才知道要修什麼。
        "/admin/short-links": False,
    }

    def test_each_denied_prefix_actually_matches_a_real_route(self):
        for path, should_block in self.PROBES.items():
            blocked = path.startswith(admin.EMERGENCY_ADMIN_DENIED)
            self.assertEqual(
                blocked, should_block,
                f"{path} 預期{'被擋' if should_block else '放行'}，實際{'被擋' if blocked else '放行'}",
            )

    def test_every_denied_prefix_has_at_least_one_probe(self):
        """清單上有、探針裡沒有 ⇒ 那一項是空的，刪掉它不會有東西變紅。"""
        probed = [path for path, blocked in self.PROBES.items() if blocked]
        uncovered = sorted(
            prefix for prefix in admin.EMERGENCY_ADMIN_DENIED
            if not any(path.startswith(prefix) for path in probed)
        )
        self.assertEqual(
            [], uncovered,
            "EMERGENCY_ADMIN_DENIED 這幾項沒有任何探針打到，等於沒有被測："
            f"{uncovered}。請在 PROBES 補一條落在它底下的路徑（值填 True）")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
