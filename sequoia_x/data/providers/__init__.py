"""Construct a provider only when its market data is needed."""

from datetime import date

from sequoia_x.core.config import DataProvider, Settings
from sequoia_x.data.providers.base import MarketDataProvider


def create_provider(name: DataProvider, settings: Settings) -> MarketDataProvider:
    if name == "baostock":
        from sequoia_x.data.providers.baostock import BaoStockProvider

        return BaoStockProvider()
    if name == "akshare":
        from sequoia_x.data.providers.akshare import AkShareProvider

        return AkShareProvider()
    if name == "tushare":
        from sequoia_x.data.providers.tushare import TushareProvider

        return TushareProvider(settings.require_tushare_token())
    if name == "tickflow":
        from sequoia_x.data.providers.tickflow import TickFlowProvider

        return TickFlowProvider()
    raise ValueError(f"不支持的数据源 {name}")


def public_trading_days(start: date, end: date) -> set[date] | None:
    from sequoia_x.data.providers.akshare import AkShareProvider

    return AkShareProvider().trading_days(start, end)
