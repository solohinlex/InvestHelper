"""MOEX ISS market data client."""

from __future__ import annotations

import ssl
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from typing import Any

import httpx

from invest_helper.models import Position, Quote

MOEX_ISS_BASE = "https://iss.moex.com/iss"
PREFERRED_BOARDS = ("TQBR", "TQTF", "TQOB", "TQCB", "TQPI", "SPEQ")
BOND_BOARDS = {"TQOB", "TQCB", "TQIR"}
CANDLE_LOOKBACK_DAYS = 370
RETRY_STATUSES = {429, 500, 502, 503, 504}
RETRY_ATTEMPTS = 3


class MoexError(RuntimeError):
    """Raised when MOEX ISS cannot provide a usable quote."""


class MoexClient:
    def __init__(self, timeout: float = 30.0, ca_bundle: str | None = None) -> None:
        self._timeout = timeout
        self._client = httpx.Client(
            base_url=MOEX_ISS_BASE,
            timeout=timeout,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (compatible; InvestHelper/0.1; "
                    "+https://github.com/solohinlex/InvestHelper)"
                ),
                "Accept": "application/json",
            },
            follow_redirects=True,
            verify=_ssl_context(ca_bundle),
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> MoexClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def fetch_quotes(self, positions: list[Position]) -> tuple[dict[str, Quote], list[str]]:
        if not positions:
            return {}, []

        workers = min(8, len(positions))
        fetched: dict[str, Quote] = {}
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = {
                executor.submit(self._fetch_quote_with_stats, position): position
                for position in positions
            }
            for future in as_completed(futures):
                position = futures[future]
                try:
                    fetched[position.ticker] = future.result()
                except MoexError:
                    continue

        quotes = {
            position.ticker: fetched[position.ticker]
            for position in positions
            if position.ticker in fetched
        }
        missing = [
            position.ticker for position in positions if position.ticker not in fetched
        ]
        return quotes, missing

    def _fetch_quote_with_stats(self, position: Position) -> Quote:
        quote = self.fetch_quote(position.ticker, position.board)
        self._apply_candle_stats(quote)
        return quote

    def fetch_quote(self, ticker: str, board: str | None = None) -> Quote:
        ticker = ticker.upper()
        if board:
            quote = self._quote_on_board(ticker, board.upper())
            if quote is not None:
                return quote
            # Explicit board may be outdated (e.g. ETF moved TQTF → TQBR)
            for candidate in self._discover_boards(ticker):
                if candidate == board.upper():
                    continue
                quote = self._quote_on_board(ticker, candidate)
                if quote is not None:
                    return quote
            raise MoexError(f"No quote for {ticker} on board {board}")

        boards = self._discover_boards(ticker)
        for candidate in boards:
            quote = self._quote_on_board(ticker, candidate)
            if quote is not None:
                return quote

        raise MoexError(f"No quote found for {ticker} on MOEX ISS")

    def _discover_boards(self, ticker: str) -> list[str]:
        payload = self._get_json(
            f"/securities/{ticker}.json",
            params={"iss.meta": "off", "iss.only": "boards"},
        )
        rows = self._table_rows(payload, "boards")
        found: list[str] = []
        for row in rows:
            is_traded = row.get("is_traded", row.get("is_trading"))
            board = row.get("boardid") or row.get("board")
            market = str(row.get("market") or "").lower()
            if not board:
                continue
            # Prefer primary cash equity/ETF boards; skip repo/mamc noise
            if market and market not in {"shares", "bonds", "index"}:
                continue
            board_id = str(board).upper()
            if is_traded in (1, True, "1") and board_id not in found:
                found.append(board_id)

        ordered: list[str] = []
        for preferred in PREFERRED_BOARDS:
            if preferred in found and preferred not in ordered:
                ordered.append(preferred)
        for board_id in found:
            if board_id not in ordered:
                ordered.append(board_id)

        if not ordered:
            ordered = list(PREFERRED_BOARDS)
        return ordered

    def _quote_on_board(self, ticker: str, board: str) -> Quote | None:
        market_name = ""
        market_row: dict[str, Any] | None = None
        security_row: dict[str, Any] | None = None
        markets = ("bonds", "shares") if board in BOND_BOARDS else ("shares", "bonds")
        for candidate in markets:
            payload = self._get_json(
                f"/engines/stock/markets/{candidate}/boards/{board}"
                f"/securities/{ticker}.json",
                params={"iss.meta": "off", "iss.only": "securities,marketdata"},
            )
            market_row = self._first_row(payload, "marketdata")
            security_row = self._first_row(payload, "securities")
            if market_row is not None or security_row is not None:
                market_name = candidate
                break

        if market_row is None and security_row is None:
            return None

        is_bond = market_name == "bonds" or board in BOND_BOARDS
        face_value: float | None = None
        price_factor = 1.0
        price_pct: float | None = None
        yield_pct: float | None = None
        duration_days: int | None = None
        mat_date: str | None = None
        coupon_percent: float | None = None
        accrued_int: float | None = None
        if is_bond:
            face_value = self._pick_float(security_row, ("FACEVALUE",), positive=True)
            if face_value is None:
                return None
            face_unit = self._pick_str(security_row, ("FACEUNIT",))
            if face_unit and face_unit.upper() not in {"SUR", "RUB", "RUR"}:
                return None
            price_factor = face_value / 100.0

            yield_pct = self._pick_float(
                market_row,
                ("YIELD", "YIELDATPREVWAPRICE", "YIELDATWAPRICE", "CLOSEYIELD"),
                positive=True,
            )
            duration_days = self._pick_int(market_row, ("DURATION",))
            mat_date = self._pick_str(security_row, ("MATDATE",))
            coupon_percent = self._pick_float(security_row, ("COUPONPERCENT",))
            accrued_int = self._pick_float(security_row, ("ACCRUEDINT",))

        last_raw = self._pick_float(
            market_row, ("LAST", "LCURRENTPRICE", "MARKETPRICE"), positive=True
        )
        # Previous session close — not today's LCLOSEPRICE (legal close of this day).
        prev_raw = self._pick_float(
            security_row, ("PREVPRICE", "PREVWAPRICE"), positive=True
        )
        if prev_raw is None:
            prev_raw = self._pick_float(market_row, ("PREVPRICE",), positive=True)

        if last_raw is None:
            last_raw = prev_raw
        if last_raw is None:
            last_raw = self._pick_float(
                security_row, ("PREVPRICE", "PREVWAPRICE", "ISSUEPRICE"), positive=True
            )

        if last_raw is None or last_raw <= 0:
            return None

        last_price = last_raw * price_factor
        prev_price = prev_raw * price_factor if prev_raw is not None else None
        if is_bond:
            price_pct = last_raw

        day_change = self._pick_float(market_row, ("LASTTOPREVPRICE",))
        if day_change is None and prev_price:
            day_change = (last_price / prev_price - 1.0) * 100.0

        return Quote(
            ticker=ticker,
            board=board,
            last_price=float(last_price),
            prev_price=float(prev_price) if prev_price is not None else None,
            short_name=self._pick_str(security_row, ("SHORTNAME",)),
            sec_name=self._pick_str(security_row, ("SECNAME",)),
            isin=self._pick_str(security_row, ("ISIN",)),
            open_price=self._scaled(
                self._pick_float(market_row, ("OPEN",), positive=True), price_factor
            ),
            high_price=self._scaled(
                self._pick_float(market_row, ("HIGH",), positive=True), price_factor
            ),
            low_price=self._scaled(
                self._pick_float(market_row, ("LOW",), positive=True), price_factor
            ),
            day_change_pct=day_change,
            volume_today=self._pick_float(market_row, ("VOLTODAY",)),
            value_today=self._pick_float(market_row, ("VALTODAY", "VALTODAY_RUR")),
            num_trades=self._pick_int(market_row, ("NUMTRADES",)),
            bid=self._scaled(
                self._pick_float(market_row, ("BID",), positive=True), price_factor
            ),
            offer=self._scaled(
                self._pick_float(market_row, ("OFFER",), positive=True), price_factor
            ),
            spread=self._scaled(
                self._pick_float(market_row, ("SPREAD",)), price_factor
            ),
            market_cap=self._pick_float(
                market_row, ("ISSUECAPITALIZATION",), positive=True
            ),
            lot_size=self._pick_float(security_row, ("LOTSIZE",), positive=True),
            list_level=self._pick_int(security_row, ("LISTLEVEL",)),
            trading_status=self._pick_str(market_row, ("TRADINGSTATUS",)),
            update_time=self._pick_str(market_row, ("UPDATETIME", "TIME", "SYSTIME")),
            face_value=face_value,
            price_pct=price_pct,
            yield_pct=yield_pct,
            duration_days=duration_days,
            mat_date=mat_date,
            coupon_percent=coupon_percent,
            accrued_int=accrued_int,
        )

    def _apply_candle_stats(self, quote: Quote) -> None:
        try:
            rows = self._fetch_candles(quote.ticker, quote.board)
        except Exception:  # noqa: BLE001 — candles are optional enrichment
            return
        price_factor = (quote.face_value / 100.0) if quote.face_value else 1.0
        stats = _stats_from_candles(rows, price_factor=price_factor)
        if stats is None:
            return
        quote.return_1w_pct = stats["return_1w_pct"]
        quote.return_1m_pct = stats["return_1m_pct"]
        quote.return_3m_pct = stats["return_3m_pct"]
        quote.return_1y_pct = stats["return_1y_pct"]
        quote.high_52w = stats["high_52w"]
        quote.low_52w = stats["low_52w"]

    def _fetch_candles(self, ticker: str, board: str) -> list[dict[str, Any]]:
        from_date = (date.today() - timedelta(days=CANDLE_LOOKBACK_DAYS)).isoformat()
        markets = ("bonds", "shares") if board in BOND_BOARDS else ("shares", "bonds")
        for market in markets:
            try:
                payload = self._get_json(
                    f"/engines/stock/markets/{market}/boards/{board}"
                    f"/securities/{ticker}/candles.json",
                    params={
                        "iss.meta": "off",
                        "iss.only": "candles",
                        "interval": "24",
                        "from": from_date,
                    },
                )
            except (httpx.HTTPError, MoexError):
                continue
            rows = self._table_rows(payload, "candles")
            if rows:
                return rows
        return []

    def _get_json(self, path: str, params: dict[str, str] | None = None) -> dict[str, Any]:
        last_error: Exception | None = None
        for attempt in range(RETRY_ATTEMPTS):
            try:
                response = self._client.get(path, params=params)
            except httpx.TransportError as exc:
                last_error = exc
                if attempt < RETRY_ATTEMPTS - 1:
                    time.sleep(0.4 * (attempt + 1))
                    continue
                raise MoexError(f"MOEX ISS недоступен: {exc}") from exc

            if response.status_code in RETRY_STATUSES and attempt < RETRY_ATTEMPTS - 1:
                time.sleep(0.4 * (attempt + 1))
                continue

            try:
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                raise MoexError(
                    f"MOEX ISS вернул HTTP {response.status_code} для {path}"
                ) from exc

            try:
                data = response.json()
            except ValueError as exc:
                raise MoexError(f"MOEX ISS вернул не JSON для {path}") from exc
            if not isinstance(data, dict):
                raise MoexError(f"Unexpected MOEX response for {path}")
            return data

        raise MoexError(f"MOEX ISS недоступен: {last_error}")

    @staticmethod
    def _table_rows(payload: dict[str, Any], table: str) -> list[dict[str, Any]]:
        block = payload.get(table)
        if not isinstance(block, dict):
            return []
        columns = block.get("columns")
        data = block.get("data")
        if not isinstance(columns, list) or not isinstance(data, list):
            return []
        rows: list[dict[str, Any]] = []
        for item in data:
            if not isinstance(item, list):
                continue
            rows.append(dict(zip(columns, item, strict=False)))
        return rows

    def _first_row(self, payload: dict[str, Any], table: str) -> dict[str, Any] | None:
        rows = self._table_rows(payload, table)
        return rows[0] if rows else None

    @staticmethod
    def _cell(row: dict[str, Any] | None, key: str) -> Any:
        if row is None:
            return None
        if key in row:
            return row[key]
        lower = key.lower()
        if lower in row:
            return row[lower]
        return None

    @classmethod
    def _pick_float(
        cls,
        row: dict[str, Any] | None,
        keys: tuple[str, ...],
        *,
        positive: bool = False,
    ) -> float | None:
        if row is None:
            return None
        for key in keys:
            value = cls._cell(row, key)
            if value is None or value == "":
                continue
            try:
                number = float(value)
            except (TypeError, ValueError):
                continue
            if positive and number <= 0:
                continue
            return number
        return None

    @classmethod
    def _pick_int(cls, row: dict[str, Any] | None, keys: tuple[str, ...]) -> int | None:
        number = cls._pick_float(row, keys)
        if number is None:
            return None
        return int(number)

    @classmethod
    def _pick_str(cls, row: dict[str, Any] | None, keys: tuple[str, ...]) -> str | None:
        if row is None:
            return None
        for key in keys:
            value = cls._cell(row, key)
            if value is None or value == "":
                continue
            text = str(value).strip()
            if text:
                return text
        return None

    @staticmethod
    def _scaled(value: float | None, factor: float) -> float | None:
        return value * factor if value is not None else None


