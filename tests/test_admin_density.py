# -*- coding: utf-8 -*-
"""全站密度層（2026-09-12 團隊：「每一頁都緊湊些」）。

守的不是某一個數字，而是「最後生效的那一條」：上面的基礎規則各有自己的理由與測試，
密度層必須排在它們**之後**才蓋得過去——搬到前面去、或被人刪掉，畫面就悄悄鬆回原樣，
沒有任何功能測試會紅。所以這裡直接照層疊規則算：同一選擇器最後一條宣告的值才算數。
"""
import pathlib
import re
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.admin import CSS  # noqa: E402

# 去掉 @media 區塊，只看無條件生效的規則（桌機工單列那條在 media 裡，另外測）。
_NO_MEDIA = re.sub(r"@media[^{]*\{(?:[^{}]*\{[^{}]*\})*[^{}]*\}", "", CSS, flags=re.S)


def last_declaration(selector: str, prop: str) -> str | None:
    """selector 這個（完全相同的）選擇器最後一條規則裡 prop 的值；沒有就 None。"""
    value = None
    for m in re.finditer(re.escape(selector) + r"\{([^}]*)\}", _NO_MEDIA):
        for decl in m.group(1).split(";"):
            if ":" in decl and decl.split(":", 1)[0].strip() == prop:
                value = decl.split(":", 1)[1].strip()
    return value


class DensityLayerTests(unittest.TestCase):
    def test_the_last_word_on_card_spacing_is_the_compact_one(self):
        self.assertEqual("var(--s3) var(--s4)", last_declaration(".card", "padding"), "卡片內距沒有被密度層蓋過")
        self.assertEqual("var(--s3)", last_declaration(".card", "margin-bottom"), "卡距沒有被密度層蓋過")

    def test_tables_paragraphs_and_headings_are_tighter(self):
        self.assertEqual("6px var(--s3)", last_declaration("th,td", "padding"))
        self.assertEqual("var(--s2) 0", last_declaration(".card p", "margin"))
        self.assertEqual("var(--s2)", last_declaration("h2", "margin-bottom"))
        self.assertEqual("var(--s3) auto", last_declaration("main", "margin"))

    def test_the_base_rules_and_their_reasons_are_left_in_place(self):
        # 密度層是覆寫，不是改寫：原本的規則（與它們的測試）要還在。
        self.assertIn(".card{background:var(--panel);border:1px solid var(--line);border-radius:var(--r-md);\n      padding:var(--s4);margin-bottom:var(--s4)", CSS)
        self.assertIn("min-height:44px", CSS, "手機的 44px 觸控下限不能被拿掉")

    def test_desktop_ticket_rows_are_40px_but_phones_keep_44(self):
        desktop = re.search(r"@media\(min-width:1101px\)\{\.mail-item>summary\{([^}]*)\}", CSS)
        self.assertIsNotNone(desktop, "桌機工單列的密度規則不見了")
        self.assertIn("min-height:40px", desktop.group(1))
        self.assertIsNone(last_declaration(".mail-item>summary", "min-height:40px"))


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
