"""主程序入口属性测试。"""

import multiprocessing
import socket
import sqlite3
import subprocess
import sys
from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from hypothesis import given, settings as h_settings
from hypothesis import strategies as st

# 预先导入 main 模块，避免在 @given 循环中重复导入
import main as main_module
from sequoia_x.core.config import Settings
from sequoia_x.data.engine import DataEngine
from sequoia_x.data.providers.base import DailyBar, Instrument, ProviderError


DAY = date(2026, 12, 7)


# Feature: sequoia-x-v2, Property 13: 主程序异常以非零退出码终止
@given(error_msg=st.text(min_size=1, max_size=100))
@h_settings(max_examples=30, deadline=None)
def test_main_exits_nonzero_on_exception(error_msg: str) -> None:
    """属性 13：main() 中任意未捕获异常应导致 sys.exit(1)。"""
    # patch main 模块中直接引用的 get_settings
    with (
        patch.object(sys, "argv", ["main.py"]),
        patch.object(main_module, "load_dotenv", return_value=False),
        patch.object(main_module, "get_settings", side_effect=RuntimeError(error_msg)),
    ):
        with pytest.raises(SystemExit) as exc_info:
            main_module.main()
        assert exc_info.value.code != 0


@pytest.mark.skipif("forkserver" not in multiprocessing.get_all_start_methods(), reason="需要 forkserver")
def test_import_main_preserves_socket_default_for_forkserver():
    script = """
import multiprocessing
import socket
import main
assert socket.getdefaulttimeout() is None
with multiprocessing.get_context("forkserver").Pool(1) as pool:
    assert pool.apply(abs, (-3,)) == 3
"""
    subprocess.run([sys.executable, "-c", script], check=True, timeout=30)


def test_baostock_sdk_connection_has_its_own_timeout(monkeypatch):
    import baostock.common.contants as constants
    import baostock.common.context as context
    import baostock.util.socketutil as transport
    from sequoia_x.data.providers.baostock import BaoStockProvider

    original_timeout = socket.getdefaulttimeout()
    observed = []

    def inspect_connection(message):
        observed.append((context.default_socket.gettimeout(), socket.getdefaulttimeout()))

    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        host, port = server.getsockname()
        monkeypatch.setattr(constants, "BAOSTOCK_SERVER_IP", host)
        monkeypatch.setattr(constants, "BAOSTOCK_SERVER_PORT", port)
        monkeypatch.setattr(context, "default_socket", None, raising=False)
        monkeypatch.setattr(transport, "send_msg", inspect_connection)
        with pytest.raises(ProviderError, match="登录"):
            BaoStockProvider().list_instruments()
    timeout, global_timeout = observed[0]
    assert 0 < timeout <= 10
    assert global_timeout == socket.getdefaulttimeout() == original_timeout


@pytest.fixture
def backfill_cli(tmp_path, monkeypatch):
    settings = Settings(_env_file=None, data_provider="baostock", db_path=str(tmp_path / "prices.db"),
                        start_date=DAY.isoformat(), feishu_webhook_url="unused")
    monkeypatch.setattr(main_module, "get_settings", lambda: settings)
    monkeypatch.setattr(main_module, "load_dotenv", lambda: False)
    monkeypatch.setattr(sys, "argv", ["main.py", "--backfill"])
    logger = Mock()
    monkeypatch.setattr(main_module, "logger", logger)
    monkeypatch.setattr("sequoia_x.data.engine.sleep", lambda seconds: None)
    monkeypatch.setattr("sequoia_x.data.engine.shanghai_today", lambda: DAY)
    return DataEngine(settings), logger


def test_backfill_login_failure_exits_nonzero(backfill_cli):
    engine, logger = backfill_cli
    with patch("baostock.login", return_value=SimpleNamespace(error_code="1", error_msg="拒绝登录")) as login:
        with pytest.raises(SystemExit) as error:
            main_module.main()
    assert error.value.code == 1
    assert login.called
    assert engine.get_local_symbols() == []
    assert "回填模式运行完成" not in str(logger.info.call_args_list)


