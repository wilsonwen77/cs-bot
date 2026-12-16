"""把 `app/main.py` 的稽核中介層架在一個只有探針路由的小 app 上，真的跑一次請求。

## 為什麼不是 `assertNotIn("await request.body()", MAIN)`

那條護欄想守的是「稽核紀錄不可以含有請求內文」（裡面可能有顧客個資），
但它守的方式是「原始碼裡不可以出現這串字」。兩個致命的缺口：

  1. 中介層的 docstring 現在就寫著「絕不讀取或保存表單內容」。哪天有人把
     說明寫成「不呼叫 `await request.body()`」，這條護欄當場永遠紅——
     **懲罰的是把理由寫清楚的人**。
  2. 反過來，讀取請求內容的方法不只一種。`await request.json()`、
     `await request.form()`、`request.stream()`、甚至 `str(request.url)`
     （查詢字串裡就有顧客電話）都能把顧客資料送進稽核表，而那條護欄
     一個都攔不到——它只認得那七個字。

所以這裡改成看**寫進資料庫的那一行到底裝了什麼**：發一個內文與查詢字串都塞了
可辨識字串的請求，把 `admin_audit_logs` 的 INSERT 參數原封不動接住，
再問「這些參數裡面有沒有出現那些字串」。不管是用哪一種方法讀的、
讀完存到第幾個欄位，只要進了稽核表就會被抓到。

## 為什麼是自建的探針 app，不是 `app.main.app`

正式 app 的 `/admin` 路由要真資料庫、要 session、要租戶註冊表才跑得起來，
而這條護欄要驗的東西跟那些完全無關。這裡只把**同一個中介層函式**
（`main.admin_audit_trail`，不是複製一份）掛到一個乾淨的 app 上，
所以驗的仍然是正式那段程式，只是周邊噪音被拿掉了。

代價要講清楚：路由是假的，所以這裡驗不到「某個真實路由自己把內文寫進稽核」。
中介層是唯一寫 `admin_audit_logs` 的地方（`admin_auth.audit` 的呼叫點），
真的多出第二個呼叫點時這支探針不會知道——那是這個取捨留下的缺口。
"""
from __future__ import annotations

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fastapi import FastAPI, Request  # noqa: E402
from starlette.middleware.base import BaseHTTPMiddleware  # noqa: E402

from app import admin, admin_auth  # noqa: E402
import app.main as main  # noqa: E402

# 探針要送出去的可辨識字串。刻意用「一看就知道是顧客資料」的形狀：
# 斷言失敗時訊息裡會直接出現它，看的人不必回頭猜這串字是什麼。
BODY_SECRET = "顧客身分證A123456789"
QUERY_SECRET = "0912345678"


class _Conn:
    def __init__(self, calls: list) -> None:
        self._calls = calls

    async def execute(self, sql, *args):
        self._calls.append((sql, args))
        return "INSERT 0 1"


class _Acquire:
    def __init__(self, calls: list) -> None:
        self._calls = calls

    async def __aenter__(self):
        return _Conn(self._calls)

    async def __aexit__(self, *exc):
        return False


class RecordingPool:
    """假連線池：把每一次 `execute` 的 SQL 與參數原封不動留下來。

    故意不做任何 SQL 解析。稽核要不要記內文，是「參數裡有沒有那串字」的問題，
    多一層解析只會多一個自己也可能出錯的地方。
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple]] = []

    def acquire(self):
        return _Acquire(self.calls)

    def audit_params(self) -> list[tuple]:
        return [args for sql, args in self.calls if "admin_audit_logs" in sql]


def build_probe_app(pool: RecordingPool) -> FastAPI:
    """只有兩條探針路由的 app，掛上正式的稽核中介層。

    路由回傳它自己看到的內文與網址，順便證明中介層沒有把請求內文吃掉——
    中介層若在 `call_next` 之前讀走 body，下游拿到什麼就會直接顯示在這裡。
    """
    probe = FastAPI()
    # 用 add_middleware 而不是 @probe.middleware("http")：後者在 starlette 0.48
    # 已標為 deprecated，會在每次建構時噴警告，而警告多了就沒人看警告。
    probe.add_middleware(BaseHTTPMiddleware, dispatch=main.admin_audit_trail)
    probe.state.pool = pool

    @probe.post("/admin/probe")
    async def probe_post(request: Request):  # pragma: no cover - 由 TestClient 呼叫
        return {"body": (await request.body()).decode("utf-8"),
                "url": str(request.url)}

    @probe.get("/admin/conversations/{conversation_id}")
    async def probe_conversation(conversation_id: int, request: Request):  # pragma: no cover
        return {"conversation_id": conversation_id, "url": str(request.url)}

    return probe


def admin_session_cookie(role: str = "admin") -> tuple[str, str]:
    """建一個真的 session token（走 `admin_auth.new_session`），回傳 (cookie 名, token)。

    不自己偽造 cookie 值：中介層是用 `admin.actor_from_token` 解析的，
    自己捏一個字串只會讓 actor 變成 None，稽核那段整個不會執行——
    那樣測試會「通過」，但它什麼都沒驗到。
    """
    actor = admin_auth.Actor(user_id=4242, username="probe.admin",
                            display_name="探針管理員", role=role,
                            tenant_ids=frozenset({1}))
    return admin.COOKIE, admin_auth.new_session(actor)


def assert_audited_without_request_content(case, pool: RecordingPool, *,
                                           expected_path: str,
                                           forbidden: tuple[str, ...]) -> tuple:
    """稽核有寫、而且寫進去的參數裡沒有任何請求內容。

    「有寫」這半段不能省：少了它，一個「乾脆不稽核」的改動會讓這條測試變綠，
    而那個改動比記錯內容更糟——出事時完全沒有紀錄。
    """
    params = pool.audit_params()
    case.assertEqual(len(params), 1,
                     f"稽核應該剛好寫一筆，實際 {len(params)} 筆：{pool.calls}")
    recorded = params[0]
    case.assertIn(expected_path, recorded,
                  f"稽核沒有記下路徑 {expected_path}：{recorded}")
    for needle in forbidden:
        for value in recorded:
            case.assertNotIn(needle, str(value),
                             f"稽核參數裡出現了請求內容 {needle!r}：{recorded}")
    return recorded
