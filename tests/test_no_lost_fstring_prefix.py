"""掉了 `f` 前綴的模板字串——今天讓後台一整頁的表單無法使用的那一種。

2026-09-07 實犯（`app/admin.py` 的品牌管理頁）：

    def block(r, index):
        return f\"\"\"…<select name="service_id">{service_options(r['service_id'])}</select>…

    return _page("品牌管理", "".join(block(r, i) …) + \"\"\"
    …<select name="service_id" required>{service_options(None)}</select>…

上面那段是 f-string，下面那段接在普通字串後面。於是瀏覽器收到的是
`<select name="service_id" required>{service_options(None)}</select>`——
**一個 <option> 都沒有，而它是 required**。管理員按下「建立」也建不出品牌。
兩處只差一個前綴字元，而**壞掉的那一處看起來跟好的那一處一模一樣**：
差異在字串的前綴，不在內容，逐字比對內容分不出來。

它也不會被任何既有測試抓到：Python 不會報錯（普通字串裡的大括號是合法字元），
頁面照常回 200，HTML 結構完整，只是那個下拉是空的。

------------------------------------------------------------------ 判準

**`str.format()` 規格上無法呼叫函式。** 所以普通字串裡出現 `{某某(...)}` 這種
「整個大括號就是一個呼叫」的東西時，它不可能是給 `.format()` 用的模板：
只剩兩種可能——掉了 `f` 前綴，或是真的要把那串字印出去（極罕見，要寫理由）。

這個判準不靠「看起來像模板」（那會把 FastAPI 的 `/tenants/{tenant_id}` 與
SQL 的 `{limit}` 一起抓進來——第一版就是這樣，102 處假陽性淹掉唯一的真陽性）。
它靠的是**那對大括號裡有沒有括號**，而那是語法事實，不是外觀判斷。
"""
import ast
import pathlib
import re
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

APP = ROOT / "app"

# 整個大括號就是一個呼叫：{name(...)} 或 {a.b.c(...)}
CALL_IN_BRACES = re.compile(r"\{\s*[A-Za-z_][A-Za-z0-9_.]*\s*\([^{}]*\)\s*\}")

# 例外清單：key 是 (檔案, 命中片段裡的一段穩定文字)，value 是理由。
# 不用行號當 key——行號會隨著上面插入幾行就整批失效，而失效的樣子是「例外沒生效」。
#
# 一條例外的清單比空的差，比十條好。每一條都要寫出「為什麼這裡的大括號不是 Python 的」。
ALLOWED = {
    ("app/admin.py", "item.answer.replaceAll"):
        "這是 <script> 區塊裡的 JavaScript，那對大括號屬於 JS 不屬於 Python。"
        "整段是要原樣送到瀏覽器執行的，所以它本來就不該是 f-string——"
        "真改成 f-string，Python 會試著求值 item.answer 然後炸掉。",
}


def _fstring_parts(tree: ast.AST) -> set[int]:
    """f-string 裡面的字面片段也是 ast.Constant，要排除掉。

    少了這一步，每一個正確的 f-string 都會被當成違規——而那種「全部都紅」
    跟「全部都綠」一樣沒有資訊。
    """
    inside = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            for part in ast.walk(node):
                if isinstance(part, ast.Constant):
                    inside.add(id(part))
    return inside


def _docstrings(tree: ast.AST) -> set[int]:
    """docstring 裡寫程式碼範例是正常的（這個檔自己就在做）。"""
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if ast.get_docstring(node, clean=False) is not None:
                if node.body and isinstance(node.body[0], ast.Expr):
                    out.add(id(node.body[0].value))
    return out


def scan(source: str, rel: str) -> list[tuple[int, str]]:
    """回傳 [(行號, 命中片段)]，已扣掉 f-string 內部、docstring 與例外清單。"""
    tree = ast.parse(source)
    skip = _fstring_parts(tree) | _docstrings(tree)
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        if id(node) in skip:
            continue
        hit = CALL_IN_BRACES.search(node.value)
        if not hit:
            continue
        snippet = hit.group(0)
        if any(rel == f and needle in snippet for f, needle in ALLOWED):
            continue
        found.append((node.lineno, snippet))
    return found


class LostFStringPrefixTests(unittest.TestCase):
    def test_the_scanner_sees_the_shape_it_is_looking_for(self):
        """正對照，無條件先跑：違規樣本寫在測試裡，不向被檢查的對象借。

        少了這一條，一個正則打錯字的掃描器會永遠回空清單，而空清單與
        「全部乾淨」在輸出上一模一樣——這一族今天踩過四次。
        樣本自帶的好處是：哪天 app/ 真的一處都不剩，它照樣證得出自己活著。
        """
        broken = 'x = "<select>{service_options(None)}</select>"\n'
        self.assertEqual(len(scan(broken, "probe.py")), 1,
                         "掃描器連寫給它看的違規都認不出來，它自己壞了")

    def test_it_does_not_fire_on_a_correct_f_string(self):
        """反面對照：正確的 f-string 不該被抓。

        少了這一條，一個「所有含大括號的字串都算違規」的實作也會通過上面那條，
        而它會把每一個正確的 f-string 都標成錯的。
        """
        fine = 'x = f"<select>{service_options(None)}</select>"\n'
        self.assertEqual(scan(fine, "probe.py"), [])

    def test_it_does_not_fire_on_route_paths_or_sql_placeholders(self):
        """反面對照：路由路徑與 SQL 佔位符本來就該是普通字串。

        第一版判準是「看起來像模板」，在 app/ 抓到 102 處，其中 101 處是
        FastAPI 的 /tenants/{tenant_id} 與 SQL 的 {limit}——**假陽性把唯一的
        真陽性淹掉了**。判準改成「大括號裡有沒有括號」之後才只剩真的那一個。
        """
        noise = ('a = "/tenants/{tenant_id}/save"\n'
                 'b = "SELECT 1 LIMIT {limit}"\n'
                 'c = "m.channel = ${n}"\n')
        self.assertEqual(scan(noise, "probe.py"), [])

    def test_no_module_lost_its_f_prefix(self):
        offenders = []
        for path in sorted(APP.rglob("*.py")):
            if "__pycache__" in str(path):
                continue
            rel = path.relative_to(ROOT).as_posix()
            for lineno, snippet in scan(path.read_text(encoding="utf-8"), rel):
                offenders.append(f"{rel}:{lineno}  {snippet}")

        self.assertEqual(offenders, [], (
            "這些普通字串裡有「整個大括號就是一個呼叫」，而 str.format() 填不了它——"
            "多半是掉了 f 前綴，那會讓那串字原封不動送到瀏覽器（2026-09-07 就是這樣"
            f"讓建立品牌的表單整個不能用）：\n  " + "\n  ".join(offenders)))


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
