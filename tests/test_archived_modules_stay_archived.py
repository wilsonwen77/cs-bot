"""封存模組的狀態守門。

2026-09-01 團隊 拍板：背景匯入功能（818 行）蓋到一半停工，保留但不接上。
這組測試讓那個決定變成機器可驗的事實，而不是一份沒人讀的文件——
有人偷偷接上、或有人以為是垃圾刪掉，都會在這裡被抓到。

## 2026-09-07 部分解封

`background_worker` 移出封存清單：`background_worker_loop` 已由 `app/main.py`
的 lifespan 啟動。解封的三個前提裡達成兩個——`sql/013` 實測已套用到正式庫、
worker 迴圈接上了；**後台介面沒做**（`background_jobs.list_for_admin` 與
`reconcile` 仍是孤兒）。所以這不是「流程走完了」，是「走了三分之二」。

因此鎖沒有被拆掉，是換了位置：底下 `test_the_partial_unseal_admits_what_is_missing`
盯著封存文件必須寫明還缺什麼。等後台介面補上，那條測試連同這段說明一起改。

## 為什麼改成看語法樹

原本這裡用正規表示式掃原始碼文字找「有沒有提到這三個模組」。2026-09-07 實測，
它同時報了三個檔案「已接上」：

    app/background_jobs.py:349   docstring 裡寫「見 background_import 的送件流程」
    app/config.py:236            註解裡寫「45 秒，見 background_worker」
    app/main.py:73               from .background_worker import background_worker_loop

只有第三個是真的。前兩個是散文——**而照這份紅字，`background_import` 看起來
也被接上了，它根本沒有。** 一個分不出程式碼與註解的守門，會讓下一個人為了
消掉紅燈而放寬過頭：他以為要解封三個模組，實際上只該解封一個。

這正是本專案 2026-09-05～07 清掉的那一類假護欄，只是方向相反：那些是散文讓
測試永遠綠，這一條是散文讓測試無故紅。兩種都是「比對文字」的後果。
所以這裡改成從 `ast` 取真正的引用節點——註解不在語法樹上，docstring 是字串
常量不是 Name 節點，兩者自動排除。
"""
from __future__ import annotations

import ast
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
APP = ROOT / "app"
ARCHIVE_DOC = ROOT / "docs" / "ARCHIVED-BACKGROUND-IMPORT-20260901.md"

# 仍然封存：真產線一次都不准呼叫。
ARCHIVED = ("background_import", "kb_publish")

# 2026-09-07 解封：已經是真產線的一部分，反過來守「不准被拔掉」。
UNSEALED = ("background_worker",)


def _live_sources():
    """真產線的程式碼：app/ 與 scripts/，但不含仍封存的模組自己。

    解封的模組（UNSEALED）**要掃**。2026-09-07 Codex 補審抓到：原本把它們一起
    跳過，於是 background_worker.py 若寫 `from . import kb_publish`，守門一個字
    都不會讀到——已上線的檔案反而成了把封存模組接回產線的暗門。
    它「引用自己」不算接線，那件事在 _wired 裡處理，不在這裡跳過整個檔。
    """
    skip = set(ARCHIVED)
    for path in list(APP.rglob("*.py")) + list((ROOT / "scripts").rglob("*.py")):
        if ".bak" in path.name or "__pycache__" in str(path) or path.stem in skip:
            continue
        yield path


def _folded_string(expr) -> str | None:
    """`"app.x"` 回字串；`"app." + "x"` 也回拼好的字串；其他回 None。"""
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return expr.value
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
        left, right = _folded_string(expr.left), _folded_string(expr.right)
        if left is not None and right is not None:
            return left + right
    return None


def _string_import_targets(node: ast.Call) -> set[str]:
    """字串形式的匯入：`importlib.import_module("app.x")`、`__import__("app.x", ...)`。

    2026-09-07 Codex 補審：AST 版守門只看 Import／Name／Attribute 節點，
    於是 `import_module("app.background_" + "import")` 這種真的會把封存模組
    載進產線的寫法，守門完全看不見。這裡只折疊**常量**與**常量相加**——
    `import_module(name)` 這種變數形式折不出來，仍是已知漏洞，列在殘留。
    """
    func = node.func
    callee = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
    if callee not in {"import_module", "__import__"} or not node.args:
        return set()
    target = _folded_string(node.args[0])
    return set(target.split(".")) if target else set()


