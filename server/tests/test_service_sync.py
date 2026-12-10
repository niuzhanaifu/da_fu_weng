import sqlite3
import unittest
from unittest.mock import patch

from stock_server import repository
from stock_server.schemas import DailyQuoteIn, MarketBoard, MinuteTrade
from stock_server.service import sync_tushare_quotes


class TushareSyncTest(unittest.TestCase):
    def test_sync_tushare_quotes_writes_each_daily_batch(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        create_schema(conn)
        batches = [
            ("2024-05-09", 1, 2, [quote("2024-05-09", code="600001", close=10.0)]),
            ("2024-05-10", 2, 2, [quote("2024-05-10", code="600002", close=11.0)]),
        ]
        progress: list[str] = []

        with (
            patch("stock_server.service.fetch_daily_quote_batches", return_value=iter(batches)),
            patch("stock_server.service.fetch_market_index_quotes_range", return_value=[]),
        ):
            count = sync_tushare_quotes(conn, "2024-05-09", "2024-05-10", progress=progress.append)

        self.assertEqual(count, 2)
        self.assertEqual(repository.count_quotes(conn, "2024-05-09"), 1)
        self.assertEqual(repository.count_quotes(conn, "2024-05-10"), 1)
        self.assertIn("wrote daily_quotes 1/2 2024-05-09 rows=1 total=1", progress)
        self.assertIn("wrote daily_quotes 2/2 2024-05-10 rows=1 total=2", progress)

    def test_sync_rebases_older_batches_after_ex_rights(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        create_schema(conn)
        # 第一批：除权前，因子 1，按自身前复权，价格 10。
        repository.upsert_daily_quotes(conn, [quote("2024-05-09", "600001", 10.0, adj_factor=1.0, qfq_base=1.0)])
        # 第二批：10 送 10 除权，因子 2，原始价 5.5，批内基准 2。
        batches = [("2024-05-10", 1, 1, [quote("2024-05-10", "600001", 5.5, adj_factor=2.0, qfq_base=2.0)])]
        with (
            patch("stock_server.service.fetch_daily_quote_batches", return_value=iter(batches)),
            patch("stock_server.service.fetch_market_index_quotes_range", return_value=[]),
        ):
            sync_tushare_quotes(conn, "2024-05-10", "2024-05-10")

        rows = conn.execute(
            "SELECT trade_date, close, previous_close, qfq_base FROM daily_quotes ORDER BY trade_date"
        ).fetchall()
        self.assertAlmostEqual(rows[0]["close"], 5.0)
        self.assertAlmostEqual(rows[0]["previous_close"], 4.95)
        self.assertAlmostEqual(rows[0]["qfq_base"], 2.0)
        self.assertAlmostEqual(rows[1]["close"], 5.5)
        price = conn.execute(
            "SELECT price FROM minute_trades WHERE trade_date = '2024-05-09'"
        ).fetchone()["price"]
        self.assertAlmostEqual(price, 5.0)

        # 再跑一次不应重复换算。
        self.assertEqual(repository.rebase_qfq_prices(conn), 0)


def create_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE daily_quotes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trade_date TEXT NOT NULL,
            code TEXT NOT NULL,
            name TEXT NOT NULL,
            board TEXT NOT NULL,
            concept TEXT NOT NULL DEFAULT '',
            previous_close REAL NOT NULL,
            open REAL NOT NULL,
            high REAL NOT NULL,
            low REAL NOT NULL,
            close REAL NOT NULL,
            volume_ratio REAL NOT NULL DEFAULT 0,
            turnover_rate REAL NOT NULL DEFAULT 0,
            total_mv_wan REAL NOT NULL DEFAULT 0,
            sealed_amount_wan REAL NOT NULL DEFAULT 0,
            next_open REAL,
            future_closes_json TEXT NOT NULL DEFAULT '[]',
            adj_factor REAL NOT NULL DEFAULT 0,
            qfq_base REAL NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(trade_date, code)
        );

        CREATE TABLE minute_trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trade_date TEXT NOT NULL,
            code TEXT NOT NULL,
            minute TEXT NOT NULL,
            price REAL NOT NULL,
            volume INTEGER NOT NULL DEFAULT 0,
            UNIQUE(trade_date, code, minute)
        );
        """
    )


def quote(trade_date: str, code: str, close: float, adj_factor: float = 0.0, qfq_base: float = 0.0) -> DailyQuoteIn:
    return DailyQuoteIn(
        adj_factor=adj_factor,
        qfq_base=qfq_base,
        trade_date=trade_date,
        code=code,
        name="Sample Equity",
        board=MarketBoard.main,
        previous_close=close - 0.1,
        open=close,
        high=close,
        low=close,
        close=close,
        volume_ratio=1.0,
        turnover_rate=1.0,
        total_mv_wan=100000.0,
        sealed_amount_wan=0.0,
        minute_trades=[MinuteTrade(minute="daily", price=close, volume=1000)],
    )


if __name__ == "__main__":
    unittest.main()
