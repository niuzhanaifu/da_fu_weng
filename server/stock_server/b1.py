"""B1 战法：趋势（大哥黄线 / 趋势白线）+ KDJ J 值超卖 + N 型量价结构。

选股（T 日收盘后）：
  1. 收盘价 > 大哥黄线，趋势白线 > 大哥黄线，大哥黄线向上；
  2. KDJ 的 J < 13；
  3. N 型上升结构：近 30 个交易日内有一段涨幅 >= 30% 的拉升，拉升段日均量 >= 回调段日均量的 1.8 倍
     （放量拉升、缩量回调），回调幅度 5%~25%，回调低点高于拉升起点；
  4. 上证指数收盘在 25 日均线上方才选股（大盘弱势时空仓）；
  5. 非 ST，20 日日均成交额 >= 1 亿；候选超过空仓位时，优先买拉升 / 回调量比最大的。
  参数来自两年回测：只用 2024-12~2025-12 选参，再在 2025-12~2026-12 做样本外验证。
交易（组合级回测）：
  - T+1 开盘价买入，开盘涨停买不进则放弃；买入当天不能卖出（A 股 T+1）；
  - 买入日收盘在白线上 -> 收盘跌破白线清仓；否则收盘跌破黄线清仓；
  - 收盘涨幅达到 7% 卖出 1/3，达到 20% 再卖出 1/3；第一次止盈后改为跌破白线清仓；
  - 持有满 7 个交易日收盘清仓；所有卖出按当天收盘价成交，收盘跌停卖不出则顺延；
  - 本金 10 万，最多同时持有 3 只，单只目标仓位为总资产的 1/3，可空仓（2 / 3 / 4 只对比后改为 3 只）；
  - 计入佣金（万 2.5，最低 5 元）、过户费、卖出印花税和买卖各 0.1% 滑点。
"""

from __future__ import annotations

import math
import sqlite3
from array import array
from bisect import bisect_left
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Collection, Iterable, Sequence

YELLOW_WINDOWS = (14, 28, 57, 114)
LOT_SIZE = 100
LIMIT_RATES = {"main": 0.10, "chinext": 0.20}
NAN = float("nan")
WARMUP_CALENDAR_DAYS = 300


@dataclass(frozen=True)
class B1Params:
    # ---- 选股 ----
    j_max: float = 13.0
    require_yellow_rising: bool = True
    max_close_above_yellow_pct: float | None = None
    n_lookback: int = 30
    n_min_rally_days: int = 3
    n_max_rally_days: int = 30
    n_min_rise_pct: float = 30.0
    n_min_pullback_days: int = 2
    n_min_pullback_pct: float = 5.0
    n_max_pullback_pct: float = 25.0
    n_rally_vol_ratio: float = 1.8
    # 缩量判断："avg" = 拉升期均量 / 整段回调均量 >= n_rally_vol_ratio（B1 现行）；
    # "max_day" = 拉升期最大单日量 / 信号日量 >= max_day_vol_ratio（B1_v1，信号日缩到拉升最大量的一半以下）。
    vol_rule: str = "avg"
    max_day_vol_ratio: float = 2.0
    n_signal_vol_ratio: float | None = None
    n_require_breakout_days: int = 0
    min_avg_amount_yi: float = 1.0
    min_history_bars: int = 120
    exclude_st: bool = True
    market_ma_filter: bool = True
    market_ma_days: int = 25
    # ---- 交易 ----
    initial_capital: float = 100000.0
    max_positions: int = 3
    rank_by: str = "vol_ratio"
    max_open_gap_pct: float | None = None
    exit_line_rule: str = "buy_day"
    line_tolerance_pct: float = 0.0
    tp1_pct: float = 7.0
    tp1_fraction: float = 1.0 / 3.0
    tp2_pct: float = 20.0
    tp2_fraction: float = 1.0 / 3.0
    tp_trigger: str = "close"
    after_tp_line: str = "white"
    max_hold_days: int = 7
    stop_loss_pct: float | None = None
    commission_rate: float = 0.00025
    min_commission: float = 5.0
    transfer_fee_rate: float = 0.00001
    stamp_tax_rate: float = 0.0005
    slippage_pct: float = 0.1
    exit_fill: str = "close"


DEFAULT_PARAMS = B1Params()


@dataclass(frozen=True)
class B1Variant:
    id: str
    name: str
    description: str
    params: B1Params


# 并行运行的模拟账户：B1 是正式策略，B1_v1 只改缩量判断，用来对比。
VARIANTS: dict[str, B1Variant] = {
    "b1": B1Variant(
        "b1",
        "B1（现行）",
        "缩量：拉升期均量 ÷ 整段回调均量 ≥ 1.8",
        DEFAULT_PARAMS,
    ),
    "b1_v1": B1Variant(
        "b1_v1",
        "B1_v1（对比）",
        "缩量：拉升期最大单日量 ÷ 当日量 ≥ 2（当日缩到最大量一半以下），其余规则与 B1 相同",
        B1Params(vol_rule="max_day"),
    ),
}


# ---------------------------------------------------------------------------
# 数据
# ---------------------------------------------------------------------------


@dataclass
class Series:
    """单只股票的行情和指标。数值序列在构建完成后转成 array('d') 以节省内存，指标未就绪时为 NaN。"""

    code: str
    name: str
    board: str
    dates: list[str] = field(default_factory=list)
    open: list[float] = field(default_factory=list)
    high: list[float] = field(default_factory=list)
    low: list[float] = field(default_factory=list)
    close: list[float] = field(default_factory=list)
    prev_close: list[float] = field(default_factory=list)
    volume: list[float] = field(default_factory=list)
    st: bytearray = field(default_factory=bytearray)
    white: list[float] = field(default_factory=list)
    yellow: list[float] = field(default_factory=list)
    j: list[float] = field(default_factory=list)
    avg_amount: list[float] = field(default_factory=list)

    def index_on(self, trade_date: str) -> int | None:
        index = bisect_left(self.dates, trade_date)
        if index < len(self.dates) and self.dates[index] == trade_date:
            return index
        return None


