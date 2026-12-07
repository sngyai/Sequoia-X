"""BaoStock 回填回归，使用真实 SDK 的登录、分页和本机 socketpair。"""

import socket
import sys
import zlib
from contextlib import ExitStack
from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock, call

import baostock as bs
import pytest
from baostock.common import contants, context
from baostock.data.messageheader import to_message_header
from baostock.data.resultset import ResultData
from baostock.util import socketutil

import main
from sequoia_x.core.config import Settings
from sequoia_x.data.engine import DataEngine
from sequoia_x.data.providers import baostock as provider_module
from sequoia_x.data.providers.base import BarRequest, Instrument, ProviderAccessDenied, ProviderError

DAY = date(2026, 12, 7)
STOCK = Instrument("600000", "SH", "浦发银行")
OTHER = Instrument("000001", "SZ", "平安银行")
FIELDS = "code,date,open,high,low,close,volume,amount,tradestatus,adjustflag".split(",")
END = b"<![CDATA[]]>\n"


def frame(kind, body):
    return to_message_header(kind, len(body)).encode() + body + END


def row(stock, day):
    code = f"{stock.exchange.lower()}.{stock.symbol}"
    return [code, day, "10", "11", "9", "10.5", "1000", "10500", "1", "1"]


def success(stock):
    result = Mock(error_code="0", fields=FIELDS)
    result.next.side_effect = [True, False]
    result.get_row_data.return_value = row(stock, DAY.isoformat())
    return result


def full_first_page(fields, record, message_type):
    page = ResultData()
    page.fields = fields
    page.data = [record]
    page.error_code = "0"
    page.cur_page_num = "1"
    page.msg_type = message_type
    page.msg_body = contants.MESSAGE_SPLIT.join(["query", "anonymous", "1"])
    return page


@pytest.fixture
def upstream(tmp_path, monkeypatch):
    peers, connections = [], []
    login_body = contants.MESSAGE_SPLIT.join(["0", "success", "login", "anonymous"]).encode()
    login_frame = frame(contants.MESSAGE_TYPE_LOGIN_RESPONSE, login_body)
    next_logins = []
    native_recv = provider_module._BaoSocket.recv

    def checked_recv(conn, size):
        chunk = native_recv(conn, size)
        # SDK 会无限循环接收空字节，回归时让测试立即失败。
        if not chunk:
            pytest.fail("EOF 应由 BaoStock socket 转成异常")
        return chunk

    monkeypatch.setattr(provider_module._BaoSocket, "recv", checked_recv)
    with ExitStack() as stack:
        def connect(client, api_key=None):
            raw, peer = socket.socketpair()
            peers.append(stack.enter_context(peer))
            conn = provider_module._BaoSocket(fileno=raw.detach())
            connections.append(stack.enter_context(conn))
            context.default_socket = conn
            if next_logins and next_logins.pop(0) == "eof":
                peer.sendall(b"partial login")
                peer.shutdown(socket.SHUT_WR)
            else:
                peer.sendall(login_frame)

        monkeypatch.setattr(socketutil.SocketUtil, "connect", connect)
        monkeypatch.setattr(context, "default_socket", None, raising=False)
        monkeypatch.setattr(context, "user_id", "anonymous", raising=False)
        monkeypatch.setattr(contants, "BAOSTOCK_PER_PAGE_COUNT", 1)
        monkeypatch.setattr(bs, "logout", Mock())
        monkeypatch.setattr(provider_module, "_IDLE_TIMEOUT", 0.15)
        wait = Mock()
        monkeypatch.setattr(provider_module, "wait_for_provider", wait, raising=False)
        provider = provider_module.BaoStockProvider()
        monkeypatch.setattr(provider, "list_instruments", lambda: [STOCK, OTHER])
        settings = Settings(
            _env_file=None, data_provider="baostock", db_path=str(tmp_path / "prices.db"),
            start_date="2026-12-04", feishu_webhook_url="unused",
        )
        engine = DataEngine(settings, provider=provider)
        yield SimpleNamespace(peers=peers, connections=connections, wait=wait, provider=provider,
                              settings=settings, engine=engine, next_logins=next_logins)


@pytest.mark.parametrize("failure", ["eof", "timeout", "invalid_zlib", "invalid_record"])
def test_silent_next_page_failure_retries_without_writing_first_page(upstream, monkeypatch, failure):
    first = full_first_page(FIELDS, row(STOCK, "2026-12-04"), contants.MESSAGE_TYPE_GETKDATAPLUS_REQUEST)

    def query(*args, **kwargs):
        if len(upstream.peers) == 1:
            if failure == "eof":
                upstream.peers[-1].sendall(b"partial")
                upstream.peers[-1].shutdown(socket.SHUT_WR)
            elif failure == "invalid_zlib":
                upstream.peers[-1].sendall(frame(contants.MESSAGE_TYPE_GETKDATAPLUS_RESPONSE, b"bad frame"))
            elif failure == "invalid_record":
                body = contants.MESSAGE_SPLIT.join(
                    ["0", "success", "history", "anonymous", "2", "1", '{"record":{}}']
                ) + "\n"
                upstream.peers[-1].sendall(
                    frame(contants.MESSAGE_TYPE_GETKDATAPLUS_RESPONSE, zlib.compress(body.encode()))
                )
            return first
        assert upstream.engine.get_ohlcv(STOCK.symbol).empty
        assert upstream.connections[0].fileno() == -1
        return success(STOCK)

    monkeypatch.setattr(bs, "query_history_k_data_plus", query)
    assert upstream.engine.backfill([STOCK.symbol], DAY) == 1
    assert first.error_code == "0"
    assert upstream.engine.get_ohlcv(STOCK.symbol)["date"].tolist() == [DAY.isoformat()]
    assert len(upstream.connections) == 2
    assert context.default_socket is None


