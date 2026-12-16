"""需要真資料庫的測試共用的閘門：沒跑到就要看得見，不能安靜 skip。

為什麼要有這個檔案（2026-09-02 獨立審查抓到的 Major）：

工作台排序的迴歸測試必須把 `app/admin.py` 的 ORDER BY 交給真的 PostgreSQL 排一次，
因為那段語意用字串比對驗不出來——審查實測過，把主鍵換回 `h.created_at DESC`、
再把新加的 CASE 降成永遠不生效的平手鍵，SQL 的每個字都還在、`assertIn` 全過，
但等最久的顧客又沉回最後一張。

問題是：連不上資料庫時原本直接 `skipTest`，於是

    .env 搬走                 → 4 skipped，退出碼 0
    .env 搬走 + 排序改壞      → 仍然退出碼 0

也就是說在任何沒有 DATABASE_URL 的環境（CI、新 clone、別台機器），
這幾天最有價值的那個修正等於沒有保護，而 gate 不會變紅。

這裡的做法：沒有資料庫時預設**失敗**，但失敗訊息要把三條路寫清楚
（建資料庫 / 給 DATABASE_URL / 明白宣告這台沒有資料庫），
免得第一次 clone 的人只看到一片紅字，最後選擇把測試關掉——那比現在更糟。

宣告用的環境變數只有在資料庫真的連不上時才生效；
資料庫在的時候設了也不會讓測試被跳過，避免有人設一次就永久瞎掉。
"""
from __future__ import annotations

import os
import pathlib
from urllib.parse import urlsplit, urlunsplit

ROOT = pathlib.Path(__file__).resolve().parents[1]

# 明白宣告「我知道這台沒有資料庫」的環境變數。
# 用完整字樣而不是縮寫，是為了讓它在 CI 設定檔裡一眼看得出代價。
OPT_OUT_ENV = "CSBOT_TESTS_WITHOUT_DB"

# 直接指定測試庫的環境變數。優先於 DATABASE_URL 的自動改寫，
# 但指過去的庫名仍然必須以 _test 結尾——這條鎖沒有例外。
TEST_DB_ENV = "CSBOT_TEST_DATABASE_URL"

# 測試庫的命名鐵規：庫名必須以這個字尾結尾，否則閘門直接拒絕。
TEST_DB_SUFFIX = "_test"


class ProductionDatabaseRefused(RuntimeError):
    """測試試圖拿到一個庫名不是 *_test 的連線字串。

    2026-09-02 的事故：測試 harness 曾往正式庫 public.tenants 靜默寫入 176 次
    （序列燒到 197、實際 4 筆），只靠 ON CONFLICT DO NOTHING 才沒出事。
    根治是測試一律用自己的資料庫；這個例外就是那條「任何情況下都不准
    把未改寫的正式庫 URL 交給測試」的鐵規。
    """


def _database_name(url: str) -> str:
    """取出連線字串裡的庫名。取不出來就是驗不了，直接拒絕（fail-closed）。"""
    try:
        path = urlsplit(url).path
    except ValueError as exc:
        raise ProductionDatabaseRefused(f"連線字串解析失敗，無法確認庫名：{exc}") from exc
    name = path.lstrip("/")
    if not name or "/" in name:
        raise ProductionDatabaseRefused(
            f"連線字串裡讀不到明確的庫名（path={path!r}）。"
            "驗不了庫名就不能保證打的不是正式庫，所以直接拒絕。")
    return name


def _rewrite_to_test(url: str) -> str:
    """把庫名改寫成 <庫名>_test。已經是 *_test 的不重複加字尾。"""
    parts = urlsplit(url)
    name = _database_name(url)
    if not name.endswith(TEST_DB_SUFFIX):
        name += TEST_DB_SUFFIX
    return urlunsplit((parts.scheme, parts.netloc, "/" + name, parts.query, parts.fragment))


def _assert_test_url(url: str) -> str:
    """終端鎖：任何要交給測試的 URL，庫名必須以 _test 結尾。

    這條鎖刻意獨立於 _rewrite_to_test——就算改寫邏輯被改壞、
    原樣漏出正式庫 URL，這裡也會當場炸掉而不是安靜放行。
    """
    name = _database_name(url)
    if not name.endswith(TEST_DB_SUFFIX):
        raise ProductionDatabaseRefused(
            f"拒絕把庫名 {name!r} 交給測試：測試只准連以 {TEST_DB_SUFFIX} 結尾的資料庫。"
            f"正式庫請測試永遠不要碰；要指定測試庫請設 {TEST_DB_ENV}。")
    return url

# 這一輪被宣告跳過的項目，交給 tests/conftest.py 在結尾印醒目提醒。
# 用 list 而不是計數，是為了讓提醒能講出「哪些保護沒跑到」。
DECLARED_ABSENCES: list[str] = []


def _raw_database_url() -> str | None:
    """原始來源：先看環境變數 DATABASE_URL，再看專案根目錄的 .env。

    注意：這裡拿到的是「正式服務用的」連線字串，**絕對不能**直接交給測試。
    對外的出口只有 database_url()，它一定會改寫庫名並過終端鎖。
    """
    from_env = os.environ.get("DATABASE_URL")
    if from_env:
        return from_env
    env_file = ROOT / ".env"
    if not env_file.exists():
        return None
    for line in env_file.read_text(encoding="utf-8").splitlines():
        if line.startswith("DATABASE_URL="):
            value = line.split("=", 1)[1].strip()
            if value:
                return value
    return None


