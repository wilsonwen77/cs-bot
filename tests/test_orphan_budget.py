"""孤兒預算：`app/` 底下沒有任何呼叫端的公開函式，必須逐一被交代過。

## 為什麼要有這一檔

這個專案最常見的失敗不是「寫錯」，是「寫好了但沒人碰得到」——兩天內八次。
`tests/test_admin_reachability.py` 已經守住「後台頁面有沒有入口」，
`tests/test_member_ops_wiring.py` 守住幾個指名的事件函式。
但那兩條都是**點名制**：沒被點到的新孤兒照樣長得出來，而且測試全綠。

這一檔是普查制。它每次都把整個 `app/` 重數一遍，任何一個「沒有呼叫端的
公開函式」都必須出現在下面那張清單上，而且要寫明處置：接上去、刪掉、
還是留著並說明為什麼。新長出來的孤兒不寫理由就進不了清單，測試就紅——
那正是這條測試要製造的摩擦。

## 為什麼用 AST 而不是搜字串

這個專案自己踩過：比對原始碼字串的護欄會被註解與 docstring 騙成永遠綠。
`app/short_links.py` 的模組說明裡就寫著 `personal_url()`，
用 grep 數呼叫端的話它永遠有「呼叫端」。所以這裡數的是語法樹上的
Name／Attribute 節點，docstring 一律不算。

## 判定規則（三種東西不算孤兒）

    HTTP 端點     呼叫端是 FastAPI，不是 Python。它該問的是「路由掛了嗎、
                  側欄找得到嗎」，那兩件事由 reachability 與 wiring 兩檔負責。
    中介層        `@app.middleware` 在 import 時就註冊了，同上。
    自己模組內用  命名是公開的但實際上是內部 helper（admin_auth.hash_password
                  就是這種）。它不是孤兒，只是名字沒加底線。

測試只算 `app/` 與 `scripts/`。**測試自己不算呼叫端**——一個只有測試在呼叫的
函式，對顧客來說跟不存在一模一樣，而那正是這裡要抓的東西。
"""
from __future__ import annotations

import ast
import pathlib
import sys
import unittest
from collections import defaultdict

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

HTTP_METHODS = {"get", "post", "put", "delete", "patch", "head", "options"}