def date_days_before(trade_date: str, days: int) -> str:
    return (datetime.strptime(trade_date, "%Y-%m-%d") - timedelta(days=days)).strftime("%Y-%m-%d")


def load_series(conn: sqlite3.Connection, start_date: str, end_date: str, board: str | None = None) -> dict[str, Series]:
    """从线上库加载行情。

    注意：库里的 previous_close 在多日批量同步时会错位，这里不使用它，统一以前一根 K 线收盘价作为昨收；
    不同批次同步的复权基准不一致，超出涨跌停幅度的跳空按除权处理并前复权校正。
    """
    load_start = date_days_before(start_date, WARMUP_CALENDAR_DAYS)
    volumes: dict[tuple[str, str], float] = {}
    for code, trade_date, volume in conn.execute(
        "SELECT code, trade_date, SUM(volume) FROM minute_trades WHERE trade_date >= ? AND trade_date <= ? GROUP BY code, trade_date",
        (load_start, end_date),
    ):
        volumes[(code, trade_date)] = float(volume or 0)
    rows = conn.execute(
        """
        SELECT code, trade_date, name, board, open, high, low, close
        FROM daily_quotes
        WHERE trade_date >= ? AND trade_date <= ?
        ORDER BY code ASC, trade_date ASC
        """,
        (load_start, end_date),
    )
    bars = (
        (code, trade_date, name, row_board, open_, high, low, close, volumes.get((code, trade_date), 0.0))
        for code, trade_date, name, row_board, open_, high, low, close in rows
        if not board or row_board == board
    )
    # 线上库已按复权因子统一前复权，不再需要按缺口推断除权。
    return build_series(bars, adjust_gaps=False)


def build_series(bars: Iterable[tuple], adjust_gaps: bool) -> dict[str, Series]:
    """bars: (code, trade_date, name, board, open, high, low, close, volume)，按 code、trade_date 升序。"""
    result: dict[str, Series] = {}
    shared_dates: dict[str, str] = {}
    for code, trade_date, name, row_board, open_, high, low, close, volume in bars:
        if not close or close <= 0 or not open_ or open_ <= 0:
            continue
        series = result.get(code)
        if series is None:
            series = Series(code=code, name=name, board=row_board)
            result[code] = series
        series.dates.append(shared_dates.setdefault(trade_date, trade_date))
        series.open.append(float(open_))
        series.high.append(float(high))
        series.low.append(float(low))
        series.close.append(float(close))
        series.volume.append(float(volume or 0.0))
        series.st.append(1 if is_st(name or "") else 0)
        series.name = name
        series.board = row_board

    for series in result.values():
        if adjust_gaps:
            adjust_price_gaps(series)
        series.prev_close = [series.close[index - 1] if index > 0 else series.open[0] for index in range(len(series.close))]
        compute_indicators(series)
        for attribute in ("open", "high", "low", "close", "prev_close", "volume", "white", "yellow", "j", "avg_amount"):
            setattr(series, attribute, array("d", getattr(series, attribute)))
    return result


def adjust_price_gaps(series: Series) -> None:
    """超出涨跌停幅度的跳空只可能来自除权（或复权基准不一致），按开盘价 / 昨收的比例把之前的价格前复权。"""
    limit = LIMIT_RATES.get(series.board, 0.10) + 0.01
    factor = 1.0
    for index in range(len(series.close) - 1, 0, -1):
        last_close = series.close[index - 1] * factor
        if last_close > 0 and (
            series.low[index] < last_close * (1.0 - limit) or series.high[index] > last_close * (1.0 + limit)
        ):
            factor *= series.open[index] / last_close
        if factor != 1.0:
            k = index - 1
            series.open[k] *= factor
            series.high[k] *= factor
            series.low[k] *= factor
            series.close[k] *= factor
            series.volume[k] /= factor


def compute_indicators(series: Series) -> None:
    closes = series.close
    n = len(closes)
    ema10: float | None = None
    white: float | None = None
    k_value: float | None = None
    d_value: float | None = None
    window_sums = {window: 0.0 for window in YELLOW_WINDOWS}
    amount_sum = 0.0
    for index in range(n):
        close = closes[index]
        ema10 = close if ema10 is None else close * (2.0 / 11.0) + ema10 * (9.0 / 11.0)
        white = ema10 if white is None else ema10 * (2.0 / 11.0) + white * (9.0 / 11.0)
        series.white.append(white)

        for window in YELLOW_WINDOWS:
            window_sums[window] += close
            if index >= window:
                window_sums[window] -= closes[index - window]
        if index + 1 >= max(YELLOW_WINDOWS):
            series.yellow.append(sum(window_sums[window] / window for window in YELLOW_WINDOWS) / len(YELLOW_WINDOWS))
        else:
            series.yellow.append(NAN)

        if index + 1 >= 9:
            highest = max(series.high[index - 8 : index + 1])
            lowest = min(series.low[index - 8 : index + 1])
            rsv = 50.0 if highest == lowest else (close - lowest) / (highest - lowest) * 100.0
            k_value = rsv if k_value is None else (rsv + 2.0 * k_value) / 3.0
            d_value = k_value if d_value is None else (k_value + 2.0 * d_value) / 3.0
            series.j.append(3.0 * k_value - 2.0 * d_value)
        else:
            series.j.append(NAN)

        amount_sum += series.volume[index] * LOT_SIZE * close
        if index >= 20:
            amount_sum -= series.volume[index - 20] * LOT_SIZE * closes[index - 20]
        series.avg_amount.append(amount_sum / 20.0 if index + 1 >= 20 else NAN)


