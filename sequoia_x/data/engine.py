"""数据引擎模块：负责 SQLite 行情数据存储与 baostock 增量同步。"""

import sqlite3
from pathlib import Path

import pandas as pd

from sequoia_x.core.config import Settings
from sequoia_x.core.logger import get_logger

logger = get_logger(__name__)


_CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS stock_daily (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol   TEXT    NOT NULL,
    date     TEXT    NOT NULL,
    open     REAL,
    high     REAL,
    low      REAL,
    close    REAL,
    volume   REAL,
    turnover REAL,
    UNIQUE (symbol, date)
);
"""

_CREATE_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_symbol_date ON stock_daily (symbol, date);
"""


class _BackfillSocket:
    """阻止 baostock 在 EOF 后空转，并保留被库吞掉的接收错误。"""

    def __init__(self, connection):
        self._connection = connection
        self.receive_error: OSError | None = None

    def __getattr__(self, name):
        return getattr(self._connection, name)

    def recv(self, size: int) -> bytes:
        try:
            data = self._connection.recv(size)
            if not data:
                raise ConnectionError("baostock 行情连接已被对端关闭")
            return data
        except OSError as exc:
            self.receive_error = exc
            raise


def _login_with_eof_guard() -> None:
    import baostock as bs
    from baostock.common import context
    from baostock.util import socketutil

    connect = socketutil.SocketUtil.connect

    def guarded_connect(client, *args, **kwargs):
        connect(client, *args, **kwargs)
        if context.default_socket is not None:
            context.default_socket = _BackfillSocket(context.default_socket)

    # 单线程回填：只在这次 login 中接管 connect，保证登录响应也受保护。
    socketutil.SocketUtil.connect = guarded_connect
    try:
        result = bs.login()
        connection = getattr(context, "default_socket", None)
        if connection is not None and connection.receive_error is not None:
            raise connection.receive_error
        if result.error_code != "0":
            raise RuntimeError(result.error_msg)
    finally:
        socketutil.SocketUtil.connect = connect


def _close_backfill_connection() -> None:
    from baostock.common import context

    # 超时后的连接可能残留半包，不能再用它发送 logout。
    connection = getattr(context, "default_socket", None)
    context.default_socket = None
    if connection is not None:
        try:
            connection.close()
        except OSError as exc:
            logger.warning(f"关闭 baostock 连接失败: {exc}")


def _bs_fetch_batch(tasks: list) -> list:
    """多进程 worker：独立 login，批量拉取 baostock 数据。"""
    import baostock as bs
    bs.login()
    results = []
    for symbol, bs_code, start, end in tasks:
        rs = bs.query_history_k_data_plus(
            bs_code,
            "date,open,high,low,close,volume,amount",
            start_date=start,
            end_date=end,
            frequency="d",
            adjustflag="1",  # 后复权
        )
        if rs.error_code != "0":
            continue
        while rs.next():
            results.append([symbol] + rs.get_row_data())
    bs.logout()
    return results


