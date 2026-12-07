"""Mainland exchange rosters and Sina daily bars through AkShare."""

import math
from collections.abc import Iterator
from datetime import date
from inspect import unwrap
from types import FunctionType

import akshare as ak
import pandas as pd
import requests

from .base import (
    BarRequest,
    DailyBar,
    Instrument,
    ProviderAccessDenied,
    ProviderError,
    ProviderRetriesExhausted,
    remaining_provider_time,
    wait_for_provider,
)


class _MarketSession(requests.Session):
    def request(self, method, url, **kwargs):
        kwargs["timeout"] = remaining_provider_time(15)
        response = super().request(method, url, **kwargs)
        response.raise_for_status()
        return response


def _with_session(method, session):
    # These AkShare entry points use module-level requests without a timeout.
    # Rebind only this invocation, leaving other users of AkShare/requests alone.
    original = unwrap(method)
    if isinstance(original, FunctionType) and original.__globals__.get("requests") is requests:
        return FunctionType(
            original.__code__,
            {**original.__globals__, "requests": session},
            original.__name__,
            original.__defaults__,
            original.__closure__,
        )
    return method


class AkShareProvider:
    def __init__(self, client=None):
        self.client = ak if client is None else client
        self.session = _MarketSession()

    def _call(self, method, label, **kwargs):
        bounded = _with_session(method, self.session)
        for attempt in range(3):
            try:
                return bounded(**kwargs)
            except ProviderError:
                raise
            except Exception as exc:
                status = getattr(getattr(exc, "response", None), "status_code", None)
                if status in (401, 403):
                    raise ProviderAccessDenied(
                        f"AkShare {label} 访问被拒绝（HTTP {status}）"
                    ) from None
                if attempt == 2 or (status is not None and 400 <= status < 500 and status != 429):
                    raise ProviderRetriesExhausted(
                        f"AkShare {label} 请求失败（{type(exc).__name__}）"
                    ) from None
                wait_for_provider(2**attempt if status != 429 else 5 * 2**attempt)

    def list_instruments(self) -> list[Instrument]:
        markets = (
            ("SH", self.client.stock_info_sh_name_code, {"symbol": "主板A股"}),
            ("SH", self.client.stock_info_sh_name_code, {"symbol": "科创板"}),
            ("SZ", self.client.stock_info_sz_name_code, {"symbol": "A股列表"}),
            ("BJ", self.client.stock_info_bj_name_code, {}),
        )
        instruments = []
        for exchange, method, params in markets:
            label = f"{exchange} {params.get('symbol', '股票列表')}"
            frame = self._call(method, label, **params)
            columns = (
                ("A股代码", "A股简称", "A股上市日期")
                if exchange == "SZ"
                else (
                    "证券代码",
                    "证券简称",
                    "上市日期",
                )
            )
            if frame.empty or not set(columns).issubset(frame.columns):
                raise ProviderError(f"AkShare {label} 名单为空或缺少字段")
            for code, name, listed in frame[list(columns)].itertuples(index=False, name=None):
                symbol = str(code).strip().zfill(6)
                if not (symbol.isascii() and symbol.isdigit() and len(symbol) == 6):
                    raise ProviderError(f"AkShare {label} 返回无效证券代码")
                listed_on = pd.to_datetime(listed, errors="coerce")
                instruments.append(
                    Instrument(
                        symbol,
                        exchange,
                        str(name) if pd.notna(name) else "",
                        listed_on.date() if pd.notna(listed_on) else None,
                    )
                )
        return instruments

    def _daily(self, instrument, start, end, adjust):
        code = f"{instrument.exchange.lower()}{instrument.symbol}"
        frame = self._call(
            self.client.stock_zh_a_daily,
            code,
            symbol=code,
            start_date=start.strftime("%Y%m%d"),
            end_date=end.strftime("%Y%m%d"),
            adjust=adjust,
        )
        if frame.empty:
            return frame
        if "date" not in frame:
            raise ProviderError(f"AkShare {code} 缺少行情日期")
        days = pd.to_datetime(frame["date"], errors="coerce").dt.date
        if days.isna().any() or days.min() < start or days.max() > end:
            raise ProviderRetriesExhausted(f"AkShare {code} 行情日期无效或超出请求范围")
        return frame.assign(date=days)

    def iter_daily_bars(
        self, requests: list[BarRequest], end_date: date
    ) -> Iterator[list[DailyBar]]:
        for request in requests:
            stock = request.instrument
            frame = self._daily(stock, request.start_date, end_date, "hfq")
            try:
                bars = [
                    DailyBar(
                        stock.symbol,
                        row.date,
                        float(row.open),
                        float(row.high),
                        float(row.low),
                        float(row.close),
                        float(row.volume),
                        float(row.amount),
                    )
                    for row in frame.itertuples(index=False)
                ]
            except (AttributeError, ValueError, TypeError) as exc:
                raise ProviderError(f"AkShare {stock.symbol} 行情字段异常") from exc
            yield bars

    def get_circulating_market_caps(
        self, instruments: list[Instrument], trade_date: date
    ) -> dict[str, float]:
        caps = {}
        for stock in instruments:
            frame = self._daily(stock, trade_date, trade_date, "")
            if frame.empty or not {"close", "outstanding_share"}.issubset(frame.columns):
                continue
            row = frame.iloc[-1]
            cap = pd.to_numeric(row["close"], errors="coerce") * pd.to_numeric(
                row["outstanding_share"], errors="coerce"
            )
            if pd.notna(cap) and math.isfinite(cap) and cap > 0:
                caps[stock.symbol] = float(cap)
        return caps

    def trading_days(self, start: date, end: date) -> set[date] | None:
        frame = self._call(self.client.tool_trade_date_hist_sina, "交易日历")
        if frame.empty or "trade_date" not in frame:
            raise ProviderError("AkShare 交易日历为空或缺少日期")
        days = pd.to_datetime(frame["trade_date"]).dt.date
        if start < days.min() or end > days.max():
            return None
        return {day for day in days if start <= day <= end}