# ---------------------------------------------------------------------------
# 已知孤兒。key 是 "檔案::函式"，值是**處置與理由**。
#
# 處置只有三種寫法，開頭那兩個字就是判決：
#     「接上去」 已經確認該接、但接線點在別人的範圍（多半是熱檔），寫明交給誰。
#     「刪掉」   確認沒有用途，等一次清理。
#     「留著」   刻意沒有呼叫端，理由要寫得讓下一個人能反駁。
#
# 寫理由不是形式。清單上每一行都是一句「我看過了，這樣沒問題」，
# 而一句沒有理由的話，下一個人只能選擇相信它。
# ---------------------------------------------------------------------------
KNOWN_ORPHANS: dict[str, str] = {
    # --- 背景工作子系統：2026-09-07 起有引擎了，但只跑到一半 ---
    # app/main.py 的 lifespan 已經起 background_worker_loop，工作會被撿起來、
    # 算完 embedding、推進到 validating 就停手。所以底下這些**不再是**
    # 「等 worker」——worker 就在跑，只是沒有呼叫它們。理由逐條寫在各自那行；
    # 寫「等 worker」是 2026-09-01 的說法，現在會誤導人。
    "app/background_jobs.py::list_for_admin":
        "接上去：後台工作清單頁。2026-09-07 之後這條**變急了**——worker 的錯誤處理會"
        "主動把有疑慮的工作扣成 blocked_manual 等人裁決，而現在只有直接查資料庫才"
        "看得到它們。一份卡住的匯入跟一份從沒送出的匯入，在畫面上長得一模一樣",
    "app/background_jobs.py::reconcile":
        "接上去：卡住工作的人工裁決。沒有 list_for_admin 就沒有地方按這個按鈕，"
        "兩條要一起做",
    # 底下五支是**送件端**的原語（把一份文件切段、記數、封存清單），
    # 不是 worker 端的。worker 只從已封存的清單裡撿工作，永遠不會呼叫它們。
    # 真正的接線點是 background_import.submit_prepared_import_job，那支還封存著。
    "app/background_jobs.py::stage_item":
        "接上去：送件端把一段內容排進待辦；入口在封存中的 background_import",
    "app/background_jobs.py::plan_staging_total":
        "接上去：送件端宣告「這份文件會有幾段」；同上",
    "app/background_jobs.py::seal_staging_manifest":
        "接上去：送件端封存清單，封存後 worker 才准撿；同上",
    "app/background_jobs.py::list_staged_embedding_items":
        "接上去：列出一份工作的所有段落，後台工作詳情頁會用到；等 list_for_admin",
    "app/background_jobs.py::expected_staged_total":
        "接上去：對帳用（實際幾段 vs 宣告幾段）；等後台頁",
    "app/background_jobs.py::save_artifact":
        "刪掉：complete_artifact_for_job 取代了它，而且更安全。這支要求用量事件"
        "**已經**是 succeeded 才存向量，是兩步；取代它的那支在同一個交易裡結算用量"
        "並存向量。兩步版的失敗形狀是「錢扣了、向量沒存進去」，留著會有人用到",
    # 底下五支 2026-09-07 隨背景 worker 迴圈接上 app/main.py，
    # 由孤兒閘門自己抓到清單過期，所以移除。
    "app/background_import.py::submit_prepared_import_job":
        "接上去：預備匯入的唯一入口，目前沒有任何畫面或指令送得出這種工作",
    "app/background_import.py::prepared_import_fingerprint":
        "留著：submit_prepared_import_job 的指紋依據，入口接上時一起用到",
    "app/kb_publish.py::mark_candidate_ready":
        "接上去：worker 完成後的收尾。worker 只把工作推到 validating 就停，"
        "後面的 indexing／publishing／finish 沒有人接——這支是那一段的東西，"
        "不是「等 worker」。而且發布會改變機器人的回答，接之前要 團隊 點頭",

    # journey_runner_loop 2026-09-18 隨 W3 接上 app/main.py 的 lifespan（規格 v3 §四刀 2），
    # 由孤兒閘門自己抓到這一行過期，所以移除。接上的是「排入＋預演」那一半；
    # 送出那一半仍然沒有任何無人值守的入口，那是 tests/test_journey_runner.py 在守。

    # --- 顧客那一側缺入口 ---
    # enter 2026-09-07 已接上：LINE 通道的表單流程（app/channels/line_channel.py
    # 真的呼叫 lottery.enter）。這一行的處置理由當初就寫著「接線點在 LINE 通道的
    # 表單流程」——寫對了，只是等了六天。
    "app/pickup_points.py::search_points":
        "接上去：顧客問「台中有嗎」時的據點搜尋，聊天路徑還沒有接",
    "app/pickup_points.py::is_open_now":
        "留著：search_points 的結果要標「現在開著嗎」，接的時候一起用",
    "app/message_personalize.py::with_quick_replies":
        "接上去：訊息底部的快速回覆，目前沒有任何送出路徑在用它",

    # --- 後台缺介面 ---
    # rename_tag 與 set_tag_active 2026-09-05 已經接上
    # `/admin/members/tags`（app/admin_members.py 的標籤管理頁），所以從清單移除。
    "app/member_tags.py::members_with":
        "接上去：「這個標籤有誰」的清單，後台標籤頁接上時一起用",
    # apply_rule 2026-09-07 已接上 `/admin/tag-rules`
    # （app/admin_tag_rules.py:254 的真呼叫），所以從清單移除。
    "app/members.py::get_member":
        "留著：單筆查詢 helper。後台會員頁走自己那句帶品牌牆的 SQL，"
        "這支是給之後的 API 用的；沒有第二個呼叫端之前不必急著接",
    "app/members.py::count_events":
        "留著：同上，計數 helper",

    # --- 生日 ---
    "app/birthdays.py::birthday_of":
        "留著：單筆查詢 helper；後台生日頁走自己的清單查詢",
    "app/birthdays.py::greeting_source":
        "接上去：祝福送出時要帶的 source。送出那一段還沒接（會發訊息給顧客，"
        "依規矩不自行接線）",

    # --- 刻意留著：測試接縫與備援 ---
    "app/cache.py::set_warm_target_resolver":
        "留著：測試接縫。讓暖機流程不必把整個服務拉起來就驗得到，"
        "正式路徑用預設的 _default_warm_target",
    "app/channels/web_channel.py::reset_chat_rate_limits":
        "留著：測試接縫。tests/conftest.py 每個測試前清速率計數，"
        "清的是計數不是規則，正式路徑不呼叫它",
    "app/http_client.py::close_all":
        "留著：測試拆解用。正式關機走 lifespan 裡的 close_client()",

    # --- 待清理 ---
    "app/qwen_answer_quality.py::accept_qwen_answer":
        "刪掉：assess_qwen_answer 的薄包裝，chat_core 直接用 assess_ 那一支。"
        "兩支並存會讓下一個人以為有兩種判定標準",
    "app/handoff_notifications.py::has_contact_notify_marker":
        "刪掉：mark_contact_notify_once 的 SQL 自己就帶了同一個條件"
        "（transcript NOT LIKE ...），這支謂詞沒有第二個用途",
    "app/customer_profiles.py::contact_block_of":
        "留著：只取最後一個【顧客留下資訊】區塊。目前 save_contact 是對整段文字"
        "抽取；改成只看同意區塊是行為變更，要另案處理，不在盤點這一刀裡",
}


