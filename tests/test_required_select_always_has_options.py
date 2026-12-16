"""必填的下拉，不能渲染出零個選項。

2026-09-07 實犯（`app/admin.py` 品牌管理頁）：所屬服務的下拉是 required，
而它的選項因為掉了 `f` 前綴變成一串字面文字。頁面回 200、HTML 結構完整、
按鈕也在——只是那個必填欄位一個選項都沒有，於是管理員按下「建立」什麼都不會發生。
瀏覽器擋在送出之前，所以連錯誤訊息都沒有。

那一次的**成因**（掉前綴）由 `test_no_lost_fstring_prefix.py` 擋住了。
這一支擋的是**形狀**：成因可以有很多種，症狀只有一個——

    一個 required 的 select，它的 option 全部來自插值，
    而插值出來的東西可能是空的。

掉前綴只是其中一種成因。更常見的是第二種：選項來自「這個帳號看得到的東西」，
而某些帳號什麼都看不到。`app/admin.py` 的回答修訂頁就是這樣：品牌下拉的選項
來自 `allowed`（授權給這個 actor 的品牌），授權為零的帳號會拿到一個空的必填下拉，
而下面的空狀態還寫著「要由客服或管理人用上面的表單建立」——指著一個他填不了的表單。

------------------------------------------------------------------ 判準

只看 `required` 的 select（沒有 required 的下拉，空著是合法狀態）。
它要通過，必須是下面兩種之一：

  1. 標記裡有寫死的 `<option>`（例如「請先選擇品牌」那種佔位選項），或
  2. 所在函式裡有一句 `if not <那個變數>:`——也就是**程式碼自己處理過空的情況**。
     守衛不必守在插值的那個名字上：`options` 是從 `allowed` 做出來的，
     `if not allowed:` 就是守著它，而且**守得比較早**（零授權的人連查詢都不必跑）。
     所以判準跟著「從什麼做出來的」這條鏈往上走，見 `_guards_emptiness`。

第 2 條是 `app/admin_lottery.py` 的寫法：選項空的時候不渲染表單，改渲染一張
空狀態卡片，並指去「先去建一份表單」。三處候選裡它是唯一寫對的，所以判準
照它的形狀寫。這也表示這支測試**不能只看 HTML 文字**：守衛在程式碼路徑裡，
不在標記裡，純文字掃描看不到它，會把寫對的那一處也判成違規。

------------------------------------------------------------------ 已知盲點

**它只管「required 卻沒有選項」。相反的那一種它管不到：該 required 而沒有。**

2026-09-07 同一天在 `app/admin_forms.py` 找到的實例：建立標籤與建立表單的品牌
下拉沒有 `required`，預設選項的值是空字串，所以使用者可以什麼都沒選就送出。
而接手的路由把「空字串」跟「你選了沒權限的品牌」走同一條路，回 `_forbidden()`，
也就是 `{"code":"ROLE_FORBIDDEN"}` 這串裸 JSON——不是 HTML、沒有返回連結。
**一個有權限的人，忘了拉那個下拉（那是預設狀態），會以為自己沒有權限。**

跟本檔管的那一種是鏡像：
    required 卻零個選項  → 瀏覽器擋在送出之前，按了沒反應
    該 required 卻沒有   → 送得出去，而答案是「你沒有權限」
兩種都讓人做出同一個錯誤結論「這件事我做不了」，然後停止嘗試——
於是資料庫裡永遠是 0，而 0 看起來像「沒有人想做」。**缺陷的證據被缺陷本身消滅了。**

**為什麼不把判準擴成涵蓋它**：哪些欄位該必填是產品判斷，靜態推不出來。
「留空是合法的」（例如「不指定＝全部」）與「留空是使用者忘了」在語法上一模一樣。

第二個盲點，同一天由另一個 session 示範：`app/admin_birthdays.py` 有一模一樣的
`not isdigit() or not _allowed(...)`，但那個欄位是 `<input type="hidden">`、
值預先填好，**使用者摸不到，所以使用者面的後果不存在**。任何靜態判準都會把它
報成真陽性。本檔看得到「有沒有 required」，看不到「這個欄位是不是使用者填的」。

第三個盲點，也是這個 repo 裡最常撞到的一個：**守衛在呼叫端時，判準看不見。**

`_guards_emptiness` 只看那個 select 所在的函式。而這個 repo 的常見寫法是
「卡片函式收一份已經篩好的清單」——`app/admin_forms.py` 的 `_new_form_card(tenants)`
就是：那兩個品牌下拉在它裡面，而擋住零品牌的 `if not names:` 在**呼叫它的那一層**
（同檔 `form_setup_page`）。判準在結構上就看不到上一層的守衛，會把它報成違規。

2026-09-07 我一度以為那不是問題，理由是「拿掉佔位選項時它照樣會紅，所以它還是
守得住」。**那個結論是對的，理由是錯的**：它紅不是因為判準看穿了什麼，是因為
它看不到守衛。**有實測（它確實紅了）反而讓那段編造的理由更難被發現**——
實測是真的、結論是真的，中間那一段沒有人會去看。

**為什麼不擴成跨函式分析**：那要追參數是怎麼傳進來的，而追錯一次就從誤報
變成漏報。這一族的誤報方向剛好是安全的——
    誤報 → 有人去看 → 發現守衛在呼叫端 → 沒事
    漏報 → 沒有人去看
**用一個會安靜失效的機制，去換掉一個會吵的機制，是往壞的方向換。**

寫下這三點不是為了自貶：**一支測試最危險的時候，是它剛好夠好到讓人不再看
那一族的其他形狀。**

------------------------------------------------------------------ 為什麼要重建 f-string

`<select required>{options}</select>` 在語法樹裡是一個 JoinedStr：字面片段是
Constant、`{options}` 是 FormattedValue。逐個 Constant 看的話，會看到
`...required>` 和 `</select>...` 兩段互不相干的文字，永遠湊不出一個完整的 select。
所以要把 JoinedStr 重建回一整串，把每個插值換成一個哨兵，記下它的變數名。

（注意這裡跟 `test_no_lost_fstring_prefix.py` **剛好相反**：那一支要排除
f-string 內部，因為它找的是「不該是普通字串的東西」；這一支要**進去**
f-string，因為正確的頁面本來就都是 f-string 寫的。同一個語法結構，
兩支測試對它的態度相反，是因為要問的問題不同。）
"""
import ast
import pathlib
import re
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

