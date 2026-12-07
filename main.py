"""Sequoia-X V2 market data collection, screening and notification."""

import argparse
import sys
from importlib.util import find_spec

from dotenv import load_dotenv

from sequoia_x.core.config import DATA_PROVIDERS, Settings, get_settings
from sequoia_x.core.logger import get_logger
from sequoia_x.data.engine import DataEngine, shanghai_today
from sequoia_x.data.providers.base import ProviderError
from sequoia_x.data.selection import select_daily_engine
from sequoia_x.notify.feishu import FeishuNotifier
from sequoia_x.strategy.base import BaseStrategy
from sequoia_x.strategy.high_tight_flag import HighTightFlagStrategy
from sequoia_x.strategy.limit_up_shakeout import LimitUpShakeoutStrategy
from sequoia_x.strategy.ma_volume import MaVolumeStrategy
from sequoia_x.strategy.private_placement import PrivatePlacementStrategy
from sequoia_x.strategy.rps_breakout import RpsBreakoutStrategy
from sequoia_x.strategy.turtle_trade import TurtleTradeStrategy
from sequoia_x.strategy.uptrend_limit_down import UptrendLimitDownStrategy

logger = get_logger(__name__)


def _notify(strategy: BaseStrategy, notifier: FeishuNotifier) -> None:
    name = type(strategy).__name__
    selected = strategy.run()
    logger.info("%s 选出 %d 只股票", name, len(selected))
    if selected:
        notifier.send(symbols=selected, strategy_name=name, webhook_key=strategy.webhook_key)


def _run_daily(settings: Settings) -> None:
    target = shanghai_today()
    engine = None
    market_error = None
    try:
        engine = select_daily_engine(settings, target)
    except ProviderError as exc:
        market_error = exc

    if engine is not None:
        notifier = FeishuNotifier(settings, engine=engine)
        for strategy in (
            MaVolumeStrategy, TurtleTradeStrategy, HighTightFlagStrategy,
            LimitUpShakeoutStrategy, UptrendLimitDownStrategy, RpsBreakoutStrategy,
        ):
            _notify(strategy(engine=engine, settings=settings), notifier)

    _notify(
        PrivatePlacementStrategy(engine=engine, settings=settings),
        FeishuNotifier(settings, engine=engine, show_market_source=False),
    )
    if market_error is not None:
        raise market_error


def main() -> None:
    parser = argparse.ArgumentParser(description="Sequoia-X V2 选股系统")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--backfill", action="store_true", help="回填指定行情源的历史日 K")
    modes.add_argument("--sync-only", action="store_true", help="仅更新指定行情源的数据库")
    parser.add_argument("--data-provider", choices=DATA_PROVIDERS, help="覆盖回填或仅同步时的行情源")
    args = parser.parse_args()
    if args.data_provider is not None and not (args.backfill or args.sync_only):
        parser.error("--data-provider 只能和 --backfill 或 --sync-only 一起使用")

    try:
        load_dotenv()
        settings = get_settings()
        logger.info("Sequoia-X V2 启动")
        if args.backfill or args.sync_only:
            source = settings.data_provider if args.data_provider is None else args.data_provider
            enabled = [source]
        else:
            source = settings.data_provider
            enabled = settings.provider_order()

        if "tushare" in enabled:
            settings.require_tushare_token()
        if "tickflow" in enabled and find_spec("tickflow") is None:
            raise ValueError("缺少 TickFlow 依赖，请运行 uv sync --locked")

        if args.backfill:
            engine = DataEngine(settings, args.data_provider)
            count = engine.backfill()
            logger.info("Sequoia-X V2 回填模式运行完成，写入 %d 条行情", count)
            return
        if args.sync_only:
            select_daily_engine(settings, shanghai_today(), only=source)
            return

        _run_daily(settings)
    except Exception:
        logger.exception("主流程发生未捕获异常，程序终止")
        sys.exit(1)

    logger.info("Sequoia-X V2 运行完成")


if __name__ == "__main__":
    main()