def _parse_candle_begin(value: Any) -> date | None:
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            return None


def _stats_from_candles(
    rows: list[dict[str, Any]],
    *,
    price_factor: float = 1.0,
) -> dict[str, float | None] | None:
    points: list[tuple[date, float, float, float]] = []
    for row in rows:
        begin = _parse_candle_begin(row.get("begin") or row.get("BEGIN"))
        close = MoexClient._pick_float(row, ("close", "CLOSE"), positive=True)
        high = MoexClient._pick_float(row, ("high", "HIGH"), positive=True)
        low = MoexClient._pick_float(row, ("low", "LOW"), positive=True)
        if begin is None or close is None:
            continue
        points.append(
            (
                begin,
                close * price_factor,
                (high or close) * price_factor,
                (low or close) * price_factor,
            )
        )

    if len(points) < 2:
        return None

    points.sort(key=lambda item: item[0])
    last_date, last_close, _, _ = points[-1]
    window = [item for item in points if item[0] >= last_date - timedelta(days=365)]
    if not window:
        window = points

    highs = [item[2] for item in window]
    lows = [item[3] for item in window]

    return {
        "return_1w_pct": _return_vs(points, last_date, last_close, days=7),
        "return_1m_pct": _return_vs(points, last_date, last_close, days=30),
        "return_3m_pct": _return_vs(points, last_date, last_close, days=91),
        "return_1y_pct": _return_vs(points, last_date, last_close, days=365),
        "high_52w": max(highs) if highs else None,
        "low_52w": min(lows) if lows else None,
    }


def _return_vs(
    points: list[tuple[date, float, float, float]],
    last_date: date,
    last_close: float,
    *,
    days: int,
) -> float | None:
    target = last_date - timedelta(days=days)
    prior = [item for item in points if item[0] <= target]
    if not prior:
        return None
    base = prior[-1][1]
    if base <= 0:
        return None
    return (last_close / base - 1.0) * 100.0


def _ssl_context(ca_bundle: str | None) -> ssl.SSLContext:
    if ca_bundle:
        try:
            return ssl.create_default_context(cafile=ca_bundle)
        except OSError as exc:
            raise MoexError(f"MOEX_CA_BUNDLE: {exc}") from exc
    return ssl.create_default_context()