def load_market_ma_flags(conn: sqlite3.Connection, start_date: str, end_date: str, days: int, code: str = "000001.SH") -> dict[str, bool]:
    rows = conn.execute(
        "SELECT trade_date, close FROM market_index_quotes WHERE code = ? AND trade_date >= ? AND trade_date <= ? ORDER BY trade_date",
        (code, date_days_before(start_date, WARMUP_CALENDAR_DAYS), end_date),
    ).fetchall()
    closes = [float(row[1]) for row in rows]
    flags: dict[str, bool] = {}
    for index, row in enumerate(rows):
        if index + 1 < days:
            flags[row[0]] = True
            continue
        ma = sum(closes[index + 1 - days : index + 1]) / days
        flags[row[0]] = closes[index] >= ma
    return flags


# ---------------------------------------------------------------------------
# 选股
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Signal:
    trade_date: str
    code: str
    name: str
    board: str
    index: int
    close: float
    white: float
    yellow: float
    j: float
    rise_pct: float
    pullback_pct: float
    vol_ratio: float
    signal_vol_ratio: float
    avg_amount_yi: float


def is_st(name: str) -> bool:
    normalized = name.upper().replace(" ", "")
    return "ST" in normalized or "退" in normalized


def b1_signal_at(series: Series, index: int, params: B1Params) -> Signal | None:
    if index + 1 < params.min_history_bars:
        return None
    yellow = series.yellow[index]
    j_value = series.j[index]
    if math.isnan(yellow) or math.isnan(j_value):
        return None
    close = series.close[index]
    white = series.white[index]
    if not (close > yellow and white > yellow and j_value < params.j_max):
        return None
    if params.require_yellow_rising:
        previous_yellow = series.yellow[index - 1]
        if not yellow >= previous_yellow:
            return None
    if params.max_close_above_yellow_pct is not None and close > yellow * (1.0 + params.max_close_above_yellow_pct / 100.0):
        return None
    if series.board not in LIMIT_RATES:
        return None
    name = series.name
    if params.exclude_st and series.st[index]:
        return None
    avg_amount = series.avg_amount[index]
    if not avg_amount >= params.min_avg_amount_yi * 1e8:
        return None

    structure = n_structure(series, index, params)
    if structure is None:
        return None
    rise_pct, pullback_pct, vol_ratio, signal_vol_ratio = structure
    return Signal(
        trade_date=series.dates[index],
        code=series.code,
        name=name,
        board=series.board,
        index=index,
        close=close,
        white=white,
        yellow=yellow,
        j=j_value,
        rise_pct=rise_pct,
        pullback_pct=pullback_pct,
        vol_ratio=vol_ratio,
        signal_vol_ratio=signal_vol_ratio,
        avg_amount_yi=avg_amount / 1e8,
    )


def n_structure(series: Series, index: int, params: B1Params) -> tuple[float, float, float, float] | None:
    """N 型结构：起点低点 -> 放量拉升到高点 -> 缩量回调（低点抬高），今天处在回调段。"""
    highs, lows, closes, volumes = series.high, series.low, series.close, series.volume
    start = max(0, index - params.n_lookback)
    peak_end = index - params.n_min_pullback_days
    if peak_end <= start:
        return None
    peak = max(range(start, peak_end + 1), key=lambda k: (highs[k], k))
    if peak - start < params.n_min_rally_days:
        return None
    base_start = max(start, peak - params.n_max_rally_days)
    base = min(range(base_start, peak), key=lambda k: (lows[k], -k))
    if peak - base < params.n_min_rally_days or lows[base] <= 0:
        return None

    peak_high = highs[peak]
    rise_pct = (peak_high / lows[base] - 1.0) * 100.0
    if rise_pct < params.n_min_rise_pct:
        return None
    pullback_pct = (1.0 - closes[index] / peak_high) * 100.0
    if not params.n_min_pullback_pct <= pullback_pct <= params.n_max_pullback_pct:
        return None
    if min(lows[peak + 1 : index + 1]) <= lows[base]:
        return None
    if params.n_require_breakout_days > 0:
        prior_start = max(0, base - params.n_require_breakout_days)
        if base > prior_start and peak_high <= max(highs[prior_start:base]):
            return None

    rally_volumes = volumes[base + 1 : peak + 1]
    pullback_volumes = volumes[peak + 1 : index + 1]
    if not rally_volumes or not pullback_volumes:
        return None
    rally_avg = sum(rally_volumes) / len(rally_volumes)
    pullback_avg = sum(pullback_volumes) / len(pullback_volumes)
    if rally_avg <= 0 or pullback_avg <= 0:
        return None
    vol_ratio = rally_avg / pullback_avg
    if params.vol_rule == "max_day":
        if volumes[index] <= 0 or max(rally_volumes) / volumes[index] < params.max_day_vol_ratio:
            return None
    elif vol_ratio < params.n_rally_vol_ratio:
        return None
    signal_vol_ratio = volumes[index] / rally_avg
    if params.n_signal_vol_ratio is not None and signal_vol_ratio > params.n_signal_vol_ratio:
        return None
    return rise_pct, pullback_pct, vol_ratio, signal_vol_ratio


def find_signals(
    series_by_code: dict[str, Series],
    start_date: str,
    end_date: str,
    params: B1Params,
    market_flags: dict[str, bool] | None = None,
) -> dict[str, list[Signal]]:
    result: dict[str, list[Signal]] = {}
    for series in series_by_code.values():
        for index, trade_date in enumerate(series.dates):
            if trade_date < start_date or trade_date > end_date:
                continue
            signal = b1_signal_at(series, index, params)
            if signal is None:
                continue
            if params.market_ma_filter and market_flags is not None and not market_flags.get(trade_date, True):
                continue
            result.setdefault(trade_date, []).append(signal)
    return result


