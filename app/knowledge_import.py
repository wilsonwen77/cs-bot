"""知識檔案匯入：格式說明、範本下載、以及真的把檔案吃進去。

## 這一支補的是什麼

知識庫一直只能用命令列匯入（`python scripts/ingest.py data/faq.md`）。
後台的「回答修訂」是改**既有**答案，不是加新知識——所以想讓機器人多懂一件事，
唯一的路是找工程師。這對一個「品牌可以持續增加」的系統來說是斷的：
新品牌上線的第一件事就是餵知識，而那正好是唯一做不到的事。

## 格式為什麼是 Markdown 標題

切塊策略沿用 `scripts/ingest.py`（同一份 `split_markdown`，不是抄一份）：
用 Markdown 標題切，因為 FAQ 天然就是「一個標題一個問題」。
標題成為那一段的檢索標籤，內容過長才再按字數切並保留重疊，
避免答案剛好被切在段落邊界上。

換句話說，**寫檔案的人只要做一件事：一個問題一個標題。**
這是刻意選的低門檻——要求填 CSV 欄位或 JSON 結構，換來的是一份沒有人願意
維護的檔案，而知識庫的價值完全取決於有沒有人持續更新它。

## 為什麼要提供範本下載

「Markdown 標題」對非工程師不是一句可執行的指示。給一個檔案讓他另存新檔、
把內容換掉，比任何說明都短。範本本身也示範了幾件事：一個標題一個問題、
答案寫成完整句子（顧客會直接看到）、以及不要在同一段裡塞兩件事。

## 已知殘留：這是同步寫入，不是發布工作

`tests/test_background_provider_inventory.py` 有一組絆線，管的是「哪些檔案
可以直接算 embedding、直接寫知識庫」。這個模組被登記在那兩張清單上——
**那是登記不是豁免**：使用者按下確認之後會等這個請求回來，所以 embedding
是同步算的，沒有排進 durable job。

目前靠兩個上限（512KB／400 段）把等待壓在可接受範圍，那是煞車不是解法。
正確的做法與清單上其他幾條一樣：改成排入工作、頁面顯示進度。
在那之前，上限不能拿掉——拿掉之後第一個上傳大檔的人會看到瀏覽器逾時，
然後以為沒成功而再按一次，於是知識庫多一份重複的文件。
"""
from __future__ import annotations

import csv
import io
import json
import logging
import pathlib
import sys

logger = logging.getLogger(__name__)

# 直接沿用匯入腳本的切塊邏輯。複製一份的話，兩邊遲早會分岔，
# 而分岔的結果是「後台匯進去的」與「命令列匯進去的」被切成不一樣的形狀，
# 同一份檔案得到兩種檢索結果——那種差異沒有人查得出來。
_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
from scripts.ingest import split_markdown  # noqa: E402

from .retrieval import embed, _to_pgvector  # noqa: E402

# 一次上傳的上限。不是技術限制，是煞車：每一段都要算一次 embedding，
# 一個 2MB 的檔案可以是幾千段，在後台按下去之後那個請求會卡住好幾分鐘，
# 而使用者會以為當掉了再按一次。
MAX_BYTES = 512 * 1024
MAX_CHUNKS = 400

# 試算表與純文字分開列：錯誤訊息還要提「純文字」（既有測試會盯這兩個字），
# 但不能把 .xlsx 也說成純文字檔。
TEXT_SUFFIXES = (".md", ".markdown", ".txt")
SPREADSHEET_SUFFIXES = (".xlsx", ".xlsm", ".csv")
ALLOWED_SUFFIXES = TEXT_SUFFIXES + SPREADSHEET_SUFFIXES

# 欄位辨識與 scripts/ingest_qa.py 同一套判準（完全相等優先於包含）。
# 不直接 import 那支腳本：它會拉進資料庫設定，後台請求不該碰那條路徑。
_Q_HINTS = ("使用者問題", "問題", "question", "客戶問題")
_A_HINTS = ("標準回答", "回答", "答案", "answer", "標準答案")
_CAT_HINTS = ("類別", "分類", "category", "章節")

# 預覽 → 確認 之間用隱藏欄位帶回解析結果。xlsx 是二進位，不能走 UTF-8 原文；
# 把「會寫進去的段落」編成一段可放進 textarea 的文字，確認時就不必再解析檔案。
_SHEET_MARKER = "[[CSBOT_QA_SHEET_V1]]\n"