def _real_references(path: pathlib.Path) -> set[str]:
    """這個檔案在**程式碼上**引用了哪些模組名。

    收四種語法樹節點：`import x`、`from x import ...`（含 `from .x import`）、
    `x` 或 `y.x` 這種名稱使用、以及 `import_module("x")`／`__import__("x")`
    的字串引數。註解不在語法樹上；docstring 是 Constant 不是 Name，也不是
    匯入呼叫的引數，所以「文件裡提到某模組」永遠不會算成引用。
    """
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="ignore"))
    except SyntaxError:
        # 語法壞掉不能當成「沒有引用」——那會讓守門在最需要說話的時候沉默。
        raise AssertionError(f"{path} 語法錯誤，守門無法判定它有沒有接上封存模組")
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name.split(".")[-1] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                found.update(node.module.split("."))
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.Name):
            found.add(node.id)
        elif isinstance(node, ast.Attribute):
            found.add(node.attr)
        elif isinstance(node, ast.Call):
            found.update(_string_import_targets(node))
    return found


def _wired(names) -> list[str]:
    """哪些產線檔案引用了 names 裡的模組。一個檔引用自己的名字不算接線。"""
    hits = []
    for path in _live_sources():
        used = _real_references(path)
        if any(name in used and name != path.stem for name in names):
            hits.append(str(path.relative_to(ROOT)))
    return hits