def rank_signals(signals: Iterable[Signal], rank_by: str) -> list[Signal]:
    keys = {
        "j": lambda s: (s.j, s.code),
        "vol_ratio": lambda s: (-s.vol_ratio, s.code),
        "signal_vol": lambda s: (s.signal_vol_ratio, s.code),
        "rise": lambda s: (-s.rise_pct, s.code),
        "pullback": lambda s: (s.pullback_pct, s.code),
        "near_yellow": lambda s: (s.close / s.yellow, s.code),
        "amount": lambda s: (-s.avg_amount_yi, s.code),
    }
    return sorted(signals, key=keys[rank_by])


# ---------------------------------------------------------------------------
# 组合回测
# ---------------------------------------------------------------------------


@dataclass
class SellFill:
    trade_date: str
    price: float
    shares: int
    reason: str


@dataclass
class Position:
    signal: Signal
    series: Series
    buy_index: int
    buy_date: str
    buy_price: float
    shares_initial: int
    shares: int
    cost: float
    line: str = "yellow"
    tp1_done: bool = False
    tp2_done: bool = False
    proceeds: float = 0.0
    fills: list[SellFill] = field(default_factory=list)
    pending: list[tuple[int, str]] = field(default_factory=list)

    @property
    def closed(self) -> bool:
        return self.shares <= 0

    @property
    def free_shares(self) -> int:
        return self.shares - sum(shares for shares, _ in self.pending)


@dataclass
class B1Result:
    params: B1Params
    start_date: str
    end_date: str
    initial_capital: float
    final_capital: float
    positions: list[Position]
    equity_curve: list[tuple[str, float]]
    signal_count: int
    invested_by_date: dict[str, float] = field(default_factory=dict)
    # 按人工要求跳过的买入：(买入日, 信号)
    skipped: list[tuple[str, "Signal"]] = field(default_factory=list)

    @property
    def total_return_pct(self) -> float:
        return (self.final_capital / self.initial_capital - 1.0) * 100.0

    @property
    def max_drawdown_pct(self) -> float:
        peak = self.initial_capital
        drawdown = 0.0
        for _, equity in self.equity_curve:
            peak = max(peak, equity)
            drawdown = max(drawdown, (peak - equity) / peak * 100.0)
        return drawdown

    def position_pnl(self, position: Position, last_prices: dict[str, float] | None = None) -> float:
        value = position.proceeds
        if position.shares > 0:
            price = (last_prices or {}).get(position.series.code, position.series.close[-1])
            value += position.shares * price
        return value - position.cost

    def summary(self) -> dict[str, float]:
        pnls = [self.position_pnl(position) for position in self.positions]
        returns = [pnl / position.cost * 100.0 for pnl, position in zip(pnls, self.positions)]
        wins = [pnl for pnl in pnls if pnl > 0]
        losses = [pnl for pnl in pnls if pnl <= 0]
        days = len(self.equity_curve)
        annual = ((self.final_capital / self.initial_capital) ** (250.0 / days) - 1.0) * 100.0 if days > 0 else 0.0
        exposure = (
            sum(self.invested_by_date.get(date, 0.0) / equity for date, equity in self.equity_curve if equity > 0) / days * 100.0
            if days
            else 0.0
        )
        return {
            "total_return_pct": self.total_return_pct,
            "annual_return_pct": annual,
            "max_drawdown_pct": self.max_drawdown_pct,
            "trades": float(len(self.positions)),
            "win_rate_pct": len(wins) / len(pnls) * 100.0 if pnls else 0.0,
            "avg_return_pct": sum(returns) / len(returns) if returns else 0.0,
            "profit_factor": (sum(wins) / -sum(losses)) if losses and sum(losses) < 0 else float("inf") if wins else 0.0,
            "avg_hold_days": (
                sum(position_hold_days(position) for position in self.positions) / len(self.positions) if self.positions else 0.0
            ),
            "exposure_pct": exposure,
            "signals": float(self.signal_count),
        }


def position_hold_days(position: Position) -> int:
    last_date = position.fills[-1].trade_date if position.fills else position.series.dates[-1]
    last_index = position.series.index_on(last_date)
    if last_index is None:
        last_index = len(position.series.dates) - 1
    return last_index - position.buy_index


def limit_price(prev_close: float, board: str, up: bool) -> float:
    rate = LIMIT_RATES.get(board, 0.10)
    return round(prev_close * (1.0 + rate if up else 1.0 - rate), 2)


def trade_fee(amount: float, params: B1Params, sell: bool) -> float:
    fee = max(params.min_commission, amount * params.commission_rate) + amount * params.transfer_fee_rate
    if sell:
        fee += amount * params.stamp_tax_rate
    return fee


