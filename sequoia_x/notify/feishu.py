"""飞书通知模块：将选股结果通过 Webhook 推送至飞书群。"""

import json

import requests

from sequoia_x.core.config import Settings
from sequoia_x.core.logger import get_logger
from sequoia_x.data.engine import DataEngine, shanghai_today
from sequoia_x.data.providers.baostock import baostock_session

logger = get_logger(__name__)


class FeishuNotifier:
    """飞书 Webhook 推送器。

    根据策略的 webhook_key 路由到对应的飞书机器人。
    若 webhook_key 未在 Settings.strategy_webhooks 中配置，
    则 fallback 到 Settings.feishu_webhook_url。
    """

    def __init__(
        self, settings: Settings, *, engine: DataEngine | None = None, show_market_source: bool = True
    ) -> None:
        """
        初始化 FeishuNotifier。

        Args:
            settings: Settings 实例，提供 Webhook URL 配置。
        """
        self.settings = settings
        self.engine = engine
        self.show_market_source = show_market_source

    def _to_xueqiu_code(self, code: str) -> str:
        if self.engine is not None:
            instrument = self.engine.get_instrument(code)
            if instrument is not None:
                return f"{instrument.exchange}{code}"
        if code.startswith("6"):
            return f"SH{code}"
        if code.startswith(("4", "8", "920")):
            return f"BJ{code}"
        return f"SZ{code}"

    @staticmethod
    def _get_baostock_names(symbols: list[str]) -> dict[str, str]:
        names: dict[str, str] = {}
        try:
            with baostock_session() as bs:
                for code in symbols:
                    prefix = "sh" if code.startswith(("6", "9")) else "sz"
                    result = bs.query_stock_basic(code=f"{prefix}.{code}")
                    if result.error_code == "0" and result.next():
                        name = result.get_row_data()[1].strip()
                        if name:
                            names[code] = name
        except Exception as exc:
            logger.warning("BaoStock 查询股票名称出现异常：%s", exc)
        return names

    def _get_stock_names(self, symbols: list[str]) -> dict[str, str]:
        if not symbols:
            return {}

        names: dict[str, str] = {}
        if self.engine is not None:
            for symbol in symbols:
                instrument = self.engine.get_instrument(symbol)
                if instrument is not None and instrument.name:
                    names[symbol] = instrument.name
        elif self.settings.data_provider == "baostock" and self.show_market_source:
            names = self._get_baostock_names(symbols)
        missing = {self._to_xueqiu_code(code).lower(): code for code in symbols if code not in names}
        if not missing:
            return names

        logger.info("缺少 %d 只股票的名称，改查新浪行情", len(missing))
        quote_codes = list(missing)
        batch_size = 100
        for start in range(0, len(quote_codes), batch_size):
            batch = ",".join(quote_codes[start : start + batch_size])
            try:
                response = requests.get(
                    f"https://hq.sinajs.cn/list={batch}",
                    headers={"Referer": "https://finance.sina.com.cn/"},
                    timeout=5,
                )
                response.raise_for_status()
            except requests.RequestException as exc:
                logger.warning("新浪行情查询失败，缺少名称的股票将显示代码：%s", exc)
                break

            for line in response.content.decode("gb18030", errors="replace").splitlines():
                key, _, quote = line.strip().partition('="')
                code = missing.get(key.removeprefix("var hq_str_"))
                name, comma, _ = quote.partition(",")
                if code is not None and comma and name.strip():
                    names[code] = name.strip()
        return names

    def _build_card(self, symbols: list[str], strategy_name: str) -> dict:
        today = shanghai_today()
        source_line = ""
        if self.engine is not None and self.show_market_source:
            if self.engine.trade_date is not None:
                today = self.engine.trade_date
            source_line = f"\n**行情源：** {self.engine.source}"
        names = self._get_stock_names(symbols)

        links: list[str] = []
        for code in symbols:
            xq_code = self._to_xueqiu_code(code)
            name = names.get(code, xq_code)
            links.append(f"[{name}](https://xueqiu.com/S/{xq_code})")

        symbol_text = " ".join(links) if links else "（无选股结果）"

        return {
            "msg_type": "interactive",
            "card": {
                "header": {
                    "title": {
                        "tag": "plain_text",
                        "content": f"📈 Sequoia-X 选股播报 | {strategy_name}",
                    },
                    "template": "blue",
                },
                "elements": [
                    {
                        "tag": "div",
                        "text": {
                            "tag": "lark_md",
                            "content": (
                                f"**日期：** {today}{source_line}\n**策略：** {strategy_name}"
                                f"\n**选股数量：** {len(symbols)}"
                            ),
                        },
                    },
                    {"tag": "hr"},
                    {
                        "tag": "div",
                        "text": {
                            "tag": "lark_md",
                            "content": f"**选股列表：**\n{symbol_text}",
                        },
                    },
                ],
            },
        }

    def send(
        self,
        symbols: list[str],
        strategy_name: str,
        webhook_key: str = "default",
    ) -> None:
        """
        将选股结果格式化为飞书卡片消息并 POST 至对应 Webhook。

        根据 webhook_key 从 Settings 中查找专属 URL；
        若未配置，则 fallback 到 feishu_webhook_url。

        Args:
            symbols: 选股结果代码列表。
            strategy_name: 策略名称，用于卡片标题。
            webhook_key: 策略标识，用于路由到对应飞书机器人。

        Raises:
            不抛出异常，HTTP 失败时记录 ERROR 日志。
        """
        url = self.settings.get_webhook_url(webhook_key)
        payload = self._build_card(symbols, strategy_name)

        try:
            resp = requests.post(
                url,
                data=json.dumps(payload),
                headers={"Content-Type": "application/json"},
                timeout=10,
            )
            # 解析飞书真正的返回体
            resp_json = resp.json()

            # 飞书真正的成功标志是内部的 code == 0
            if resp.status_code != 200 or resp_json.get("code") != 0:
                logger.error(
                    f"飞书推送失败 [{webhook_key}] "
                    f"HTTP状态={resp.status_code} 飞书响应码={resp_json.get('code')}"
                )
            else:
                logger.info(f"飞书推送成功 [{webhook_key}]，共 {len(symbols)} 只股票")

        except requests.RequestException as exc:
            logger.error("飞书推送请求异常 [%s]：%s", webhook_key, type(exc).__name__)
