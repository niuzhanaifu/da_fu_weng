import unittest
from dataclasses import replace
from datetime import datetime, timedelta

from stock_server import b1


def trading_dates(start: str, count: int) -> list[str]:
    day = datetime.strptime(start, "%Y-%m-%d")
    result = []
    while len(result) < count:
        if day.weekday() < 5:
            result.append(day.strftime("%Y-%m-%d"))
        day += timedelta(days=1)
    return result


def setup_closes() -> tuple[list[float], list[float]]:
    """140 根缓慢上涨 -> 6 天放量拉升 -> 5 天缩量回调（J 跌到 13 以下）。"""
    closes = [10.0 + index * 0.03 for index in range(140)]
    volumes = [100000.0] * 140
    price = closes[-1]
    for _ in range(6):
        price *= 1.04
        closes.append(price)
        volumes.append(300000.0)
    for _ in range(5):
        price *= 0.965
        closes.append(price)
        volumes.append(90000.0)
    return closes, volumes


def bars_from_closes(code: str, dates: list[str], closes: list[float], volumes: list[float], opens: list[float] | None = None):
    rows = []
    for index, close in enumerate(closes):
        open_ = opens[index] if opens else (closes[index - 1] if index else close)
        high = max(open_, close) * 1.005
        low = min(open_, close) * 0.995
        rows.append((code, dates[index], "测试股份", "main", open_, high, low, close, volumes[index]))
    return rows


def lenient_params(**overrides) -> b1.B1Params:
    """合成数据的拉升幅度 / 成交额小于正式参数的门槛，测试规则本身时放宽这几项。"""
    params = replace(b1.DEFAULT_PARAMS, min_avg_amount_yi=0.0, n_min_rise_pct=15.0, n_rally_vol_ratio=1.3, slippage_pct=0.0)
    return replace(params, **overrides)


