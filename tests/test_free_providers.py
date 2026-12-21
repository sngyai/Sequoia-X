from datetime import date, timedelta
from time import monotonic
from unittest.mock import Mock, call

import pandas as pd
import pytest
import requests

from sequoia_x.core.config import Settings
from sequoia_x.data.engine import DataEngine
from sequoia_x.data.providers.akshare import AkShareProvider
from sequoia_x.data.providers.base import (
    BarRequest,
    Instrument,
    ProviderAccessDenied,
    ProviderError,
    ProviderRetriesExhausted,
    provider_deadline,
)
from sequoia_x.data.providers.tickflow import TickFlowProvider

DAY = date(2026, 12, 7)
SH = Instrument("600000", "SH", "浦发银行", date(1999, 11, 10))
SZ = Instrument("000001", "SZ", "平安银行", date(1991, 4, 3))
BJ = Instrument("920002", "BJ", "万达轴承", date(2024, 5, 30))
# Midnight on the Shanghai trading day is still Sunday in UTC.
SHANGHAI_MIDNIGHT = 1796572800000


def compact_bar(close=10, volume=21):
    return {
        "timestamp": [SHANGHAI_MIDNIGHT],
        "open": [close],
        "high": [close + 1],
        "low": [close - 1],
        "close": [close],
        "volume": [volume],
        "amount": [34567.8],
    }


@pytest.fixture(autouse=True)
def skip_waits(monkeypatch):
    monkeypatch.setattr("sequoia_x.data.providers.base.sleep", lambda _: None)


def metadata(instrument, shares=2000000):
    return {
        "symbol": f"{instrument.symbol}.{instrument.exchange}",
        "code": instrument.symbol,
        "exchange": instrument.exchange,
        "name": instrument.name,
        "ext": {"listing_date": instrument.listed_on.isoformat(), "float_shares": shares},
    }


def test_tickflow_universe_with_exchange_names_and_listing_dates():
    client = Mock()
    rows = [metadata(i) for i in (SH, SZ, BJ)]
    client.universes.get.return_value = {"symbol_count": 3, "symbols": [r["symbol"] for r in rows]}
    client.instruments.batch.return_value = rows
    provider = TickFlowProvider(client=client)
    assert set(provider.list_instruments()) == {SH, SZ, BJ}
    client.universes.get.assert_called_once_with("CN_Equity_A")


@pytest.mark.parametrize("placeholder", ["1970-01-01", None])
def test_tickflow_backfill_uses_confirmed_ipo_listing_date(tmp_path, monkeypatch, placeholder):
    listing_day = date(2026, 12, 8)
    ipo = Instrument("301661", "SZ", "猎奇智能", listing_day)
    rows = [metadata(SZ), metadata(ipo)]
    rows[1]["ext"]["listing_date"] = placeholder
    client = Mock()
    client.universes.get.return_value = {"symbol_count": 2, "symbols": [r["symbol"] for r in rows]}
    client.instruments.batch.return_value = rows
    ipo_midnight = SHANGHAI_MIDNIGHT + 86400000

    def reply(symbols, **params):
        return {
            symbol: {**compact_bar(), "timestamp": [params["end_time"]]}
            for symbol in symbols
            if symbol == "000001.SZ" or params["end_time"] >= ipo_midnight
        }

    client.klines.batch.side_effect = reply
    response = Mock()
    response.json.return_value = {
        "success": True,
        "result": {
            "pages": 1,
            "count": 1,
            "data": [{"SECUCODE": "301661.SZ", "LISTING_DATE": "2026-12-08 00:00:00"}],
        },
    }
    lookup = Mock(return_value=response)
    monkeypatch.setattr(requests, "get", lookup)
    settings = Settings(
        _env_file=None,
        data_provider="tickflow",
        feishu_webhook_url="https://example.com/webhook",
        db_path=str(tmp_path / "tickflow.db"),
        start_date="2024-01-01",
        data_min_daily_coverage=1.0,
    )
    engine = DataEngine(settings, provider=TickFlowProvider(client=client))

    assert engine.backfill(day=listing_day - timedelta(days=1)) == 3
    assert engine.get_ohlcv("301661").empty
    assert all(c.args[0] == ["000001.SZ"] for c in client.klines.batch.call_args_list)
    assert lookup.call_args.kwargs["params"]["filter"] == '(SECUCODE in ("301661.SZ"))'
    lookup.side_effect = requests.Timeout
    resumed = DataEngine(settings, provider=TickFlowProvider(client=client))
    assert resumed.backfill(day=listing_day - timedelta(days=1)) == 0
    assert resumed.get_instrument("301661") == ipo
    assert resumed.backfill(day=listing_day) == 2
    assert client.klines.batch.call_args.kwargs["start_time"] == ipo_midnight
    assert resumed.get_ohlcv("301661")["date"].tolist() == ["2026-12-08"]