TEMPLATE = """# 這是知識檔案的範本

把下面的內容換成你自己的，存成 .md 檔再上傳就可以了。
這一段（第一個標題以前的文字）不會被匯入，可以留著當說明。

## 一個標題就是一個問題

標題請用問句或名詞短語，例如「運費怎麼算」「保固範圍」。
機器人是用標題去對顧客的問題的，所以標題越接近顧客會怎麼問，命中率越高。

## 答案要寫成完整的句子

顧客會直接看到這段文字，所以不要寫成條列式的關鍵字。
把它當成「客服會怎麼回這一句」來寫，例如：

本店標準運費 60 元，單筆滿 1000 元免運。離島（澎湖、金門、馬祖）150 元，
且不適用免運優惠。

## 一個標題只講一件事

「運費與退貨」這種標題會讓兩件事被切在同一段，
顧客問退貨時會連運費一起被撈出來，答案就變得很囉嗦。
拆成兩個標題比較好。

## 不確定的事情不要寫

寫進來的東西機器人會當成事實回答顧客。價格、天數、保固範圍這類會變的資訊，
寧可寫「請洽客服確認」，也不要寫一個過期的數字——
顧客拿著錯的答案來對質時，那是我們的問題不是他的。

## 檔案要怎麼命名

檔名會變成這份文件在後台的名稱，所以取「產品保固說明」這種看得懂的名字，
不要用 doc1、新增資料夾 之類的。
"""


class ImportError_(ValueError):
    """匯入的前置條件不成立。訊息要能讓人直接知道下一步做什麼。"""


def is_spreadsheet(filename: str) -> bool:
    return pathlib.Path(filename or "").suffix.lower() in SPREADSHEET_SUFFIXES


def is_spreadsheet_payload(text: str) -> bool:
    """隱藏欄位裡帶回來的是不是試算表解析結果（不是 Markdown 原文）。"""
    return isinstance(text, str) and text.startswith(_SHEET_MARKER)


def _pick(headers: list[str], hints: tuple[str, ...]) -> int | None:
    """挑出最符合的欄位索引。完全相等優先於包含，避免「問題類型」搶走「使用者問題」。"""
    stripped = [(h or "").strip() for h in headers]
    for hint in hints:
        for i, h in enumerate(stripped):
            if h == hint:
                return i
    for hint in hints:
        for i, h in enumerate(stripped):
            if hint in h:
                return i
    return None


def _encode_sheet_chunks(chunks: list[tuple[str, str]]) -> str:
    return _SHEET_MARKER + json.dumps(chunks, ensure_ascii=False)


def _decode_sheet_chunks(text: str) -> list[tuple[str, str]]:
    payload = text[len(_SHEET_MARKER):]
    try:
        raw = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise ImportError_("試算表預覽資料損壞了，請重新選檔上傳。") from exc
    if not isinstance(raw, list):
        raise ImportError_("試算表預覽資料損壞了，請重新選檔上傳。")
    out: list[tuple[str, str]] = []
    for item in raw:
        if not (isinstance(item, (list, tuple)) and len(item) == 2):
            raise ImportError_("試算表預覽資料損壞了，請重新選檔上傳。")
        out.append((str(item[0]), str(item[1])))
    return out


def _read_sheet_matrix(filename: str, raw: bytes) -> list[list[str]]:
    suffix = pathlib.Path(filename or "").suffix.lower()
    if suffix in (".xlsx", ".xlsm"):
        import openpyxl
        try:
            wb = openpyxl.load_workbook(io.BytesIO(raw), data_only=True, read_only=True)
        except Exception as exc:
            raise ImportError_(
                "這個 Excel 檔讀不開。請確認是 .xlsx／.xlsm，"
                "而不是損毀的檔或舊版 .xls。") from exc
        try:
            ws = wb[wb.sheetnames[0]]
            return [[("" if c is None else str(c).strip()) for c in row]
                    for row in ws.iter_rows(values_only=True)]
        finally:
            wb.close()
    # CSV：跟命令列 ingest_qa 一樣吃 utf-8-sig（Excel 另存 CSV 常帶 BOM）。
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ImportError_(
            "這個檔案不是 UTF-8 編碼，讀出來會是亂碼。"
            "如果是用記事本存的，另存新檔時把編碼選成「UTF-8」再上傳。") from None
    return [[c.strip() for c in row] for row in csv.reader(io.StringIO(text))]


def _header_names(headers: list[str]) -> set[str]:
    return {(h or "").strip() for h in headers if (h or "").strip()}


def _spreadsheet_to_chunks(filename: str, raw: bytes) -> list[tuple[str, str]]:
    """一列一段。內容格式對齊 scripts/ingest_qa.py，檢索才找得到問句。

    回傳 [(顯示用標題, 會寫進 kb_chunks 的全文), ...]。
    顯示用標題＝問題本身，預覽頁才看得出「第一段長這樣」。
    """
    rows = _read_sheet_matrix(filename, raw)
    if not rows or not any((c or "").strip() for c in rows[0]):
        raise ImportError_("第一列要是欄位名稱。")

    headers = rows[0]
    names = _header_names(headers)
    # ① 匯出的回填檔：認得出來就明白拒絕，不准當新知識灌進去。
    if "chunk_id" in names and "document_id" in names:
        raise ImportError_(
            "這看起來是匯出的回填檔。回填會覆蓋既有答案，"
            "要走『回答修訂』的審核流程，這一頁只能新增。")

    qi = _pick(headers, _Q_HINTS)
    if qi is None:
        raise ImportError_(
            "找不到問題欄。欄名可以是："
            + "／".join(_Q_HINTS))
    ai = _pick(headers, _A_HINTS)
    if ai is None:
        raise ImportError_(
            "找不到回答欄。欄名可以是："
            + "／".join(_A_HINTS))
    ci = _pick(headers, _CAT_HINTS)

    out: list[tuple[str, str]] = []
    for row in rows[1:]:
        if len(row) <= max(qi, ai):
            continue
        question, answer = row[qi], row[ai]
        if not question or not answer:
            continue
        cat = row[ci] if ci is not None and len(row) > ci else ""
        # 與 ingest_qa 同一形狀：問題本身要進段落，否則客戶原句對不到答案。
        full = (f"{cat}\n問：{question}\n答：{answer}"
                if cat else f"問：{question}\n答：{answer}")
        out.append((question, full))
    if not out:
        raise ImportError_("試算表裡沒有可匯入的問答（需要問題與回答都有字的列）。")
    return out


