"""測試自己的品質：不准用字串比對原始碼來斷言「某段程式不存在」。

這個 repo 在 2026-09-04～05 被同一件事咬了七次。形狀永遠一樣：

    assertNotIn("run_journey", SOURCE)      # 想守「這裡不准呼叫它」

而好的程式碼會在註解裡解釋「為什麼這裡不呼叫它」，那句解釋含有一模一樣的字。
於是測試變成永遠紅。反過來寫 `assertIn` 也一樣壞——被 docstring 裡的同一句話
騙成永遠綠，那次的突變（把預演改成真的送出）直接存活了下來。

**這種寫法懲罰的是好習慣**：註解寫得越清楚，測試越容易壞。所以不是「小心使用」，
是不要用。要斷言呼叫或參數值，看 `ast.walk(ast.parse(SOURCE))` 的 `ast.Call`。

## 第一版自己就是假綠——這條測試改過一次

第一版用**變數名清單**認「整份原始碼」：`SOURCE`、`LINE_SOURCE`、`ADMIN_SOURCE`……
異質審查一句話戳破：repo 裡還有 `MAIN`、`AUTH`、`ADMIN`、`SQL`、`source`
這些名字，它們一樣是 `read_text()` 讀進來的整份檔案，卻不在清單上。
實測結果是 52 處這種寫法裡只認得 6 處——**一條禁止假綠的測試，自己是假綠**。

現在改成看**來源**而不是看名字：模組層級用 `read_text()` 賦值的變數，
不管叫什麼，一律算整份原始碼。名字可以隨便取，來源騙不了人。

同時把 `assertNotRegex` 也納入。目前 repo 裡是 0 處，加進來是因為它是最順手的
繞道——禁掉 `assertNotIn` 之後，下一個想繞的人會先想到它。

## 這條測試不管什麼

比對 HTML 片段、文案、CSS class、網址——那些本來就是資料，
拿字串比對它們完全正確。掃描只看「像程式碼的針」，剩下的靠下面那份清單具名放行。
"""
import ast
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# 像程式碼而不是文案的特徵。
#
# `=` 不帶空白是刻意的：第一版寫成 `" = "`，於是 `apply=True` 被判成文案而漏掉，
# 而 `apply = True`（同一條測試的下一行）被認出來——清單與掃描結果因此對不上，
# 是「過期清單」那條測試把它抓出來的。
# 文案裡出現裸 `=` 的機會很低，而漏掉一顆炸彈的代價高得多。
CODE_MARKS = ("(", "=", "import ", "def ", "await ",
              "SELECT ", "INSERT INTO", "UPDATE ", "ON CONFLICT")

# 會被掃描的斷言形狀。
#
# `assertNotRegex` 目前一處都沒有。放進來不是因為它已經是問題，而是因為
# 禁掉 `assertNotIn` 之後它是最短的繞道，而繞道被想到的時候通常沒人在看。
NEGATIVE_ASSERTIONS = ("assertNotIn", "assertNotRegex")

# 放行理由。每一處既有的護欄都要落在其中一類，而且理由要能被下一個人檢查。
REASON_STRING_CONTENT = "字串內容"   # 針對的是塞在 Python 字串裡的 CSS/HTML/JS/網址
REASON_NOT_PYTHON = "非 Python"      # 目標檔是 .sql/.ps1/.sh/.html，Python 的 AST 沒有意見
REASON_TODO = "待汰換"               # 真的在斷言程式行為，該改成 AST，還沒改

VALID_REASONS = {REASON_STRING_CONTENT, REASON_NOT_PYTHON, REASON_TODO}

