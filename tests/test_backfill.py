"""回填的连接恢复、断点续传和进度日志回归测试（不访问网络）。"""

import socket
import zlib
from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock, call

import baostock as bs
import pytest
from baostock.common import context, contants
from baostock.data.messageheader import to_message_header
from baostock.data.resultset import ResultData
from baostock.util import socketutil

from sequoia_x.core.config import Settings
from sequoia_x.data import engine as engine_module
from sequoia_x.data.engine import DataEngine


FIELDS = ["date", "open", "high", "low", "close", "volume", "amount"]
ROW = ["2026-12-04", "10", "11", "9", "10.5", "1000", "10500"]


def result(rows=()):
    response = Mock(error_code="0", error_msg="success", fields=FIELDS)
    response.next.side_effect = [True] * len(rows) + [False]
    response.get_row_data.side_effect = rows
    return response


@pytest.fixture
def backfill(tmp_path, monkeypatch):
    engine = DataEngine(Settings(
        _env_file=None,
        db_path=str(tmp_path / "backfill.db"),
        feishu_webhook_url="https://example.com/not-used",
    ))
    connections = []

    def connect(client):
        assert all(connection.close.called for connection in connections)
        connection = Mock()
        connections.append(connection)
        context.default_socket = connection

    def login():
        socketutil.SocketUtil().connect()
        return SimpleNamespace(error_code="0", error_msg="success")

    login_mock = Mock(side_effect=login)
    query = Mock(side_effect=lambda *args, **kwargs: result())
    logout = Mock()
    log = Mock()
    sleep = Mock()
    monkeypatch.setattr(context, "default_socket", None, raising=False)
    monkeypatch.setattr(socketutil.SocketUtil, "connect", connect)
    monkeypatch.setattr(bs, "login", login_mock)
    monkeypatch.setattr(bs, "query_history_k_data_plus", query)
    monkeypatch.setattr(bs, "logout", logout)
    monkeypatch.setattr(engine_module, "logger", log)
    monkeypatch.setattr("time.sleep", sleep)
    return SimpleNamespace(
        engine=engine, login=login_mock, query=query, logout=logout,
        log=log, sleep=sleep, connections=connections,
    )


def test_backfill_timeout_is_connection_local_and_resumes(backfill, monkeypatch):
    original_timeout = socket.getdefaulttimeout()
    monkeypatch.setattr(backfill.engine, "_get_last_date", lambda symbol: "2026-12-03")
    backfill.query.side_effect = lambda *args, **kwargs: result([ROW])

    backfill.engine.backfill(["600000"])

    backfill.connections[0].settimeout.assert_called_once_with(60.0)
    assert socket.getdefaulttimeout() == original_timeout
    assert backfill.query.call_args.kwargs["start_date"] == "2026-12-04"
    assert len(backfill.engine.get_ohlcv("600000")) == 1
    assert backfill.connections[0].close.called
    assert context.default_socket is None


@pytest.mark.parametrize("failure", ["timeout", "response", "iteration"])
def test_backfill_discards_bad_connection_before_retry(backfill, failure):
    first = result([ROW])
    if failure == "timeout":
        first = TimeoutError("timed out")
    elif failure == "response":
        first.error_code, first.error_msg = "10002007", "网络接收错误"
    else:
        calls = iter([True, False])

        def next_page():
            if next(calls):
                return True
            first.error_code, first.error_msg = "10002007", "下一页读取失败"
            return False

        first.next.side_effect = next_page
    backfill.query.side_effect = [first, result([ROW])]

    backfill.engine.backfill(["600000"])

    assert backfill.login.call_count == 2
    assert len(backfill.engine.get_ohlcv("600000")) == 1
    assert all(connection.close.called for connection in backfill.connections)
    backfill.logout.assert_not_called()
    backfill.sleep.assert_called_once_with(2)


@pytest.mark.parametrize("raises", [False, True])
def test_backfill_initial_login_failure_closes_connection(backfill, raises):
    login = backfill.login.side_effect
    def failed_login():
        login()
        if raises:
            raise TimeoutError("login timed out")
        return SimpleNamespace(error_code="1", error_msg="login failed")
    backfill.login.side_effect = failed_login

    backfill.engine.backfill(["600000"])

    backfill.query.assert_not_called()
    assert backfill.connections[0].close.called
    assert context.default_socket is None


