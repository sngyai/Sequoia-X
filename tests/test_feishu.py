"""飞书通知属性测试。"""

import json
import logging
from unittest.mock import MagicMock, patch

import pytest
from hypothesis import given, settings as h_settings
from hypothesis import strategies as st

from sequoia_x.core.config import Settings
from sequoia_x.data.providers.base import Instrument
from sequoia_x.notify.feishu import FeishuNotifier


def make_settings(webhook_url: str = "https://example.com/default") -> Settings:
    return Settings(
        data_provider="baostock",
        db_path="data/test.db",
        start_date="2024-01-01",
        feishu_webhook_url=webhook_url,
    )


@pytest.fixture
def without_stock_name_lookup():
    with patch.object(FeishuNotifier, "_get_stock_names", return_value={}):
        yield


@pytest.mark.parametrize(
    ("login_error_code", "expected_codes", "expected_first_name"),
    [
        ("0", "sh603991,sh688551", "金螳螂"),
        ("10002007", "sz002081,sh603991,sh688551", "金 螳 螂"),
    ],
)
def test_card_fills_missing_stock_names(
    login_error_code: str, expected_codes: str, expected_first_name: str
) -> None:
    baostock_name = MagicMock(error_code="0")
    baostock_name.next.side_effect = [True, False]
    baostock_name.get_row_data.return_value = [
        "sz.002081", "金螳螂", "2006-11-20", "", "1", "1"
    ]
    no_name = MagicMock(error_code="0")
    no_name.next.return_value = False
    first_result = baostock_name if login_error_code == "0" else no_name
    quotes = (
        'var hq_str_sz002081="金 螳 螂,4.36,4.48";\n'
        'var hq_str_sh603991="领先股份,32.30,32.00";\n'
        'var hq_str_sh688551="科威尔,40.10,39.88";\n'
    ).encode("gb18030")
    notifier = FeishuNotifier(make_settings())

    with (
        patch("baostock.login", return_value=MagicMock(error_code=login_error_code)),
        patch("baostock.query_stock_basic", side_effect=[first_result, no_name, no_name]),
        patch("baostock.logout"),
        patch("requests.get", return_value=MagicMock(content=quotes)) as get_quotes,
    ):
        card = notifier._build_card(["002081", "603991", "688551"], "UptrendLimitDownStrategy")

    links = card["card"]["elements"][-1]["text"]["content"]
    assert f"[{expected_first_name}](https://xueqiu.com/S/SZ002081)" in links
    assert "[领先股份](https://xueqiu.com/S/SH603991)" in links
    assert "[科威尔](https://xueqiu.com/S/SH688551)" in links
    assert get_quotes.call_args.args[0] == f"https://hq.sinajs.cn/list={expected_codes}"


def test_card_shows_active_provider_and_uses_its_instrument_metadata() -> None:
    from datetime import date

    engine = MagicMock(source="tickflow", trade_date=date(2026, 12, 7))
    engine.get_instrument.return_value = Instrument("920002", "BJ", "万达轴承")
    notifier = FeishuNotifier(make_settings(), engine=engine)

    with patch("baostock.login") as login, patch("requests.get") as fetch:
        card = notifier._build_card(["920002"], "TurtleTradeStrategy")

    entries = card["card"]["elements"]
    assert "**日期：** 2026-12-07" in entries[0]["text"]["content"]
    assert "**行情源：** tickflow" in entries[0]["text"]["content"]
    assert "[万达轴承](https://xueqiu.com/S/BJ920002)" in entries[-1]["text"]["content"]
    login.assert_not_called()
    fetch.assert_not_called()


# Feature: sequoia-x-v2, Property 10: 飞书通知包含所有选股结果
@pytest.mark.usefixtures("without_stock_name_lookup")
@given(
    symbols=st.lists(
        st.text(min_size=6, max_size=6, alphabet="0123456789"),
        min_size=1, max_size=10, unique=True,
    )
)
@h_settings(max_examples=50)
def test_notification_contains_all_symbols(symbols: list[str]) -> None:
    """属性 10：send() 发出的请求体应包含所有 symbol。"""
    settings = make_settings()
    notifier = FeishuNotifier(settings)

    with patch("requests.post") as mock_post:
        mock_post.return_value = MagicMock(status_code=200)
        notifier.send(symbols=symbols, strategy_name="TestStrategy")

    call_args = mock_post.call_args
    body = json.loads(call_args.kwargs.get("data") or call_args.args[1] if len(call_args.args) > 1 else call_args.kwargs["data"])
    card_text = json.dumps(body)
    for symbol in symbols:
        assert symbol in card_text


# Feature: sequoia-x-v2, Property 11: 飞书通知使用 ConfigManager 中的 Webhook URL
@pytest.mark.usefixtures("without_stock_name_lookup")
@given(
    webhook_url=st.from_regex(r"https://open\.feishu\.cn/open-apis/bot/v2/hook/[a-z0-9\-]{8,36}", fullmatch=True)
)
@h_settings(max_examples=50)
def test_notification_uses_config_url(webhook_url: str) -> None:
    """属性 11：send() 发出的 HTTP 请求目标 URL 应等于 settings.feishu_webhook_url。"""
    settings = make_settings(webhook_url=webhook_url)
    notifier = FeishuNotifier(settings)

    with patch("requests.post") as mock_post:
        mock_post.return_value = MagicMock(status_code=200)
        notifier.send(symbols=["000001"], strategy_name="Test", webhook_key="default")

    called_url = mock_post.call_args.args[0] if mock_post.call_args.args else mock_post.call_args.kwargs.get("url")
    assert called_url == webhook_url


# Feature: sequoia-x-v2, Property 12: HTTP 失败时记录 ERROR 日志
@pytest.mark.usefixtures("without_stock_name_lookup")
@given(status_code=st.integers(min_value=400, max_value=599))
@h_settings(max_examples=50)
def test_http_failure_logs_error(status_code: int) -> None:
    """属性 12：非 200 响应时，send() 应记录 ERROR 级别日志，不抛出异常。"""
    import logging as _logging
    import sequoia_x.notify.feishu as feishu_module

    settings = make_settings()
    notifier = FeishuNotifier(settings)

    # feishu logger 设置了 propagate=False，需直接在其上挂 handler
    feishu_logger = _logging.getLogger(feishu_module.__name__)
    log_records: list[_logging.LogRecord] = []

    class _ListHandler(_logging.Handler):
        def emit(self, record: _logging.LogRecord) -> None:
            log_records.append(record)

    handler = _ListHandler(_logging.ERROR)
    feishu_logger.addHandler(handler)
    try:
        with patch("requests.post") as mock_post:
            mock_post.return_value = MagicMock(status_code=status_code, text="error")
            notifier.send(symbols=["000001"], strategy_name="Test")
    finally:
        feishu_logger.removeHandler(handler)

    assert any(r.levelno == _logging.ERROR for r in log_records)