def _live_py(directory: pathlib.Path):
    """跳過 .bak-*：它們是備份，不是還在跑的程式。"""
    if not directory.exists():
        return
    for path in sorted(directory.rglob("*.py")):
        if ".bak-" not in path.name and "__pycache__" not in str(path):
            yield path


APP_FILES = list(_live_py(ROOT / "app"))
CALLER_FILES = APP_FILES + list(_live_py(ROOT / "scripts")) + list(_live_py(ROOT / "bin"))


def _parse(path: pathlib.Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"))


def _decorator_names(node) -> set[str]:
    """`@router.get(...)` -> "router.get"，`@app.middleware("http")` -> "app.middleware"。"""
    found = set()
    for decorator in node.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        parts = []
        while isinstance(target, ast.Attribute):
            parts.append(target.attr)
            target = target.value
        if isinstance(target, ast.Name):
            parts.append(target.id)
        found.add(".".join(reversed(parts)))
    return found


def _docstring_nodes(tree: ast.Module) -> set[int]:
    """每個 module／函式／類別的第一段字串常數。這些不算「用到」。"""
    marked = set()
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if not isinstance(node, (ast.Module, ast.FunctionDef,
                                 ast.AsyncFunctionDef, ast.ClassDef)) or not body:
            continue
        first = body[0]
        if (isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)):
            marked.add(id(first.value))
    return marked


def _used_names(tree: ast.Module) -> set[str]:
    """這個檔案裡被「用到」的識別字。

    字串常數也算：`getattr(mod, "fn")` 這種動態呼叫看不到 Name 節點，
    漏算它會把有人用的函式誤報成孤兒，而誤報會讓整份清單被忽略。
    """
    docstrings = _docstring_nodes(tree)
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) not in docstrings:
                names.add(node.value.strip())
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                names.add(alias.name)
                if alias.asname:
                    names.add(alias.asname)
    return names


