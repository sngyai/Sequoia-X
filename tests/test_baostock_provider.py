import socket
from datetime import date
from multiprocessing import TimeoutError as PoolTimeout
from time import monotonic
from types import SimpleNamespace
from unittest.mock import MagicMock

import baostock as bs
import baostock.common.contants as bs_constants
import pytest

from sequoia_x.data.providers import baostock as provider_module
from sequoia_x.data.providers.baostock import BaoStockProvider
from sequoia_x.data.providers.base import (
    BarRequest, Instrument, ProviderAccessDenied, ProviderError, provider_deadline,
)


DAY = date(2026, 12, 7)
STOCK = Instrument("000887", "SZ", "中鼎股份")


def result(fields, *records):
    response = MagicMock(error_code="0", fields=fields.split(","))
    response.next.side_effect = [True] * len(records) + [False]
    response.get_row_data.side_effect = records
    return response


@pytest.fixture
def sdk(monkeypatch):
    for name in ("login", "logout", "query_stock_basic", "query_history_k_data_plus", "query_trade_dates"):
        monkeypatch.setattr(bs, name, MagicMock(return_value=result("")))
    return bs


def test_symbol_list_uses_named_exchange_and_date_fields(sdk):
    sdk.query_stock_basic.return_value = result(
        "code,code_name,ipoDate,outDate,type,status",
        ["sz.000887", "中鼎股份", "1998-12-03", "", "1", "1"],
        ["sh.000001", "上证指数", "1991-07-15", "", "2", "1"],
        ["sz.000003", "已退市", "1991-01-01", "2000-01-01", "1", "0"],
        ["sh.900901", "沪市 B 股", "1992-01-01", "", "1", "1"],
        ["sz.200002", "深市 B 股", "1992-01-01", "", "1", "1"],
    )
    assert BaoStockProvider().list_instruments() == [
        Instrument("000887", "SZ", "中鼎股份", date(1998, 12, 3))
    ]


@pytest.mark.parametrize("code,message", [
    ("10001011", "黑名单用户"),
    ("10005001", "当前 IP 已被限制访问"),
    ("10001006", "用户权限不足"),
])
def test_access_denial_terminates_before_query(sdk, code, message):
    sdk.login.return_value = SimpleNamespace(error_code=code, error_msg=message)
    with pytest.raises(ProviderAccessDenied):
        BaoStockProvider().list_instruments()
    sdk.login.assert_called_once_with()
    sdk.query_stock_basic.assert_not_called()


def test_normal_and_ex_date_use_upstream_hfq_including_suspensions(sdk):
    # 除权日批量未复权收盘 14.25 × 当日因子 7.004540，与逐股后复权不一致。
    fields = "code,date,open,high,low,close,volume,amount,tradestatus,adjustflag"
    sdk.query_history_k_data_plus.return_value = result(
        fields,
        ["sz.000887", "2026-12-03", "", "", "", "", "0", "", "0", "1"],
        ["sz.000887", "2026-12-04", "106.8016959", "108.61662668", "101.2172935",
         "101.70592871", "28259925", "422599122.75", "1", "1"],
        ["sz.000887", "2026-12-07", "100.58904823", "102.40397901", "98.4250923",
         "99.47216775", "16377115", "235325281.98", "1", "1"],
    )
    start = date(2026, 12, 3)
    bars, = BaoStockProvider().iter_daily_bars([BarRequest(STOCK, start)], DAY)
    assert [(bar.trade_date, bar.close) for bar in bars if bar.volume] == [
        (date(2026, 12, 4), 101.70592871), (DAY, 99.47216775)
    ]
    assert bars[0].trade_date == start and bars[0].volume == 0
    assert bars[-1].volume == 16377115 and bars[-1].amount == 235325281.98
    sdk.query_history_k_data_plus.assert_called_once_with(
        "sz.000887", fields, start_date="2026-12-03", end_date="2026-12-07",
        frequency="d", adjustflag="1",
    )


@pytest.mark.parametrize("symbol,day,adjustflag", [
    ("sh.600000", "2026-12-07", "1"), ("sz.000887", "2026-12-08", "1"),
    ("sz.000887", "2026-12-07", "3"),
])
def test_mismatched_history_is_rejected(sdk, symbol, day, adjustflag):
    sdk.query_history_k_data_plus.return_value = result(
        "code,date,open,high,low,close,volume,amount,tradestatus,adjustflag",
        [symbol, day, "10", "10", "10", "10", "100", "1000", "1", adjustflag],
    )
    with pytest.raises(ProviderError):
        list(BaoStockProvider().iter_daily_bars([BarRequest(STOCK, DAY)], DAY))