def test_valid_fragmented_compressed_empty_next_page_finishes_stock(upstream, monkeypatch):
    page = full_first_page(FIELDS, row(STOCK, DAY.isoformat()), contants.MESSAGE_TYPE_GETKDATAPLUS_REQUEST)
    recv = provider_module._BaoSocket.recv
    monkeypatch.setattr(provider_module._BaoSocket, "recv", lambda conn, size: recv(conn, min(5, size)))

    def query(*args, **kwargs):
        body = contants.MESSAGE_SPLIT.join(["0", "success", "history", "anonymous", "2", "1", '{"record":[]}']) + "\n"
        upstream.peers[-1].sendall(frame(contants.MESSAGE_TYPE_GETKDATAPLUS_RESPONSE, zlib.compress(body.encode())))
        return page

    monkeypatch.setattr(bs, "query_history_k_data_plus", query)
    assert upstream.engine.backfill([STOCK.symbol], DAY) == 1
    assert page.cur_page_num == "2"
    assert len(upstream.connections) == 1
    upstream.wait.assert_not_called()


def test_exhausted_stock_does_not_block_next_stock_and_cli_exits_nonzero(upstream, monkeypatch):
    queries = []

    def query(code, *args, **kwargs):
        queries.append(code)
        if code == "sh.600000":
            return SimpleNamespace(error_code="10002007", error_msg="网络接收错误")
        return success(OTHER)

    monkeypatch.setattr(bs, "query_history_k_data_plus", query)
    monkeypatch.setattr(main, "get_settings", lambda: upstream.settings)
    monkeypatch.setattr(main, "DataEngine", lambda *args: upstream.engine)
    monkeypatch.setattr("sequoia_x.data.engine.shanghai_today", lambda: DAY)
    monkeypatch.setattr(sys, "argv", ["main.py", "--backfill"])
    with pytest.raises(SystemExit) as exc:
        main.main()
    assert exc.value.code == 1
    assert queries == ["sh.600000"] * 3 + ["sz.000001"]
    assert upstream.wait.call_args_list == [call(2), call(4)]
    assert upstream.engine.get_local_symbols() == [OTHER.symbol]
    assert context.default_socket is None


def test_stock_list_pagination_eof_discards_partial_universe(upstream, monkeypatch):
    fields = "code,code_name,ipoDate,outDate,type,status".split(",")
    record = ["sh.600000", "浦发银行", "", "", "1", "1"]
    page = full_first_page(fields, record, contants.MESSAGE_TYPE_QUERYSTOCKBASIC_REQUEST)

    def query(**kwargs):
        upstream.peers[-1].shutdown(socket.SHUT_WR)
        return page

    monkeypatch.setattr(bs, "query_stock_basic", query)
    with pytest.raises(ProviderError):
        provider_module.BaoStockProvider().list_instruments()
    assert page.error_code == "0"
    assert context.default_socket is None


def test_login_eof_during_reconnect_discards_connection_and_resumes(upstream, monkeypatch):
    upstream.next_logins.extend(["ok", "eof", "ok"])
    responses = [SimpleNamespace(error_code="10002007", error_msg="网络接收错误"), success(STOCK)]
    query = Mock(side_effect=responses)
    monkeypatch.setattr(bs, "query_history_k_data_plus", query)
    assert upstream.engine.backfill([STOCK.symbol], DAY) == 1
    assert query.call_count == 2
    assert len(upstream.connections) == 3
    assert all(conn.fileno() == -1 for conn in upstream.connections)
    assert upstream.wait.call_args_list == [call(2), call(4)]


def test_access_denied_aborts_backfill_without_querying_next_stock(upstream, monkeypatch):
    query = Mock(return_value=SimpleNamespace(error_code="10001011", error_msg="黑名单用户"))
    monkeypatch.setattr(bs, "query_history_k_data_plus", query)
    with pytest.raises(ProviderAccessDenied):
        upstream.engine.backfill(day=DAY)
    assert query.call_count == 1
    assert upstream.engine.get_local_symbols() == []
    upstream.wait.assert_not_called()


def test_periodic_reconnect_releases_previous_session(upstream, monkeypatch):
    requests = [BarRequest(Instrument(f"{i:06d}", "SZ", "测试"), DAY) for i in range(201)]
    seen = []
    logger = Mock()
    monkeypatch.setattr(provider_module, "logger", logger)

    def query(code, *args, **kwargs):
        seen.append(len(upstream.connections))
        if seen[-1] > 1:
            assert upstream.connections[0].fileno() == -1
        return success(Instrument(code.split(".")[1], "SZ", "测试"))

    monkeypatch.setattr(bs, "query_history_k_data_plus", query)
    batches = list(upstream.provider.iter_backfill_bars(requests, DAY))
    assert len(batches) == 201
    assert seen == [1] * 200 + [2]
    messages = [args[0] % args[1:] for args, _ in logger.info.call_args_list]
    assert any("50/201" in message for message in messages)
    assert context.default_socket is None


def test_close_error_does_not_replace_access_denial_or_leave_stale_connection(upstream, monkeypatch):
    original_close = provider_module._BaoSocket.close

    def close(conn):
        still_open = conn.fileno() != -1
        original_close(conn)
        if still_open:
            raise OSError("close failed")

    monkeypatch.setattr(provider_module._BaoSocket, "close", close)
    monkeypatch.setattr(bs, "query_history_k_data_plus", Mock(return_value=SimpleNamespace(
        error_code="10001011", error_msg="黑名单用户"
    )))
    with pytest.raises(ProviderAccessDenied):
        upstream.engine.backfill(day=DAY)
    assert context.default_socket is None