def find_orphans() -> dict[str, int]:
    """沒有任何呼叫端的公開函式 -> 行號。"""
    trees = {path: _parse(path) for path in CALLER_FILES}
    used = {path: _used_names(tree) for path, tree in trees.items()}

    orphans: dict[str, int] = {}
    for path in APP_FILES:
        module = path.relative_to(ROOT).as_posix()
        for node in trees[path].body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if node.name.startswith("_"):
                continue
            decorators = _decorator_names(node)
            if any(d.split(".")[-1] in HTTP_METHODS for d in decorators):
                continue                       # HTTP 端點：呼叫端是 FastAPI
            if any(d.endswith("middleware") for d in decorators):
                continue                       # 中介層：import 時就註冊了
            if node.name in used[path]:
                continue                       # 自己模組內用得到，是內部 helper
            if any(node.name in used[other] for other in CALLER_FILES if other != path):
                continue
            orphans[f"{module}::{node.name}"] = node.lineno
    return orphans


class OrphanBudgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.orphans = find_orphans()

    def test_every_orphan_has_been_accounted_for(self):
        """新長出來的孤兒必須先被交代，才進得了清單。"""
        undeclared = sorted(set(self.orphans) - set(KNOWN_ORPHANS))
        self.assertEqual(undeclared, [], (
            "這些公開函式沒有任何呼叫端，而且不在 KNOWN_ORPHANS 上——"
            "寫好了但沒有人碰得到，跟不存在是同一件事。\n"
            "請接上去、刪掉，或加進 KNOWN_ORPHANS 並寫明處置與理由：\n  "
            + "\n  ".join(f"{name}（L{self.orphans[name]}）" for name in undeclared)))

    def test_the_list_has_no_stale_entries(self):
        """清單上的函式若已經接上了（或被刪了），那一行就變成一句假話。

        比「漏掉一個」輕，但同一種病：說明與實際不符，而說明看起來很有信心。
        接上去的東西要從清單上拿掉，這樣清單長度才會誠實地反映還欠多少。
        """
        stale = sorted(set(KNOWN_ORPHANS) - set(self.orphans))
        self.assertEqual(stale, [], (
            "這幾行已經不是孤兒了（接上了或刪掉了），請從 KNOWN_ORPHANS 移除："
            f"{stale}"))

    def test_every_entry_says_what_to_do_about_it(self):
        """沒有處置的理由等於沒有理由——它只是把問題留在原地並蓋上一個章。"""
        verdicts = ("接上去", "刪掉", "留著")
        for name, reason in KNOWN_ORPHANS.items():
            self.assertTrue(
                reason.startswith(verdicts),
                f"{name} 的理由沒有以處置開頭（接上去／刪掉／留著）：{reason!r}")
            self.assertGreater(
                len(reason), 12,
                f"{name} 的理由太短，看不出為什麼：{reason!r}")


class LinkClickHasAProducerTests(unittest.TestCase):
    """link_click 這個事件型別，有沒有人在寫。

    三個地方在讀它（journeys.INBOUND_EVENTS、segments 的 did_event、
    後台會員頁的時間軸），在 2026-09-05 之前零個地方在寫。
    症狀不是報錯：是喚回旅程去敲一個上週才點過連結的人。

    用 AST 看轉址端點**自己呼叫了什麼**，不是搜整份檔案有沒有這個字——
    搜字串的話，上面那段註解就足以讓這條測試永遠綠。
    """

    def test_the_redirect_endpoint_writes_a_member_event(self):
        source = (ROOT / "app" / "channels" / "link_channel.py").read_text(
            encoding="utf-8")
        endpoint = next(
            (node for node in ast.walk(ast.parse(source))
             if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
             and node.name == "follow_short_link"), None)
        self.assertIsNotNone(endpoint, "轉址端點不見了")

        called = {node.func.attr for node in ast.walk(endpoint)
                  if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)}
        self.assertIn("record_link_click", called,
                      f"顧客點了連結，會員時間軸上不會有任何紀錄。實際呼叫的是：{sorted(called)}")
        self.assertIn("record_click", called,
                      "連結成效的點擊數沒有被記下來")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
