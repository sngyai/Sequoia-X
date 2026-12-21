"""SQLite persistence and synchronization for the configured market data source."""

import re
import sqlite3
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from math import isfinite
from pathlib import Path
from time import monotonic, sleep
from zoneinfo import ZoneInfo

import pandas as pd

from sequoia_x.core.config import DataProvider, Settings
from sequoia_x.core.logger import get_logger
from sequoia_x.data.providers import create_provider, public_trading_days
from sequoia_x.data.providers.base import (
    BarRequest,
    DailyBar,
    Instrument,
    MarketDataProvider,
    ProviderAccessDenied,
    ProviderError,
    ProviderRetriesExhausted,
    parse_listing_date,
    provider_deadline,
    remaining_provider_time,
)

logger = get_logger(__name__)
SHANGHAI = ZoneInfo("Asia/Shanghai")
A_SHARE_CLOSE = time(15)

_CREATE_DAILY = """
CREATE TABLE IF NOT EXISTS stock_daily (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT NOT NULL,
    date TEXT NOT NULL,
    open REAL,
    high REAL,
    low REAL,
    close REAL,
    volume REAL,
    turnover REAL,
    UNIQUE (symbol, date)
)
"""

_CREATE_INSTRUMENT = """
CREATE TABLE IF NOT EXISTS stock_instrument (
    symbol TEXT PRIMARY KEY,
    exchange TEXT NOT NULL,
    name TEXT NOT NULL,
    listed_on TEXT,
    delisted_on TEXT
)
"""

_UPSERT_BAR = """
INSERT INTO stock_daily (symbol, date, open, high, low, close, volume, turnover)
VALUES (?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (symbol, date) DO UPDATE SET
    open = excluded.open, high = excluded.high, low = excluded.low,
    close = excluded.close, volume = excluded.volume, turnover = excluded.turnover
"""


def shanghai_now() -> datetime:
    return datetime.now(SHANGHAI)


def shanghai_today() -> date:
    return shanghai_now().date()


def _tickflow_backfill_end() -> date:
    now = shanghai_now()
    if now.time() < A_SHARE_CLOSE:
        return now.date() - timedelta(days=1)
    return now.date()


