import sqlite3
from datetime import date, datetime, timedelta
from unittest.mock import Mock

import pytest

from sequoia_x.core.config import Settings
from sequoia_x.data.engine import DataEngine
from sequoia_x.data.providers.base import (
    DailyBar,
    Instrument,
    ProviderAccessDenied,
    ProviderError,
    ProviderRetriesExhausted,
)
from sequoia_x.data.selection import select_daily_engine

DAY = date(2026, 12, 7)


class FakeEngine:
    def __init__(self, source, events, *, error=None, warm=True, open_day=True):
        self.source = source
        self.events = events
        self.error = error
        self.warm = warm
        self.open_day = open_day

    def has_history(self, day, sessions) -> bool:
        return self.warm

    def trading_days(self, start, end):
        return {end} if self.open_day else set()

    def sync_today_bulk(self, day, *, deadline):
        self.events.append(self.source)
        if self.error:
            raise self.error
        return 20

    def check_history(self, day, sessions=121) -> None:
        pass


def test_rejected_source_skips_cold_backup_and_selects_ready_source(monkeypatch) -> None:
    events = []
    sources = {
        "baostock": FakeEngine("baostock", events, error=ProviderAccessDenied("IP 被限制")),
        "tickflow": FakeEngine("tickflow", events, warm=False),
        "akshare": FakeEngine("akshare", events),
    }
    monkeypatch.setattr(
        "sequoia_x.data.selection.DataEngine", lambda settings, source: sources[source]
    )
    settings = Settings(
        _env_file=None, data_provider="baostock", data_provider_fallbacks=["tickflow", "akshare"],
        feishu_webhook_url="https://example.invalid",
    )

    assert select_daily_engine(settings, DAY) is sources["akshare"]
    assert events == ["baostock", "akshare"]
    sources["baostock"].error = None
    assert select_daily_engine(settings, DAY) is sources["baostock"]
    assert events == ["baostock", "akshare", "baostock"]


def test_no_remaining_source_reports_failure(monkeypatch) -> None:
    events = []
    engine = FakeEngine("baostock", events, error=ProviderError("没有当日行情"))
    monkeypatch.setattr("sequoia_x.data.selection.DataEngine", lambda *_: engine)
    settings = Settings(
        _env_file=None, data_provider="baostock", feishu_webhook_url="https://example.invalid",
    )

    with pytest.raises(ProviderError, match="没有可用的行情源"):
        select_daily_engine(settings, DAY)


def test_non_trading_day_does_not_sync(monkeypatch) -> None:
    events = []
    engine = FakeEngine("baostock", events, open_day=False)
    monkeypatch.setattr("sequoia_x.data.selection.DataEngine", lambda *_: engine)
    settings = Settings(
        _env_file=None, data_provider="baostock", feishu_webhook_url="https://example.invalid",
    )

    assert select_daily_engine(settings, DAY) is None
    assert events == []


def test_single_source_also_requires_strategy_history(monkeypatch) -> None:
    class ShortHistory(FakeEngine):
        def check_history(self, day, sessions=121) -> None:
            raise ProviderError("历史不足")

    monkeypatch.setattr(
        "sequoia_x.data.selection.DataEngine", lambda *_: ShortHistory("baostock", [])
    )
    settings = Settings(
        _env_file=None, data_provider="baostock", feishu_webhook_url="https://example.invalid",
    )

    with pytest.raises(ProviderError, match="历史不足"):
        select_daily_engine(settings, DAY)


def test_budget_expired_after_sync_rejects_source(monkeypatch) -> None:
    class SlowEngine(FakeEngine):
        def sync_today_bulk(self, day, *, deadline):
            now[0] = 11
            return 10

    now = [0]
    monkeypatch.setattr("sequoia_x.data.selection.monotonic", lambda: now[0])
    monkeypatch.setattr("sequoia_x.data.providers.base.monotonic", lambda: now[0])
    monkeypatch.setattr(
        "sequoia_x.data.selection.DataEngine", lambda *_: SlowEngine("baostock", [])
    )
    settings = Settings(
        _env_file=None, data_provider="baostock",
        data_provider_timeout_seconds=10, feishu_webhook_url="https://example.invalid",
    )

    with pytest.raises(ProviderError, match="时间预算"):
        select_daily_engine(settings, DAY)


def test_auxiliary_calendar_failure_does_not_discard_valid_quotes(monkeypatch) -> None:
    class WithoutCalendar(FakeEngine):
        def trading_days(self, start, end):
            return None

    def public_error(start, end):
        raise ProviderRetriesExhausted("辅助日历请求失败")

    events = []
    engine = WithoutCalendar("tickflow", events)
    monkeypatch.setattr("sequoia_x.data.selection.DataEngine", lambda *_: engine)
    monkeypatch.setattr("sequoia_x.data.selection.public_trading_days", public_error)
    settings = Settings(_env_file=None, data_provider="tickflow", feishu_webhook_url="https://x")

    assert select_daily_engine(settings, DAY) is engine
    assert events == ["tickflow"]