def _test_url_from_file() -> str | None:
    """從 .env.test 讀測試庫位址。

    有這一步是因為環境變數活不過 hook。2026-09-05 的實況：正式庫所在的
    Docker 引擎壞了，測試庫臨時搬到另一個埠，我在自己的 shell 裡 export
    了變數所以測試全綠——但 pre-commit 掛鉤是另一個行程，它照著 .env 去連
    那個已經死掉的位址，於是 500 條資料庫測試全紅、提交被擋下。
    測試綠而提交過不了，兩邊講的還是同一件事，只是看到的環境不同。

    這個檔案沒有進版控（.gitignore 第 29 行），因為它記的是「這台機器
    現在的臨時狀況」，不是專案的一部分。
    """
    env_file = ROOT / ".env.test"
    if not env_file.exists():
        return None
    for line in env_file.read_text(encoding="utf-8").splitlines():
        if line.startswith(f"{TEST_DB_ENV}="):
            value = line.split("=", 1)[1].strip()
            if value:
                return value
    return None


def database_url() -> str | None:
    """解析給測試用的連線字串。回傳值保證庫名以 _test 結尾，否則拋例外。

    順序：
      1. 環境變數 CSBOT_TEST_DATABASE_URL（必須本來就指向 *_test，不代改）；
      2. 專案根目錄的 .env.test 裡的同一個變數（同樣不代改）；
      3. DATABASE_URL（環境變數或 .env），把庫名改寫成 <庫名>_test；
      4. 都拿不到就回 None，交給 require_database 走原本的 fail-closed 流程。

    第 2 步一樣要過終端鎖，所以它不能被拿來偷偷指向正式庫——
    這個檔案能做的只有「換一個 *_test 資料庫」，不能放寬任何東西。

    任何情況下都不會把未改寫的正式庫 URL 交給測試——這是 2026-09-02
    事故（測試靜默寫進 public.tenants 176 次）之後立下的鐵規。
    """
    explicit = os.environ.get(TEST_DB_ENV) or _test_url_from_file()
    if explicit:
        return _assert_test_url(explicit)
    raw = _raw_database_url()
    if not raw:
        return None
    return _assert_test_url(_rewrite_to_test(raw))


def opt_out_declared() -> bool:
    """有沒有明白宣告這台環境沒有資料庫。空字串和 0 都不算宣告。"""
    raw = os.environ.get(OPT_OUT_ENV, "").strip().lower()
    return raw not in ("", "0", "false", "no")


def _message(what: str, reason: str) -> str:
    return (
        f"\n沒有可用的資料庫，{what}這一組保護就沒有跑到。\n"
        f"原因：{reason}\n"
        "\n"
        "這裡不用 skip 而是直接失敗，因為 skip 的退出碼是 0——\n"
        "看起來一切正常，實際上排序改壞了也沒人會知道。\n"
        "\n"
        "三條路，挑一條：\n"
        "  1. 建好 PostgreSQL，並在專案根目錄的 .env 寫一行\n"
        "         DATABASE_URL=postgresql://使用者:密碼@主機:埠/資料庫\n"
        "     （設定步驟見 README.md 與 DEPLOY.md 的資料庫段落）\n"
        "  2. 這次先用環境變數指過去：\n"
        "         DATABASE_URL=... ./.venv/Scripts/python.exe -m pytest tests/ -q\n"
        "     （測試不會直接用這個庫：庫名一律被改寫成 <庫名>_test。\n"
        f"      要指定測試庫本身，請改設 {TEST_DB_ENV}=...，庫名必須以 _test 結尾。）\n"
        f"  3. 這台環境確實不會有資料庫，就明白宣告一次：\n"
        f"         {OPT_OUT_ENV}=1\n"
        "     宣告之後這組測試會改成 skip，並在測試結尾印出醒目提醒，\n"
        "     說清楚哪一項保護沒跑到。開發中的快速迴圈可以用\n"
        "         bash scripts/verify.sh --fast\n"
        "     它已經幫你帶上這個宣告了。提交前請跑完整的 verify.sh。\n"
    )


def _unavailable(test_case, what: str, reason: str):
    """統一出口：有宣告就 skip 並留下紀錄，沒宣告就紅。"""
    if opt_out_declared():
        label = f"{test_case.__class__.__name__}.{test_case._testMethodName}"
        DECLARED_ABSENCES.append(f"{label} — {reason}")
        test_case.skipTest(f"已用 {OPT_OUT_ENV} 宣告這台沒有資料庫：{reason}")
    test_case.fail(_message(what, reason))


def require_database(test_case, what: str = "") -> str:
    """回傳 DATABASE_URL。沒有的話依宣告決定紅還是 skip，不會安靜通過。"""
    url = database_url()
    if url:
        return url
    _unavailable(test_case, what, "環境變數 DATABASE_URL 沒設，專案根目錄的 .env 也找不到這一行")
    raise AssertionError("unreachable")  # fail()/skipTest() 一定會拋，這行只是給讀者看


def database_unavailable(test_case, reason: str, what: str = ""):
    """URL 有了但還是用不了（連不上、缺 asyncpg）時走這裡，處置與上面一致。"""
    _unavailable(test_case, what, reason)