@pytest.mark.parametrize("lookup_fails", [False, True])
def test_tickflow_keeps_unverified_listing_date_unknown(monkeypatch, lookup_fails):
    stock = Instrument("301639", "SZ", "新股")
    client = Mock()
    client.universes.get.return_value = {"symbol_count": 1, "symbols": ["301639.SZ"]}
    client.instruments.batch.return_value = [
        {
            "symbol": "301639.SZ", "code": stock.symbol, "exchange": stock.exchange,
            "name": stock.name, "ext": {"listing_date": "1970-01-01"},
        },
    ]
    response = Mock()
    response.json.return_value = {
        "success": True,
        "result": {
            "pages": 1,
            "count": 2,
            "data": [
                {"SECUCODE": "301639.SZ", "LISTING_DATE": None},
                {"SECUCODE": "301639.SH", "LISTING_DATE": "2026-12-08 00:00:00"},
            ],
        },
    }
    monkeypatch.setattr(
        requests, "get",
        Mock(return_value=response, side_effect=requests.Timeout if lookup_fails else None),
    )

    assert TickFlowProvider(client=client).list_instruments() == [stock]


def test_tickflow_daily_sync_skips_unverified_listing(monkeypatch, tmp_path):
    unknown = Instrument("301639", "SZ", "新股")
    client = Mock()
    client.universes.get.return_value = {
        "symbol_count": 2,
        "symbols": ["000001.SZ", "301639.SZ"],
    }
    client.instruments.batch.return_value = [
        metadata(SZ),
        {
            "symbol": "301639.SZ", "code": unknown.symbol, "exchange": unknown.exchange,
            "name": unknown.name, "ext": {"listing_date": "1970-01-01"},
        },
    ]
    response = Mock()
    response.json.return_value = {
        "success": True,
        "result": {
            "pages": 1,
            "count": 1,
            "data": [{"SECUCODE": "301639.SZ", "LISTING_DATE": None}],
        },
    }
    monkeypatch.setattr(requests, "get", Mock(return_value=response))
    client.klines.batch.return_value = {"000001.SZ": compact_bar()}
    settings = Settings(
        _env_file=None,
        data_provider="tickflow",
        feishu_webhook_url="https://example.com/webhook",
        db_path=str(tmp_path / "tickflow.db"),
        start_date=DAY.isoformat(),
        data_min_daily_coverage=1.0,
    )
    engine = DataEngine(settings, provider=TickFlowProvider(client=client))

    assert engine.sync_today_bulk(DAY) == 1
    assert client.klines.batch.call_args.args[0] == ["000001.SZ"]


def test_tickflow_back_adjusted_bars_shanghai_day_and_share_volume():
    client = Mock()
    client.klines.batch.return_value = {
        "920002.BJ": compact_bar(),
        "000001.SZ": compact_bar(volume=0),
    }
    provider = TickFlowProvider(client=client)
    rows = [
        row
        for batch in provider.iter_daily_bars([BarRequest(i, DAY) for i in (BJ, SZ)], DAY)
        for row in batch
    ]
    assert [(r.symbol, r.trade_date, r.close, r.volume, r.amount) for r in rows] == [
        ("920002", DAY, 10.0, 2100.0, 34567.8),
        ("000001", DAY, 10.0, 0, 34567.8),
    ]
    args = client.klines.batch.call_args.kwargs
    assert args["adjust"] == "backward"
    assert args["start_time"] == SHANGHAI_MIDNIGHT
    assert args["end_time"] == SHANGHAI_MIDNIGHT + 86400000 - 1


@pytest.mark.parametrize("anchor_forward", [5.0, 2.5])
def test_tickflow_corrects_huawei_design_back_adjustment_on_a_fixed_basis(anchor_forward):
    stock = Instrument("920427", "BJ", "华维设计", date(2021, 2, 5))

    def reply(symbols, *, adjust, start_time, **params):
        assert symbols == ["920427.BJ"]
        if start_time == SHANGHAI_MIDNIGHT:
            close = {"backward": -30, "forward": 2 * anchor_forward, "none": 12}[adjust]
            return {symbols[0]: compact_bar(close=close)}
        table = compact_bar(close=anchor_forward if adjust == "forward" else 10)
        table["timestamp"] = [start_time]
        return {symbols[0]: table}

    client = Mock()
    client.klines.batch.side_effect = reply
    provider = TickFlowProvider(client=client)
    batches = provider.iter_daily_bars([BarRequest(stock, DAY)], DAY)
    [bar] = [bar for batch in batches for bar in batch]
    assert (bar.close, bar.volume, bar.amount) == (20, 2100, 34567.8)