def test_backfill_does_not_query_after_failed_relogin(backfill):
    login = backfill.login.side_effect
    def failed_relogin():
        response = login()
        if backfill.login.call_count > 1:
            return SimpleNamespace(error_code="1", error_msg="login failed")
        return response
    backfill.login.side_effect = failed_relogin
    backfill.query.side_effect = TimeoutError("timed out")

    backfill.engine.backfill(["600000"])

    assert backfill.login.call_count == 3
    assert backfill.query.call_count == 1
    assert "失败: 1" in backfill.log.info.call_args.args[0]
    assert all(connection.close.called for connection in backfill.connections)
    backfill.logout.assert_not_called()


def test_backfill_recovers_for_next_symbol_after_retry_limit(backfill):
    backfill.query.side_effect = [TimeoutError("timed out")] * 3 + [result([ROW])]

    backfill.engine.backfill(["600000", "600001"])

    assert backfill.engine.get_ohlcv("600000").empty
    assert len(backfill.engine.get_ohlcv("600001")) == 1
    assert backfill.login.call_count == 4
    assert backfill.sleep.call_args_list == [call(2), call(4)]
    assert "成功: 1 | 跳过: 0 | 失败: 1" in backfill.log.info.call_args.args[0]


@pytest.mark.parametrize("outcome", ["current", "empty", "failed"])
def test_backfill_logs_progress_for_all_paths(backfill, monkeypatch, outcome):
    if outcome == "current":
        monkeypatch.setattr(backfill.engine, "_get_last_date", lambda symbol: date.today().isoformat())
    elif outcome == "failed":
        backfill.query.side_effect = TimeoutError("timed out")
    symbols = [f"{600000 + index}" for index in range(53)]

    backfill.engine.backfill(symbols)

    messages = [entry.args[0] for entry in backfill.log.info.call_args_list]
    assert any("已处理 50/53" in message for message in messages)
    assert any("已处理 53/53" in message for message in messages)
    if outcome == "current":
        backfill.query.assert_not_called()
    if outcome == "failed":
        assert "失败: 53" in messages[-1]


def test_backfill_periodic_reconnect_closes_old_socket(backfill):
    backfill.engine.backfill([f"{600000 + index}" for index in range(201)])

    assert backfill.query.call_count == 201
    assert backfill.login.call_count == 2
    assert all(connection.close.called for connection in backfill.connections)
    assert all(connection.settimeout.call_args == call(60.0) for connection in backfill.connections)


def test_backfill_retries_failed_periodic_login(backfill):
    login = backfill.login.side_effect

    def fail_second_login():
        response = login()
        if backfill.login.call_count == 2:
            return SimpleNamespace(error_code="1", error_msg="login failed")
        return response

    backfill.login.side_effect = fail_second_login
    backfill.engine.backfill([f"{600000 + index}" for index in range(201)])

    assert backfill.query.call_count == 201
    assert backfill.login.call_count == 3
    assert backfill.sleep.call_args_list == [call(1), call(2)]
    assert all(connection.close.called for connection in backfill.connections)


def test_backfill_interrupt_closes_socket(backfill):
    backfill.query.side_effect = KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        backfill.engine.backfill(["600000"])

    assert backfill.connections[0].close.called
    assert context.default_socket is None


def test_backfill_close_error_does_not_leave_bad_connection(backfill):
    def empty_result(*args, **kwargs):
        backfill.connections[-1].close.side_effect = OSError("close failed")
        return result()
    backfill.query.side_effect = empty_result

    backfill.engine.backfill(["600000"])

    assert context.default_socket is None
    assert "关闭 baostock 连接失败" in backfill.log.warning.call_args.args[0]


class AbortReceiveLoop(BaseException):
    """旧版库若忽略 EOF，强制终止测试，避免测试自身挂死。"""


