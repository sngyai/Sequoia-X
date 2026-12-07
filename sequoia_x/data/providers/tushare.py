"""Tushare Pro 官方 HTTPS 行情接口。"""

from collections.abc import Iterator
from datetime import date, datetime
from math import isfinite

import requests

from .base import (
    BarRequest,
    DailyBar,
    Instrument,
    ProviderAccessDenied,
    ProviderError,
    remaining_provider_time,
)


def _date(value: str) -> date:
    try:
        return datetime.strptime(value, "%Y%m%d").date()
    except (TypeError, ValueError):
        raise ProviderError("Tushare 日期无效") from None


def _number(value: object) -> float:
    try:
        number = float(value)
    except (ValueError, TypeError, OverflowError):
        raise ProviderError("Tushare 行情数值无效") from None
    if not isfinite(number) or number < 0:
        raise ProviderError("Tushare 行情数值无效")
    return number


class TushareProvider:
    def __init__(self, token: str):
        if not token or not token.strip():
            raise ProviderAccessDenied("请配置 TUSHARE_TOKEN")
        self._token = token

    def _query(self, api: str, fields: str, **params: str) -> list[dict]:
        budget = remaining_provider_time(25)
        connect_timeout = min(5, budget / 2)
        try:
            response = requests.post(
                "https://api.tushare.pro",
                json={"api_name": api, "token": self._token, "params": params, "fields": fields},
                timeout=(connect_timeout, budget - connect_timeout),
                allow_redirects=False,
            )
        except requests.RequestException:
            raise ProviderError(f"Tushare {api} 网络请求失败") from None
        if response.status_code in (401, 403):
            raise ProviderAccessDenied(f"Tushare {api} 拒绝访问")
        if response.status_code != 200:
            raise ProviderError(f"Tushare {api} HTTP {response.status_code}")
        try:
            payload = response.json()
        except ValueError:
            raise ProviderError(f"Tushare {api} 响应格式无效") from None
        if not isinstance(payload, dict):
            raise ProviderError(f"Tushare {api} 响应格式无效")
        code = payload.get("code")
        if code != 0:
            message = str(payload.get("msg", "")).lower()
            if any(word in message for word in ("频次", "频率", "每分钟", "每小时", "每天最多", "rate limit")):
                raise ProviderError(f"Tushare {api} 超过调用频率")
            if code == 2002 or any(word in message for word in ("权限", "token", "黑名单", "禁止访问", "封禁")):
                raise ProviderAccessDenied(f"Tushare {api} 拒绝访问")
            raise ProviderError(f"Tushare {api} 业务请求失败")
        data = payload.get("data")
        if not isinstance(data, dict):
            raise ProviderError(f"Tushare {api} 缺少返回数据")
        columns, rows = data.get("fields"), data.get("items")
        expected = fields.split(",")
        if (not isinstance(rows, list) or not isinstance(columns, list)
                or len(columns) != len(expected) or any(field not in columns for field in expected)):
            raise ProviderError(f"Tushare {api} 返回字段不完整")
        if len(rows) >= 6000 or data.get("has_more") or payload.get("has_more"):
            raise ProviderError(f"Tushare {api} 达到返回上限或尚有下一页（单次上限按 6000 条检查）")
        if any(not isinstance(row, list) or len(row) != len(columns) for row in rows):
            raise ProviderError(f"Tushare {api} 行数据不完整")
        return [dict(zip(columns, row)) for row in rows]

    def list_instruments(self) -> list[Instrument]:
        rows = self._query("stock_basic", "ts_code,name,list_date", list_status="L")
        if not rows:
            raise ProviderError("Tushare stock_basic 返回空股票列表")
        instruments = []
        for row in rows:
            code = row["ts_code"]
            if not isinstance(code, str):
                raise ProviderError("Tushare 股票代码无效")
            symbol, _, exchange = code.partition(".")
            if len(symbol) != 6 or not symbol.isascii() or not symbol.isdigit() or exchange not in {"SH", "SZ", "BJ"}:
                raise ProviderError("Tushare 股票代码或交易所无效")
            instruments.append(Instrument(symbol, exchange, row["name"], _date(row["list_date"])))
        return instruments

    def trading_days(self, start: date, end: date) -> set[date]:
        if start > end:
            return set()
        rows = self._query(
            "trade_cal", "cal_date,is_open", exchange="SSE",
            start_date=start.strftime("%Y%m%d"), end_date=end.strftime("%Y%m%d"),
        )
        days = {}
        for row in rows:
            day, status = _date(row["cal_date"]), str(row["is_open"])
            if not start <= day <= end or status not in {"0", "1"} or day in days:
                raise ProviderError("Tushare 交易日历数据无效")
            days[day] = status == "1"
        if len(days) != (end - start).days + 1:
            raise ProviderError("Tushare 交易日历不完整")
        return {day for day, is_open in days.items() if is_open}

    def _daily_rows(self, api: str, fields: str, day: date) -> dict[str, dict]:
        date_key = day.strftime("%Y%m%d")
        rows = self._query(api, f"ts_code,trade_date,{fields}", trade_date=date_key)
        result = {}
        for row in rows:
            code = row["ts_code"]
            if row["trade_date"] != date_key or not isinstance(code, str) or code in result:
                raise ProviderError(f"Tushare {api} 日期或股票代码无效")
            result[code] = row
        return result

    def iter_daily_bars(self, requests: list[BarRequest], end_date: date) -> Iterator[list[DailyBar]]:
        if not requests:
            return
        start = min(request.start_date for request in requests)
        for day in sorted(self.trading_days(start, end_date)):
            wanted = {
                f"{req.instrument.symbol}.{req.instrument.exchange}": req.instrument.symbol
                for req in requests if req.start_date <= day
                and (req.instrument.listed_on is None or req.instrument.listed_on <= day)
                and (req.instrument.delisted_on is None or day <= req.instrument.delisted_on)
            }
            if not wanted:
                continue
            prices = self._daily_rows("daily", "open,high,low,close,vol,amount", day)
            if not prices:
                raise ProviderError(f"Tushare {day} 全市场日线为空")
            factors = self._daily_rows("adj_factor", "adj_factor", day)
            bars, missing = [], []
            for code, symbol in wanted.items():
                row = prices.get(code)
                if row is None:
                    continue  # daily 对停牌股票不返回记录
                volume = _number(row["vol"]) * 100
                if volume == 0:
                    bars.append(DailyBar(symbol, day, 0, 0, 0, 0, 0, 0))
                    continue
                factor_row = factors.get(code)
                if factor_row is None or factor_row["adj_factor"] is None:
                    missing.append(symbol)
                    continue
                factor = _number(factor_row["adj_factor"])
                if factor == 0:
                    raise ProviderError(f"Tushare {day} {symbol} 复权因子为零")
                bars.append(DailyBar(
                    symbol, day, *(_number(row[key]) * factor for key in ("open", "high", "low", "close")),
                    volume, _number(row["amount"]) * 1000,
                ))
            if bars:
                yield bars
            if missing:
                raise ProviderError(f"Tushare {day} 有 {len(missing)} 只缺复权因子，含 {','.join(missing[:5])}")

    def get_circulating_market_caps(self, instruments: list[Instrument], trade_date: date) -> dict[str, float]:
        if not instruments:
            return {}
        rows = self._daily_rows("daily_basic", "circ_mv", trade_date)
        caps = {}
        for instrument in instruments:
            row = rows.get(f"{instrument.symbol}.{instrument.exchange}")
            if row is not None and row["circ_mv"] is not None:
                caps[instrument.symbol] = _number(row["circ_mv"]) * 10000
        return caps
