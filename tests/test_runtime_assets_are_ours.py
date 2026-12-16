# -*- coding: utf-8 -*-
"""執行期資產不准住在別的專案裡。

## 這一檔守的病

2026-09-08 實查：`ONNX_MODEL_DIR` 的預設值是

    D:/starship/dev/node_modules/@huggingface/transformers/.cache/Xenova/multilingual-e5-small

而 `D:/cs-bot-runtime/.env` 沒有覆寫它——**線上服務的語意模型是從星艦專案的
node_modules 載入的**，儘管 `D:/cs-bot/models/` 底下就有一份 sha256 完全相同的。

為什麼它一直沒被發現：`OnnxSemanticEngine.discover()` 找不到就回 `None`，
`app/main.py:44` 那段照樣往下跑，服務正常啟動、健康檢查正常、畫面沒有任何提示。
**「語意檢索沒載入」跟「語意檢索載入了但這題沒命中」在畫面上長得一模一樣。**
星艦那邊跑一次 `npm ci`，客服的答案品質會下降而沒有人知道為什麼。

## 為什麼不是測「那個目錄存在」

存在與否取決於這台機器裝了什麼，那種測試在別人的機器上會無故變紅，
而且它答的是「這台有沒有」，不是「我們有沒有把自己綁在別人身上」。
這裡測的是**設定的形狀**：預設值必須落在這個 repo 底下。
"""
import pathlib
import re
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

CONFIG_SOURCE = (ROOT / "app" / "config.py").read_text(encoding="utf-8")

# 別的專案根目錄。出現在預設值裡就是把執行期綁在別人身上。
FOREIGN_ROOTS = ("starship", "node_modules", "AppData", "Program Files")


class RuntimeAssetDefaultsTests(unittest.TestCase):
    def test_the_onnx_model_default_lives_in_this_repo(self):
        from app.config import PROJECT_ROOT, settings

        default = pathlib.Path(settings.onnx_model_dir).resolve()
        root = pathlib.Path(PROJECT_ROOT).resolve()
        # 環境變數覆寫是合法的（維運可以把模型放在別的磁碟），
        # 所以只有在沒有覆寫時才要求它在 repo 底下。
        import os
        if os.getenv("ONNX_MODEL_DIR"):
            self.skipTest("ONNX_MODEL_DIR 被環境變數覆寫，本條只管預設值")
        self.assertTrue(
            str(default).startswith(str(root)),
            f"語意模型的預設路徑跑到 repo 外面了：{default}。"
            "執行期資產放在別的專案底下，那個專案重裝套件就會讓語意檢索安靜消失——"
            "而 discover() 回 None 不會報錯，沒有人會發現。")

    def test_no_other_project_root_is_hardcoded_as_a_default(self):
        """設定檔的預設值裡不准出現別的專案根目錄。

        比對的是 `_env("X", "預設值")` 的第二個參數，不是整個檔案——
        整檔比對會被註解與 docstring 餵飽（2026-09-08 當天踩過：一條護欄被
        它自己的說明文件免疫）。這一檔的檔頭就寫著那個舊路徑，
        整檔比對的話這條會永遠紅。
        """
        defaults = re.findall(r'_env\(\s*"[A-Z0-9_]+"\s*,\s*"([^"]*)"', CONFIG_SOURCE)
        self.assertGreater(len(defaults), 10,
                           "沒抓到幾個預設值，這條的比對方式壞了")
        offenders = [
            value for value in defaults
            if any(bad.lower() in value.lower() for bad in FOREIGN_ROOTS)
        ]
        self.assertEqual(
            [], offenders,
            f"這些預設值指到別的專案或機器特定路徑：{offenders}。"
            "換一台機器、或那個專案重裝一次，它們就會安靜地失效。")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