def test_network_error_is_reported(sdk):
    sdk.query_history_k_data_plus.return_value = SimpleNamespace(
        error_code="10002007", error_msg="网络接收错误。"
    )
    with pytest.raises(ProviderError, match="10002007") as exc:
        list(BaoStockProvider().iter_daily_bars([BarRequest(STOCK, DAY)], DAY))
    assert not isinstance(exc.value, ProviderAccessDenied)


def test_partial_response_error_after_next_does_not_return_truncated_list(sdk):
    page = result(
        "code,code_name,ipoDate,outDate,type,status", ["sz.000887", "中鼎股份", "", "", "1", "1"]
    )

    def end_of_page():
        if not page.get_row_data.called:
            return True
        page.error_code = "10002007"
        page.error_msg = "网络接收错误"
        return False

    page.next.side_effect = end_of_page
    sdk.query_stock_basic.return_value = page
    with pytest.raises(ProviderError, match="网络"):
        BaoStockProvider().list_instruments()


def test_iterating_history_saves_earlier_symbols_before_a_query_fails(sdk):
    sdk.query_history_k_data_plus.side_effect = [
        result(
            "code,date,open,high,low,close,volume,amount,tradestatus,adjustflag",
            ["sz.000887", "2026-12-07", "10", "10", "10", "10", "200", "2000", "1", "1"],
        ),
        SimpleNamespace(error_code="10001011", error_msg="黑名单用户"),
    ]
    other = Instrument("600000", "SH", "浦发银行")
    batches = BaoStockProvider().iter_daily_bars([BarRequest(STOCK, DAY), BarRequest(other, DAY)], DAY)
    assert [bar.symbol for bar in next(batches)] == ["000887"]
    with pytest.raises(ProviderAccessDenied):
        next(batches)


def test_unadjusted_market_cap_uses_requested_day(sdk):
    fields = "code,date,close,volume,turn,tradestatus,adjustflag"
    sdk.query_history_k_data_plus.return_value = result(
        fields, ["sz.000887", "2026-12-07", "14.25", "16377115", "1.2461", "1", "3"]
    )
    assert BaoStockProvider().get_circulating_market_caps([STOCK], DAY) == {
        "000887": pytest.approx(14.25 * 16377115 * 100 / 1.2461)
    }
    sdk.query_history_k_data_plus.assert_called_once_with(
        "sz.000887", fields, start_date="2026-12-07", end_date="2026-12-07",
        frequency="d", adjustflag="3",
    )


def test_calendar_checks_missing_days(sdk):
    sdk.query_trade_dates.return_value = result("calendar_date,is_trading_day", ["2026-12-06", "0"])
    with pytest.raises(ProviderError):
        BaoStockProvider().trading_days(date(2026, 12, 6), DAY)
    sdk.query_trade_dates.return_value = result(
        "calendar_date,is_trading_day", ["2026-12-06", "0"], ["2026-12-07", "1"]
    )
    assert BaoStockProvider().trading_days(date(2026, 12, 6), DAY) == {DAY}


def test_sdk_receive_timeout_does_not_change_socket_default(monkeypatch):
    previous = socket.getdefaulttimeout()
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        host, port = server.getsockname()
        monkeypatch.setattr(bs_constants, "BAOSTOCK_SERVER_IP", host)
        monkeypatch.setattr(bs_constants, "BAOSTOCK_SERVER_PORT", port)
        monkeypatch.setattr(provider_module, "_IDLE_TIMEOUT", 0.05)
        with pytest.raises(ProviderError, match="10002007"):
            BaoStockProvider().list_instruments()
    assert socket.getdefaulttimeout() == previous


def test_server_eof_raises_without_spinning():
    client, server = socket.socketpair()
    with provider_module._BaoSocket(fileno=client.detach()) as conn:
        with server:
            conn.send(b"query")
            assert server.recv(5) == b"query"
        with pytest.raises(ConnectionError):
            conn.recv(1024)
        assert conn.failed


def test_pool_honors_deadline_before_the_first_batch(monkeypatch):
    factory = MagicMock()
    pool = factory.return_value.__enter__.return_value
    results = pool.imap_unordered.return_value
    results.next.side_effect = PoolTimeout
    monkeypatch.setattr(provider_module, "Pool", factory)
    requests = [BarRequest(Instrument(f"{n:06d}", "SZ", ""), DAY) for n in range(1, 9)]
    with provider_deadline(monotonic() + 0.8), pytest.raises(ProviderError, match="等待取数进程超时"):
        next(BaoStockProvider().iter_daily_bars(requests, DAY))
    assert 0 < results.next.call_args.kwargs["timeout"] <= 0.8
    factory.return_value.__exit__.assert_called_once()
