"""用錯直譯器跑測試時，退出碼必須說實話。

## 這裡在防哪一種綠燈

六十幾個測試檔開頭原本有一段好意：偵測到不是 `.venv` 的 python，
就 `os.execv` 自動換過去。2026-09-06 實測，那段好意在 Windows 上長這樣：

    python -m pytest tests/test_customer_card_qwen.py
    → stdout 完全是空的，退出碼 0

連 `--collect-only` 都印不出東西；連 `-k zzz_matches_nothing` 這種
照理該回 exit 5（沒有測試被選到）的指令也回 0。也就是說**用錯 python
跑這個 repo 的測試，看起來跟全綠一模一樣**——當天有人把三個這樣的
空 exit 0 當成通過寫進回報，事後才發現什麼都沒跑。

## 為什麼不是「先 flush 再 exec」就好

因為在說謊的是退出碼，不是輸出。Windows 沒有真正的 exec：
`os.execv` 走的是 CRT 的 `_execv`，原行程**立刻**以 0 結束，
新行程另外活著、跟呼叫端的管線脫鉤。當天的實測腳本（父行程 exec 出一個
`sys.exit(7)` 的子行程）呼叫端拿到的是 0；把子行程換成會拋例外的版本，
它的 traceback 是在父行程已經印完 `EXIT=0` 之後才飄出來的，
而只要 stdout 被導到檔案或管線（也就是任何自動化的情境），整段就消失。

先 flush 救得回父行程那幾行字，救不回「子行程做了什麼、跑了幾條、
有沒有紅」——那些資訊從頭到尾就沒有回到呼叫端過。

所以這裡不換直譯器，改成當場拒絕：一個非零退出碼加一段看得懂的字，
讓「用錯 python」跟「測試紅了」一樣吵。

## 為什麼沒有 .venv 的環境放行

容器與 CI 映像檔本來就是把套件裝在系統直譯器上跑，那是合法用法，
不是失誤。這條規則只講一件事：`.venv` 就在這裡，你卻沒有用它。
"""
from __future__ import annotations

import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
VENV_DIR = ROOT / ".venv"

# 純 ASCII 的定位字串。Windows 主控台預設不是 UTF-8，訊息裡的中文在那裡
# 會變成亂碼（同一台機器上 scripts/mutate.py 的中文說明就是這樣），
# 但這一段永遠 grep 得到——人跟自動化都靠它認出這個失敗。
MARKER = "WRONG-PYTHON"

# 刻意避開 pytest 自己用掉的 0~5，讓呼叫端一眼分得出
# 「測試紅了」（1）跟「測試根本沒開始跑」（97）。
EXIT_CODE = 97


def venv_python(venv_dir: pathlib.Path | None = None) -> pathlib.Path | None:
    """回傳 venv 裡的直譯器路徑；找不到就回 None。

    兩種版面都認：Windows 的 `Scripts/python.exe` 與 POSIX 的 `bin/python`。
    原本那段 re-exec 只寫死了前者，所以它在 Linux 上其實從來沒有生效過——
    一條在一半的環境裡靜靜不存在的防線，比沒有防線更難發現。
    """
    base = VENV_DIR if venv_dir is None else pathlib.Path(venv_dir)
    for candidate in (base / "Scripts" / "python.exe", base / "bin" / "python"):
        if candidate.exists():
            return candidate
    return None


def _same_place(left, right) -> bool:
    """Windows 的路徑比對要連大小寫一起正規化，否則同一個目錄會判成兩個。"""
    return (os.path.normcase(os.path.realpath(str(left)))
            == os.path.normcase(os.path.realpath(str(right))))


