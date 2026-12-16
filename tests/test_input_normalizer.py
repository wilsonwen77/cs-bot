import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from app.input_normalizer import normalize_basic_input


class InputNormalizerTests(unittest.TestCase):
    def test_contextual_customer_typos_are_repaired(self):
        self.assertEqual(normalize_basic_input("我像知道你們的商品"), "我想知道你們的商品")
        self.assertEqual(normalize_basic_input("我像了解產品"), "我想了解產品")
        self.assertEqual(normalize_basic_input("安著APP下載"), "安卓APP下載")
        self.assertEqual(normalize_basic_input("我要安著版"), "我要安卓版")
        self.assertEqual(normalize_basic_input("安著載點"), "安卓載點")

    def test_legitimate_words_and_identifiers_are_preserved(self):
        for text in ("這個人像商品很好看", "王小像", "訂單A123-像", "商品何時寄到", "型號AN-ZHU-01"):
            self.assertEqual(normalize_basic_input(text), text)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
