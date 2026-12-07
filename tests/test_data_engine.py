"""数据引擎属性测试。"""

import sqlite3
import tempfile
from datetime import date, datetime
from pathlib import Path

import pandas as pd
from hypothesis import given, settings as h_settings
from hypothesis import strategies as st
import pytest

from sequoia_x.core.config import Settings
from sequoia_x.data.engine import DataEngine
from sequoia_x.data.providers.base import DailyBar, Instrument, ProviderError


def make_engine_in(tmp_dir: str) -> tuple[DataEngine, Settings]:
    """创建使用临时数据库的 DataEngine 实例。"""
    settings = Settings(
        db_path=str(Path(tmp_dir) / "test.db"),
        start_date="2024-01-01",
        feishu_webhook_url="https://example.com/hook",
    )
    engine = DataEngine(settings)
    return engine, settings


# Property 4: (symbol, date) 唯一约束防止重复写入
@given(
    symbol=st.text(min_size=6, max_size=6, alphabet="0123456789"),
    trade_date=st.dates(min_value=date(2024, 1, 1), max_value=date(2025, 12, 31)),
)
@h_settings(max_examples=50, deadline=None)
def test_unique_symbol_date_constraint(symbol: str, trade_date: date) -> None:
    """相同 (symbol, date) 插入两次，数据库中该组合记录数应保持为 1。"""
    with tempfile.TemporaryDirectory() as tmp_dir:
        engine, _ = make_engine_in(tmp_dir)
        row = {
            "symbol": symbol, "date": str(trade_date),
            "open": 10.0, "high": 11.0, "low": 9.0, "close": 10.5,
            "volume": 1000.0, "turnover": 10500.0,
        }
        df = pd.DataFrame([row])
        with sqlite3.connect(engine.db_path) as conn:
            df.to_sql("stock_daily", conn, if_exists="append", index=False, method="multi")
            try:
                df.to_sql("stock_daily", conn, if_exists="append", index=False, method="multi")
            except sqlite3.IntegrityError:
                pass
            count = conn.execute(
                "SELECT COUNT(*) FROM stock_daily WHERE symbol=? AND date=?",
                (symbol, str(trade_date)),
            ).fetchone()[0]
        assert count == 1


def test_old_database_rejects_different_provider(tmp_path) -> None:
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE stock_daily (symbol TEXT, date TEXT)")
        conn.execute("INSERT INTO stock_daily VALUES ('000001', '2026-12-04')")
    settings = Settings(
        _env_file=None, db_path=str(path), data_provider="tickflow",
        feishu_webhook_url="https://example.invalid",
    )

    with pytest.raises(ProviderError, match="baostock"):
        DataEngine(settings, provider=object())

    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT * FROM stock_daily").fetchall() == [("000001", "2026-12-04")]


def test_partial_sync_keeps_existing_bars(tmp_path) -> None:
    target = date(2026, 12, 7)

    class Source:
        def list_instruments(self):
            return [Instrument("000001", "SZ", "平安银行"), Instrument("000002", "SZ", "万科Ａ")]

        def iter_daily_bars(self, requests, end_date):
            assert [r.instrument.symbol for r in requests] == ["000002"]
            yield [DailyBar("000002", target, 10, 10, 10, 10, 1, 10)]

    settings = Settings(
        _env_file=None, db_path=str(tmp_path / "data.db"), feishu_webhook_url="https://example.invalid",
    )
    engine = DataEngine(settings, provider=Source())
    with sqlite3.connect(engine.db_path) as conn:
        conn.execute(
            "INSERT INTO stock_daily (symbol, date, close, volume) VALUES ('000001', ?, 12, 10)",
            (target.isoformat(),),
        )

    assert engine.sync_today_bulk(target) == 1
    assert engine.get_local_symbols() == ["000001", "000002"]