def test_backfill_already_current_succeeds(backfill_cli):
    engine, logger = backfill_cli
    with sqlite3.connect(engine.db_path) as conn:
        conn.execute("INSERT INTO stock_daily(symbol,date) VALUES (?,?)", ("600000", DAY.isoformat()))
    provider = Mock()
    provider.list_instruments.return_value = [Instrument("600000", "SH", "浦发银行")]
    with patch("sequoia_x.data.engine.create_provider", return_value=provider):
        main_module.main()
    provider.iter_daily_bars.assert_not_called()
    assert "回填模式运行完成" in str(logger.info.call_args_list)


def test_backfill_partial_failure_keeps_successful_rows(backfill_cli):
    engine, logger = backfill_cli
    first = Instrument("600000", "SH", "浦发银行")
    second = Instrument("600001", "SH", "测试股票")
    provider = Mock()
    provider.list_instruments.return_value = [first, second]
    pending = []

    def fetch(requests, day):
        symbols = [request.instrument.symbol for request in requests]
        pending.append(symbols)
        if first.symbol in symbols:
            yield [DailyBar(first.symbol, day, 1, 1, 1, 1, 10, 10)]
        raise ProviderError("600001 获取失败")

    provider.iter_daily_bars.side_effect = fetch
    with (
        patch("sequoia_x.data.engine.create_provider", return_value=provider),
        pytest.raises(SystemExit) as error,
    ):
        main_module.main()
    assert error.value.code == 1
    assert pending == [["600000", "600001"], ["600001"], ["600001"]]
    assert engine.get_local_symbols() == ["600000"]
    assert "回填模式运行完成" not in str(logger.info.call_args_list)


def test_sync_only_uses_automatic_target_for_requested_provider(monkeypatch):
    settings = Settings(_env_file=None, feishu_webhook_url="")
    monkeypatch.setattr(sys, "argv", ["main.py", "--sync-only", "--data-provider", "baostock"])
    monkeypatch.setattr(main_module, "load_dotenv", lambda: False)
    monkeypatch.setattr(main_module, "get_settings", lambda: settings)
    with (
        patch.object(main_module, "select_daily_engine") as select,
        patch.object(main_module, "_run_daily") as run_strategies,
    ):
        main_module.main()
    select.assert_called_once_with(settings, only="baostock")
    run_strategies.assert_not_called()


def test_default_backfill_uses_tickflow_without_touching_the_baostock_db(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DATA_PROVIDER", raising=False)
    monkeypatch.delenv("DATA_PROVIDER_FALLBACKS", raising=False)
    monkeypatch.setenv("DB_PATH", "data/sequoia_v2.db")
    data = tmp_path / "data"
    data.mkdir()
    legacy = data / "sequoia_v2.db"
    with sqlite3.connect(legacy) as conn:
        conn.execute("CREATE TABLE stock_daily (symbol TEXT, date TEXT)")
        conn.execute("INSERT INTO stock_daily VALUES ('600000', '2026-12-04')")
    original = legacy.read_bytes()
    settings = Settings(
        _env_file=None, start_date=str(DAY), feishu_webhook_url="https://example.invalid",
    )
    fake_tickflow = Mock()
    fake_tickflow.list_instruments.return_value = [Instrument("600000", "SH", "浦发银行")]
    fake_tickflow.iter_daily_bars.return_value = iter([
        [DailyBar("600000", DAY, 10, 10, 10, 10, 100, 1000)]
    ])
    monkeypatch.setattr(sys, "argv", ["main.py", "--backfill"])
    monkeypatch.setattr(main_module, "load_dotenv", lambda: False)
    monkeypatch.setattr(main_module, "get_settings", lambda: settings)
    monkeypatch.setattr(main_module, "find_spec", lambda name: object())
    monkeypatch.setattr("sequoia_x.data.engine._tickflow_backfill_end", lambda: DAY)

    with patch("sequoia_x.data.engine.create_provider", return_value=fake_tickflow) as construct:
        main_module.main()

    construct.assert_called_once_with("tickflow", settings)
    assert legacy.read_bytes() == original
    with sqlite3.connect(data / "sequoia_v2_tickflow.db") as conn:
        assert conn.execute("SELECT provider FROM market_data_source").fetchone() == ("tickflow",)
        assert conn.execute("SELECT symbol, date FROM stock_daily").fetchone() == ("600000", str(DAY))