def test_tickflow_partial_response_retries_only_missing_symbol():
    client = Mock()
    client.klines.batch.side_effect = [{"600000.SH": compact_bar()}, {"920002.BJ": compact_bar()}]
    provider = TickFlowProvider(client=client)
    batches = provider.iter_daily_bars([BarRequest(SH, DAY), BarRequest(BJ, DAY)], DAY)
    assert {row.symbol for batch in batches for row in batch} == {"600000", "920002"}
    assert client.klines.batch.call_args_list[1].args[0] == ["920002.BJ"]


def test_tickflow_partial_and_network_failures_share_the_same_three_attempts():
    client = Mock()
    client.klines.batch.side_effect = [
        {"600000.SH": compact_bar()},
        TimeoutError(),
        TimeoutError(),
        {"920002.BJ": compact_bar()},
    ]
    provider = TickFlowProvider(client=client)
    batches = provider.iter_daily_bars([BarRequest(SH, DAY), BarRequest(BJ, DAY)], DAY)
    assert [row.symbol for row in next(batches)] == ["600000"]
    with pytest.raises(ProviderRetriesExhausted):
        list(batches)
    assert client.klines.batch.call_count == 3


def test_tickflow_does_not_advance_past_omitted_stock_in_historical_window():
    client = Mock()

    def reply(symbols, **params):
        if "600000.SH" in symbols and params["start_time"] == SHANGHAI_MIDNIGHT:
            return {"600000.SH": compact_bar()}
        return {}

    client.klines.batch.side_effect = reply
    provider = TickFlowProvider(client=client)
    batches = provider.iter_daily_bars([BarRequest(i, DAY) for i in (SH, BJ)], date(2028, 1, 1))
    assert [row.symbol for row in next(batches)] == ["600000"]
    with pytest.raises(ProviderRetriesExhausted, match="920002.BJ"):
        list(batches)
    assert client.klines.batch.call_count == 3
    assert {c.kwargs["start_time"] for c in client.klines.batch.call_args_list} == {
        SHANGHAI_MIDNIGHT
    }


@pytest.mark.parametrize(
    "corruption", ["unexpected_symbol", "bad_date", "truncated_column", "bad_volume"]
)
def test_tickflow_rejects_corrupt_batches(corruption):
    client = Mock()
    row = compact_bar()
    symbol = "600000.SH"
    if corruption == "unexpected_symbol":
        symbol = "000001.SZ"
    elif corruption == "bad_date":
        row["timestamp"] = [SHANGHAI_MIDNIGHT - 86400000]
    elif corruption == "truncated_column":
        row["amount"] = []
    else:
        row["volume"] = ["unknown"]
    client.klines.batch.return_value = {symbol: row}
    with pytest.raises(ProviderError):
        list(TickFlowProvider(client=client).iter_daily_bars([BarRequest(SH, DAY)], DAY))


def test_tickflow_market_cap_from_unadjusted_close_and_float_shares():
    client = Mock()
    client.instruments.batch.return_value = [metadata(BJ, 123456)]
    client.klines.batch.return_value = {"920002.BJ": compact_bar(close=44)}
    assert TickFlowProvider(client=client).get_circulating_market_caps([BJ], DAY) == {
        "920002": 44 * 123456,
    }
    assert client.klines.batch.call_args.kwargs["adjust"] == "none"


@pytest.mark.parametrize(
    "status,expected_attempts,error",
    [
        (403, 1, ProviderAccessDenied),
        (429, 3, ProviderRetriesExhausted),
    ],
)
def test_tickflow_explicit_denial_and_rate_limit(status, expected_attempts, error):
    client = Mock()
    exc = RuntimeError("upstream")
    exc.status_code = status
    client.universes.get.side_effect = exc
    with pytest.raises(error):
        TickFlowProvider(client=client).list_instruments()
    assert client.universes.get.call_count == expected_attempts


def test_tickflow_skips_rate_limit_wait_beyond_source_budget():
    client = Mock()
    exc = RuntimeError("upstream")
    exc.status_code = 429
    client.universes.get.side_effect = exc
    with provider_deadline(monotonic() + 2), pytest.raises(ProviderRetriesExhausted):
        TickFlowProvider(client=client).list_instruments()
    assert client.universes.get.call_count == 1


def test_tickflow_malformed_metadata_classified_as_provider_failure():
    client = Mock()
    client.universes.get.return_value = {"symbol_count": 1, "symbols": ["920002.BJ"]}
    client.instruments.batch.return_value = [{"symbol": "920002.BJ"}]
    with pytest.raises(ProviderRetriesExhausted):
        TickFlowProvider(client=client).list_instruments()


