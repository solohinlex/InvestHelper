"""Fetch key rate and CPI facts from Bank of Russia pages."""

from __future__ import annotations

import calendar
import html
import re
import ssl
import time
from dataclasses import dataclass
from datetime import date, datetime

import httpx

KEY_RATE_URL = "https://www.cbr.ru/press/keypr/"
INFLATION_URL = "https://www.cbr.ru/hd_base/infl/"
USER_AGENT = "InvestHelper/0.1 (+https://github.com/solohinlex/InvestHelper)"
RETRY_STATUSES = {429, 500, 502, 503, 504}
RETRY_ATTEMPTS = 3

_TITLE_RE = re.compile(r"<title>(.*?)</title>", re.S | re.I)
_DATE_DIV_RE = re.compile(r'news-info-line_date">(.*?)</div>', re.S | re.I)
_DATE_RE = re.compile(r"(\d{1,2})\s+([а-яе]+)\s+(\d{4})", re.I)
_SIGNAL_RE = re.compile(
    r"(Банк России будет принимать дальнейшие решения по ключевой ставке.*?\.)",
    re.S,
)
_PERCENT_RE = re.compile(r"(?:на уровне|до)\s+([\d,]+)\s*%")
_INFLATION_TABLE_RE = re.compile(
    r'<table class="data">(.*?)</table>', re.S | re.I
)
_INFLATION_ROW_RE = re.compile(
    r"<tr>\s*<td>(\d{2}\.\d{4})</td>\s*<td>([\d,]+)</td>\s*"
    r"<td>([\d,]+)</td>\s*<td>([\d,]+)</td>\s*</tr>",
    re.S,
)

_MONTHS = {
    "января": 1,
    "февраля": 2,
    "марта": 3,
    "апреля": 4,
    "мая": 5,
    "июня": 6,
    "июля": 7,
    "августа": 8,
    "сентября": 9,
    "октября": 10,
    "ноября": 11,
    "декабря": 12,
}


class MacroError(RuntimeError):
    """Raised when CBR data cannot be fetched or parsed."""


@dataclass(frozen=True)
class MacroRate:
    decided_on: str
    percent: float
    direction: str
    signal: str | None


@dataclass(frozen=True)
class MacroInflation:
    measured_on: str
    percent: float
    source: str


@dataclass(frozen=True)
class MacroSnapshot:
    key_rate: MacroRate | None
    inflation: MacroInflation | None
    fetched_at: datetime


def fetch_macro(timeout: float = 30.0) -> MacroSnapshot:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml",
    }
    with httpx.Client(
        timeout=timeout,
        headers=headers,
        follow_redirects=True,
        verify=ssl.create_default_context(),
    ) as client:
        key_rate_html = _get_text(client, KEY_RATE_URL)
        inflation_html = _get_text(client, INFLATION_URL)

    return MacroSnapshot(
        key_rate=parse_key_rate(key_rate_html),
        inflation=parse_inflation(inflation_html),
        fetched_at=datetime.now(),
    )


def parse_key_rate(page: str) -> MacroRate:
    title = _first_text(_TITLE_RE, page)
    date_text = _first_text(_DATE_DIV_RE, page)
    plain = _plain_text(page)

    if not date_text:
        match = _DATE_RE.search(plain)
        date_text = match.group(0) if match else ""
    if not title or not date_text:
        raise MacroError("Не удалось разобрать дату или заголовок решения ЦБ")

    decided_on = _parse_russian_date(date_text)
    percent = _parse_percent(title) or _parse_percent(plain)
    if decided_on is None or percent is None:
        raise MacroError("Не удалось разобрать дату или процент ключевой ставки")

    normalized = title.casefold().replace("ё", "е")
    if "сохранить" in normalized:
        direction = "сохранена"
    elif "снизить" in normalized:
        direction = "снижена"
    elif "повысить" in normalized:
        direction = "повышена"
    else:
        direction = "не задано"

    signal_match = _SIGNAL_RE.search(plain)
    signal = signal_match.group(1).strip() if signal_match else None
    return MacroRate(
        decided_on=decided_on.isoformat(),
        percent=percent,
        direction=direction,
        signal=signal,
    )


def parse_inflation(page: str) -> MacroInflation:
    table = _INFLATION_TABLE_RE.search(page)
    if table is None:
        raise MacroError("На странице ЦБ не найдена таблица инфляции")
    rows = _INFLATION_ROW_RE.findall(table.group(1))
    if not rows:
        raise MacroError("В таблице ЦБ нет строк с инфляцией")

    month_text, _, inflation_text, _ = rows[0]
    month, year = (int(part) for part in month_text.split("."))
    try:
        last_day = calendar.monthrange(year, month)[1]
        measured_on = date(year, month, last_day)
        percent = float(inflation_text.replace(",", "."))
    except ValueError as exc:
        raise MacroError("Не удалось разобрать строку инфляции") from exc

    return MacroInflation(
        measured_on=measured_on.isoformat(),
        percent=percent,
        source=f"Банк России / Росстат, ИПЦ {month:02d}.{year} г/г",
    )


def _get_text(client: httpx.Client, url: str) -> str:
    last_error: Exception | None = None
    for attempt in range(RETRY_ATTEMPTS):
        try:
            response = client.get(url)
        except httpx.TransportError as exc:
            last_error = exc
            if attempt < RETRY_ATTEMPTS - 1:
                time.sleep(0.4 * (attempt + 1))
                continue
            raise MacroError(f"Не удалось получить {url}: {exc}") from exc

        if response.status_code in RETRY_STATUSES and attempt < RETRY_ATTEMPTS - 1:
            time.sleep(0.4 * (attempt + 1))
            continue
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise MacroError(f"{url}: HTTP {response.status_code}") from exc
        return response.text

    raise MacroError(f"Не удалось получить {url}: {last_error}")


def _first_text(pattern: re.Pattern[str], text: str) -> str:
    match = pattern.search(text)
    return _plain_text(match.group(1)) if match else ""


def _plain_text(fragment: str) -> str:
    fragment = re.sub(
        r"<script.*?</script>|<style.*?</style>",
        " ",
        fragment,
        flags=re.S | re.I,
    )
    fragment = re.sub(r"<[^>]+>", " ", fragment)
    return re.sub(r"\s+", " ", html.unescape(fragment)).strip()


def _parse_percent(text: str) -> float | None:
    match = _PERCENT_RE.search(text)
    if match is None:
        return None
    try:
        return float(match.group(1).replace(",", "."))
    except ValueError:
        return None


def _parse_russian_date(text: str) -> date | None:
    match = _DATE_RE.search(text.casefold().replace("ё", "е"))
    if match is None:
        return None
    day = int(match.group(1))
    month = _MONTHS.get(match.group(2))
    year = int(match.group(3))
    if month is None:
        return None
    try:
        return date(year, month, day)
    except ValueError:
        return None
