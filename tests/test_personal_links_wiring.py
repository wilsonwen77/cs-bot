"""發送時，訊息裡的自家短網址要換成收件人各自的版本。

這一刀之前，短網址的「誰點過」永遠是空的：能力做好了，沒有人呼叫。
這個檔案測的就是那條接線，而且特別盯住兩種寫錯的方式：

    每個人拿到同一條連結  —— 就地修改那份稿子，第二個人拿到第一個人的識別碼。
                            這比沒有識別碼糟得多：點擊會被算到別人頭上，
                            然後分眾照著錯的資料挑下一批收件人。
    別人的網址也被改      —— 訊息裡常常還有官網、產品頁。誤改別人的網址
                            會讓顧客點到壞連結，那是顧客問題不是統計問題。
"""
import pathlib
import sys
import unittest
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from db_isolated_schema import IsolatedSchemaTestCase  # noqa: E402
from app import members, short_links  # noqa: E402

BASE = "https://example.test"

SENDER_SOURCE = (ROOT / "app" / "broadcast_sender.py").read_text(encoding="utf-8")
JOURNEY_SOURCE = (ROOT / "app" / "journeys.py").read_text(encoding="utf-8")


class PersonalLinkTests(IsolatedSchemaTestCase):
    WHAT = "訊息裡的短網址換成收件人自己的"
    PREFIX = "plink"
    EXTRA_MIGRATIONS = ("025-short-links.sql", "032-click-attribution.sql")

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"pl-{stamp}", f"連結測試服務 {stamp}")
            self.tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"pl-{stamp}", "連結測試品牌", sid)
        self.code = await short_links.create(
            self.pool, self.tenant_id, "https://uttec.example/autumn")
        self.other_code = await short_links.create(
            self.pool, self.tenant_id, "https://uttec.example/sizes")
        self.alice = await members.ensure_member(
            self.pool, tenant_id=self.tenant_id, channel="line",
            external_user_id=f"U{uuid.uuid4().hex}")
        self.bob = await members.ensure_member(
            self.pool, tenant_id=self.tenant_id, channel="line",
            external_user_id=f"U{uuid.uuid4().hex}")

    def _text(self, *codes) -> dict:
        body = "秋季保養開始了\n" + "\n".join(f"{BASE}/r/{c}" for c in codes)
        return {"type": "text", "text": body}

    async def _swap(self, message, member_id):
        return await short_links.personalise(
            self.pool, message, member_id, base_url=BASE)

    # ------------------------------------------------ 每個人各自一條
    async def test_two_people_get_different_links(self):
        """就地修改那份稿子的話，第二個人會拿到第一個人的識別碼——
        點擊被算到別人頭上，然後分眾照著錯的資料挑下一批收件人。"""
        draft = self._text(self.code)
        for_alice = await self._swap(draft, self.alice)
        for_bob = await self._swap(draft, self.bob)
        self.assertNotEqual(for_alice["text"], for_bob["text"])
        self.assertIn(f"~{self.alice}~", for_alice["text"])
        self.assertIn(f"~{self.bob}~", for_bob["text"])

    async def test_the_draft_itself_is_never_modified(self):
        draft = self._text(self.code)
        original = draft["text"]
        await self._swap(draft, self.alice)
        self.assertEqual(draft["text"], original, "原稿被就地改掉了")

    async def test_the_personalised_link_actually_resolves_back_to_that_person(self):
        """換出來的網址要真的驗得過——換得漂亮但驗不過，
        結果是全部算成匿名，而那從外面完全看不出來。"""
        swapped = await self._swap(self._text(self.code), self.alice)
        segment = swapped["text"].rsplit("/r/", 1)[1].strip()
        found = await short_links.resolve_click(self.pool, segment)
        self.assertIsNotNone(found.target, f"自己組的網址轉不出去：{segment}")
        self.assertEqual(found.member_id, self.alice, "驗出來的人不是原本那一位")
        self.assertEqual(found.code, self.code,
                         "純短碼被污染了——識別碼不能跟著寫進點擊紀錄")

    async def test_two_different_links_in_one_message_each_keep_their_own_code(self):
        """一份訊息裡有兩條短網址時，最容易寫成「第二條把第一條蓋掉」。"""
        swapped = await self._swap(self._text(self.code, self.other_code), self.alice)
        self.assertIn(f"/r/{self.code}~", swapped["text"])
        self.assertIn(f"/r/{self.other_code}~", swapped["text"])

    # ------------------------------------------------------ 不該碰的
    async def test_other_peoples_urls_are_left_alone(self):
        draft = {"type": "text",
                 "text": f"看這裡 https://uttec.example/r/ABCdefg 或 {BASE}/r/{self.code}"}
        swapped = await self._swap(draft, self.alice)
        self.assertIn("https://uttec.example/r/ABCdefg", swapped["text"],
                      "別人網站的網址被改掉了")

    async def test_a_link_that_already_carries_an_identifier_is_not_stamped_twice(self):
        """疊兩段識別碼的話驗證必定失敗，於是明明接上了卻全部算成匿名。"""
        once = await self._swap(self._text(self.code), self.alice)
        twice = await self._swap(once, self.alice)
        self.assertEqual(once["text"], twice["text"])

    async def test_an_anonymous_send_changes_nothing(self):
        draft = self._text(self.code)
        self.assertEqual(await self._swap(draft, None), draft)

    async def test_buttons_and_nested_structures_are_covered_too(self):
        """連結最常出現的地方其實是按鈕，不是內文。只換內文等於白做。"""
        draft = {"type": "template", "altText": f"詳情 {BASE}/r/{self.code}",
                 "template": {"type": "buttons", "text": "秋季保養",
                              "actions": [{"type": "uri", "label": "看活動",
                                           "uri": f"{BASE}/r/{self.code}"}]}}
        swapped = await self._swap(draft, self.alice)
        self.assertIn(f"~{self.alice}~", swapped["template"]["actions"][0]["uri"])
        self.assertIn(f"~{self.alice}~", swapped["altText"])


class WiringTests(unittest.TestCase):
    """能力做好而沒人呼叫，跟不存在是一樣的——這一輪已經發生四次。"""

    def test_both_senders_ask_for_personalised_links(self):
        for name, source in (("群發", SENDER_SOURCE), ("旅程", JOURNEY_SOURCE)):
            self.assertIn("short_links.personalise", source,
                          f"{name}送出時沒有換連結，「誰點過」永遠會是空的")

    def test_a_link_failure_does_not_stop_the_send(self):
        # 認不出點擊是統計問題，發不出訊息是顧客問題。兩支都要選前者。
        for name, source in (("群發", SENDER_SOURCE), ("旅程", JOURNEY_SOURCE)):
            index = source.index("short_links.personalise")
            self.assertIn("except Exception", source[index:index + 400],
                          f"{name}的連結個人化沒有退路，換不成就整批發不出去")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