@pytest.mark.parametrize(("hour", "explicit_day"), [(2, None), (15, None), (2, date(2026, 12, 8))])
def test_tickflow_backfill_before_close_defaults_to_previous_day(
    tmp_path, monkeypatch, hour, explicit_day,
) -> None:
    today = date(2026, 12, 8)
    previous_day = date(2026, 12, 7)
    stock = Instrument("000001", "SZ", "平安银行")
    ipo = Instrument("301661", "SZ", "猎奇智能", listed_on=today)

    class ShanghaiClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 8, hour, 22, tzinfo=tz)

    class Source:
        def list_instruments(self):
            return [stock, ipo]

        def iter_daily_bars(self, requests, end_date):
            if end_date == previous_day:
                assert [item.instrument for item in requests] == [stock]
            yield [DailyBar(stock.symbol, previous_day, 10, 10, 10, 10, 1, 10)]

        def trading_days(self, start, end):
            return {today}

    monkeypatch.setattr("sequoia_x.data.engine.datetime", ShanghaiClock)
    settings = Settings(
        _env_file=None, data_provider="tickflow", db_path=str(tmp_path / "data.db"),
        start_date=str(previous_day), feishu_webhook_url="",
    )
    engine = DataEngine(settings, provider=Source())
    if explicit_day is None and hour == 2:
        assert engine.backfill() == 1
        assert engine.backfill() == 0
    else:
        with pytest.raises(ProviderError, match="回填未取到完整行情"):
            engine.backfill(day=explicit_day)


@pytest.mark.parametrize("open_day", [True, False])
def test_empty_backfill_is_only_successful_on_a_known_closed_range(tmp_path, open_day) -> None:
    target = date(2026, 12, 7)

    class Source:
        def list_instruments(self):
            return [Instrument("000001", "SZ", "平安银行")]

        def iter_daily_bars(self, requests, end_date):
            yield []

        def trading_days(self, start, end):
            return {target} if open_day else set()

    settings = Settings(
        _env_file=None, db_path=str(tmp_path / "data.db"), start_date=str(target),
        feishu_webhook_url="https://example.invalid",
    )
    engine = DataEngine(settings, provider=Source())
    if open_day:
        with pytest.raises(ProviderError, match="回填未取到"):
            engine.backfill(day=target)
    else:
        assert engine.backfill(day=target) == 0


def test_daily_coverage_counts_an_explicit_suspension_without_creating_prices(tmp_path) -> None:
    target = date(2026, 12, 7)

    class Source:
        def list_instruments(self):
            return [Instrument("000001", "SZ", "交易"), Instrument("000002", "SZ", "停牌")]

        def iter_daily_bars(self, requests, end_date):
            yield [
                DailyBar("000001", target, 10, 10, 10, 10, 5, 50),
                DailyBar("000002", target, 0, 0, 0, 0, 0, 0),
            ]

    settings = Settings(
        _env_file=None, db_path=str(tmp_path / "data.db"), start_date=str(target),
        data_min_daily_coverage=1, feishu_webhook_url="https://example.invalid",
    )
    engine = DataEngine(settings, provider=Source())

    assert engine.sync_today_bulk(target) == 1
    assert engine.get_local_symbols() == ["000001"]
    assert engine.get_ohlcv("000002").empty

    def updated_bars(requests, end_date):
        assert [r.instrument.symbol for r in requests] == ["000002"]
        yield [DailyBar("000002", target, 11, 11, 11, 11, 5, 55)]

    engine.provider.iter_daily_bars = updated_bars
    assert engine.sync_today_bulk(target) == 1
    assert engine.get_local_symbols() == ["000001", "000002"]
    with sqlite3.connect(engine.db_path) as conn:
        assert conn.execute("SELECT * FROM stock_no_trade").fetchall() == []


def test_backfill_reports_missing_market_data_after_retaining_partial_rows(tmp_path) -> None:
    target = date(2026, 12, 7)

    class Source:
        def list_instruments(self):
            return [Instrument("000001", "SZ", "交易"), Instrument("000002", "SZ", "缺失")]

        def iter_daily_bars(self, requests, end_date):
            yield [DailyBar("000001", target, 10, 10, 10, 10, 5, 50)]

    settings = Settings(
        _env_file=None, db_path=str(tmp_path / "data.db"), start_date=str(target),
        data_min_daily_coverage=1, feishu_webhook_url="https://example.invalid",
    )
    engine = DataEngine(settings, provider=Source())
    with pytest.raises(ProviderError, match="覆盖不足 1/2"):
        engine.backfill(day=target)
    assert engine.get_local_symbols() == ["000001"]


def test_weekend_backfill_with_no_provider_calendar_can_report_zero(tmp_path) -> None:
    target = date(2026, 12, 6)

    class Source:
        def list_instruments(self):
            return [Instrument("000001", "SZ", "交易")]

        def iter_daily_bars(self, requests, end_date):
            yield []

    settings = Settings(
        _env_file=None, db_path=str(tmp_path / "data.db"), start_date="2026-12-05",
        feishu_webhook_url="https://example.invalid",
    )
    assert DataEngine(settings, provider=Source()).backfill(day=target) == 0