def run_portfolio(
    series_by_code: dict[str, Series],
    signals_by_date: dict[str, list[Signal]],
    start_date: str,
    end_date: str,
    params: B1Params,
    skip_buys: Collection[tuple[str, str]] = (),
) -> B1Result:
    """skip_buys：(买入日, 代码)，模拟账户当天不买这只（视同人工放弃），空出的仓位不由候补顺延。"""
    skipped: list[tuple[str, Signal]] = []
    calendar = sorted({d for series in series_by_code.values() for d in series.dates if start_date <= d <= end_date})
    cash = params.initial_capital
    holdings: list[Position] = []
    all_positions: list[Position] = []
    equity_curve: list[tuple[str, float]] = []
    invested_by_date: dict[str, float] = {}
    last_equity = params.initial_capital
    previous_date: str | None = None
    signal_count = sum(len(items) for date, items in signals_by_date.items() if start_date <= date <= end_date)

    for trade_date in calendar:
        # ---- 开盘：先执行昨天收盘后决定的卖单（exit_fill=next_open） ----
        for position in holdings:
            if position.pending:
                cash += fill_pending_at_open(position, trade_date, params)
        holdings = [position for position in holdings if not position.closed]

        # ---- 开盘：按上一交易日信号买入 ----
        if previous_date is not None:
            slots = params.max_positions - len(holdings)
            held_codes = {position.series.code for position in holdings}
            if slots > 0:
                for signal in rank_signals(signals_by_date.get(previous_date, []), params.rank_by):
                    if slots <= 0:
                        break
                    if signal.code in held_codes:
                        continue
                    series = series_by_code[signal.code]
                    index = series.index_on(trade_date)
                    if index is None or index != signal.index + 1:
                        continue
                    open_price = series.open[index]
                    prev_close = series.prev_close[index] or series.close[index - 1]
                    if open_price >= limit_price(prev_close, series.board, up=True) - 0.005:
                        continue
                    if params.max_open_gap_pct is not None and open_price > prev_close * (1.0 + params.max_open_gap_pct / 100.0):
                        continue
                    if (trade_date, signal.code) in skip_buys:
                        skipped.append((trade_date, signal))
                        slots -= 1
                        continue
                    open_price *= 1.0 + params.slippage_pct / 100.0
                    target = min(last_equity / params.max_positions, cash)
                    shares = int(target / (open_price * LOT_SIZE * (1.0 + params.commission_rate + params.transfer_fee_rate))) * LOT_SIZE
                    if shares <= 0:
                        continue
                    amount = shares * open_price
                    fee = trade_fee(amount, params, sell=False)
                    if amount + fee > cash:
                        continue
                    cash -= amount + fee
                    position = Position(
                        signal=signal,
                        series=series,
                        buy_index=index,
                        buy_date=trade_date,
                        buy_price=open_price,
                        shares_initial=shares,
                        shares=shares,
                        cost=amount + fee,
                    )
                    position.line = initial_exit_line(series, index, params)
                    holdings.append(position)
                    all_positions.append(position)
                    held_codes.add(signal.code)
                    slots -= 1

        # ---- 收盘：卖出判断（买入当天不能卖） ----
        for position in holdings:
            series = position.series
            index = series.index_on(trade_date)
            if index is None or index <= position.buy_index:
                continue
            cash += process_position_day(position, index, params)
        holdings = [position for position in holdings if not position.closed]

        invested = 0.0
        for position in holdings:
            series = position.series
            index = series.index_on(trade_date)
            price = series.close[index] if index is not None else last_close_on_or_before(series, trade_date)
            invested += position.shares * price
        last_equity = cash + invested
        equity_curve.append((trade_date, last_equity))
        invested_by_date[trade_date] = invested
        previous_date = trade_date

    result = B1Result(
        params=params,
        start_date=start_date,
        end_date=end_date,
        initial_capital=params.initial_capital,
        final_capital=last_equity,
        positions=all_positions,
        equity_curve=equity_curve,
        signal_count=signal_count,
        invested_by_date=invested_by_date,
        skipped=skipped,
    )
    return result


def last_close_on_or_before(series: Series, trade_date: str) -> float:
    index = bisect_left(series.dates, trade_date)
    if index < len(series.dates) and series.dates[index] == trade_date:
        return series.close[index]
    return series.close[max(0, index - 1)]


def initial_exit_line(series: Series, buy_index: int, params: B1Params) -> str:
    if params.exit_line_rule == "white":
        return "white"
    if params.exit_line_rule == "yellow":
        return "yellow"
    white = series.white[buy_index]
    return "white" if series.close[buy_index] >= white else "yellow"


def process_position_day(position: Position, index: int, params: B1Params) -> float:
    """处理持仓在某个交易日的卖出，返回卖出到账金额。"""
    series = position.series
    trade_date = series.dates[index]
    close = series.close[index]
    prev_close = series.prev_close[index] or series.close[index - 1]
    received = 0.0
    buy_price = position.buy_price

    # 盘中止盈（限价单）
    if params.tp_trigger == "intraday":
        for level, pct, fraction in ((1, params.tp1_pct, params.tp1_fraction), (2, params.tp2_pct, params.tp2_fraction)):
            done = position.tp1_done if level == 1 else position.tp2_done
            target = buy_price * (1.0 + pct / 100.0)
            if not done and series.high[index] >= target and position.free_shares > 0:
                fill_price = max(series.open[index], target)
                received += sell_partial(position, trade_date, fill_price, fraction, f"盘中涨{pct:.0f}%止盈", params, immediate=True)
                mark_tp(position, level, params)

    limit_down_close = close <= limit_price(prev_close, series.board, up=False) + 0.005 and close <= series.low[index] + 0.005
    if params.exit_fill == "close" and limit_down_close:
        return received
    if position.free_shares <= 0:
        return received

    hold_days = index - position.buy_index
    line_name = position.line
    line_value = series.white[index] if line_name == "white" else series.yellow[index]
    tolerance = 1.0 - params.line_tolerance_pct / 100.0
    gain_pct = (close / buy_price - 1.0) * 100.0

    if params.stop_loss_pct is not None and gain_pct <= -params.stop_loss_pct:
        return received + sell_all(position, trade_date, close, f"亏损{params.stop_loss_pct:.0f}%止损", params)
    if not math.isnan(line_value) and close < line_value * tolerance:
        label = "趋势白线" if line_name == "white" else "大哥黄线"
        return received + sell_all(position, trade_date, close, f"跌破{label}", params)
    if hold_days >= params.max_hold_days:
        return received + sell_all(position, trade_date, close, f"持有满{params.max_hold_days}个交易日", params)

    if params.tp_trigger == "close":
        if not position.tp1_done and gain_pct >= params.tp1_pct:
            received += sell_partial(position, trade_date, close, params.tp1_fraction, f"收盘涨{params.tp1_pct:.0f}%止盈", params)
            mark_tp(position, 1, params)
        if not position.tp2_done and gain_pct >= params.tp2_pct:
            received += sell_partial(position, trade_date, close, params.tp2_fraction, f"收盘涨{params.tp2_pct:.0f}%止盈", params)
            mark_tp(position, 2, params)
    return received