class DataEngine:
    """行情数据引擎，负责 SQLite 存储和 baostock 数据同步。"""

    def __init__(self, settings: Settings) -> None:
        self.db_path: str = settings.db_path
        self.start_date: str = settings.start_date
        self._init_db()

    def _init_db(self) -> None:
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(_CREATE_TABLE_SQL)
            conn.execute(_CREATE_INDEX_SQL)
            conn.commit()
        logger.info(f"数据库初始化完成：{self.db_path}")

    def _get_last_date(self, symbol: str) -> str | None:
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT MAX(date) FROM stock_daily WHERE symbol = ?",
                (symbol,),
            ).fetchone()
        return row[0] if row and row[0] else None

    def get_ohlcv(self, symbol: str) -> pd.DataFrame:
        with sqlite3.connect(self.db_path) as conn:
            df = pd.read_sql(
                "SELECT * FROM stock_daily WHERE symbol = ? ORDER BY date",
                conn,
                params=(symbol,),
            )
        return df

    @staticmethod
    def _to_baostock_code(symbol: str) -> str:
        """将纯数字代码转为 baostock 格式：6/9开头 -> sh，其余 -> sz。"""
        prefix = "sh" if symbol.startswith(("6", "9")) else "sz"
        return f"{prefix}.{symbol}"

    # ── 数据同步 ──

    def sync_today_bulk(self) -> int:
        """多进程并行通过 baostock 拉取增量数据（后复权），写入 SQLite。"""
        from datetime import date, timedelta
        from multiprocessing import Pool

        today_str = date.today().strftime("%Y-%m-%d")

        tasks = []
        with sqlite3.connect(self.db_path) as conn:
            rows = conn.execute(
                "SELECT symbol, MAX(date) FROM stock_daily GROUP BY symbol"
            ).fetchall()

        if not rows:
            logger.warning("本地无股票数据，请先执行 --backfill")
            return 0

        for symbol, last_date in rows:
            if last_date and last_date >= today_str:
                continue
            start = today_str
            if last_date:
                start = (date.fromisoformat(last_date) + timedelta(days=1)).strftime("%Y-%m-%d")
            tasks.append((symbol, self._to_baostock_code(symbol), start, today_str))

        if not tasks:
            logger.info("所有股票已是最新，无需更新")
            return 0

        logger.info(f"需要更新 {len(tasks)} 只股票，启动多进程并行拉取...")

        n_workers = min(8, len(tasks))
        chunks = [tasks[i::n_workers] for i in range(n_workers)]

        with Pool(n_workers) as pool:
            batch_results = pool.map(_bs_fetch_batch, chunks)

        all_rows = []
        for batch in batch_results:
            all_rows.extend(batch)

        if not all_rows:
            logger.info("无新数据（可能非交易日）")
            return 0

        df = pd.DataFrame(all_rows, columns=["symbol", "date", "open", "high", "low", "close", "volume", "turnover"])
        for col in ["open", "high", "low", "close", "volume", "turnover"]:
            df[col] = pd.to_numeric(df[col], errors="coerce")
        df = df.dropna(subset=["close"])
        df = df[df["volume"] > 0]

        count = len(df)
        with sqlite3.connect(self.db_path) as conn:
            for d in df["date"].unique().tolist():
                conn.execute("DELETE FROM stock_daily WHERE date = ?", (d,))
            df.to_sql("stock_daily", conn, if_exists="append", index=False, method="multi", chunksize=500)
            conn.commit()

        logger.info(f"sync_today_bulk: 写入 {count} 条数据")
        return count

    def backfill(self, symbols: list[str]) -> None:
        """通过 baostock 回填历史日 K 线，支持断点续传。

        行情读取超时为 60 秒；单只股票最多尝试 3 次，失败后等待 2s/4s。
        断连立即退出接收，出错后丢弃旧连接，每 200 只定期重连，每 50 只输出进度。
        """
        import time
        from datetime import date, timedelta

        import baostock as bs
        from baostock.common import context

        today_str = date.today().strftime("%Y-%m-%d")
        max_retries = 3
        reconnect_interval = 200
        read_timeout = 60.0

        def _login() -> bool:
            _close_backfill_connection()
            try:
                _login_with_eof_guard()
                context.default_socket.settimeout(read_timeout)
                return True
            except Exception as exc:
                _close_backfill_connection()
                logger.error(f"baostock 登录失败: {exc}")
                return False

        logger.info(
            f"开始回填，共 {len(symbols)} 只股票，行情读取超时 {read_timeout:g}s，"
            "每 50 只输出进度"
        )
        success = 0
        skipped = 0
        failed = 0
        since_reconnect = 0

        try:
            if not _login():
                return
            for i, symbol in enumerate(symbols):
                if i and i % 50 == 0:
                    logger.info(
                        f"已处理 {i}/{len(symbols)}，"
                        f"成功 {success} 跳过 {skipped} 失败 {failed}"
                    )

                last_date = self._get_last_date(symbol)
                if last_date and last_date >= today_str:
                    skipped += 1
                    continue

                since_reconnect += 1
                if since_reconnect >= reconnect_interval:
                    _close_backfill_connection()
                    time.sleep(1)
                    # 定期重连也走单只股票的重试，避免一次登录失败终止回填。
                    since_reconnect = 0

                start = last_date or self.start_date
                if last_date:
                    start = (date.fromisoformat(last_date) + timedelta(days=1)).strftime("%Y-%m-%d")

                bs_code = self._to_baostock_code(symbol)
                rows = []
                query_ok = False
                for attempt in range(max_retries):
                    try:
                        if context.default_socket is None and not _login():
                            raise RuntimeError("baostock 重连登录失败")
                        connection = context.default_socket
                        rs = bs.query_history_k_data_plus(
                            bs_code,
                            "date,open,high,low,close,volume,amount",
                            start_date=start,
                            end_date=today_str,
                            frequency="d",
                            adjustflag="1",  # 后复权
                        )

                        if rs.error_code != "0":
                            raise RuntimeError(rs.error_msg)

                        rows = []
                        while rs.next():
                            rows.append(rs.get_row_data())
                        # baostock 分页失败可能只返回 False，不更新 error_code。
                        if connection.receive_error is not None:
                            raise connection.receive_error
                        if rs.error_code != "0":
                            raise RuntimeError(rs.error_msg)
                        query_ok = True
                        break

                    except Exception as exc:
                        _close_backfill_connection()
                        if attempt < max_retries - 1:
                            wait = 2 ** (attempt + 1)
                            logger.warning(
                                f"[{symbol}] 第{attempt + 1}次失败: {exc}，{wait}s 后重试"
                            )
                            time.sleep(wait)
                        else:
                            logger.warning(f"[{symbol}] {max_retries}次重试均失败，跳过")

                if not query_ok:
                    failed += 1
                    continue

                if not rows:
                    skipped += 1
                    continue

                df = pd.DataFrame(rows, columns=rs.fields)
                for col in ["open", "high", "low", "close", "volume", "amount"]:
                    df[col] = pd.to_numeric(df[col], errors="coerce")
                df = df.dropna(subset=["close"])
                df = df[df["volume"] > 0]

                if df.empty:
                    skipped += 1
                    continue

                df["symbol"] = symbol
                df = df.rename(columns={"amount": "turnover"})
                df = df[["symbol", "date", "open", "high", "low", "close", "volume", "turnover"]]

                try:
                    with sqlite3.connect(self.db_path) as conn:
                        df.to_sql(
                            "stock_daily", conn, if_exists="append",
                            index=False, method="multi", chunksize=500,
                        )
                except sqlite3.IntegrityError:
                    pass

                success += 1

        finally:
            _close_backfill_connection()

        logger.info(
            f"已处理 {len(symbols)}/{len(symbols)}，"
            f"成功 {success} 跳过 {skipped} 失败 {failed}"
        )
        logger.info(f"回填完成 — 成功: {success} | 跳过: {skipped} | 失败: {failed}")

    # ── 股票列表 ──

    def get_all_symbols(self) -> list[str]:
        """通过 baostock 获取全市场 A 股代码列表。"""
        import baostock as bs
        from baostock.common import context

        try:
            _login_with_eof_guard()
            rs = bs.query_stock_basic(code_name="", code="")
            if rs.error_code != "0":
                raise RuntimeError(rs.error_msg)
            symbols = []
            while rs.next():
                row = rs.get_row_data()
                code = row[0]           # "sh.600000" or "sz.000001"
                status = row[4]         # "1" = 上市
                stock_type = row[5]     # "1" = 股票
                if status == "1" and stock_type == "1":
                    symbols.append(code.split(".")[1])  # 提取纯数字代码
            if context.default_socket.receive_error is not None:
                raise context.default_socket.receive_error
            if rs.error_code != "0":
                raise RuntimeError(rs.error_msg)
            logger.info(f"获取股票列表完成，共 {len(symbols)} 只")
            return symbols
        except Exception as e:
            logger.error(f"获取股票列表失败: {e}")
            return []
        finally:
            _close_backfill_connection()

    def get_local_symbols(self) -> list[str]:
        with sqlite3.connect(self.db_path) as conn:
            rows = conn.execute(
                "SELECT DISTINCT symbol FROM stock_daily"
            ).fetchall()
        return [row[0] for row in rows]