@pytest.mark.parametrize(
    ("now", "published"),
    [
        (datetime(2026, 12, 8, 2, 47), date(2026, 12, 7)),
        (datetime(2026, 12, 7, 14, 59), date(2026, 12, 4)),
        (datetime(2026, 10, 8, 9), date(2026, 9, 30)),
    ],
)
def test_automatic_selection_before_close_uses_last_session(monkeypatch, now, published):
    class Market(FakeEngine):
        def trading_days(self, start, end):
            return {day for day in (published, now.date()) if start <= day <= end}

        def sync_today_bulk(self, day, *, deadline):
            self.events.append(day)
            return 1

    class ShanghaiClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.replace(tzinfo=tz)

    engine = Market("baostock", [])
    monkeypatch.setattr("sequoia_x.data.engine.datetime", ShanghaiClock)
    monkeypatch.setattr("sequoia_x.data.selection.DataEngine", lambda *_: engine)
    settings = Settings(_env_file=None, data_provider="baostock", feishu_webhook_url="")

    assert select_daily_engine(settings) is engine
    assert engine.events == [published]


def test_automatic_selection_after_close_keeps_today_when_quotes_missing(monkeypatch):
    class ShanghaiClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 8, 15, 0, tzinfo=tz)

    class Market(FakeEngine):
        def sync_today_bulk(self, day, *, deadline):
            assert day == date(2026, 12, 8)
            raise ProviderError("没有当日行情")

    monkeypatch.setattr("sequoia_x.data.engine.datetime", ShanghaiClock)
    monkeypatch.setattr("sequoia_x.data.selection.DataEngine", lambda *_: Market("baostock", []))
    settings = Settings(_env_file=None, data_provider="baostock", feishu_webhook_url="")

    with pytest.raises(ProviderError, match="2026-12-08.*没有当日行情"):
        select_daily_engine(settings)


@pytest.mark.parametrize("closed", [date(2026, 10, 7), date(2026, 12, 12)])
def test_automatic_selection_after_close_skips_closed_day(monkeypatch, closed):
    engine = FakeEngine("baostock", [], open_day=False)
    monkeypatch.setattr(
        "sequoia_x.data.selection.shanghai_now",
        lambda: datetime.combine(closed, datetime.min.time()).replace(hour=19),
    )
    monkeypatch.setattr("sequoia_x.data.selection.DataEngine", lambda *_: engine)
    settings = Settings(_env_file=None, data_provider="baostock", feishu_webhook_url="")

    assert select_daily_engine(settings) is None
    assert engine.events == []


@pytest.mark.parametrize("source", ["baostock", "akshare", "tushare", "tickflow"])
def test_all_sources_reach_the_same_strategy_and_card_path(tmp_path, monkeypatch, source) -> None:
    import main

    market = Mock()
    market.list_instruments.return_value = [Instrument("000001", "SZ", "平安银行")]
    market.trading_days.return_value = {DAY}
    market.iter_daily_bars.side_effect = lambda _requests, _end: iter([
        [DailyBar("000001", DAY, 10, 10, 10, 10, 100, 1000)]
    ])
    settings = Settings(
        _env_file=None, db_path=str(tmp_path / f"{source}.db"), data_provider=source,
        tushare_token="mock-only", feishu_webhook_url="https://example.invalid",
    )
    engine = DataEngine(settings, source, provider=market)
    with sqlite3.connect(engine.db_path) as conn:
        conn.executemany(
            "INSERT INTO stock_daily "
            "(symbol, date, open, high, low, close, volume, turnover) "
            "VALUES ('000001', ?, 10, 10, 10, 10, 100, 1000)",
            [(str(DAY - timedelta(days=n)),) for n in range(1, 121)],
        )

    cards = []

    def capture(notifier, *, symbols, strategy_name, webhook_key):
        cards.append(notifier._build_card(symbols, strategy_name))

    class ShanghaiClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 8, 2, 47, tzinfo=tz)

    monkeypatch.setattr("sequoia_x.data.selection.DataEngine", lambda *_: engine)
    monkeypatch.setattr("sequoia_x.data.engine.datetime", ShanghaiClock)
    monkeypatch.setattr(main.PrivatePlacementStrategy, "run", lambda self: [])
    monkeypatch.setattr(main.FeishuNotifier, "send", capture)

    main._run_daily(settings)

    assert len(cards) == 1
    elements = cards[0]["card"]["elements"]
    assert "2026-12-07" in elements[0]["text"]["content"]
    assert f"**行情源：** {source}" in elements[0]["text"]["content"]
    assert "[平安银行]" in elements[-1]["text"]["content"]