def mark_tp(position: Position, level: int, params: B1Params) -> None:
    if level == 1:
        position.tp1_done = True
    else:
        position.tp2_done = True
    if params.after_tp_line == "white":
        position.line = "white"


def sell_partial(
    position: Position,
    trade_date: str,
    price: float,
    fraction: float,
    reason: str,
    params: B1Params,
    immediate: bool = False,
) -> float:
    shares = partial_sell_shares(position, fraction)
    if shares <= 0:
        return 0.0
    return place_sell(position, trade_date, price, shares, reason, params, immediate)


def partial_sell_shares(position: Position, fraction: float) -> int:
    """分批止盈卖出的股数：按初始股数的比例取整手，并至少留 1 手给最后的离场条件。"""
    available = position.free_shares
    lots = int(round(position.shares_initial * fraction / LOT_SIZE))
    shares = min(max(lots, 1) * LOT_SIZE, available)
    if shares >= available and available > LOT_SIZE:
        shares = available - LOT_SIZE
    return max(shares, 0)


def sell_all(position: Position, trade_date: str, price: float, reason: str, params: B1Params) -> float:
    return place_sell(position, trade_date, price, position.free_shares, reason, params, immediate=False)


def place_sell(
    position: Position,
    trade_date: str,
    price: float,
    shares: int,
    reason: str,
    params: B1Params,
    immediate: bool,
) -> float:
    """收盘价成交（默认），或挂到下一交易日开盘成交（exit_fill=next_open，更保守）。盘中限价止盈总是立即成交。"""
    if shares <= 0:
        return 0.0
    if immediate or params.exit_fill == "close":
        return execute_sell(position, trade_date, price, shares, reason, params)
    position.pending.append((shares, reason))
    return 0.0


def fill_pending_at_open(position: Position, trade_date: str, params: B1Params) -> float:
    series = position.series
    index = series.index_on(trade_date)
    if index is None:
        return 0.0
    open_price = series.open[index]
    prev_close = series.prev_close[index]
    one_word_limit_down = (
        open_price <= limit_price(prev_close, series.board, up=False) + 0.005 and series.high[index] <= series.low[index] + 0.005
    )
    if one_word_limit_down:
        return 0.0
    received = 0.0
    orders, position.pending = position.pending, []
    for shares, reason in orders:
        received += execute_sell(position, trade_date, open_price, shares, reason + "（次日开盘卖）", params)
    return received


def execute_sell(position: Position, trade_date: str, price: float, shares: int, reason: str, params: B1Params) -> float:
    price *= 1.0 - params.slippage_pct / 100.0
    amount = shares * price
    net = amount - trade_fee(amount, params, sell=True)
    position.shares -= shares
    position.proceeds += net
    position.fills.append(SellFill(trade_date=trade_date, price=price, shares=shares, reason=reason))
    return net


def run_b1(
    conn: sqlite3.Connection,
    start_date: str,
    end_date: str,
    params: B1Params = DEFAULT_PARAMS,
    board: str | None = None,
    series_by_code: dict[str, Series] | None = None,
) -> B1Result:
    series_by_code = series_by_code if series_by_code is not None else load_series(conn, start_date, end_date, board)
    market_flags = load_market_ma_flags(conn, start_date, end_date, params.market_ma_days) if params.market_ma_filter else None
    signals = find_signals(series_by_code, start_date, end_date, params, market_flags)
    return run_portfolio(series_by_code, signals, start_date, end_date, params)


def latest_signals(
    conn: sqlite3.Connection,
    trade_date: str,
    params: B1Params = DEFAULT_PARAMS,
    board: str | None = None,
) -> list[Signal]:
    series_by_code = load_series(conn, trade_date, trade_date, board)
    market_flags = load_market_ma_flags(conn, trade_date, trade_date, params.market_ma_days) if params.market_ma_filter else None
    signals = find_signals(series_by_code, trade_date, trade_date, params, market_flags)
    return rank_signals(signals.get(trade_date, []), params.rank_by)


# ---------------------------------------------------------------------------
# 模拟账户每日操作计划
# ---------------------------------------------------------------------------


def exit_line_thresholds(series: Series, index: int) -> tuple[float, float]:
    """下一交易日收盘价低于返回值时，收盘即跌破对应的线：(趋势白线, 大哥黄线)。

    白线 = EMA(EMA(C,10),10)，黄线 = (MA14+MA28+MA57+MA114)/4，两者对当天收盘价都是线性的，
    所以“收盘 < 当天的线”可以直接解出收盘价的临界值。
    """
    alpha = 2.0 / 11.0
    ema10 = series.close[0]
    for k in range(1, index + 1):
        ema10 = series.close[k] * alpha + ema10 * (1.0 - alpha)
    white_threshold = (alpha * ema10 + series.white[index]) / (1.0 + alpha)

    if index + 2 < max(YELLOW_WINDOWS):
        return white_threshold, NAN
    weighted_sum = 0.0
    weight = 0.0
    for window in YELLOW_WINDOWS:
        previous = sum(series.close[index - window + 2 : index + 1])
        weighted_sum += previous / window
        weight += 1.0 / window
    count = len(YELLOW_WINDOWS)
    yellow_threshold = (weighted_sum / count) / (1.0 - weight / count)
    return white_threshold, yellow_threshold


def last_index_on_or_before(series: Series, trade_date: str) -> int:
    return bisect_left(series.dates, trade_date + "~") - 1