APP = ROOT / "app"

SENTINEL = "\x00"
SELECT = re.compile(r"<select(?P<attrs>[^>]*)>(?P<inner>.*?)</select>", re.S)
REQUIRED = re.compile(r"\brequired\b")

# 例外清單：key 是 (檔案, 命中片段裡的一段穩定文字)，value 是理由。
#
# 每一條理由都必須是**查得回去的事實**，不是「應該沒問題」。今天才踩過反例：
# `tests/test_admin_tenant_authorization.py` 的 AUTHZ_EXEMPT 把建立品牌列為豁免，
# 理由寫著「由 admin 角色檢查把關」，**而那個檢查當時並不存在**——
# 一個假理由讓掃描器放行，任何登入的客服都能建立新品牌。
#
# 理由還要附上**失效條件**，而失效條件有兩種寫壞的方式，今天各出現一次：
#
#   AUTHZ_EXEMPT   理由指向一個**從未存在**的檢查
#   這個檔第一版   失效條件寫「哪天加了服務管理頁就會失效」，
#                  而那個頁面**當時已經存在**（新增服務的路由）
#
# 兩者的共同後果是一樣的：讀的人**沒辦法用那句話判斷現在的狀態**。
# 指向已經發生的事，會讓人以為豁免早就失效、或以為那個觸發點過去了不用再看。
#
# 附指令比附行號耐久。第一版寫 admin.py:4299，同一天就因為別人在上面加了
# 十幾行而位移成 4313——**行號會安靜地指到錯的地方，指令不會**。
# 指令也要挑對：別只 grep "UPDATE services"，因為新增服務那句是
# `INSERT ... ON CONFLICT DO UPDATE SET`，它就是一個更新，而那個字串抓不到它。
ALLOWED = {
    ("app/admin.py", "service_options"):
        "服務下拉。2026-09-07 查證三件事，每一件都附可以重跑的指令："
        "(1) 這張表單只有管理員看得到，而管理員的 scope 是 None，"
        "所以服務查詢不帶範圍過濾、回的是全部啟用中的服務"
        "〔重驗：grep -n \"scope = None if actor.role\\|FROM services\" app/admin.py，"
        "品牌管理頁是最後那一對〕；"
        "(2) sql/003-service-management.sql 種了一筆 customer-support，"
        "同檔的 services.is_active 預設 TRUE；"
        "(3) 站內沒有任何能刪除或停用服務的路徑"
        "〔重驗：grep -rn \"FROM services\\|INTO services\\|UPDATE services\" app/ --include=*.py，"
        "今天回三筆，兩筆讀取、一筆新增〕。"
        "失效條件：**出現任何能刪除或停用服務的路徑時，這條豁免立刻失效**。"
        "新增服務不會讓下拉變空，只有刪除或停用會。",
}