class B1SignalTest(unittest.TestCase):
    def test_signal_on_shrinking_pullback_after_volume_rally(self):
        closes, volumes = setup_closes()
        dates = trading_dates("2024-01-01", len(closes))
        series = b1.build_series(bars_from_closes("600001", dates, closes, volumes), adjust_gaps=False)["600001"]
        index = len(closes) - 1
        self.assertLess(series.j[index], 13.0)
        self.assertGreater(series.close[index], series.yellow[index])
        self.assertGreater(series.white[index], series.yellow[index])
        signal = b1.b1_signal_at(series, index, lenient_params())
        self.assertIsNotNone(signal)
        self.assertGreater(signal.vol_ratio, 1.5)
        self.assertGreater(signal.rise_pct, 20.0)

    def test_no_signal_when_pullback_volume_is_not_shrinking(self):
        closes, volumes = setup_closes()
        volumes[-5:] = [400000.0] * 5
        dates = trading_dates("2024-01-01", len(closes))
        series = b1.build_series(bars_from_closes("600001", dates, closes, volumes), adjust_gaps=False)["600001"]
        self.assertIsNone(b1.b1_signal_at(series, len(closes) - 1, lenient_params()))

    def test_v1_max_day_volume_rule(self):
        """回调段均量不够小（B1 不选），但信号日缩到拉升最大量一半以下（B1_v1 选）。"""
        closes, volumes = setup_closes()
        volumes[-5:] = [300000.0, 280000.0, 250000.0, 200000.0, 120000.0]
        dates = trading_dates("2024-01-01", len(closes))
        series = b1.build_series(bars_from_closes("600001", dates, closes, volumes), adjust_gaps=False)["600001"]
        index = len(closes) - 1
        self.assertIsNone(b1.b1_signal_at(series, index, lenient_params(n_rally_vol_ratio=1.8)))
        signal = b1.b1_signal_at(series, index, lenient_params(n_rally_vol_ratio=1.8, vol_rule="max_day"))
        self.assertIsNotNone(signal)
        self.assertLess(signal.vol_ratio, 1.8)  # 排序仍用拉升/回调均量比，这里达不到 B1 的门槛

        volumes[-1] = 200000.0  # 当日量只缩到最大量的 2/3
        series = b1.build_series(bars_from_closes("600001", dates, closes, volumes), adjust_gaps=False)["600001"]
        self.assertIsNone(b1.b1_signal_at(series, index, lenient_params(vol_rule="max_day")))

    def test_variants_differ_only_in_volume_rule(self):
        base = b1.VARIANTS["b1"].params
        v1 = b1.VARIANTS["b1_v1"].params
        self.assertEqual(base, b1.DEFAULT_PARAMS)
        self.assertEqual(replace(v1, vol_rule="avg"), base)
        self.assertEqual(v1.max_day_vol_ratio, 2.0)

    def test_no_signal_for_st_stock(self):
        closes, volumes = setup_closes()
        dates = trading_dates("2024-01-01", len(closes))
        rows = [row[:2] + ("*ST测试",) + row[3:] for row in bars_from_closes("600001", dates, closes, volumes)]
        # 只有信号当天是 ST 名称也要排除
        rows = [row if index == len(rows) - 1 else row[:2] + ("测试股份",) + row[3:] for index, row in enumerate(rows)]
        series = b1.build_series(rows, adjust_gaps=False)["600001"]
        self.assertIsNone(b1.b1_signal_at(series, len(closes) - 1, lenient_params()))

    def test_default_params_require_thirty_percent_rally(self):
        closes, volumes = setup_closes()
        dates = trading_dates("2024-01-01", len(closes))
        series = b1.build_series(bars_from_closes("600001", dates, closes, volumes), adjust_gaps=False)["600001"]
        self.assertIsNone(b1.b1_signal_at(series, len(closes) - 1, replace(b1.DEFAULT_PARAMS, min_avg_amount_yi=0.0)))

    def test_market_filter_drops_signals_when_index_below_ma(self):
        closes, volumes = setup_closes()
        dates = trading_dates("2024-01-01", len(closes))
        series_by_code = b1.build_series(bars_from_closes("600001", dates, closes, volumes), adjust_gaps=False)
        params = lenient_params()
        day = dates[-1]
        self.assertEqual(len(b1.find_signals(series_by_code, day, day, params, {day: True})[day]), 1)
        self.assertEqual(b1.find_signals(series_by_code, day, day, params, {day: False}), {})

    def test_gap_beyond_limit_is_forward_adjusted(self):
        closes = [20.0] * 10 + [10.0] * 10
        volumes = [1000.0] * 20
        dates = trading_dates("2024-01-01", 20)
        series = b1.build_series(bars_from_closes("600001", dates, closes, volumes, opens=closes), adjust_gaps=True)["600001"]
        self.assertAlmostEqual(series.close[0], 10.0)
        self.assertAlmostEqual(series.volume[0], 2000.0)