def test_akshare_bad_date_classified_as_provider_failure():
    client = Mock()
    client.stock_zh_a_daily.return_value = pd.DataFrame([{"date": "unexpected"}])
    with pytest.raises(ProviderRetriesExhausted):
        list(AkShareProvider(client=client).iter_daily_bars([BarRequest(SZ, DAY)], DAY))


def ak_roster(instrument):
    keys = (
        ("A股代码", "A股简称", "A股上市日期")
        if instrument == SZ
        else ("证券代码", "证券简称", "上市日期")
    )
    return pd.DataFrame(
        [dict(zip(keys, (instrument.symbol, instrument.name, instrument.listed_on)))]
    )


def test_akshare_exchange_lists_retry_only_failed_market():
    client = Mock()
    star = Instrument("688001", "SH", "华兴源创", date(2019, 7, 22))
    client.stock_info_sh_name_code.side_effect = [ak_roster(SH), ak_roster(star)]
    client.stock_info_sz_name_code.return_value = ak_roster(SZ)
    client.stock_info_bj_name_code.side_effect = [requests.Timeout(), ak_roster(BJ)]
    result = AkShareProvider(client=client).list_instruments()
    assert set(result) == {SH, SZ, BJ, star}
    assert client.stock_info_sh_name_code.call_args_list == [
        call(symbol="主板A股"),
        call(symbol="科创板"),
    ]
    assert client.stock_info_bj_name_code.call_count == 2


def test_akshare_exchange_lists_do_not_accept_missing_exchange():
    client = Mock()
    client.stock_info_sh_name_code.return_value = pd.DataFrame()
    with pytest.raises(ProviderError):
        AkShareProvider(client=client).list_instruments()


def test_akshare_real_sina_entry_point_sets_request_timeout_and_classifies_http(monkeypatch):
    response = requests.Response()
    response.status_code = 403
    transport = Mock(return_value=response)
    monkeypatch.setattr(requests.Session, "request", transport)
    with pytest.raises(ProviderAccessDenied):
        AkShareProvider().trading_days(DAY, DAY)
    assert transport.call_count == 1
    assert transport.call_args.kwargs["timeout"] == 15


def test_akshare_returns_explicit_suspension_for_engine_coverage():
    client = Mock()
    client.stock_zh_a_daily.return_value = pd.DataFrame(
        [
            dict(date=DAY, open=10, high=10, low=10, close=10, volume=0, amount=0),
        ]
    )
    batches = AkShareProvider(client=client).iter_daily_bars([BarRequest(SZ, DAY)], DAY)
    assert [(row.symbol, row.volume) for batch in batches for row in batch] == [("000001", 0)]


@pytest.mark.parametrize("instrument", [SH, SZ, BJ])
def test_akshare_hfq_and_unadjusted_market_cap(instrument):
    client = Mock()
    daily = {
        "date": DAY,
        "open": 91,
        "high": 93,
        "low": 88,
        "close": 90,
        "volume": 4123,
        "amount": 53001.0,
        "outstanding_share": 9999,
    }
    client.stock_zh_a_daily.side_effect = [
        pd.DataFrame([daily]),
        pd.DataFrame([{**daily, "close": 32.5, "outstanding_share": 12345}]),
    ]
    provider = AkShareProvider(client=client)
    rows = [
        row
        for batch in provider.iter_daily_bars([BarRequest(instrument, DAY)], DAY)
        for row in batch
    ]
    assert [(r.symbol, r.trade_date, r.close, r.volume, r.amount) for r in rows] == [
        (instrument.symbol, DAY, 90, 4123, 53001.0),
    ]
    assert provider.get_circulating_market_caps([instrument], DAY) == {
        instrument.symbol: 32.5 * 12345
    }
    kwargs = dict(
        symbol=f"{instrument.exchange.lower()}{instrument.symbol}",
        start_date="20261207",
        end_date="20261207",
    )
    assert client.stock_zh_a_daily.call_args_list == [
        call(**kwargs, adjust="hfq"),
        call(**kwargs, adjust=""),
    ]


def test_akshare_calendar_bounds_and_successful_empty_kline():
    client = Mock()
    client.tool_trade_date_hist_sina.return_value = pd.DataFrame(
        {
            "trade_date": [date(2026, 12, 4), DAY, date(2026, 12, 8)],
        }
    )
    client.stock_zh_a_daily.return_value = pd.DataFrame()
    provider = AkShareProvider(client=client)
    assert provider.trading_days(date(2026, 12, 5), DAY) == {DAY}
    assert provider.trading_days(date(2027, 1, 4), date(2027, 1, 4)) is None
    assert not any(provider.iter_daily_bars([BarRequest(SZ, DAY)], DAY))