def _root_name(node: ast.AST) -> str:
    """插值表達式的根變數名。`options` → options；`f(x)` → f；`a.b()` → a。"""
    while True:
        if isinstance(node, ast.Call):
            node = node.func
        elif isinstance(node, ast.Attribute):
            node = node.value
        elif isinstance(node, ast.Subscript):
            node = node.value
        else:
            break
    return node.id if isinstance(node, ast.Name) else "?"


def _flatten(node: ast.AST) -> tuple[str, list[str]]:
    """把一個字串節點攤平成 (文字, 插值用到的變數名)。

    插值換成哨兵字元而不是空字串：空字串會讓
    `<select required></select>` 跟 `<select required>{options}</select>`
    長得一樣，而前者是寫死的空下拉、後者是本題要問的東西。
    """
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value, []
    if not isinstance(node, ast.JoinedStr):
        return "", []
    text, names = [], []
    for part in node.values:
        if isinstance(part, ast.Constant) and isinstance(part.value, str):
            text.append(part.value)
        elif isinstance(part, ast.FormattedValue):
            names.append(_root_name(part.value))
            text.append(SENTINEL)
        else:
            text.append(SENTINEL)
    return "".join(text), names


def _functions(tree: ast.AST) -> list[ast.AST]:
    return [n for n in ast.walk(tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]


def _sources_of(value: ast.AST) -> set[str]:
    """這個運算式是「從什麼東西做出來的」。

    `"".join(f'…' for t in allowed)` → {allowed}：推導式跑過的那個東西。
    `render(rows)` → {rows}：呼叫時餵進去的東西。
    只收這兩種來源，不收運算式裡出現過的每一個名字——後者會把 `html.escape`
    的 `html`、或剛好被插進去的 `prefill_tenant` 也算成來源，
    那條守衛就變成「函式裡任何一個 if not 都算數」，等於沒有判準。
    """
    out: set[str] = set()
    bound: set[str] = set()
    for node in ast.walk(value):
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            for gen in node.generators:
                out.add(_root_name(gen.iter))
                for target in ast.walk(gen.target):
                    if isinstance(target, ast.Name):
                        bound.add(target.id)   # 推導式自己綁的變數不是來源
        elif isinstance(node, ast.Call):
            for arg in node.args:
                out.add(_root_name(arg))
    if isinstance(value, (ast.Name, ast.Attribute, ast.Subscript)):
        out.add(_root_name(value))
    return {n for n in out if n and n != "?" and n not in bound}


def _assignments(func: ast.AST) -> dict[str, set[str]]:
    """函式裡每個被賦值的名字，對應到它是從什麼做出來的。"""
    out: dict[str, set[str]] = {}
    for node in ast.walk(func):
        if isinstance(node, ast.Assign):
            targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
            sources = _sources_of(node.value)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            targets = [node.target.id] if isinstance(node.target, ast.Name) else []
            sources = _sources_of(node.value) if node.value is not None else set()
        else:
            continue
        for name in targets:
            out.setdefault(name, set()).update(sources)
    return out


def _guards_emptiness(func: ast.AST | None, names: set[str]) -> bool:
    """所在函式裡有沒有守住這個下拉的 `if not …:`。

    **不是只認 select 裡插的那個變數名，要跟著推導鏈往上走。**
    2026-09-07 實犯：第一版只認插值那個名字，於是

        allowed = [t for t in ... if _allowed(actor, t.id)]
        if not allowed:                     ← 守衛在這裡
            return 空狀態
        options = "".join(... for t in allowed)
        <select required>{options}</select> ← 插的是 options

    被判成違規。而那個寫法**比認得出來的寫法好**：守衛提前到查詢之前，
    零授權的人連資料庫都不用碰。判準太窄的代價，是逼人把好的寫法改成
    測試認得的寫法——**那是本末倒置，該改的是判準**。

    往上走要有節制：只走「從什麼做出來的」這條鏈（見 `_sources_of`），
    而且要求那條鏈真的存在於程式碼裡。深度上限四層——沒有上限的話，
    一個夠長的函式最後會把每個名字都連在一起，判準就失效了。
    """
    if func is None:
        return False
    assigns = _assignments(func)
    reachable, frontier = set(names), set(names)
    for _ in range(4):
        nxt = set()
        for name in frontier:
            nxt |= assigns.get(name, set())
        nxt -= reachable
        if not nxt:
            break
        reachable |= nxt
        frontier = nxt
    for node in ast.walk(func):
        if not isinstance(node, ast.If):
            continue
        test = node.test
        if (isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not)
                and _root_name(test.operand) in reachable):
            return True
    return False