def build_daily_plan(
    conn: sqlite3.Connection,
    live_start: str,
    trade_date: str,
    params: B1Params = DEFAULT_PARAMS,
    skip_buys: Collection[tuple[str, str]] = (),
) -> dict:
    """从 live_start 起按策略规则回放模拟账户，给出 trade_date 收盘后的账户状态、当天已执行的操作和下一交易日的计划。"""
    series_by_code = load_series(conn, live_start, trade_date)
    market_flags = load_market_ma_flags(conn, live_start, trade_date, params.market_ma_days)
    signals = find_signals(series_by_code, live_start, trade_date, params, market_flags if params.market_ma_filter else None)
    result = run_portfolio(series_by_code, signals, live_start, trade_date, params, skip_buys)
    if not result.equity_curve:
        raise ValueError(f"{live_start} 至 {trade_date} 没有行情数据")
    plan_date = result.equity_curve[-1][0]
    equity = result.final_capital
    invested = result.invested_by_date.get(plan_date, 0.0)
    cash = equity - invested
    holdings = [position for position in result.positions if position.shares > 0]

    # ---- 当天已执行（模拟账户） ----
    executed: list[dict] = []
    for position in result.positions:
        if position.buy_date == plan_date:
            executed.append(
                {
                    "action": "buy",
                    "code": position.series.code,
                    "name": position.series.name,
                    "price": round(position.buy_price, 3),
                    "shares": position.shares_initial,
                    "amount": round(position.buy_price * position.shares_initial, 2),
                    "reason": f"{position.signal.trade_date} 选出，开盘买入",
                }
            )
        for fill in position.fills:
            if fill.trade_date == plan_date:
                executed.append(
                    {
                        "action": "sell",
                        "code": position.series.code,
                        "name": position.series.name,
                        "price": round(fill.price, 3),
                        "shares": fill.shares,
                        "amount": round(fill.price * fill.shares, 2),
                        "reason": fill.reason,
                    }
                )
    for skip_date, signal in result.skipped:
        if skip_date == plan_date:
            executed.append(
                {
                    "action": "skip",
                    "code": signal.code,
                    "name": signal.name,
                    "price": 0.0,
                    "shares": 0,
                    "amount": 0.0,
                    "reason": f"{signal.trade_date} 选出，按你的要求模拟账户不买入，这个仓位当天空着",
                }
            )

    # ---- 持仓：下一交易日的卖出条件 ----
    holding_plans: list[dict] = []
    for position in holdings:
        series = position.series
        index = last_index_on_or_before(series, plan_date)
        close = series.close[index]
        white_threshold, yellow_threshold = exit_line_thresholds(series, index)
        line_threshold = white_threshold if position.line == "white" else yellow_threshold
        line_label = "趋势白线" if position.line == "white" else "大哥黄线"
        next_hold_days = index + 1 - position.buy_index
        rules: list[str] = []
        take_profits: list[dict] = []
        if next_hold_days >= params.max_hold_days:
            rules.append(f"下一交易日是持有第 {next_hold_days} 个交易日：收盘全部卖出")
        else:
            rules.append(f"收盘价低于 {line_threshold:.2f}（跌破{line_label}）：收盘全部卖出")
            for level, pct, fraction, done in (
                (1, params.tp1_pct, params.tp1_fraction, position.tp1_done),
                (2, params.tp2_pct, params.tp2_fraction, position.tp2_done),
            ):
                if done:
                    continue
                price = position.buy_price * (1.0 + pct / 100.0)
                shares = partial_sell_shares(position, fraction)
                if shares <= 0:
                    continue
                take_profits.append({"level": level, "price": round(price, 2), "shares": shares, "pct": pct})
                switch = position.line != "white" and not take_profits[:-1]
                rules.append(f"收盘价不低于 {price:.2f}（涨{pct:.0f}%）：卖出 {shares} 股" + ("，之后改看趋势白线" if switch else ""))
            rules.append("收盘跌停卖不出时顺延到下一交易日")
            rules.append(f"以上都没触发：继续持有（已持有 {next_hold_days - 1} 个交易日，满 {params.max_hold_days} 个交易日收盘清仓）")
        if position.buy_date == plan_date:
            rules.insert(0, "今天刚买入，下一交易日起才能卖出")
        holding_plans.append(
            {
                "code": series.code,
                "name": series.name,
                "board": series.board,
                "buy_date": position.buy_date,
                "buy_price": round(position.buy_price, 3),
                "shares": position.shares,
                "shares_initial": position.shares_initial,
                "close": round(close, 3),
                "gain_pct": round((close / position.buy_price - 1.0) * 100.0, 2),
                "market_value": round(close * position.shares, 2),
                "exit_line": position.line,
                "exit_line_label": line_label,
                "exit_price": round(line_threshold, 2) if math.isfinite(line_threshold) else None,
                "white_threshold": round(white_threshold, 2),
                "yellow_threshold": round(yellow_threshold, 2) if math.isfinite(yellow_threshold) else None,
                "take_profits": take_profits,
                "hold_days": next_hold_days - 1,
                "sell_all_next_day": next_hold_days >= params.max_hold_days,
                "suspended": series.dates[index] != plan_date,
                "rules": rules,
            }
        )

    # ---- 下一交易日开盘买入 ----
    market_ok = market_flags.get(plan_date, True) if params.market_ma_filter else True
    slots = params.max_positions - len(holdings)
    held_codes = {position.series.code for position in holdings}
    candidates = [signal for signal in rank_signals(signals.get(plan_date, []), params.rank_by) if signal.code not in held_codes]
    buy_plans: list[dict] = []
    remaining_cash = cash
    planned = 0
    for signal in candidates:
        estimate = signal.close * (1.0 + params.slippage_pct / 100.0)
        target = min(equity / params.max_positions, remaining_cash)
        shares = int(target / (estimate * LOT_SIZE * (1.0 + params.commission_rate + params.transfer_fee_rate))) * LOT_SIZE
        primary = planned < slots and shares > 0
        if primary:
            planned += 1
            remaining_cash -= shares * estimate + trade_fee(shares * estimate, params, sell=False)
        buy_plans.append(
            {
                "rank": len(buy_plans) + 1,
                "code": signal.code,
                "name": signal.name,
                "board": signal.board,
                "close": round(signal.close, 3),
                "limit_up_price": limit_price(signal.close, signal.board, up=True),
                "shares": shares if primary else 0,
                "estimated_amount": round(shares * estimate, 2) if primary else 0.0,
                "role": "buy" if primary else "backup",
                "exit_line_label": "趋势白线" if signal.close >= signal.white else "大哥黄线",
                "white": round(signal.white, 3),
                "yellow": round(signal.yellow, 3),
                "j": round(signal.j, 2),
                "rise_pct": round(signal.rise_pct, 1),
                "pullback_pct": round(signal.pullback_pct, 1),
                "vol_ratio": round(signal.vol_ratio, 2),
            }
        )
    if not market_ok:
        buy_note = "上证收盘在 25 日均线下方，今晚不选股，下一交易日不买入"
    elif not candidates:
        buy_note = "今晚没有符合 B1 条件的股票，下一交易日不买入"
    elif slots <= 0:
        buy_note = f"已持有 {len(holdings)} 只，仓位已满，下一交易日不买入"
    else:
        buy_note = (
            f"空余 {slots} 个仓位：下一交易日开盘按顺序买入标记为“买入”的股票；"
            "开盘涨停买不进就放弃，由后面的候补顺延；股数按今天收盘价估算，以开盘价为准"
        )

    index_rows = conn.execute(
        "SELECT trade_date, close FROM market_index_quotes WHERE code = '000001.SH' AND trade_date <= ? ORDER BY trade_date DESC LIMIT ?",
        (plan_date, params.market_ma_days),
    ).fetchall()
    index_close = float(index_rows[0][1]) if index_rows else 0.0
    index_ma = sum(float(row[1]) for row in index_rows) / len(index_rows) if len(index_rows) == params.market_ma_days else 0.0

    history: list[dict] = []
    for position in sorted(result.positions, key=lambda item: item.buy_date, reverse=True):
        pnl = result.position_pnl(position)
        history.append(
            {
                "code": position.series.code,
                "name": position.series.name,
                "buy_date": position.buy_date,
                "buy_price": round(position.buy_price, 3),
                "shares": position.shares_initial,
                "status": "open" if position.shares > 0 else "closed",
                "profit_amount": round(pnl, 2),
                "return_percent": round(pnl / position.cost * 100.0, 2) if position.cost else 0.0,
                "sells": [
                    {"date": fill.trade_date, "price": round(fill.price, 3), "shares": fill.shares, "reason": fill.reason}
                    for fill in position.fills
                ],
            }
        )

    return {
        "trade_date": plan_date,
        "live_start": live_start,
        "market": {
            "index_close": round(index_close, 2),
            "index_ma": round(index_ma, 2),
            "ma_days": params.market_ma_days,
            "selecting": market_ok,
        },
        "account": {
            "initial_capital": params.initial_capital,
            "equity": round(equity, 2),
            "cash": round(cash, 2),
            "market_value": round(invested, 2),
            "total_return_percent": round(result.total_return_pct, 2),
            "max_drawdown_percent": round(result.max_drawdown_pct, 2),
            "holding_count": len(holdings),
            "max_positions": params.max_positions,
        },
        "executed": executed,
        "holdings": holding_plans,
        "buy_note": buy_note,
        "buys": buy_plans[: max(slots, 0) + 3] if market_ok else [],
        "history": history,
        "equity_curve": [{"trade_date": date, "capital": round(capital, 2)} for date, capital in result.equity_curve],
    }


