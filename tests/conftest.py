"""測試結尾的醒目提醒：被宣告跳過的資料庫保護，不能只留一個灰色的 s。

pytest 預設把 skip 印成一個小小的 `s`，混在幾百個點裡面根本看不到。
`CSBOT_TESTS_WITHOUT_DB` 是一條合法的逃生門（CI 上真的沒有資料庫），
但走了逃生門就要有代價：這裡在整份報告的最後印一塊擋不掉的方框，
把「哪一項保護這一輪沒跑到」寫出來，讓人不會誤以為綠燈等於驗過了。

註：不在這裡改退出碼。宣告過的環境本來就該是 0，
真正的防線是「沒宣告就直接紅」，那一段在 tests/db_guard.py。

這個檔案還管另一件同族的事：用錯 python 跑測試不准看起來像綠燈。
理由與實測寫在 tests/venv_guard.py，那一條在下面第一行就執行，
因為 pytest 匯入 conftest 早於匯入任何測試檔——搶在前面才擋得住。
"""
from __future__ import annotations

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import venv_guard

# 這一行刻意排在其他匯入之前：直譯器不對的時候，後面的東西一個都不該開始跑，
# 而且不該由「哪個套件先 ImportError」來決定使用者看到什麼訊息。
venv_guard.refuse_foreign_interpreter()

import pytest

import db_guard


@pytest.fixture(autouse=True)
def _reset_chat_rate_limits():
    """每個測試開始前清掉公開聊天的速率計數。

    web_channel 的計數是 module-level dict、以來源 IP 為 key，而測試替身
    多半沒有 client 屬性，全部落在同一個 "unknown" 桶。不清的話，先跑的
    測試檔會把配額用完，後面的測試拿到的是限流罐頭訊息而不是真正的回覆，
    單獨跑綠、混著跑紅。清的是計數，不是規則，防線本身沒有被放寬。
    """
    from app.channels import web_channel

    web_channel.reset_chat_rate_limits()


@pytest.fixture(autouse=True)
def _adaptive_writes_stay_out_of_the_repo(tmp_path, monkeypatch):
    """自適應學習的寫入在測試期間一律導向暫存目錄。

    2026-09-02 實案（CS-29）：全套跑完後 repo 裡的
    data/adaptive/learned_fast_phrase_aliases.json 多了兩條從合成測試流量
    「學」來的別名——測試在污染追蹤中的資料檔，跟測試寫正式資料庫是同一族
    的病，只是介質換成檔案。三個預設寫入路徑都改指到 tmp_path；
    種子檔（fast_phrase_aliases.json）是唯讀的，不用動。
    測試自己傳明確 path 參數的行為不受影響。
    """
    from app import adaptive_phrases

    monkeypatch.setattr(adaptive_phrases, "ACTIVE_ALIASES_PATH",
                        tmp_path / "learned_fast_phrase_aliases.json")
    monkeypatch.setattr(adaptive_phrases, "PENDING_SUGGESTIONS_PATH",
                        tmp_path / "pending_slow_phrase_suggestions.jsonl")
    monkeypatch.setattr(adaptive_phrases, "REVIEW_DECISIONS_PATH",
                        tmp_path / "adaptive_review_decisions.jsonl")


@pytest.fixture(autouse=True)
def _opening_summary_state_stays_out_of_the_repo(tmp_path, monkeypatch):
    """開工摘要的防重狀態檔在測試期間導向暫存目錄（CS-29 同族防護）。"""
    from app import opening_summary

    monkeypatch.setattr(opening_summary, "STATE_PATH",
                        tmp_path / "opening_summary_state.json")


@pytest.fixture(autouse=True)
def _shutdown_requests_stay_out_of_the_repo(tmp_path, monkeypatch):
    """收工請求的哨兵檔在測試期間導向暫存目錄（CS-29 同族防護，但更兇）。

    這一個不只是「別污染追蹤中的資料檔」：`data/shutdown.request` 的意思是
    「請服務關機」。測試不小心在 repo 裡落下一個，任何從 D:\\cs-bot 直接跑的
    服務下一秒就會把自己關掉——而且看起來會像隨機當機。
    """
    from app import shutdown_request

    monkeypatch.setattr(shutdown_request, "_DATA_DIR", tmp_path)


def pytest_terminal_summary(terminalreporter, exitstatus, config):
    absences = db_guard.DECLARED_ABSENCES
    if not absences:
        return
    write = terminalreporter.write_line
    write("")
    write("=" * 72, yellow=True, bold=True)
    write(f"注意：這一輪有 {len(absences)} 項需要真資料庫的保護沒有跑到。",
          yellow=True, bold=True)
    write(f"因為環境有宣告 {db_guard.OPT_OUT_ENV}，所以放行成 skip，退出碼仍是 0。",
          yellow=True)
    write("綠燈在這裡只代表「其他測試過了」，不代表下列項目驗過了：", yellow=True)
    for item in absences:
        write(f"  - {item}", yellow=True)
    write("要真的驗到，請設好 DATABASE_URL 後重跑一次。", yellow=True)
    write("=" * 72, yellow=True, bold=True)
