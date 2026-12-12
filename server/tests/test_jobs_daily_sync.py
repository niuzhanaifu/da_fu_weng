import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from stock_server.jobs import daily_sync, sync_until_complete


class FakeClock:
    def __init__(self, start: datetime):
        self.current = start
        self.sleeps: list[float] = []

    def now(self) -> datetime:
        return self.current

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.current += timedelta(seconds=seconds)


class SyncRetryTest(unittest.TestCase):
    def test_stops_retrying_after_success(self):
        clock = FakeClock(datetime(2026, 12, 10, 20, 30))
        outcomes = [RuntimeError("daily_basic returned too few rows"), "incomplete", "ok", "ok"]
        state = {"complete": False}

        def sync():
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            state["complete"] = outcome == "ok"

        with patch("stock_server.jobs.log"):
            ok = sync_until_complete(sync, lambda: state["complete"], datetime(2026, 12, 10, 23, 0), 900, clock.now, clock.sleep)
        self.assertTrue(ok)
        self.assertEqual(clock.sleeps, [900, 900])
        self.assertEqual(outcomes, ["ok"])

    def test_gives_up_at_deadline(self):
        clock = FakeClock(datetime(2026, 12, 10, 20, 30))
        calls = []

        def sync():
            calls.append(clock.now())
            raise RuntimeError("not ready")

        with patch("stock_server.jobs.log"):
            ok = sync_until_complete(sync, lambda: False, datetime(2026, 12, 10, 23, 0), 900, clock.now, clock.sleep)
        self.assertFalse(ok)
        # 20:30 起每 15 分钟一次，最后一次 23:00
        self.assertEqual(calls[0], datetime(2026, 12, 10, 20, 30))
        self.assertEqual(calls[-1], datetime(2026, 12, 10, 23, 0))
        self.assertEqual(len(calls), 11)

    def test_skips_non_trading_day(self):
        with (
            patch("stock_server.jobs.settings") as settings,
            patch("stock_server.jobs.open_trade_dates", return_value=[]),
            patch("stock_server.jobs.sync_tushare_quotes") as sync,
            patch("stock_server.jobs.log"),
        ):
            settings.tushare_token = "token"
            self.assertTrue(daily_sync(None, "2026-10-01", "23:00", 15))
        sync.assert_not_called()

    def test_runs_selection_and_plan_after_sync(self):
        with (
            patch("stock_server.jobs.settings") as settings,
            patch("stock_server.jobs.open_trade_dates", return_value=["20261210"]),
            patch("stock_server.jobs.sync_tushare_quotes") as sync,
            patch("stock_server.jobs.count_quotes", return_value=5000),
            patch("stock_server.jobs.run_daily_selection") as selection,
            patch("stock_server.jobs.get_b1_plan", return_value={"trade_date": "2026-12-10", "account": {"equity": 1}, "holdings": [], "buys": []}) as plan,
            patch("stock_server.jobs.log"),
        ):
            settings.tushare_token = "token"
            self.assertTrue(daily_sync("conn", "2026-12-10", "23:00", 15))
        sync.assert_called_once()
        selection.assert_called_once()
        self.assertEqual(
            [c.kwargs["strategy"] for c in plan.call_args_list],
            ["b1", "b1_v1"],
        )
        for c in plan.call_args_list:
            self.assertEqual(c.args, ("conn", "2026-12-10"))
            self.assertTrue(c.kwargs["refresh"])

    def test_one_plan_failure_does_not_block_the_other(self):
        def fake_plan(conn, trade_date, refresh, strategy):
            if strategy == "b1":
                raise ValueError("boom")
            return {"trade_date": trade_date, "account": {"equity": 1}, "holdings": [], "buys": []}

        with (
            patch("stock_server.jobs.settings") as settings,
            patch("stock_server.jobs.open_trade_dates", return_value=["20261210"]),
            patch("stock_server.jobs.sync_tushare_quotes"),
            patch("stock_server.jobs.count_quotes", return_value=5000),
            patch("stock_server.jobs.run_daily_selection"),
            patch("stock_server.jobs.get_b1_plan", side_effect=fake_plan) as plan,
            patch("stock_server.jobs.log"),
        ):
            settings.tushare_token = "token"
            self.assertTrue(daily_sync("conn", "2026-12-10", "23:00", 15))
        self.assertEqual(plan.call_count, 2)


if __name__ == "__main__":
    unittest.main()