# ---------------------------------------------------------------------------
# 接口输出
# ---------------------------------------------------------------------------


def to_backtest_result(result: B1Result) -> "BacktestResultOut":
    from .schemas import BacktestResultOut, BacktestTradeOut, EquityPointOut, MarketBoard

    trades: list[BacktestTradeOut] = []
    for position in result.positions:
        pnl = result.position_pnl(position)
        sold_shares = sum(fill.shares for fill in position.fills)
        reasons = [f"{fill.trade_date[5:]} {fill.reason}卖{fill.shares}股@{fill.price:.2f}" for fill in position.fills]
        if position.shares > 0:
            last_close = position.series.close[-1]
            reasons.append(f"未平仓{position.shares}股按{last_close:.2f}估值")
            sell_date = "持仓中"
            sell_value = sum(fill.price * fill.shares for fill in position.fills) + last_close * position.shares
        else:
            sell_date = position.fills[-1].trade_date
            sell_value = sum(fill.price * fill.shares for fill in position.fills)
        total_shares = sold_shares + position.shares
        line_label = "白线" if initial_exit_line(position.series, position.buy_index, result.params) == "white" else "黄线"
        trades.append(
            BacktestTradeOut(
                code=position.series.code,
                name=position.signal.name,
                board=MarketBoard(position.series.board),
                buy_date=position.buy_date,
                sell_date=sell_date,
                buy_price=position.buy_price,
                sell_price=sell_value / total_shares if total_shares else position.buy_price,
                shares=position.shares_initial,
                position_amount=position.buy_price * position.shares_initial,
                profit_amount=pnl,
                stop_loss_price=finite_or_zero(
                    position.series.white[position.buy_index]
                    if line_label == "白线"
                    else position.series.yellow[position.buy_index]
                ),
                return_percent=pnl / position.cost * 100.0 if position.cost else 0.0,
                exit_reason=f"B1（守{line_label}）：" + "；".join(reasons),
            )
        )
    wins = sum(1 for trade in trades if trade.profit_amount > 0)
    return BacktestResultOut(
        initial_capital=result.initial_capital,
        final_capital=result.final_capital,
        total_trades=len(trades),
        win_rate=wins / len(trades) * 100.0 if trades else 0.0,
        total_return_percent=result.total_return_pct,
        max_drawdown_percent=result.max_drawdown_pct,
        trades=sorted(trades, key=lambda item: item.buy_date, reverse=True),
        equity_curve=[EquityPointOut(trade_date=date, capital=capital) for date, capital in result.equity_curve],
    )


def finite_or_zero(value: float) -> float:
    return value if math.isfinite(value) else 0.0
