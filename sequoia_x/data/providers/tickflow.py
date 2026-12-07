"""TickFlow free daily market data."""

import math
import time
from collections.abc import Iterator
from dataclasses import replace
from datetime import date, datetime, timedelta
from datetime import time as wall_time
from zoneinfo import ZoneInfo

import requests

from sequoia_x.core.logger import get_logger

from .base import (
    BarRequest,
    DailyBar,
    Instrument,
    ProviderAccessDenied,
    ProviderError,
    ProviderRetriesExhausted,
    parse_listing_date,
    remaining_provider_time,
    wait_for_provider,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")
DAY = timedelta(days=1)
IPO_DATA_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
# TickFlow's native backward series for this security carries a negative pre-listing factor.
_BACKWARD_ANCHORS = {("920427", "BJ"): date(2021, 2, 5)}

logger = get_logger(__name__)


def _midnight(day: date) -> int:
    return int(datetime.combine(day, wall_time.min, tzinfo=SHANGHAI).timestamp() * 1000)


def _ipo_listing_dates(tickers: list[str]) -> dict[str, date]:
    candidates: dict[str, set[date]] = {ticker: set() for ticker in tickers}
    for offset in range(0, len(tickers), 100):
        batch = tickers[offset : offset + 100]
        quoted_tickers = ",".join(f'"{ticker}"' for ticker in batch)
        try:
            response = requests.get(
                IPO_DATA_URL,
                params={
                    "reportName": "RPTA_APP_IPOAPPLY",
                    "columns": "SECUCODE,LISTING_DATE",
                    "filter": f"(SECUCODE in ({quoted_tickers}))",
                    "pageSize": 100,
                    "pageNumber": 1,
                },
                timeout=remaining_provider_time(5.0),
            )
            response.raise_for_status()
            payload = response.json()
        except (requests.RequestException, ValueError) as exc:
            logger.warning("新股上市日期查询失败（%s）", type(exc).__name__)
            continue
        if not isinstance(payload, dict) or payload.get("success") is not True:
            continue
        result = payload.get("result")
        if not isinstance(result, dict) or result.get("pages") != 1:
            continue
        rows = result.get("data")
        if not isinstance(rows, list) or result.get("count") != len(rows):
            continue
        requested = set(batch)
        for row in rows:
            if not isinstance(row, dict):
                continue
            ticker = row.get("SECUCODE")
            if isinstance(ticker, str) and ticker in requested:
                listed_on = parse_listing_date(row.get("LISTING_DATE"))
                if listed_on is not None:
                    candidates[ticker].add(listed_on)
    return {ticker: next(iter(dates)) for ticker, dates in candidates.items() if len(dates) == 1}


class TickFlowProvider:
    def __init__(self, client=None):
        if client is None:
            try:
                from tickflow import TickFlow
            except ImportError:
                raise ProviderError("缺少 TickFlow 依赖，请运行 uv sync --locked") from None
            client = TickFlow.free(timeout=remaining_provider_time(15.0), max_retries=0)
        self.client = client
        self._next_request = 0.0
        self._float_shares: dict[str, float] = {}

    def _responses(self, label, fetch):
        # Transport errors and incomplete successful responses share one retry budget.
        for attempt in range(3):
            # The free API allows 60 requests per minute per IP.
            delay = self._next_request - time.monotonic()
            if delay > 0:
                wait_for_provider(delay)
            self.client.timeout = remaining_provider_time(15.0)
            self._next_request = time.monotonic() + 1.05
            try:
                response = fetch()
            except Exception as exc:
                status = getattr(exc, "status_code", None)
                if status in (401, 403):
                    raise ProviderAccessDenied(
                        f"TickFlow {label} 访问被拒绝（HTTP {status}）"
                    ) from None
                if attempt == 2 or (status is not None and 400 <= status < 500 and status != 429):
                    raise ProviderRetriesExhausted(
                        f"TickFlow {label} 请求失败（{type(exc).__name__}）"
                    ) from None
                if status == 429:
                    self._next_request = time.monotonic() + 60
            else:
                yield response

    def _metadata(self, tickers: list[str], *, require_all: bool = True) -> list[Instrument]:
        instruments = []
        for offset in range(0, len(tickers), 1000):
            pending = tickers[offset : offset + 1000]
            # A partial successful response can be completed without fetching valid entries again.
            for rows in self._responses("证券资料", lambda: self.client.instruments.batch(pending)):
                received = set()
                requested = set(pending)
                for row in rows:
                    code, exchange = row.get("code"), row.get("exchange")
                    ticker = f"{code}.{exchange}"
                    if (
                        ticker != row.get("symbol")
                        or ticker not in requested
                        or ticker in received
                        or exchange not in ("SH", "SZ", "BJ")
                        or len(code) != 6
                        or not code.isascii()
                        or not code.isdigit()
                    ):
                        raise ProviderRetriesExhausted("TickFlow 证券资料返回了无效标的")
                    received.add(ticker)
                    ext = row.get("ext") or {}
                    instruments.append(
                        Instrument(
                            code,
                            exchange,
                            row.get("name") or "",
                            parse_listing_date(ext.get("listing_date")),
                        )
                    )
                    shares = ext.get("float_shares")
                    if shares is not None and math.isfinite(shares) and shares > 0:
                        self._float_shares[ticker] = shares
                pending = [ticker for ticker in pending if ticker not in received]
                if not pending:
                    break
            if pending and require_all:
                raise ProviderRetriesExhausted(f"TickFlow 证券资料缺少 {len(pending)} 只标的")
        return instruments

    def list_instruments(self) -> list[Instrument]:
        universe = next(
            self._responses("A 股名单", lambda: self.client.universes.get("CN_Equity_A"))
        )
        tickers = universe.get("symbols")
        if (
            not tickers
            or len(set(tickers)) != universe.get("symbol_count")
            or len(set(tickers)) != len(tickers)
        ):
            raise ProviderError("TickFlow A 股名单不完整")
        self._float_shares.clear()
        instruments = self._metadata(tickers)
        unknown = {
            f"{item.symbol}.{item.exchange}": index
            for index, item in enumerate(instruments)
            if item.listed_on is None
        }
        if unknown:
            # TickFlow can publish an instrument before listing with a placeholder date.
            for ticker, listed_on in _ipo_listing_dates(list(unknown)).items():
                index = unknown.pop(ticker)
                instruments[index] = replace(instruments[index], listed_on=listed_on)
            if unknown:
                logger.warning("TickFlow 本次未查到上市日期：%s", ", ".join(unknown))
        return instruments

    def _window(
        self, stocks: dict[str, BarRequest], start: date, end: date, adjust: str, *, has_next: bool
    ):
        pending = list(stocks)

        def query_pending():
            return self.client.klines.batch(
                pending,
                period="1d",
                count=(end - start).days + 1,
                start_time=_midnight(start),
                end_time=_midnight(end + DAY) - 1,
                adjust=adjust,
            )

        for data in self._responses("日 K", query_pending):
            if not set(data).issubset(pending):
                raise ProviderRetriesExhausted("TickFlow 行情返回了未请求的标的")
            bars = []
            for ticker, table in data.items():
                request = stocks[ticker]
                try:
                    columns = [
                        table[key]
                        for key in ("timestamp", "open", "high", "low", "close", "volume", "amount")
                    ]
                    for stamp, opening, high, low, close, hands, amount in zip(
                        *columns, strict=True
                    ):
                        day = datetime.fromtimestamp(stamp / 1000, SHANGHAI).date()
                        if not start <= day <= end:
                            raise ProviderRetriesExhausted(
                                f"TickFlow {ticker} 行情超出请求日期范围"
                            )
                        if day >= request.start_date:
                            bars.append(
                                DailyBar(
                                    request.instrument.symbol,
                                    day,
                                    float(opening),
                                    float(high),
                                    float(low),
                                    float(close),
                                    float(hands) * 100,
                                    float(amount),
                                )
                            )
                except (KeyError, TypeError, ValueError, OverflowError) as exc:
                    raise ProviderRetriesExhausted(f"TickFlow {ticker} 行情字段异常") from exc
            yield bars
            observed = {bar.symbol for bar in bars}
            pending = [
                ticker for ticker in pending if stocks[ticker].instrument.symbol not in observed
            ]
            # The service omits suspended stocks and returns {} for a non-trading day.
            if not pending or (not bars and not has_next):
                return
        if has_next:
            # Advancing the SQLite checkpoint would permanently skip these missing ranges.
            raise ProviderRetriesExhausted(
                f"TickFlow {start} 至 {end} 历史行情缺失：{', '.join(pending)}"
            )

    def _bars(
        self, requests: list[BarRequest], end_date: date, adjust: str
    ) -> Iterator[list[DailyBar]]:
        ordered = sorted(requests, key=lambda req: req.start_date)
        for offset in range(0, len(ordered), 100):
            batch = ordered[offset : offset + 100]
            start = batch[0].start_date
            while start <= end_date:
                # Bound the response size even for a multi-year first backfill.
                end = min(end_date, start + timedelta(days=364))
                stocks = {
                    f"{r.instrument.symbol}.{r.instrument.exchange}": r
                    for r in batch
                    if r.start_date <= end
                }
                yield from self._window(stocks, start, end, adjust, has_next=end < end_date)
                start = end + DAY

    def iter_daily_bars(
        self, requests: list[BarRequest], end_date: date
    ) -> Iterator[list[DailyBar]]:
        regular = []
        for request in requests:
            stock = request.instrument
            anchor_day = _BACKWARD_ANCHORS.get((stock.symbol, stock.exchange))
            if anchor_day is None:
                regular.append(request)
                continue
            anchor = [BarRequest(stock, anchor_day)]
            raw, forward = (
                [row.close for batch in self._bars(anchor, anchor_day, mode) for row in batch]
                for mode in ("none", "forward")
            )
            if any(len(prices) != 1 or not math.isfinite(prices[0]) or prices[0] <= 0
                   for prices in (raw, forward)):
                raise ProviderRetriesExhausted(f"TickFlow {stock.symbol} 复权基准价格无效")
            factor = raw[0] / forward[0]
            # A fresh ratio keeps the listing-day basis when forward prices are rebased.
            for batch in self._bars([request], end_date, "forward"):
                yield [
                    replace(row, open=row.open * factor, high=row.high * factor,
                            low=row.low * factor, close=row.close * factor)
                    for row in batch
                ]
        yield from self._bars(regular, end_date, "backward")

    def get_circulating_market_caps(
        self, instruments: list[Instrument], trade_date: date
    ) -> dict[str, float]:
        tickers = {i.symbol: f"{i.symbol}.{i.exchange}" for i in instruments}
        missing = [ticker for ticker in tickers.values() if ticker not in self._float_shares]
        if missing:
            self._metadata(missing, require_all=False)
        requests = [BarRequest(stock, trade_date) for stock in instruments]
        caps = {}
        for batch in self._bars(requests, trade_date, "none"):
            for row in batch:
                shares = self._float_shares.get(tickers[row.symbol])
                if shares is not None and math.isfinite(row.close) and row.close > 0:
                    caps[row.symbol] = row.close * shares
        return caps

    def trading_days(self, start: date, end: date) -> set[date] | None:
        return None