class B1PortfolioTest(unittest.TestCase):
    def run_single(self, after_closes: list[float], params: b1.B1Params | None = None, buy_open: float | None = None):
        closes, volumes = setup_closes()
        signal_index = len(closes) - 1
        opens = [closes[index - 1] if index else closes[0] for index in range(len(closes))]
        last = closes[-1]
        for close in after_closes:
            opens.append(last)
            closes.append(close)
            volumes.append(100000.0)
            last = close
        if buy_open is not None:
            opens[signal_index + 1] = buy_open
        dates = trading_dates("2024-01-01", len(closes))
        series_by_code = b1.build_series(bars_from_closes("600001", dates, closes, volumes, opens), adjust_gaps=False)
        params = params or lenient_params()
        signal = b1.b1_signal_at(series_by_code["600001"], signal_index, params)
        self.assertIsNotNone(signal)
        result = b1.run_portfolio(series_by_code, {dates[signal_index]: [signal]}, dates[signal_index], dates[-1], params)
        return result, dates, signal_index

    def test_buy_next_open_and_cannot_sell_on_buy_day(self):
        closes, _ = setup_closes()
        base = closes[-1]
        result, dates, signal_index = self.run_single([base * 0.5, base * 0.5, base * 0.5])
        position = result.positions[0]
        self.assertEqual(position.buy_date, dates[signal_index + 1])
        self.assertAlmostEqual(position.buy_price, base)
        # 买入当天暴跌也不能卖，次日收盘才卖出
        self.assertEqual(position.fills[0].trade_date, dates[signal_index + 2])
        self.assertEqual(position.shares, 0)

    def test_take_profit_one_third_then_white_line_exit(self):
        closes, _ = setup_closes()
        base = closes[-1]
        result, dates, signal_index = self.run_single([base * 1.01, base * 1.08, base * 1.21, base * 0.9])
        position = result.positions[0]
        reasons = [fill.reason for fill in position.fills]
        self.assertEqual(reasons[0], "收盘涨7%止盈")
        self.assertEqual(reasons[1], "收盘涨20%止盈")
        self.assertIn("跌破", reasons[2])
        third = round(position.shares_initial / 3 / 100) * 100
        self.assertEqual(position.fills[0].shares, third)
        self.assertEqual(position.fills[1].shares, third)
        self.assertEqual(position.shares, 0)

    def test_next_open_exit_fill_with_slippage(self):
        closes, _ = setup_closes()
        base = closes[-1]
        params = lenient_params(exit_fill="next_open", slippage_pct=0.1)
        result, dates, signal_index = self.run_single([base * 0.95, base * 0.5, base * 0.6], params)
        position = result.positions[0]
        self.assertAlmostEqual(position.buy_price, base * 1.001)
        # 第二天收盘跌破黄线，第三天开盘（= 第二天收盘价）减滑点卖出
        self.assertEqual(position.fills[0].trade_date, dates[signal_index + 3])
        self.assertAlmostEqual(position.fills[0].price, base * 0.5 * 0.999)
        self.assertIn("次日开盘卖", position.fills[0].reason)

    def test_max_hold_days_exit(self):
        closes, _ = setup_closes()
        base = closes[-1]
        path = [base * (1.0 + 0.002 * day) for day in range(12)]
        result, dates, signal_index = self.run_single(path, lenient_params(exit_line_rule="yellow"))
        position = result.positions[0]
        self.assertEqual(position.fills[-1].reason, "持有满7个交易日")
        self.assertEqual(position.fills[-1].trade_date, dates[signal_index + 1 + 7])

    def test_skip_when_open_at_limit_up(self):
        closes, _ = setup_closes()
        base = closes[-1]
        result, _, _ = self.run_single([base * 1.1, base * 1.1], buy_open=round(base * 1.1, 2))
        self.assertEqual(result.positions, [])

    def test_max_positions_and_fees(self):
        closes, volumes = setup_closes()
        signal_index = len(closes) - 1
        base = closes[-1]
        closes = closes + [base] * 3
        volumes = volumes + [100000.0] * 3
        dates = trading_dates("2024-01-01", len(closes))
        rows = []
        for number in range(6):
            rows.extend(bars_from_closes(f"60000{number}", dates, closes, volumes))
        series_by_code = b1.build_series(rows, adjust_gaps=False)
        params = lenient_params()
        signals = [b1.b1_signal_at(series, signal_index, params) for series in series_by_code.values()]
        result = b1.run_portfolio(series_by_code, {dates[signal_index]: signals}, dates[signal_index], dates[-1], params)
        self.assertEqual(len(result.positions), params.max_positions)
        for position in result.positions:
            self.assertLessEqual(position.buy_price * position.shares_initial, 100000.0 / params.max_positions)
            self.assertGreater(position.cost, position.buy_price * position.shares_initial)

    def test_skip_buy_leaves_slot_empty(self):
        closes, volumes = setup_closes()
        signal_index = len(closes) - 1
        base = closes[-1]
        closes = closes + [base] * 3
        volumes = volumes + [100000.0] * 3
        dates = trading_dates("2024-01-01", len(closes))
        rows = []
        for number in range(6):
            rows.extend(bars_from_closes(f"60000{number}", dates, closes, volumes))
        series_by_code = b1.build_series(rows, adjust_gaps=False)
        params = lenient_params()
        signals = [b1.b1_signal_at(series, signal_index, params) for series in series_by_code.values()]
        ranked = b1.rank_signals(signals, params.rank_by)
        skip_code = ranked[0].code
        buy_date = dates[signal_index + 1]
        result = b1.run_portfolio(
            series_by_code, {dates[signal_index]: signals}, dates[signal_index], dates[-1], params, {(buy_date, skip_code)}
        )
        bought = [position.series.code for position in result.positions]
        self.assertNotIn(skip_code, bought)
        self.assertEqual(len(bought), params.max_positions - 1)  # 空出的仓位不由候补顺延
        self.assertEqual([(d, s.code) for d, s in result.skipped], [(buy_date, skip_code)])