def _message(current: str, base: pathlib.Path) -> str:
    wanted = venv_python(base) or (base / "Scripts" / "python.exe")
    line = "=" * 72
    return (
        f"\n{line}\n"
        f"{MARKER}：測試沒有開始跑，因為用的不是這個專案的 .venv。\n"
        f"  你用的直譯器： {current}\n"
        f"  該用的直譯器： {wanted}\n"
        "\n"
        "改成這樣跑：\n"
        f"    {wanted} -m pytest tests/ -q\n"
        "或者走單一驗證入口（它會自己挑對直譯器）：\n"
        "    bash scripts/verify.sh\n"
        "\n"
        "這裡直接中止，不自動幫你換直譯器：Windows 的 os.execv 不會取代行程，\n"
        "呼叫端拿到的永遠是 0，於是「用錯 python」看起來會跟全綠一模一樣。\n"
        f"{line}\n"
    )


def wrong_interpreter(prefix: str | None = None,
                      venv_dir: pathlib.Path | None = None) -> str | None:
    """該不該拒絕現在這個直譯器。可以放行回 None，否則回完整的中文訊息。

    判斷看的是 `sys.prefix` 而不是 `sys.executable`：venv 裡的 `pytest.exe`
    這類 console script 是另一支執行檔，executable 指向的是啟動器；
    prefix 才是「我屬於哪一個 venv」的定義。兩種啟動方式在 2026-09-06
    都實測過（`python.exe` 與 `pytest.exe` 的 prefix 都是 D:\\cs-bot\\.venv）。

    參數只為了讓測試能餵假的環境進來，正式路徑一律用 None 走真實值。
    """
    base = VENV_DIR if venv_dir is None else pathlib.Path(venv_dir)
    if not base.exists():
        return None
    current = sys.prefix if prefix is None else prefix
    if _same_place(current, base):
        return None
    return _message(current, base)


def _emit(message: str) -> None:
    """把訊息送到 stderr，而且要讓人看得懂，不能反過來變成另一種爆炸。

    先走文字層，因為它用的是這個終端機自己的編碼——這台機器的 stderr 是
    gbk，中文照它的規則寫出去才會正確顯示；改成硬塞 UTF-8 位元組反而全是亂碼
    （2026-09-06 兩種都試過，差別看得很清楚）。
    編碼表容不下這些字時（純 ASCII 的環境）才退回 UTF-8 位元組，
    此時中文雖然難讀，MARKER 與兩條路徑仍然是 ASCII，人跟 grep 都還認得出來。
    """
    try:
        sys.stderr.write(message)
        sys.stderr.flush()
        return
    except UnicodeEncodeError:
        pass
    stream = getattr(sys.stderr, "buffer", None)
    if stream is None:
        return
    stream.write(message.encode("utf-8", "replace"))
    stream.flush()


def refuse_foreign_interpreter() -> None:
    """兩條啟動路徑共用的那一道拒絕；不合格就當場結束整輪，退出碼 EXIT_CODE。

    ## 兩個呼叫點，一段訊息

    - `tests/conftest.py`：走 pytest 的時候。
    - 每支測試檔的 `if __name__ == "__main__":` 第一行：直接
      `python tests/test_x.py` 的時候——那條路徑根本不會載入 conftest，
      2026-09-07 實測「系統 python 跑 test_brand_voice.py」會印出
      `Ran 15 tests ... OK` 加退出碼 0，比舊的空 exit 0 更像真的。

    兩邊都呼叫同一支函式而不是各寫一段判斷與訊息：兩套訊息會各自漂移，
    而漂移的那天沒有人會發現。

    ## 為什麼放在 conftest 的匯入階段，而不是 pytest_configure

    為了搶在測試模組被匯入之前。pytest 一定先匯入 conftest 才匯入測試檔，
    所以測試模組層級的任何東西——匯入失敗、副作用、以前那段 `os.execv`——
    都排在這道拒絕後面。那段 execv 現在已經整棵樹掃掉了
    （`tests/test_no_reexec_in_tests.py` 用 AST 擋它長回來），
    但「拒絕要跑在模組匯入之前」這個順序本身仍然是要求，不是歷史：
    `test_venv_guard.py` 裡的順序探針就是在證這一條還成立。
    """
    message = wrong_interpreter()
    if message is None:
        return
    _emit(message)
    raise SystemExit(EXIT_CODE)