def check_upload(filename: str, raw: bytes) -> str:
    """檢查並解碼。過不了就拋，訊息是給人看的。

    三個問題分開講而不是一句「檔案格式不對」：使用者要知道的是
    「我該怎麼改」，而那三種情況的改法完全不同。

    試算表回傳的是編碼過的段落清單（給 preview／確認表單用），不是檔案原文。
    """
    suffix = pathlib.Path(filename or "").suffix.lower()
    if suffix not in ALLOWED_SUFFIXES:
        raise ImportError_(
            f"只收 {'、'.join(ALLOWED_SUFFIXES)}，收到的是「{suffix or '沒有副檔名'}」。"
            "Word 或 PDF 請先另存成純文字或 Excel／CSV 再上傳——"
            "那些格式的排版資訊我們用不到，而轉檔過程常常把表格弄亂。")
    if not raw:
        raise ImportError_("這個檔案是空的。")
    if len(raw) > MAX_BYTES:
        raise ImportError_(
            f"檔案 {len(raw) // 1024} KB，超過 {MAX_BYTES // 1024} KB 的上限。"
            "請拆成幾個主題各一個檔案——那樣在後台也比較好管理。")
    if suffix in SPREADSHEET_SUFFIXES:
        return _encode_sheet_chunks(_spreadsheet_to_chunks(filename, raw))
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        # 這是最常見的一種失敗，而預設的錯誤訊息完全看不懂。
        raise ImportError_(
            "這個檔案不是 UTF-8 編碼，讀出來會是亂碼。"
            "如果是用記事本存的，另存新檔時把編碼選成「UTF-8」再上傳。") from None


def preview(text: str) -> list[tuple[str, str]]:
    """切好但不寫入。後台先顯示這個，讓人確認切得對不對再按匯入。

    Markdown 與實際匯入走同一支 `split_markdown`；試算表則是一列一段、不切塊——
    預覽與實際不一致的預覽比沒有預覽更危險（同 broadcast 的 dry-run）。
    """
    if is_spreadsheet_payload(text):
        chunks = _decode_sheet_chunks(text)
    else:
        chunks = split_markdown(text)
    if not chunks:
        raise ImportError_(
            "這個檔案切不出任何內容。檢查一下有沒有用 ## 開頭的標題，"
            "以及標題底下有沒有文字。")
    if len(chunks) > MAX_CHUNKS:
        raise ImportError_(
            f"這個檔案會切成 {len(chunks)} 段，超過一次 {MAX_CHUNKS} 段的上限。"
            "每一段都要算一次語意向量，太多會讓這個頁面卡住好幾分鐘。請拆成幾個檔案。")
    return chunks


async def import_document(pool, *, tenant_id: int, title: str, text: str,
                          category: str | None = None,
                          source_url: str | None = None) -> dict:
    """真的寫進知識庫。回傳 {document_id, chunks}。

    整個匯入包在一個交易裡：算 embedding 的過程中任何一段失敗，
    整份都不要進去。半份知識比沒有知識糟——顧客會得到一個聽起來完整
    但其實漏了後半段的答案，而沒有人看得出來它漏了。
    """
    sheet = is_spreadsheet_payload(text)
    chunks = preview(text)
    async with pool.acquire() as conn:
        async with conn.transaction():
            document_id = await conn.fetchval(
                "INSERT INTO kb_documents (tenant_id, title, source_url, category)"
                " VALUES ($1, $2, $3, $4) RETURNING id",
                tenant_id, title, source_url, category)
            for index, (section, content) in enumerate(chunks):
                # 試算表：content 已是會寫入的全文（含「問：…／答：…」）；
                # section 只給預覽當標題，不能再拼一次，否則問題會重複。
                if sheet:
                    full = content
                else:
                    full = f"{section}\n{content}" if section != "總覽" else content
                vector = await embed(full)
                await conn.execute(
                    "INSERT INTO kb_chunks"
                    " (tenant_id, document_id, chunk_index, content, embedding, token_count)"
                    " VALUES ($1, $2, $3, $4, $5::vector, $6)",
                    tenant_id, document_id, index, full,
                    _to_pgvector(vector), len(full))
    logger.info("後台匯入知識 tenant=%s document=%s 段數=%s",
                tenant_id, document_id, len(chunks))
    return {"document_id": document_id, "chunks": len(chunks)}