def scan(source: str, rel: str) -> list[tuple[int, str]]:
    """回傳 [(行號, 命中片段)]：必填、選項全靠插值、且沒有空值守衛的 select。"""
    tree = ast.parse(source)
    funcs = _functions(tree)
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Constant, ast.JoinedStr)):
            continue
        if isinstance(node, ast.Constant) and not isinstance(node.value, str):
            continue
        text, names = _flatten(node)
        if "<select" not in text:
            continue
        for hit in SELECT.finditer(text):
            if not REQUIRED.search(hit.group("attrs")):
                continue
            inner = hit.group("inner")
            if "<option" in inner:
                continue                      # 有寫死的選項，永遠填得出東西
            if SENTINEL not in inner:
                continue                      # 完全沒有插值：是寫死的空下拉，另一個問題
            # 最內層、行號範圍蓋住這個節點的那個函式
            enclosing = None
            for f in funcs:
                if f.lineno <= node.lineno <= (f.end_lineno or f.lineno):
                    if enclosing is None or f.lineno > enclosing.lineno:
                        enclosing = f
            if _guards_emptiness(enclosing, set(names)):
                continue                      # 程式碼自己處理過空的情況
            # 行號要指到那個 select 所在的行，不是整串 f-string 開頭的行——
            # 一大段 HTML 的 f-string 動輒橫跨數十行，指到開頭等於叫人自己去找。
            lineno = node.lineno + text[:hit.start()].count("\n")
            snippet = "<select " + " ".join(
                (hit.group("attrs").strip() + ">" + inner).replace(SENTINEL, "{…}").split()
            )[:90] + "</select>"
            if any(rel == f and needle in snippet or
                   (rel == f and needle in " ".join(names))
                   for f, needle in ALLOWED):
                continue
            found.append((lineno, snippet))
    return found