class ArchivedModulesTests(unittest.TestCase):
    def test_the_archive_note_still_exists(self):
        # 文件不見了，下一個人就得重新調查一次才知道這些模組是刻意留著的。
        self.assertTrue(ARCHIVE_DOC.exists(),
                        "封存說明文件不見了；沒有它，這些模組看起來就像有人忘記接")

    def test_each_archived_module_says_so_at_the_top(self):
        for name in ARCHIVED:
            source = (APP / f"{name}.py").read_text(encoding="utf-8")
            head = source[:900]
            self.assertIn("封存中", head, f"{name}.py 頂端少了封存標記")
            self.assertIn("ARCHIVED-BACKGROUND-IMPORT", head,
                          f"{name}.py 沒有指向封存說明文件")

    def test_archived_modules_are_still_unwired(self):
        # 這是封存的定義：真產線一次都不呼叫它們。
        self.assertEqual(
            _wired(ARCHIVED), [],
            "有人把封存模組接上真產線了。這不一定是錯的——但要接就要走完整流程："
            f"確認 sql/013 已套用、補 worker 迴圈與後台介面，並更新 {ARCHIVE_DOC.name}。\n"
            f"目前接上的檔案：{_wired(ARCHIVED)}",
        )

    def test_prose_mentioning_an_archived_module_is_not_wiring(self):
        """註解與 docstring 提到封存模組，不算接上。

        這條守的是守門自己。2026-09-07 之前它比對原始碼文字，於是
        `app/config.py` 的一句註解就足以讓它報「background_worker 已接上」。
        一個會因為散文而變紅的鎖，最後會被人為了安靜而放寬——放寬的幅度
        還會超過實際需要。這裡用真的散文餵它一次，證明它現在分得出來。
        """
        prose = (
            '"""這個模組的說明裡提到 background_import 的送件流程。"""\n'
            "# 也在註解裡提到 kb_publish 與 background_import。\n"
            "VALUE = '字串常量裡的 kb_publish 也不算'\n"
        )
        tmp = ROOT / ".tmp-archive-guard-prose.py"
        tmp.write_text(prose, encoding="utf-8")
        self.addCleanup(tmp.unlink)
        used = _real_references(tmp)
        for name in ARCHIVED:
            self.assertNotIn(name, used,
                             f"守門把散文裡的 {name} 當成了真的引用——它又在比對文字了")

    def test_a_string_import_of_an_archived_module_is_still_wiring(self):
        """Codex 2026-09-07 Major 3：字串形式的匯入也是匯入。

        `importlib.import_module("app.background_import")` 會真的把封存模組
        載進行程，跟 `from app import background_import` 效果一樣——但前者
        在語法樹上是一個 Call 節點加一個字串常量，原本的守門只看
        Import／Name／Attribute，完全看不見。三種寫法各餵一次，缺一不可。
        """
        cases = {
            'importlib.import_module("app.background_import")\n': "background_import",
            'importlib.import_module("app.background_" + "import")\n': "background_import",
            '__import__("app.kb_publish", fromlist=["mark_candidate_ready"])\n': "kb_publish",
        }
        for source, expected in cases.items():
            tmp = ROOT / ".tmp-archive-guard-string-import.py"
            tmp.write_text("import importlib\n" + source, encoding="utf-8")
            self.addCleanup(lambda p=tmp: p.exists() and p.unlink())
            used = _real_references(tmp)
            self.assertIn(expected, used,
                          f"守門看不見這種匯入：{source.strip()!r}")

    def test_the_unsealed_module_itself_is_scanned(self):
        """Codex 2026-09-07 Major 4：解封的檔案不能整個跳過。

        原本 `_live_sources` 把 UNSEALED 一併跳過，理由是「它引用自己不算接線」。
        但跳過整個檔的後果是：background_worker.py 若 `from . import kb_publish`，
        封存禁令對它完全不生效——已上線的檔成了暗門。現在只跳過仍封存的檔，
        「引用自己」在 _wired 裡用 `name != path.stem` 排除。
        """
        scanned = {p.name for p in _live_sources()}
        for name in UNSEALED:
            self.assertIn(f"{name}.py", scanned,
                          f"{name}.py 已解封卻不在掃描範圍，它 import 封存模組守門看不到")
        for name in ARCHIVED:
            self.assertNotIn(f"{name}.py", scanned,
                             f"{name}.py 仍封存，不該掃它自己")

    def test_the_unsealed_worker_is_actually_wired(self):
        """反方向：解封的模組必須真的還接著。

        `background_worker` 移出封存清單的唯一理由是它接上了。如果哪天那行
        import 被拿掉而這裡沒人發現，我們會退回 2026-09-01 的處境——818 行
        零件齊全、沒有引擎——但因為它已經不在封存清單裡，就再也沒有東西
        會提醒任何人。這條測試就是那個提醒。
        """
        wired = [path.replace("\\", "/") for path in _wired(UNSEALED)]
        self.assertIn(
            "app/main.py", wired,
            "background_worker 不再被 app/main.py 引用，背景工作沒有引擎了；"
            f"目前引用它的檔案：{wired}",
        )

    def test_archived_modules_were_not_quietly_deleted(self):
        # 保留的理由是「日後撿回來比重寫快」；被刪掉就失去這個價值。
        for name in ARCHIVED + UNSEALED:
            self.assertTrue((APP / f"{name}.py").exists(),
                            f"{name}.py 被刪了；團隊 的決定是保留不刪")

    def test_the_migration_is_documented_and_its_status_is_current(self):
        """文件必須指名那份遷移，而且不准再說它沒套用。

        2026-09-07 實測正式庫：sql/013 建的六張表全部存在。文件原本寫
        「未套用（實測 background_provider_jobs 資料表不存在）」——那句話
        當時是對的，現在是錯的，而它差一點讓人為了一個不存在的問題把剛接好的
        worker 關掉再部署。過期的實測結論比沒有結論更危險，因為它看起來有憑據。
        """
        doc = ARCHIVE_DOC.read_text(encoding="utf-8")
        self.assertIn("013-background-provider-jobs.sql", doc,
                      "遷移檔名必須留在文件裡，否則日後接上時會漏掉")
        self.assertNotIn("資料表不存在", doc,
                         "文件還寫著 013 沒套用，但正式庫實測六張表都在；"
                         "過期的實測結論要改掉，不要只是補一段新的在後面")

    def test_the_partial_unseal_admits_what_is_missing(self):
        """部分解封必須寫明還缺什麼，否則會被讀成「做完了」。

        接上的只有 embedding 那一段，工作會停在 validating；而且沒有任何
        後台介面看得到這些工作——包括會被錯誤處理主動扣成 blocked_manual 的那些。
        文件不寫，下一個人看到「worker 已接上」就會以為匯入是通的。
        """
        doc = ARCHIVE_DOC.read_text(encoding="utf-8")
        for needle in ("2026-09-07", "validating", "後台介面"):
            self.assertIn(needle, doc,
                          f"封存文件沒有交代部分解封的範圍（缺「{needle}」）")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
