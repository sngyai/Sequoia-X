from datetime import date
from unittest.mock import Mock

import pytest

from sequoia_x.data.providers.base import BarRequest, ProviderAccessDenied, ProviderError
from sequoia_x.data.providers.tushare import TushareProvider


DAY = date(2026, 12, 7)


@pytest.fixture
def service(monkeypatch):
    replies = {
        "stock_basic": [
            ["600000.SH", "浦发银行", "19991110"],
            ["000001.SZ", "平安银行", "19910403"],
            ["920001.BJ", "北交所样本", "20240102"],
        ],
        "trade_cal": [["20261207", 1]],
        "daily": [["920001.BJ", "20261207", 5, 6, 4, 5.5, 32.17, 17.123]],
        "adj_factor": [["920001.BJ", "20261207", 2]],
        "daily_basic": [["920001.BJ", "20261207", 123.45]],
    }
    calls = []

    def post(url, *, json, timeout, allow_redirects):
        assert url == "https://api.tushare.pro"
        assert timeout and not allow_redirects
        assert json["token"] == "test-credential"
        calls.append(json)
        rows = replies[json["api_name"]]
        payload = rows if isinstance(rows, dict) else {
            "code": 0, "data": {"fields": json["fields"].split(","), "items": rows}
        }
        return Mock(status_code=200, json=Mock(return_value=payload))

    monkeypatch.setattr("requests.post", post)
    return TushareProvider("test-credential"), replies, calls


def test_market_batch_hfq_and_units(service):
    provider, _, calls = service
    instruments = provider.list_instruments()
    assert [(item.symbol, item.exchange) for item in instruments] == [
        ("600000", "SH"), ("000001", "SZ"), ("920001", "BJ")]
    assert instruments[-1].listed_on == date(2024, 1, 2)
    bars, = provider.iter_daily_bars([BarRequest(item, DAY) for item in instruments], DAY)
    bar, = bars
    assert (bar.symbol, bar.trade_date) == ("920001", DAY)
    assert (bar.open, bar.high, bar.low, bar.close) == (10, 12, 8, 11)
    assert (bar.volume, bar.amount) == pytest.approx((3217, 17123))
    assert provider.get_circulating_market_caps(instruments, DAY) == {"920001": 1234500}
    assert [call["api_name"] for call in calls].count("daily") == 1
    assert [call["api_name"] for call in calls].count("adj_factor") == 1


def test_closed_day_skips_queries(service):
    provider, replies, calls = service
    replies["trade_cal"] = [["20261207", 0]]
    instruments = provider.list_instruments()
    assert list(provider.iter_daily_bars([BarRequest(instruments[0], DAY)], DAY)) == []
    assert [call["api_name"] for call in calls] == ["stock_basic", "trade_cal"]


@pytest.mark.parametrize("endpoint", ["trade_cal", "daily", "adj_factor"])
def test_missing_open_day_data_cannot_complete(service, endpoint):
    provider, replies, _ = service
    instruments = provider.list_instruments()
    replies[endpoint] = []
    with pytest.raises(ProviderError):
        list(provider.iter_daily_bars([BarRequest(instruments[-1], DAY)], DAY))


def test_api_denial_sanitizes_upstream_message(service):
    provider, replies, _ = service
    replies["stock_basic"] = {"code": 2002, "msg": "无权限 test-credential"}
    with pytest.raises(ProviderAccessDenied) as err:
        provider.list_instruments()
    assert "test-credential" not in str(err.value)


def test_rate_limit_is_retryable(service, monkeypatch):
    provider, _, _ = service
    monkeypatch.setattr("requests.post", Mock(return_value=Mock(status_code=429)))
    with pytest.raises(ProviderError) as err:
        provider.list_instruments()
    assert not isinstance(err.value, ProviderAccessDenied)


def test_possible_truncation_fails_closed(service):
    provider, replies, _ = service
    replies["stock_basic"] = replies["stock_basic"][:1] * 6000
    with pytest.raises(ProviderError, match="6000"):
        provider.list_instruments()


def test_missing_factor_preserves_other_symbol_then_reports_gap(service):
    provider, replies, _ = service
    replies["daily"].append(["600000.SH", "20261207", 8, 9, 7, 8, 30, 12])
    instruments = provider.list_instruments()
    batches = provider.iter_daily_bars([BarRequest(item, DAY) for item in instruments], DAY)
    assert [bar.symbol for bar in next(batches)] == ["920001"]
    with pytest.raises(ProviderError, match="600000"):
        next(batches)