class RequiredSelectTests(unittest.TestCase):
    def test_the_scanner_sees_the_shape_it_is_looking_for(self):
        """正對照，無條件先跑：違規樣本寫在測試裡，不向被檢查的對象借。

        少了這一條，一個正則打錯字的掃描器會永遠回空清單，而空清單跟
        「全部乾淨」在輸出上一模一樣。今天我自己就寫過一支這樣的掃描器：
        走訪迴圈漏掉一行，堆疊在根節點就空了，**任何檔案都回 0 處**，
        而它對已知的真 bug 也說「乾淨」。抓到它的正是這種樣本自帶的正對照。
        """
        broken = (
            "def page(rows):\n"
            "    opts = ''.join(f'<option>{r}</option>' for r in rows)\n"
            "    return f'<select name=\"x\" required>{opts}</select>'\n")
        self.assertEqual(len(scan(broken, "probe.py")), 1,
                         "掃描器連寫給它看的違規都認不出來，它自己壞了")

    def test_a_static_option_makes_it_fillable(self):
        """反面對照：有寫死的佔位選項就永遠填得出東西。"""
        ok = ("def page(rows):\n"
              "    opts = ''\n"
              "    return f'<select required><option value=\"\">請選擇</option>{opts}</select>'\n")
        self.assertEqual(scan(ok, "probe.py"), [])

    def test_an_emptiness_guard_makes_it_safe(self):
        """反面對照：程式碼自己處理過空的情況（admin_lottery.py 的寫法）。

        這一條是判準的重點。守衛在程式碼路徑裡、不在標記裡，
        所以純看 HTML 文字的掃描器會把寫對的那一處也判成違規——
        那種「全部都紅」跟「全部都綠」一樣沒有資訊。
        """
        ok = ("def page(rows):\n"
              "    opts = ''.join(str(r) for r in rows)\n"
              "    if not opts:\n"
              "        return '<div class=\"empty\">還沒有可選的項目</div>'\n"
              "    return f'<select required>{opts}</select>'\n")
        self.assertEqual(scan(ok, "probe.py"), [])

    def test_a_guard_on_what_the_options_were_built_from_also_counts(self):
        """守衛守在來源變數上也算數——而且那個寫法比較好。

        2026-09-07：判準第一版只認插值那個名字，把這個寫法判成違規。
        它其實比認得出來的寫法好：守衛提前到查詢之前，零授權的人連資料庫
        都不必碰。**測試逼人把好的寫法改成它認得的寫法，那是本末倒置。**
        """
        ok = ("def page(rows):\n"
              "    allowed = [r for r in rows if r]\n"
              "    if not allowed:\n"
              "        return '<div class=\"empty\">你還沒有被授權任何品牌</div>'\n"
              "    opts = ''.join(str(a) for a in allowed)\n"
              "    return f'<select required>{opts}</select>'\n")
        self.assertEqual(scan(ok, "probe.py"), [])

    def test_a_guard_on_an_unrelated_variable_does_not_count(self):
        """反面對照：放寬不能放成橡皮圖章。

        上面那條讓判準往上走推導鏈。**只有這一條擋得住「往上走」變成
        「函式裡任何一句 if not 都算數」**——少了它，我沒辦法分辨判準是
        變聰明了還是變成永遠說好。這裡的 `keyword` 跟 `opts` 沒有推導關係。
        """
        bad = ("def page(rows, keyword):\n"
               "    if not keyword:\n"
               "        return '<div>請先搜尋</div>'\n"
               "    opts = ''.join(str(r) for r in rows)\n"
               "    return f'<select required>{opts}</select>'\n")
        self.assertEqual(len(scan(bad, "probe.py")), 1,
                         "守衛守的是不相干的變數，判準卻放行了——它變成橡皮圖章")

    def test_a_select_that_is_not_required_is_none_of_our_business(self):
        """反面對照：沒有 required 的下拉，空著是合法狀態（例如「不指定」）。"""
        ok = ("def page(rows):\n"
              "    opts = ''\n"
              "    return f'<select name=\"x\">{opts}</select>'\n")
        self.assertEqual(scan(ok, "probe.py"), [])

    def test_every_required_select_can_actually_be_filled_in(self):
        offenders = []
        for path in sorted(APP.rglob("*.py")):
            if "__pycache__" in str(path) or ".bak-" in path.name:
                continue
            rel = path.relative_to(ROOT).as_posix()
            for lineno, snippet in scan(path.read_text(encoding="utf-8"), rel):
                offenders.append(f"{rel}:{lineno}  {snippet}")

        self.assertEqual(offenders, [], (
            "這些下拉是必填的，但選項全部來自插值，而所在函式沒有處理「插值出來是空的」"
            "這種情況，也沒有寫死的佔位選項。空的時候使用者會看到一個填不了的必填欄位，"
            "而瀏覽器擋在送出之前，所以連錯誤訊息都沒有（2026-09-07 品牌管理頁就是這樣）。"
            "修法看 app/admin_lottery.py 的 `if not options:`：不渲染表單，改渲染空狀態並"
            "指出下一步該去哪裡。\n  " + "\n  ".join(offenders)))


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
