"""Common types for market data providers."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, datetime
from time import monotonic, sleep
from typing import Protocol


class ProviderError(RuntimeError):
    """Market data could not be retrieved or validated."""


class ProviderAccessDenied(ProviderError):
    """The remote service explicitly rejected access."""


class ProviderRetriesExhausted(ProviderError):
    """The provider has already used its retry or time budget."""


_deadline: ContextVar[float | None] = ContextVar("provider_deadline", default=None)


@contextmanager
def provider_deadline(deadline: float | None) -> Iterator[None]:
    current = _deadline.get()
    if deadline is None:
        deadline = current
    elif current is not None:
        deadline = min(current, deadline)
    token = _deadline.set(deadline)
    try:
        yield
    finally:
        _deadline.reset(token)


def remaining_provider_time(maximum: float) -> float:
    deadline = _deadline.get()
    if deadline is None:
        return maximum
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise ProviderRetriesExhausted("已达到行情源的时间预算")
    return min(maximum, remaining)


def wait_for_provider(seconds: float) -> None:
    if remaining_provider_time(seconds) < seconds:
        raise ProviderRetriesExhausted("等待或退避将超过行情源的时间预算")
    sleep(seconds)


def parse_listing_date(value: object) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        listed_on = datetime.fromisoformat(value).date()
    except ValueError:
        return None
    # Some upstreams use the Unix epoch as a placeholder.
    return listed_on if listed_on > date(1970, 1, 1) else None


@dataclass(frozen=True)
class Instrument:
    symbol: str
    exchange: str
    name: str
    listed_on: date | None = None
    delisted_on: date | None = None


@dataclass(frozen=True)
class BarRequest:
    instrument: Instrument
    start_date: date


@dataclass(frozen=True)
class DailyBar:
    symbol: str
    trade_date: date
    open: float
    high: float
    low: float
    close: float
    volume: float
    amount: float


class MarketDataProvider(Protocol):
    def list_instruments(self) -> list[Instrument]: ...

    def iter_daily_bars(
        self, requests: list[BarRequest], end_date: date
    ) -> Iterator[list[DailyBar]]: ...

    def get_circulating_market_caps(
        self, instruments: list[Instrument], trade_date: date
    ) -> dict[str, float]: ...

    def trading_days(self, start: date, end: date) -> set[date] | None: ...