@pytest.mark.parametrize("prefix", [b"", b"incomplete response"])
def test_backfill_socket_stops_baostock_receive_loop_at_eof(monkeypatch, prefix):
    raw = Mock()
    chunks = ([prefix] if prefix else []) + [b"", AbortReceiveLoop()]
    raw.recv.side_effect = chunks
    connection = engine_module._BackfillSocket(raw)
    monkeypatch.setattr(context, "default_socket", connection, raising=False)

    assert socketutil.send_msg("offline-eof-test") is None

    assert isinstance(connection.receive_error, ConnectionError)
    assert raw.recv.call_count == len(chunks) - 1


@pytest.mark.parametrize("compressed", [False, True])
def test_backfill_socket_preserves_fragmented_response(monkeypatch, compressed):
    body = "offline-success"
    if compressed:
        payload = zlib.compress(body.encode("utf-8"))
        header = to_message_header(contants.MESSAGE_TYPE_GETKDATAPLUS_RESPONSE, len(payload))
        wire = header.encode("utf-8") + payload + b"<![CDATA[]]>\n"
        expected = header + body
    else:
        wire = (to_message_header(contants.MESSAGE_TYPE_LOGIN_RESPONSE, len(body))
                + body + "<![CDATA[]]>\n").encode("utf-8")
        expected = wire.decode("utf-8")
    raw = Mock()
    raw.recv.side_effect = [wire[:5], wire[5:-4], wire[-4:], AbortReceiveLoop()]
    connection = engine_module._BackfillSocket(raw)
    monkeypatch.setattr(context, "default_socket", connection, raising=False)

    assert socketutil.send_msg("offline-success-test") == expected

    assert connection.receive_error is None
    raw.send.assert_called_once_with(b"offline-success-test\n")
    assert raw.recv.call_count == 3


def test_backfill_socket_records_receive_timeout():
    raw = Mock()
    error = TimeoutError("timed out")
    raw.recv.side_effect = error
    connection = engine_module._BackfillSocket(raw)

    with pytest.raises(TimeoutError, match="timed out"):
        connection.recv(8192)

    assert connection.receive_error is error


@pytest.mark.parametrize("failure", ["eof", "timeout"])
def test_backfill_retries_silent_pagination_failure_without_partial_write(
    backfill, monkeypatch, failure,
):
    monkeypatch.setattr(contants, "BAOSTOCK_PER_PAGE_COUNT", 1)
    first = ResultData()
    first.error_code = "0"
    first.fields = FIELDS
    first.data = [["2026-12-03", *ROW[1:]]]
    first.cur_page_num = "1"
    first.msg_body = "history\x01anonymous\x011"
    first.msg_type = contants.MESSAGE_TYPE_GETKDATAPLUS_REQUEST

    def query(*args, **kwargs):
        if backfill.query.call_count == 1:
            chunks = ([b"partial", b""] if failure == "eof"
                      else [TimeoutError("timed out")])
            backfill.connections[-1].recv.side_effect = [*chunks, AbortReceiveLoop()]
            return first
        assert backfill.engine.get_ohlcv("600000").empty
        return result([ROW])

    backfill.query.side_effect = query

    backfill.engine.backfill(["600000"])

    assert first.error_code == "0"  # baostock 吞掉分页接收错误，不更新错误码。
    assert backfill.login.call_count == 2
    assert backfill.query.call_count == 2
    assert backfill.engine.get_ohlcv("600000")["date"].tolist() == [ROW[0]]
    assert all(connection.close.called for connection in backfill.connections)
    backfill.sleep.assert_called_once_with(2)


@pytest.fixture
def real_login(monkeypatch):
    monkeypatch.setattr(context, "default_socket", None, raising=False)
    monkeypatch.setattr(context, "user_id", "anonymous", raising=False)
    raw_socket = Mock()
    monkeypatch.setattr(socketutil, "socket", SimpleNamespace(
        AF_INET=socket.AF_INET, SOCK_STREAM=socket.SOCK_STREAM, socket=raw_socket,
    ))
    body = contants.MESSAGE_SPLIT.join(["0", "success", "login", "anonymous"])
    header = to_message_header(contants.MESSAGE_TYPE_LOGIN_RESPONSE, len(body))
    return raw_socket, (header + body + "<![CDATA[]]>\n").encode("utf-8")


