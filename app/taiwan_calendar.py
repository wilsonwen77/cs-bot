"""行政院人事行政總處辦公日曆同步與只讀快取。"""
from __future__ import annotations

import asyncio
import csv
import html
import io
import json
import logging
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse

import httpx

logger = logging.getLogger(__name__)
DATASET_URL = "https://data.gov.tw/dataset/14718"
OFFICIAL_HOST = "www.dgpa.gov.tw"
CACHE_PATH = Path(__file__).resolve().parent.parent / "data" / "taiwan-holidays.json"
TAIPEI = timezone(timedelta(hours=8), name="Asia/Taipei")


def _name(note: str) -> str | None:
    note = note.strip().replace("農曆", "")
    for key in ("除夕", "春節", "端午節", "中秋節", "元旦", "和平紀念日",
                "兒童節", "清明節", "勞動節", "國慶日", "光復節", "行憲紀念日"):
        if key in note:
            return "臺灣光復紀念日" if key == "光復節" else key
    return None


def parse_official_csv(payload: bytes, year: int) -> dict[str, str]:
    text = payload.decode("utf-8-sig")
    rows = csv.DictReader(io.StringIO(text))
    result: dict[str, str] = {}
    for row in rows:
        raw_date = (row.get("西元日期") or "").strip().replace("/", "").replace("-", "")
        flag = (row.get("是否放假") or "").strip()
        note = row.get("備註") or ""
        if len(raw_date) != 8 or not raw_date.isdigit() or int(raw_date[:4]) != year or flag != "2":
            continue
        name = _name(note)
        if name:
            result[date(int(raw_date[:4]), int(raw_date[4:6]), int(raw_date[6:])).isoformat()] = name
    if len(result) < 4:
        raise ValueError("DGPA_CALENDAR_INCOMPLETE")
    return result


def find_official_csv(page: str, year: int) -> str:
    roc_year = year - 1911
    links = re.findall(r'href=["\']([^"\']+)["\']', page, re.I)
    for raw in links:
        url = html.unescape(urljoin(DATASET_URL, raw))
        parsed = urlparse(url)
        if parsed.hostname != OFFICIAL_HOST or not parsed.path.endswith("/FileConversion"):
            continue
        if f"{roc_year}%E5%B9%B4" in url or f"name={roc_year}" in url:
            if "Google" not in url and ".csv" in url.lower():
                return url
    raise ValueError("DGPA_OFFICIAL_CSV_NOT_FOUND")


def load_cache(path: Path = CACHE_PATH) -> dict[int, dict[str, str]]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return {int(year): dict(days) for year, days in raw.get("years", {}).items()}
    except (OSError, ValueError, TypeError):
        return {}


def cached_holiday(day: date, path: Path = CACHE_PATH) -> str | None:
    return load_cache(path).get(day.year, {}).get(day.isoformat())


async def sync_year(year: int, path: Path = CACHE_PATH) -> int:
    timeout = httpx.Timeout(12.0)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        page = (await client.get(DATASET_URL)).raise_for_status().text
        csv_url = find_official_csv(page, year)
        response = await client.get(csv_url)
        response.raise_for_status()
    days = parse_official_csv(response.content, year)
    current = load_cache(path)
    current[year] = days
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"source": DATASET_URL, "updated_at": datetime.now(TAIPEI).isoformat(),
                               "years": current}, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return len(days)


async def annual_sync_loop() -> None:
    """12/1 起重試次年資料；缺少今年/次年快取時也會在背景補齊。"""
    while True:
        now = datetime.now(TAIPEI)
        cached = load_cache()
        targets = {now.year}
        if now.month == 12 or now.year + 1 not in cached:
            targets.add(now.year + 1)
        for year in sorted(targets):
            if year in cached and not (now.month == 12 and year == now.year + 1):
                continue
            try:
                count = await sync_year(year)
                logger.info("DGPA %d 行事曆已更新，%d 個節日", year, count)
            except Exception:
                logger.exception("DGPA %d 行事曆更新失敗，沿用既有快取", year)
        await asyncio.sleep(6 * 60 * 60)