class DataEngine:
    def __init__(
        self,
        settings: Settings,
        source: DataProvider | None = None,
        *,
        provider: MarketDataProvider | None = None,
    ) -> None:
        self.settings = settings
        self.source = settings.data_provider if source is None else source
        self.db_path = settings.database_path(self.source)
        self.start_date = date.fromisoformat(settings.start_date)
        self.trade_date: date | None = None
        self._provider = provider
        self._instruments: dict[str, Instrument] | None = None
        self._init_db()

    @property
    def provider(self) -> MarketDataProvider:
        if self._provider is None:
            self._provider = create_provider(self.source, self.settings)
        return self._provider

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS market_data_source "
                "(id INTEGER PRIMARY KEY CHECK (id = 1), provider TEXT NOT NULL)"
            )
            marker = conn.execute(
                "SELECT provider FROM market_data_source WHERE id = 1"
            ).fetchone()
            existing_source = marker[0] if marker else self.source
            if marker is None:
                has_old_table = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'stock_daily'"
                ).fetchone()
                if has_old_table and conn.execute("SELECT 1 FROM stock_daily LIMIT 1").fetchone():
                    existing_source = "baostock"
            if existing_source != self.source:
                raise ProviderError(
                    f"数据库 {self.db_path} 属于 {existing_source}，"
                    f"请为 {self.source} 使用独立数据库"
                )
            conn.execute(
                "INSERT OR IGNORE INTO market_data_source (id, provider) VALUES (1, ?)",
                (self.source,),
            )
            conn.execute(_CREATE_DAILY)
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_symbol_date ON stock_daily (symbol, date)"
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_daily_date ON stock_daily (date)")
            conn.execute(_CREATE_INSTRUMENT)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS stock_no_trade "
                "(symbol TEXT NOT NULL, date TEXT NOT NULL, PRIMARY KEY (symbol, date))"
            )

    def _get_instruments(self) -> list[Instrument]:
        if self._instruments is not None:
            return list(self._instruments.values())
        from sequoia_x.data.providers.tickflow import TickFlowProvider

        provider = self.provider
        is_tickflow_provider = isinstance(provider, TickFlowProvider)
        by_symbol: dict[str, Instrument] = {}
        for item in provider.list_instruments():
            if re.fullmatch(r"[0-9]{6}", item.symbol) is None or item.exchange not in {"SH", "SZ", "BJ"}:
                raise ProviderError(f"无效的行情标识 {item.exchange}.{item.symbol}")
            existing = by_symbol.get(item.symbol)
            if existing is not None and existing.exchange != item.exchange:
                raise ProviderError(f"跨市场股票代码冲突 {item.symbol}")
            by_symbol[item.symbol] = item
        if not by_symbol:
            raise ProviderError("获取的股票列表为空")

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for symbol, exchange, listed_on in conn.execute(
                "SELECT symbol, exchange, listed_on FROM stock_instrument"
            ):
                current = by_symbol.get(symbol)
                if current is None:
                    continue
                if current.exchange != exchange:
                    raise ProviderError(f"股票 {symbol} 的交易所与入库记录不一致")
                if is_tickflow_provider and current.listed_on is None:
                    confirmed = parse_listing_date(listed_on)
                    if confirmed is not None:
                        by_symbol[symbol] = replace(current, listed_on=confirmed)
            if is_tickflow_provider:
                unknown_listing = sorted(
                    f"{item.symbol}.{item.exchange}"
                    for item in by_symbol.values()
                    if item.listed_on is None
                )
                if unknown_listing:
                    logger.warning(
                        "TickFlow 暂跳过上市日期未知的标的：%s", ", ".join(unknown_listing)
                    )
                    by_symbol = {
                        symbol: item
                        for symbol, item in by_symbol.items()
                        if item.listed_on is not None
                    }
            conn.executemany(
                """
                INSERT INTO stock_instrument (symbol, exchange, name, listed_on, delisted_on)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (symbol) DO UPDATE SET
                    name = excluded.name, listed_on = excluded.listed_on,
                    delisted_on = excluded.delisted_on
                """,
                [
                    (
                        item.symbol, item.exchange, item.name,
                        item.listed_on.isoformat() if item.listed_on else None,
                        item.delisted_on.isoformat() if item.delisted_on else None,
                    )
                    for item in by_symbol.values()
                ],
            )
        if is_tickflow_provider and not by_symbol:
            raise ProviderError("TickFlow 没有可用的已上市标的")
        self._instruments = by_symbol
        return list(by_symbol.values())

    def get_instrument(self, symbol: str) -> Instrument | None:
        if self._instruments is not None:
            return self._instruments.get(symbol)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT symbol, exchange, name FROM stock_instrument WHERE symbol = ?", (symbol,)
            ).fetchone()
        return Instrument(*row) if row else None

    def trading_days(self, start: date, end: date) -> set[date] | None:
        return self.provider.trading_days(start, end)

    def has_history(self, day: date, sessions: int) -> bool:
        with self._connect() as conn:
            return conn.execute(
                "SELECT DISTINCT date FROM stock_daily WHERE date <= ? "
                "ORDER BY date DESC LIMIT 1 OFFSET ?", (day.isoformat(), sessions - 1)
            ).fetchone() is not None

    def get_all_symbols(self) -> list[str]:
        return [item.symbol for item in self._get_instruments()]

    def get_local_symbols(self) -> list[str]:
        with self._connect() as conn:
            if self.trade_date is None:
                rows = conn.execute("SELECT DISTINCT symbol FROM stock_daily ORDER BY symbol")
            else:
                rows = conn.execute(
                    "SELECT symbol FROM stock_daily WHERE date = ? ORDER BY symbol",
                    (self.trade_date.isoformat(),),
                )
            return [row[0] for row in rows]

    def get_ohlcv(self, symbol: str) -> pd.DataFrame:
        with self._connect() as conn:
            if self.trade_date is None:
                return pd.read_sql(
                    "SELECT * FROM stock_daily WHERE symbol = ? ORDER BY date",
                    conn, params=(symbol,),
                )
            return pd.read_sql(
                "SELECT * FROM stock_daily WHERE symbol = ? AND date <= ? ORDER BY date",
                conn, params=(symbol, self.trade_date.isoformat()),
            )

    def get_circulating_market_caps(self, symbols: list[str]) -> dict[str, float]:
        wanted = set(symbols)
        instruments = [item for item in self._get_instruments() if item.symbol in wanted]
        trade_date = self.trade_date if self.trade_date is not None else shanghai_today()
        try:
            return self.provider.get_circulating_market_caps(instruments, trade_date)
        except ProviderError as exc:
            logger.warning("%s 流通市值查询失败，候选保留原顺序：%s", self.source, exc)
            return {}

    def _requests(self, instruments: list[Instrument], end_date: date) -> list[BarRequest]:
        with self._connect() as conn:
            last_dates = dict(
                conn.execute(
                    "SELECT symbol, MAX(date) FROM stock_daily WHERE date <= ? GROUP BY symbol",
                    (end_date.isoformat(),),
                )
            )
        requests = []
        for item in instruments:
            start = self.start_date
            if item.listed_on is not None:
                start = max(start, item.listed_on)
            if item.symbol in last_dates:
                start = max(start, date.fromisoformat(last_dates[item.symbol]) + timedelta(days=1))
            if start <= end_date:
                requests.append(BarRequest(item, start))
        return requests

    def _write_batch(
        self, bars: list[DailyBar], starts: dict[str, date], end_date: date
    ) -> int:
        traded, no_trade = [], []
        for bar in bars:
            start = starts.get(bar.symbol)
            numbers = (bar.open, bar.high, bar.low, bar.close, bar.volume, bar.amount)
            if start is None or not start <= bar.trade_date <= end_date:
                raise ProviderError(f"{self.source} 返回请求范围外的行情 {bar.symbol} {bar.trade_date}")
            if not all(isfinite(v) for v in numbers) or bar.volume < 0 or bar.amount < 0:
                raise ProviderError(f"{self.source} 返回无效行情 {bar.symbol} {bar.trade_date}")
            day = bar.trade_date.isoformat()
            if bar.volume == 0:
                no_trade.append((bar.symbol, day))
            elif min(numbers[:4]) <= 0:
                raise ProviderError(f"{self.source} 返回无效价格 {bar.symbol} {bar.trade_date}")
            else:
                traded.append((bar.symbol, day, *numbers))
        if traded or no_trade:
            with self._connect() as conn:
                conn.executemany(_UPSERT_BAR, traded)
                conn.executemany(
                    "DELETE FROM stock_no_trade WHERE symbol = ? AND date = ?",
                    ((row[0], row[1]) for row in traded),
                )
                conn.executemany(
                    "INSERT OR IGNORE INTO stock_no_trade (symbol, date) "
                    "SELECT ?, ? WHERE NOT EXISTS "
                    "(SELECT 1 FROM stock_daily WHERE symbol = ? AND date = ?)",
                    ((symbol, day, symbol, day) for symbol, day in no_trade),
                )
        return len(traded)

    def _check_daily_coverage(
        self, instruments: list[Instrument], day: date, *, allow_all_suspended: bool = False
    ) -> None:
        with self._connect() as conn:
            params = (day.isoformat(), day.isoformat())
            covered = {
                row[0] for row in conn.execute(
                    "SELECT symbol FROM stock_daily WHERE date = ? "
                    "UNION SELECT symbol FROM stock_no_trade WHERE date = ?", params
                )
            }
            traded = {
                row[0] for row in conn.execute(
                    "SELECT symbol FROM stock_daily WHERE date = ?", (day.isoformat(),)
                )
            }
        active = {item.symbol for item in instruments}
        if not traded.intersection(active) and (
            not allow_all_suspended or not covered.intersection(active)
        ):
            raise ProviderError(f"{self.source} 没有 {day} 的有效成交行情")
        self._check_exchange_coverage(instruments, covered, "当日行情")

    def _check_exchange_coverage(
        self, instruments: list[Instrument], covered: set[str], label: str
    ) -> None:
        expected = Counter(item.exchange for item in instruments)
        actual = Counter(item.exchange for item in instruments if item.symbol in covered)
        for exchange, size in expected.items():
            if actual[exchange] / size < self.settings.data_min_daily_coverage:
                raise ProviderError(
                    f"{self.source} {exchange} {label}覆盖不足 {actual[exchange]}/{size}"
                )

    def check_history(self, day: date, sessions: int = 121) -> None:
        with self._connect() as conn:
            oldest_session = conn.execute(
                "SELECT DISTINCT date FROM stock_daily WHERE date <= ? "
                "ORDER BY date DESC LIMIT 1 OFFSET ?", (day.isoformat(), sessions - 1)
            ).fetchone()
            if oldest_session is None:
                raise ProviderError(f"{self.source} 历史不足 {sessions} 个交易日，请先回填")
            covered = {
                row[0] for row in conn.execute(
                    "SELECT symbol FROM stock_daily WHERE date <= ? GROUP BY symbol "
                    "HAVING COUNT(*) >= ?", (day.isoformat(), sessions)
                )
            }
        oldest = date.fromisoformat(oldest_session[0])
        seasoned = [
            item for item in self._active_instruments(self._get_instruments(), day)
            if item.listed_on is None or item.listed_on <= oldest
        ]
        self._check_exchange_coverage(seasoned, covered, "历史日 K")

    @staticmethod
    def _active_instruments(instruments: list[Instrument], end_date: date) -> list[Instrument]:
        return [
            item for item in instruments
            if (item.listed_on is None or item.listed_on <= end_date)
            and (item.delisted_on is None or item.delisted_on >= end_date)
        ]

    def _retry(self, operation: Callable, deadline: float | None = None):
        for attempt in range(3):
            if deadline is not None and monotonic() >= deadline:
                raise ProviderRetriesExhausted(f"{self.source} 取数超过时间预算")
            try:
                with provider_deadline(deadline):
                    result = operation()
                    remaining_provider_time(1)
                    return result
            except (ProviderAccessDenied, ProviderRetriesExhausted):
                raise
            except ProviderError as exc:
                if attempt == 2:
                    raise
                logger.warning("%s 取数失败，第 %d 次重试前：%s", self.source, attempt + 1, exc)
                pause = 2 ** attempt
                if deadline is not None and monotonic() + pause >= deadline:
                    raise
                sleep(pause)

    def _sync(
        self, instruments: list[Instrument], end_date: date, *, require_today: bool,
        deadline: float | None,
        fetch_batches: Callable[[list[BarRequest], date], Iterator[list[DailyBar]]] | None = None,
    ) -> int:
        written = 0
        read_batches = self.provider.iter_daily_bars if fetch_batches is None else fetch_batches

        def fetch() -> None:
            nonlocal written
            pending = self._requests(instruments, end_date)
            starts = {item.instrument.symbol: item.start_date for item in pending}
            if pending:
                for batch in read_batches(pending, end_date):
                    written += self._write_batch(batch, starts, end_date)
                    if deadline is not None and monotonic() >= deadline:
                        raise ProviderRetriesExhausted(f"{self.source} 取数超过时间预算")
            if require_today:
                self._check_daily_coverage(instruments, end_date)

        self._retry(fetch, deadline)
        return written

    def sync_today_bulk(self, day: date | None = None, *, deadline: float | None = None) -> int:
        end_date = day if day is not None else shanghai_today()
        if deadline is None:
            deadline = monotonic() + self.settings.data_provider_timeout_seconds
        instruments = self._active_instruments(
            self._retry(self._get_instruments, deadline), end_date
        )
        written = self._sync(instruments, end_date, require_today=True, deadline=deadline)
        self.trade_date = end_date
        return written

    def backfill(self, symbols: list[str] | None = None, day: date | None = None) -> int:
        if day is None:
            end_date = _tickflow_backfill_end() if self.source == "tickflow" else shanghai_today()
        else:
            end_date = day
        instruments = self._retry(self._get_instruments)
        if symbols is not None:
            wanted = set(symbols)
            instruments = [item for item in instruments if item.symbol in wanted]
        active = self._active_instruments(instruments, end_date)
        if not active:
            raise ProviderError(f"{self.source} 回填股票列表为空")
        pending_count = len(self._requests(active, end_date))
        logger.info(
            "%s 回填开始，共 %d 只股票，待更新 %d 只", self.source, len(active), pending_count
        )
        if pending_count == 0:
            return 0

        from sequoia_x.data.providers.baostock import BaoStockProvider

        provider = self.provider
        fetch_batches = (
            provider.iter_backfill_bars if isinstance(provider, BaoStockProvider) else None
        )
        written = self._sync(
            active, end_date, require_today=False, deadline=None, fetch_batches=fetch_batches
        )
        pending = self._requests(active, end_date)
        if not pending:
            return written
        first_day = min(item.start_date for item in pending)
        if first_day.weekday() >= 5 and (end_date - first_day).days <= 6 - first_day.weekday():
            return written

        with self._connect() as conn:
            current = conn.execute(
                "SELECT 1 FROM stock_daily WHERE date = ? "
                "UNION ALL SELECT 1 FROM stock_no_trade WHERE date = ? LIMIT 1",
                (end_date.isoformat(), end_date.isoformat()),
            ).fetchone()
        if current:
            open_days: set[date] | None = {end_date}
        else:
            open_days = self._retry(lambda: self.trading_days(first_day, end_date))
            if open_days is None:
                open_days = public_trading_days(first_day, end_date)
        if open_days is None:
            raise ProviderError(f"{self.source} 回填未取到 {first_day} 至 {end_date} 的行情")
        if open_days:
            latest = max(open_days)
            try:
                self._check_daily_coverage(
                    self._active_instruments(active, latest), latest, allow_all_suspended=True
                )
            except ProviderError as exc:
                raise ProviderError(f"{self.source} 回填未取到完整行情：{exc}") from exc
        return written
