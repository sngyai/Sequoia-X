"""BaoStock 沪深 A 股后复权行情。"""

import re
import socket
import zlib
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import date
from math import isfinite
from multiprocessing import Pool
from multiprocessing import TimeoutError as PoolTimeout
from multiprocessing.util import Finalize
from threading import Lock
from time import monotonic
from types import SimpleNamespace

import baostock as bs
import baostock.common.context as context
import baostock.util.socketutil as transport

from .base import (
    BarRequest, DailyBar, Instrument, ProviderAccessDenied, ProviderError, remaining_provider_time,
)


_IDLE_TIMEOUT = 10
_REQUEST_TIMEOUT = 45
_SESSION_LOCK = Lock()  # SDK 在模块级保存当前连接。
_RECONNECT_INTERVAL = 200
_AUTH_CODES = {"10001002", "10001006", "10001007", "10001011", "10001012"}
_SDK_ERRORS = (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, zlib.error)
_FIELDS = "code,date,open,high,low,close,volume,amount,tradestatus,adjustflag"
_CAP_FIELDS = "code,date,close,volume,turn,tradestatus,adjustflag"


class _BaoSocket(socket.socket):
    """SDK 无连接超时参数，并且会在 recv 返回 EOF 时继续读取。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.failed = False

    def connect(self, address):
        self.settimeout(remaining_provider_time(_IDLE_TIMEOUT))
        return super().connect(address)

    def send(self, data):
        try:
            timeout = remaining_provider_time(_REQUEST_TIMEOUT)
            self.deadline = monotonic() + timeout
            self.settimeout(min(timeout, _IDLE_TIMEOUT))
            self.sendall(data)
        except (OSError, ProviderError):
            self.failed = True
            raise
        return len(data)

    def recv(self, size):
        try:
            left = self.deadline - monotonic()
            if left <= 0:
                raise TimeoutError("BaoStock 行情请求超时")
            self.settimeout(min(left, _IDLE_TIMEOUT))
            data = super().recv(size)
            if not data:
                raise ConnectionError("BaoStock 连接已关闭")
            return data
        except OSError:
            self.failed = True
            raise


def _check_result(result, operation):
    code = str(result.error_code)
    if code == "0":
        return
    message = str(result.error_msg).lower()
    explicit_ban = re.search(
        r"黑名单|无权限|权限不足|拒绝访问|access denied|forbidden|"
        r"ip.{0,40}(?:限制|受限|被封|封禁|封锁|屏蔽|禁止|block|ban|denied|restricted)", message,
    )
    if code in _AUTH_CODES or explicit_ban:
        raise ProviderAccessDenied(f"BaoStock {operation}被拒绝（{code}）")
    if code.startswith("10002"):
        raise ProviderError(f"BaoStock {operation}网络通信失败（{code}）")
    raise ProviderError(f"BaoStock {operation}失败（{code}）")


@contextmanager
def baostock_session():
    with _SESSION_LOCK:
        original = transport.socket
        logged_in = False
        try:
            # 仅替换 BaoStock 建连模块引用的工厂，保留其服务器选择逻辑。
            transport.socket = SimpleNamespace(
                AF_INET=socket.AF_INET, SOCK_STREAM=socket.SOCK_STREAM, socket=_BaoSocket,
            )
            try:
                _check_result(bs.login(), "登录")
                logged_in = True
            finally:
                transport.socket = original
            yield bs
        except _SDK_ERRORS as exc:
            raise ProviderError(f"BaoStock 连接或响应异常（{type(exc).__name__}）") from exc
        finally:
            conn = getattr(context, "default_socket", None)
            try:
                if logged_in and not (isinstance(conn, _BaoSocket) and conn.failed):
                    with suppress(*_SDK_ERRORS):
                        bs.logout()
            finally:
                if isinstance(conn, _BaoSocket):
                    conn.close()
                    context.default_socket = None


def _records(result, operation):
    _check_result(result, operation)
    while result.next():
        yield dict(zip(result.fields, result.get_row_data(), strict=True))
    _check_result(result, operation)
    conn = getattr(context, "default_socket", None)
    # ResultData.next() 在翻页网络失败时可能只返回 False，error_code 仍为 0。
    if isinstance(conn, _BaoSocket) and conn.failed:
        raise ProviderError(f"BaoStock {operation}读取中断")


def _history(instrument, start, end, fields, flag):
    code = f"{instrument.exchange.lower()}.{instrument.symbol}"
    rs = bs.query_history_k_data_plus(
        code, fields, start_date=start.isoformat(), end_date=end.isoformat(),
        frequency="d", adjustflag=flag,
    )
    for row in _records(rs, f"{code} 行情"):
        day = date.fromisoformat(row["date"])
        if row["code"] != code or row["adjustflag"] != flag or not start <= day <= end:
            raise ProviderError(f"BaoStock {code} 返回的代码、日期或复权标记不符")
        if row["tradestatus"] not in {"0", "1"}:
            raise ProviderError(f"BaoStock {code} 交易状态无效")
        yield day, row


def _bars(request: BarRequest, end: date) -> list[DailyBar]:
    stock = request.instrument
    bars = []
    # 批量接口只返回未复权价格，除权日的当日因子不能复现逐股接口结果。
    for day, row in _history(stock, request.start_date, end, _FIELDS, "1"):
        if row["tradestatus"] == "0" or float(row["volume"]) == 0:
            bars.append(DailyBar(stock.symbol, day, 0, 0, 0, 0, 0, 0))
        else:
            bars.append(DailyBar(
                stock.symbol, day, float(row["open"]), float(row["high"]), float(row["low"]),
                float(row["close"]), float(row["volume"]), float(row["amount"]),
            ))
    return bars


_worker_login_error: ProviderError | None = None


def _open_worker_session():
    global _worker_login_error
    session = baostock_session()
    try:
        session.__enter__()
    except ProviderError as exc:
        # Pool 会反复替换初始化异常的进程。将登录错误交给任务直接传回父进程。
        _worker_login_error = exc
    else:
        Finalize(None, session.__exit__, args=(None, None, None), exitpriority=10)


def _worker_bars(task):
    if _worker_login_error is not None:
        raise _worker_login_error
    try:
        return _bars(*task)
    except _SDK_ERRORS as exc:
        raise ProviderError(f"BaoStock 行情响应异常（{type(exc).__name__}）") from exc


class BaoStockProvider:
    def list_instruments(self) -> list[Instrument]:
        items = []
        with baostock_session():
            for row in _records(bs.query_stock_basic(code="", code_name=""), "证券名单"):
                if row["status"] != "1" or row["type"] != "1":
                    continue
                exchange, symbol = row["code"].split(".")
                if row["code"].startswith(("sh.900", "sz.200")):
                    continue  # 沪市 900xxx、深市 200xxx 是 B 股。
                items.append(Instrument(
                    symbol, exchange.upper(), row["code_name"].strip(),
                    date.fromisoformat(row["ipoDate"]) if row["ipoDate"] else None,
                    date.fromisoformat(row["outDate"]) if row["outDate"] else None,
                ))
        return items

    def iter_daily_bars(
        self, requests: list[BarRequest], end_date: date
    ) -> Iterator[list[DailyBar]]:
        # 新股、积压历史和日常增量可以同时存在。短区间沿用最多 8 个独立进程。
        short, history = [], []
        for request in requests:
            if (end_date - request.start_date).days <= 10:
                short.append(request)
            else:
                history.append(request)
        if len(short) >= 8:
            with Pool(8, initializer=_open_worker_session, maxtasksperchild=_RECONNECT_INTERVAL) as pool:
                results = pool.imap_unordered(_worker_bars, ((req, end_date) for req in short))
                pool.close()
                for _ in short:
                    # 子进程独立登录及取数，父进程即使尚未收到首批也受总时限约束。
                    try:
                        timeout = remaining_provider_time(2 * _REQUEST_TIMEOUT + _IDLE_TIMEOUT)
                        batch = results.next(timeout=timeout)
                    except PoolTimeout as exc:
                        raise ProviderError("BaoStock 等待取数进程超时") from exc
                    yield batch
        else:
            history = short + history
        for offset in range(0, len(history), _RECONNECT_INTERVAL):
            with baostock_session():
                for request in history[offset:offset + _RECONNECT_INTERVAL]:
                    yield _bars(request, end_date)

    def get_circulating_market_caps(
        self, instruments: list[Instrument], trade_date: date
    ) -> dict[str, float]:
        caps = {}
        if not instruments:
            return caps
        with baostock_session():
            for stock in instruments:
                for _, row in _history(stock, trade_date, trade_date, _CAP_FIELDS, "3"):
                    values = (row["close"], row["volume"], row["turn"])
                    if row["tradestatus"] == "0" or not all(values):
                        continue
                    close, volume, turn = map(float, values)
                    if all(isfinite(v) and v > 0 for v in (close, volume, turn)):
                        caps[stock.symbol] = close * volume * 100 / turn
        return caps

    def trading_days(self, start: date, end: date) -> set[date]:
        days = {}
        with baostock_session():
            rs = bs.query_trade_dates(start_date=start.isoformat(), end_date=end.isoformat())
            for row in _records(rs, "交易日历"):
                day = date.fromisoformat(row["calendar_date"])
                if not start <= day <= end or row["is_trading_day"] not in {"0", "1"}:
                    raise ProviderError("BaoStock 返回无效交易日历")
                days[day] = row["is_trading_day"]
        if len(days) != (end - start).days + 1:
            raise ProviderError("BaoStock 交易日历缺少所请求日期")
        return {day for day, status in days.items() if status == "1"}