@pytest.mark.parametrize("entry", ["backfill", "get_all_symbols"])
def test_login_eof_stops_before_query_and_releases_socket(tmp_path, monkeypatch, real_login, entry):
    factory, _ = real_login
    raw = factory.return_value
    raw.recv.side_effect = [b"partial login response", b"", AbortReceiveLoop()]
    engine = DataEngine(Settings(
        _env_file=None, db_path=str(tmp_path / "backfill.db"),
        feishu_webhook_url="https://example.com/not-used",
    ))
    logger = Mock()
    query = Mock(side_effect=AssertionError("cannot query after failed login"))
    monkeypatch.setattr(engine_module, "logger", logger)
    monkeypatch.setattr(bs, "query_history_k_data_plus", query)
    monkeypatch.setattr(bs, "query_stock_basic", query)
    original_connect = socketutil.SocketUtil.connect

    if entry == "backfill":
        engine.backfill(["600000"])
    else:
        assert engine.get_all_symbols() == []

    assert raw.recv.call_count == 2
    assert "行情连接已被对端关闭" in logger.error.call_args.args[0]
    raw.close.assert_called_once_with()
    query.assert_not_called()
    assert context.default_socket is None
    assert socketutil.SocketUtil.connect is original_connect


@pytest.mark.parametrize("failure", [False, True])
def test_stock_list_does_not_return_partial_results(tmp_path, monkeypatch, real_login, failure):
    factory, login_response = real_login
    raw = factory.return_value
    raw.recv.side_effect = [login_response, b"", AbortReceiveLoop()]
    engine = DataEngine(Settings(
        _env_file=None, db_path=str(tmp_path / "backfill.db"),
        feishu_webhook_url="https://example.com/not-used",
    ))
    monkeypatch.setattr(contants, "BAOSTOCK_PER_PAGE_COUNT", 1 if failure else 2)
    reply = ResultData()
    reply.error_code = "0"
    reply.cur_page_num = "1"
    reply.msg_body = "basic\x01anonymous\x011"
    reply.msg_type = contants.MESSAGE_TYPE_QUERYSTOCKBASIC_REQUEST
    reply.data = [["sh.600000", "", "", "", "1", "1"]]
    monkeypatch.setattr(bs, "query_stock_basic", lambda **kwargs: reply)

    assert engine.get_all_symbols() == ([] if failure else ["600000"])
    assert raw.recv.call_count == (2 if failure else 1)
    raw.close.assert_called_once_with()
    assert context.default_socket is None


def test_backfill_retries_after_eof_during_real_relogin(tmp_path, monkeypatch, real_login):
    factory, login_response = real_login
    original_connect = socketutil.SocketUtil.connect
    first, broken, recovered = Mock(), Mock(), Mock()
    first.recv.side_effect = [login_response, TimeoutError("query timeout")]
    broken.recv.side_effect = [b"", AbortReceiveLoop()]
    recovered.recv.side_effect = [login_response]
    factory.side_effect = [first, broken, recovered]
    engine = DataEngine(Settings(
        _env_file=None, db_path=str(tmp_path / "backfill.db"),
        feishu_webhook_url="https://example.com/not-used",
    ))
    query = Mock()

    def query_history(*args, **kwargs):
        assert socketutil.SocketUtil.connect is original_connect
        if query.call_count == 1:
            assert socketutil.send_msg("query") is None
            return SimpleNamespace(error_code="1", error_msg="query timeout")
        assert first.close.called and broken.close.called
        return result([ROW])

    query.side_effect = query_history
    sleep = Mock()
    monkeypatch.setattr(bs, "query_history_k_data_plus", query)
    monkeypatch.setattr("time.sleep", sleep)

    engine.backfill(["600000"])

    assert factory.call_count == 3
    assert broken.recv.call_count == 1
    broken.settimeout.assert_not_called()
    first.settimeout.assert_called_once_with(60.0)
    recovered.settimeout.assert_called_once_with(60.0)
    assert query.call_count == 2
    assert sleep.call_args_list == [call(2), call(4)]
    assert all(raw.close.call_count == 1 for raw in (first, broken, recovered))
    assert engine.get_ohlcv("600000")["date"].tolist() == [ROW[0]]
    assert context.default_socket is None