# 既有的護欄，逐處具名登記。**新的一律擋下來，這份清單只出不進。**
#
# 標成「待汰換」的那些是真正的待辦：它們斷言的是程式行為，而註解騙得動它們。
# 標成另外兩類的不是待辦——CSS 選擇器與 PowerShell 片段本來就是文字，
# 硬要 AST 反而更糟，因為 Python 的語法樹只看得到一顆字串常數。
#
# 汰換時要一條一條改，不能批次取代：每一條都得先弄清楚它原本想守什麼，
# 而改錯的代價是把一條真的護欄變成裝飾——那比留著炸彈更糟，
# 因為留著的炸彈至少有一天會爆，變成裝飾的護欄則永遠不會。
KNOWN_TEXT_GUARDS: dict[tuple[str, str], str] = {
    # ---- 待汰換：斷言程式行為，該改成 AST ----
    # **這一區已經空了。** 12 條全部汰換完畢，過程分三批：
    #
    # 2026-09-05，後果最重的三組（5 條）：
    #   稽核兩條 → 真的發一次請求，接住 admin_audit_logs 的 INSERT 參數
    #              （tests/audit_probe.py）
    #   權杖一條 → 真資料庫發一張邀請，逐欄掃描找原文
    #              （test_admin_invites_db.py 的 test_raw_invite_token_never_lands_in_any_column）
    #   工人兩條 → 掃 ast.Call 與 import 節點，不看字面
    #
    # 2026-09-06 上午，碰顧客個資的兩組（3 條）：
    #   每日 CSV 不寫逐字稿 → 真的產一份 CSV，在正文放哨兵，斷言它不在輸出裡
    #                         （test_daily_customer_summary.py 的 CsvNeverCarriesTheTranscriptTests）
    #   log 不寫識別碼與問句 → 走語法樹逐個 logger 呼叫看參數子樹
    #                         （test_provider_online_usage.py 的 test_log_calls_never_carry_customer_text）
    #
    # 2026-09-06 下午，最後四條。優先度最低（都不碰個資），但既然是最後四條，
    # 留著的意義只剩「這份清單還沒清完」，不如收掉：
    #   閒聊模型預算 → 換掉 llm.complete_json、接住真正送出去的 max_tokens
    #                  （test_chitchat_guard.py 的 test_unknown_chitchat_has_bounded_model_budget）
    #   對話視窗輪數 → 行為（跑一次 LINE 問答看倉庫被要求幾輪）＋語法樹掃五處呼叫端
    #                  （test_line_handoff_regression.py 的 ContextWindowTests）
    #   圖片不進 AI → 送一則真的圖片事件進 webhook，數聊天核心被呼叫幾次
    #                 （test_line_media_capture.py 的 ImageNeverReachesTheChatCoreTests）
    #   查詢參數不遮蔽內建 → 問 FastAPI 本人要 route.dependant.query_params
    #                        （test_workbench_layout.py 的
    #                          test_the_query_param_does_not_shadow_a_builtin）
    #
    # REASON_TODO 這個類別**刻意留著**：它不是「已經沒用了」，而是
    # 「現在的正確數量是 0」。下面那條測試把上限釘在 0，所以任何人想再放一條
    # 進來，都得先動手改那個數字——那一下手動修改就是有人看見了的證據。

    # ---- 字串內容：針對的是 Python 檔裡的 CSS / HTML / JS / 網址 ----
    ('test_admin_alert_ux.py', 'csbotLastBeepAt = now'): REASON_STRING_CONTENT,
    ('test_admin_alert_ux.py', 'csbotSpokeOnce = true'): REASON_STRING_CONTENT,
    ('test_admin_alert_ux.py',
     "&& location.pathname.indexOf('/admin/handoffs') === 0 && !csbotSeenTimer"):
        REASON_STRING_CONTENT,
    ('test_admin_contrast_and_selectors.py',
     'header a:hover{color:var(--on-brand)}'): REASON_STRING_CONTENT,
    ('test_admin_contrast_and_selectors.py',
     '#alert-sound-toggle:hover{background:rgba(255,255,255,.12);color:var(--on-brand)}'):
        REASON_STRING_CONTENT,
    ('test_admin_contrast_and_selectors.py',
     'querySelectorAll(\'header a[href^="/admin"]\')'): REASON_STRING_CONTENT,
    ('test_admin_contrast_and_selectors.py',
     'id="admin-nav" data-collapsed'): REASON_STRING_CONTENT,
    ('test_admin_notification.py', 'for (let i = 0; i < 3; i++)'): REASON_STRING_CONTENT,
    ('test_admin_notification.py', 'new AudioCtx()'): REASON_STRING_CONTENT,
    ('test_rollup_view_db.py', '&who='): REASON_STRING_CONTENT,

    # ---- 非 Python：目標檔不是 .py，Python 的語法樹幫不上忙 ----
    ('test_startup_runtime_normalization.py', 'LINE_CHANNEL'): REASON_NOT_PYTHON,
    ('test_verify_gate_worker_cap.py',
     'PYTEST_XDIST_AUTO_NUM_WORKERS="4"'): REASON_NOT_PYTHON,
    ('test_widget_handoff_ui.py', 'name="name" required'): REASON_NOT_PYTHON,
}


def _looks_like_code(text) -> bool:
    if not isinstance(text, str):
        return False
    if any(mark in text for mark in CODE_MARKS):
        return True
    # 底線命名且不含空白：`record_menu_click` 這種函式名。
    return "_" in text and " " not in text and text.isascii()