if __name__ == "__main__":
    unittest.main()


def plan_db(rows):
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.executescript(
        """
        CREATE TABLE daily_quotes (code TEXT, trade_date TEXT, name TEXT, board TEXT,
            open REAL, high REAL, low REAL, close REAL);
        CREATE TABLE minute_trades (code TEXT, trade_date TEXT, volume REAL);
        CREATE TABLE market_index_quotes (code TEXT, trade_date TEXT, close REAL);
        """
    )
    for code, trade_date, name, board, open_, high, low, close, volume in rows:
        conn.execute("INSERT INTO daily_quotes VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (code, trade_date, name, board, open_, high, low, close))
        conn.execute("INSERT INTO minute_trades VALUES (?, ?, ?)", (code, trade_date, volume))
    for trade_date in sorted({row[1] for row in rows}):
        conn.execute("INSERT INTO market_index_quotes VALUES ('000001.SH', ?, 3000)", (trade_date,))
    return conn


class B1DailyPlanTest(unittest.TestCase):
    def test_exit_thresholds_match_next_day_lines(self):
        closes, volumes = setup_closes()
        dates = trading_dates("2024-01-01", len(closes) + 1)
        series = b1.build_series(bars_from_closes("600001", dates[:-1], closes, volumes), adjust_gaps=False)["600001"]
        white_threshold, yellow_threshold = b1.exit_line_thresholds(series, len(closes) - 1)
        for threshold, line in ((white_threshold, "white"), (yellow_threshold, "yellow")):
            for factor, below in ((0.999, True), (1.001, False)):
                next_close = threshold * factor
                rows = bars_from_closes("600001", dates, closes + [next_close], volumes + [100000.0])
                extended = b1.build_series(rows, adjust_gaps=False)["600001"]
                value = getattr(extended, line)[-1]
                self.assertEqual(next_close < value, below, (line, factor))

    def test_plan_lists_buy_then_holding_rules(self):
        closes, volumes = setup_closes()
        dates = trading_dates("2024-01-01", len(closes) + 1)
        params = lenient_params()
        signal_date = dates[len(closes) - 1]

        conn = plan_db(bars_from_closes("600001", dates[:-1], closes, volumes))
        plan = b1.build_daily_plan(conn, signal_date, signal_date, params)
        self.assertEqual(plan["trade_date"], signal_date)
        self.assertEqual(plan["holdings"], [])
        self.assertEqual([item["code"] for item in plan["buys"]], ["600001"])
        self.assertEqual(plan["buys"][0]["role"], "buy")
        self.assertGreater(plan["buys"][0]["shares"], 0)
        self.assertEqual(plan["buys"][0]["shares"] % 100, 0)

        next_close = closes[-1] * 1.01
        conn = plan_db(bars_from_closes("600001", dates, closes + [next_close], volumes + [100000.0]))
        plan = b1.build_daily_plan(conn, signal_date, dates[-1], params)
        self.assertEqual([item["action"] for item in plan["executed"]], ["buy"])
        self.assertEqual(len(plan["holdings"]), 1)
        holding = plan["holdings"][0]
        self.assertIn("今天刚买入", holding["rules"][0])
        self.assertEqual([item["level"] for item in holding["take_profits"]], [1, 2])
        self.assertAlmostEqual(plan["account"]["equity"], plan["account"]["cash"] + plan["account"]["market_value"], places=1)

    def test_plan_has_no_buys_when_market_below_ma(self):
        closes, volumes = setup_closes()
        dates = trading_dates("2024-01-01", len(closes))
        conn = plan_db(bars_from_closes("600001", dates, closes, volumes))
        conn.execute("UPDATE market_index_quotes SET close = 2000 WHERE trade_date = ?", (dates[-1],))
        plan = b1.build_daily_plan(conn, dates[-1], dates[-1], lenient_params())
        self.assertFalse(plan["market"]["selecting"])
        self.assertEqual(plan["buys"], [])
        self.assertIn("25 日均线下方", plan["buy_note"])
