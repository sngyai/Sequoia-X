"""Choose a ready source before dispatching any market-dependent strategies."""

import sqlite3
from datetime import date, timedelta
from time import monotonic

from sequoia_x.core.config import DataProvider, Settings
from sequoia_x.core.logger import get_logger
from sequoia_x.data.engine import A_SHARE_CLOSE, DataEngine, shanghai_now
from sequoia_x.data.providers import public_trading_days
from sequoia_x.data.providers.base import (
    ProviderAccessDenied,
    ProviderError,
    provider_deadline,
    remaining_provider_time,
)

logger = get_logger(__name__)


def select_daily_engine(
    settings: Settings, target: date | None = None, *, only: DataProvider | None = None
) -> DataEngine | None:
    before_close = False
    if target is None:
        now = shanghai_now()
        before_close = now.time() < A_SHARE_CLOSE
        target = now.date()
        if before_close:
            target -= timedelta(days=1)
            if target.weekday() >= 5:
                target -= timedelta(days=target.weekday() - 4)
    if not before_close and target.weekday() >= 5:
        logger.info("%s 休市，跳过行情任务", target)
        return None

    calendar_start = target - timedelta(days=30) if before_close else target
    sources = settings.provider_order() if only is None else [only]
    overall_deadline = monotonic() + settings.data_run_timeout_seconds
    failures: list[str] = []
    calendar = None
    calendar_fallback_tried = False
    for index, source in enumerate(sources):
        started = monotonic()
        if started >= overall_deadline:
            failures.append("已达到行情运行时间预算")
            break
        deadline = min(started + settings.data_provider_timeout_seconds, overall_deadline)
        try:
            with provider_deadline(deadline):
                engine = DataEngine(settings, source)
                if calendar is None:
                    try:
                        calendar = engine.trading_days(calendar_start, target)
                    except ProviderAccessDenied:
                        raise
                    except ProviderError as exc:
                        remaining_provider_time(1)
                        logger.warning("%s 交易日历暂不可用：%s", source, exc)
                    if calendar is None and not calendar_fallback_tried:
                        calendar_fallback_tried = True
                        try:
                            calendar = public_trading_days(calendar_start, target)
                        except ProviderError as exc:
                            remaining_provider_time(1)
                            logger.warning("备用交易日历暂不可用：%s", exc)
                if before_close and calendar:
                    target = max(calendar)
                elif calendar is not None and target not in calendar:
                    logger.info("%s 休市，跳过行情任务", target)
                    return None
                if not engine.has_history(target, 120 if index else 1):
                    raise ProviderError("历史行情尚未回填，请先执行 --backfill")
                if index:
                    engine.check_history(target - timedelta(days=1), sessions=120)

                written = engine.sync_today_bulk(target, deadline=deadline)
                if only is None:
                    engine.check_history(target)
                remaining_provider_time(1)
                logger.info("%s 使用 %s，写入 %d 条行情", target, source, written)
                return engine
        except (ProviderError, sqlite3.Error, OSError) as exc:
            logger.warning("%s %s 不可用：%s", target, source, exc)
            failures.append(f"{source}: {exc}")
    raise ProviderError(f"{target} 没有可用的行情源 ({' | '.join(failures)})")