def _source_text_holders(tree) -> set[str]:
    """哪些變數裝的是整份檔案的內容。

    看賦值來源而不是看名字。名字清單漏掉過 `MAIN`、`AUTH`、`SQL`、`source`
    這些同樣是 `read_text()` 結果的變數，而漏掉的那些正是風險最高的幾條
    （RBAC 稽核、憑證儲存）。`read_text()` 這個來源騙不了人。
    """
    names = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        if not any(isinstance(call, ast.Call)
                   and isinstance(call.func, ast.Attribute)
                   and call.func.attr in ("read_text", "read_bytes")
                   for call in ast.walk(node.value)):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name):
                names.add(target.id)
    return names


def _negative_source_assertions():
    """回傳 [(檔名, 行號, 針)]：拿程式碼片段去比對整份原始碼、斷言它不存在的地方。"""
    found = []
    for path in sorted((ROOT / "tests").glob("test_*.py")):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        holders = _source_text_holders(tree)
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)):
                continue
            if node.func.attr not in NEGATIVE_ASSERTIONS or len(node.args) < 2:
                continue
            holder = getattr(node.args[1], "id", None)
            if holder not in holders:
                continue
            needle = getattr(node.args[0], "value", None)
            if _looks_like_code(needle):
                found.append((path.name, node.lineno, needle))
    return found


class NoNewTextGuardsTests(unittest.TestCase):
    def test_no_new_assertion_that_code_is_absent_from_source_text(self):
        """新的這種護欄一律擋下來。舊的在清單上，逐步汰換。"""
        offenders = [
            f"{name}:{line} ({needle!r})"
            for name, line, needle in _negative_source_assertions()
            if (name, needle) not in KNOWN_TEXT_GUARDS
        ]
        self.assertEqual(offenders, [], (
            "用字串比對原始碼來斷言「某段程式不存在」會被註解騙——"
            "好的程式碼會解釋『為什麼這裡不這樣做』，而那句解釋含有一模一樣的字。"
            "請改用 ast.walk(ast.parse(SOURCE)) 看實際的呼叫節點：\n  "
            + "\n  ".join(offenders)))

    def test_the_known_list_has_no_stale_entries(self):
        """清單上的護欄若已經被改掉了，那一行就該從清單上移除。

        留著會讓下一個人以為「這裡還有五顆炸彈」，然後花時間去找不存在的東西——
        而過期的清單比沒有清單更浪費人。
        """
        present = {(name, needle) for name, _, needle in _negative_source_assertions()}
        stale = sorted(set(KNOWN_TEXT_GUARDS) - present)
        self.assertEqual(stale, [], f"清單上有已經改掉的護欄，請移除：{stale}")

    def test_every_grandfathered_guard_states_why(self):
        """放行要有理由，而且理由要是可檢查的那三類之一。

        「暫時留著」如果不用寫原因，這份清單三個月後就會變成一個誰都不敢動的
        黑箱——因為沒有人知道哪幾條是真的該留、哪幾條只是當初沒時間改。
        """
        bad = sorted(key for key, reason in KNOWN_TEXT_GUARDS.items()
                     if reason not in VALID_REASONS)
        self.assertEqual(bad, [], f"這些放行沒有可辨識的理由：{bad}")

    def test_the_backlog_is_visible(self):
        """待汰換的數量釘在這裡，讓它只能往下走。

        沒有這條，「待汰換」會是一個可以無限成長的暫存區——而暫存區一旦
        可以成長，它就是新的預設寫法。數字往下調要一起改這裡，
        那一下手動修改就是這件事有人在看的證據。
        """
        todo = sorted(name for (name, _), reason in KNOWN_TEXT_GUARDS.items()
                      if reason == REASON_TODO)
        # 12 → 7：2026-09-05 汰換掉後果最重的三組（稽核 2、權杖 1、工人 2）。
        # 7 → 4：2026-09-06 汰換掉碰顧客個資的兩組（CSV 逐字稿 1、log 識別碼與問句 2）。
        # 4 → 0：2026-09-06 汰換掉最後四條（閒聊預算、對話視窗、圖片不進 AI、
        #        查詢參數不遮蔽內建）。到 0 之後這條測試換了一個身分：
        #        它從「別再變多」變成「別再有第一條」。
        self.assertLessEqual(len(todo), 0, (
            f"待汰換的護欄變多了（現在 {len(todo)} 條）：{todo}。"
            "這份清單只出不進——新的護欄請直接寫成 AST 版本。"))


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
