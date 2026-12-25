"""M3 回测核心引擎：强制 known_at、T+1 开盘成交、公司行动、停牌/涨跌停拦截、佣金滑点与逐笔账本。"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Callable

from ms.pit.store import PitStore
from ms.pit.timeutil import epoch


@dataclass(frozen=True)
class BacktestConfig:
    ticker: str
    start_day: str
    end_day: str
    initial_cash: float = 1_000_000.0
    commission_rate: float = 0.0002   # 万二单边
    min_commission: float = 0.0
    slippage_rate: float = 0.0005     # 5 bps 单边
    lot_size: int = 100
    price_limit_pct: float | None = 0.10  # None 表示关闭涨跌停近似拦截
    rebalance_band: float = 0.05      # 目标仓位与当前仓位偏差 <= 此值时不调仓（目标为 0 或 1 的清仓/满仓除外）
    limit_eps: float = 1e-4
    decision_time: str = '18:00:00+08:00'  # 与 M2 A 股日线 exchange_rule 可用时刻对齐


@dataclass
class BacktestResult:
    strategy_id: str
    config: BacktestConfig
    daily: list[dict] = field(default_factory=list)
    trades: list[dict] = field(default_factory=list)
    actions_applied: list[dict] = field(default_factory=list)
    blocked_orders: list[dict] = field(default_factory=list)
    signals: list[dict] = field(default_factory=list)


class PitBacktestData:
    """围绕只读 PitStore 的内存 PIT 视图。

    每次读取依然严格按 `available_ts <= epoch(known_at)` 筛选并按
    `(available_ts DESC, revision_seq DESC, id DESC)` 取最新修订，与
    `PitStore.query_as_of(..., known_at=...)` 数学等价，避免逐日全表扫描开销。
    """

    def __init__(self, store: PitStore, ticker: str, *, end_day: str,
                 macro_series: tuple[str, ...] = ('BAA10Y',)):
        if not store.readonly:
            raise ValueError('回测只允许传入 readonly=True 的 PitStore')
        self.store = store
        self.ticker = ticker
        self.end_day = end_day
        self.macro_series = tuple(macro_series)

        # 读取截至 end_day 之后仍可能包含修订的原始行，随后在每次查询时严格按 available_ts <= known_at 过滤
        con = store._con
        cur = con.execute(
            'SELECT r.*, i.publish_day FROM tradable_bars r '
            'JOIN instruments i ON i.ticker = r.ticker '
            'WHERE r.ticker = ? AND r.day <= ? '
            'ORDER BY r.day, r.available_ts, r.revision_seq, r.id',
            (ticker, end_day),
        )
        cols = [d[0] for d in cur.description]
        self._bar_rows = [dict(zip(cols, r)) for r in cur.fetchall()]

        cur = con.execute(
            'SELECT * FROM corporate_actions '
            'WHERE ticker = ? AND ex_day <= ? '
            'ORDER BY ex_day, available_ts, revision_seq, id',
            (ticker, end_day),
        )
        cols = [d[0] for d in cur.description]
        self._action_rows = [dict(zip(cols, r)) for r in cur.fetchall()]

        self._macro_rows: dict[str, list[dict]] = {}
        for sid in self.macro_series:
            cur = con.execute(
                'SELECT m.*, s.vintage_coverage_start, s.timezone AS series_timezone '
                'FROM macro_vintages m JOIN series_meta s ON s.series_id = m.series_id '
                'WHERE m.series_id = ? '
                'ORDER BY m.effective_day, m.available_ts, m.revision_seq, m.id',
                (sid,),
            )
            cols = [d[0] for d in cur.description]
            self._macro_rows[sid] = [dict(zip(cols, r)) for r in cur.fetchall()]

        # 交易所交易日历（用于判断停牌日）
        cur = con.execute(
            'SELECT day, is_open FROM calendar WHERE day <= ? ORDER BY day',
            (end_day,),
        )
        self.open_days = [r[0] for r in cur.fetchall() if r[1] == 1]

    @staticmethod
    def _latest_by_key(rows: list[dict], kts: int, key_fn) -> list[dict]:
        best: dict = {}
        for r in rows:
            if r['available_ts'] > kts:
                continue
            k = key_fn(r)
            rank = (r['available_ts'], r['revision_seq'], r['id'])
            prev = best.get(k)
            if prev is None or rank > prev[0]:
                best[k] = (rank, r)
        return [v[1] for _, v in sorted(best.items(), key=lambda kv: kv[0])]

    def tradable_bars(self, *, known_at: str, end_day: str | None = None) -> list[dict]:
        kts = epoch(known_at)
        rows = self._latest_by_key(self._bar_rows, kts, lambda r: r['day'])
        out = [
            r for r in rows
            if (r['publish_day'] is None or r['day'] >= r['publish_day'])
            and (end_day is None or r['day'] <= end_day)
        ]
        out.sort(key=lambda r: r['day'])
        return out

    def actions(self, *, known_at: str, end_day: str | None = None) -> list[dict]:
        kts = epoch(known_at)
        rows = self._latest_by_key(self._action_rows, kts, lambda r: r['action_group'])
        out = [
            r for r in rows
            if r['terms_complete'] == 1
            and r['include_in_pit_default'] == 1
            and r['verification_status'] in ('pdf_only', 'cross_checked')
            and (end_day is None or r['ex_day'] <= end_day)
        ]
        out.sort(key=lambda r: (r['ex_day'], r['kind'], r['id']))
        return out

    def macro(self, series_id: str, *, known_at: str, non_null: bool = True) -> list[dict]:
        kts = epoch(known_at)
        rows = self._latest_by_key(self._macro_rows.get(series_id, []), kts, lambda r: r['effective_day'])
        if non_null:
            rows = [r for r in rows if r['value'] is not None]
        rows.sort(key=lambda r: r['effective_day'])
        return rows

    def adjusted_bars(self, *, known_at: str, end_day: str | None = None) -> list[dict]:
        """按 known_at 动态计算含息复权总回报指数（供策略信号计算使用，严禁未来分红泄漏）。"""
        bars = self.tradable_bars(known_at=known_at, end_day=end_day)
        acts = self.actions(known_at=known_at, end_day=end_day)
        by_ex: dict[str, list[dict]] = {}
        for a in acts:
            by_ex.setdefault(a['ex_day'], []).append(a)
        out = []
        tr_index = 1.0
        for i, b in enumerate(bars):
            cp = float(bars[i - 1]['close']) if i > 0 else None
            day_acts = by_ex.get(b['day'], [])
            cash = sum(float(a['cash_per_share'] or 0.0) for a in day_acts)
            ratio = 1.0
            for a in day_acts:
                ratio *= float(a['ratio'])
            close = float(b['close'])
            if cp is not None and cp > 0:
                tr_gross = (close * ratio + cash) / cp
                tr_index *= tr_gross
            else:
                tr_gross = None
            out.append({
                'day': b['day'],
                'open': float(b['open']),
                'high': float(b['high']),
                'low': float(b['low']),
                'close': close,
                'tr_gross': tr_gross,
                'tr_index': tr_index,
            })
        return out


SignalFn = Callable[[str, str, PitBacktestData], float]


def _check_price_limit(side: str, open_px: float, ref_close: float | None,
                       limit_pct: float | None, eps: float) -> bool:
    """True 表示被涨跌停拦截无法成交。"""
    if limit_pct is None or ref_close is None or ref_close <= 0:
        return False
    if side == 'buy' and open_px >= ref_close * (1.0 + limit_pct - eps):
        return True
    if side == 'sell' and open_px <= ref_close * (1.0 - limit_pct + eps):
        return True
    return False


def _calc_commission(notional: float, rate: float, min_comm: float) -> float:
    if notional <= 0:
        return 0.0
    return max(min_comm, notional * rate)


def _round_lot(shares: float, lot_size: int) -> float:
    if lot_size <= 0:
        return max(0.0, shares)
    return math.floor(max(0.0, shares) / lot_size) * lot_size


def run_backtest(
    strategy_id: str,
    signal_fn: SignalFn,
    data: PitBacktestData,
    config: BacktestConfig,
) -> BacktestResult:
    """执行单标的 + 现金 PIT 回测。

    严格时序：
    - 每日 D 早晨（09:00+08:00）：应用已知 ex_day == D 的分红与折算
    - 每日 D 开盘：执行上一交易日收盘产生的挂单（停牌/涨跌停拦截则保留或记录）
    - 每日 D 收盘：按收盘价估值并记录权益曲线
    - 每日 D 收盘后（15:00+08:00）：以显式 known_at 调用 signal_fn 产生下一个交易日的目标仓位
    """
    if config.initial_cash <= 0:
        raise ValueError('initial_cash 必须为正数')

    days = [d for d in data.open_days if config.start_day <= d <= config.end_day]
    if not days:
        raise ValueError(f'区间 {config.start_day}..{config.end_day} 内无交易日')

    res = BacktestResult(strategy_id=strategy_id, config=config)
    cash = float(config.initial_cash)
    shares = 0.0
    last_close: float | None = None
    pending_target: float | None = None
    pending_signal_day: str | None = None
    applied_action_groups: set[str] = set()

    # 若 start_day 之前已有历史交易日，取前一日收盘作首个参考价（仅用 start_day 之前已知数据）
    pre_bars = data.tradable_bars(known_at=f'{config.start_day}T09:00:00+08:00', end_day=config.end_day)
    pre_bars = [b for b in pre_bars if b['day'] < config.start_day]
    if pre_bars:
        last_close = float(pre_bars[-1]['close'])

    for day in days:
        morning_known = f'{day}T09:30:00+08:00'  # 与 M2 公告日期级保守可用时刻 09:30+08:00 对齐（盘前已确定除权除息）
        close_known = f'{day}T{config.decision_time}'

        # 1) 公司行动（ex_day == day 且 09:00 前已知）
        day_cash_div = 0.0
        day_ratio = 1.0
        if shares > 0:
            acts = [a for a in data.actions(known_at=morning_known, end_day=day)
                    if a['ex_day'] == day and a['action_group'] not in applied_action_groups]
            for a in acts:
                applied_action_groups.add(a['action_group'])
                c_ps = float(a['cash_per_share'] or 0.0)
                ratio = float(a['ratio'])
                div_amount = shares * c_ps
                shares_before = shares
                if c_ps != 0.0:
                    cash += div_amount
                    day_cash_div += c_ps
                if ratio != 1.0:
                    shares = shares * ratio
                    day_ratio *= ratio
                res.actions_applied.append({
                    'day': day,
                    'action_group': a['action_group'],
                    'kind': a['kind'],
                    'cash_per_share': c_ps,
                    'ratio': ratio,
                    'shares_before': shares_before,
                    'shares_after': shares,
                    'cash_received': div_amount,
                    'known_at': morning_known,
                })

        # 2) 当日是否可交易
        today_bars = [b for b in data.tradable_bars(known_at=close_known, end_day=day) if b['day'] == day]
        bar = today_bars[-1] if today_bars else None

        # 3) 执行挂单（最早 T+1 开盘）
        if pending_target is not None:
            if bar is None:
                res.blocked_orders.append({
                    'day': day,
                    'signal_day': pending_signal_day,
                    'target_weight': pending_target,
                    'reason': 'halted',
                })
            else:
                open_px = float(bar['open'])
                ref_close = ((last_close - day_cash_div) / day_ratio) if (last_close is not None and day_ratio > 0) else last_close
                equity_open = cash + shares * open_px
                cur_weight = (shares * open_px / equity_open) if equity_open > 0 else 0.0
                diff = pending_target - cur_weight
                force_edge = (pending_target == 0.0 and shares > 0) or (pending_target == 1.0 and diff > 0.02)

                if abs(diff) > config.rebalance_band or force_edge:
                    if diff > 0:
                        side = 'buy'
                        if _check_price_limit(side, open_px, ref_close, config.price_limit_pct, config.limit_eps):
                            res.blocked_orders.append({
                                'day': day, 'signal_day': pending_signal_day,
                                'target_weight': pending_target, 'reason': 'limit_up',
                            })
                        else:
                            fill_px = open_px * (1.0 + config.slippage_rate)
                            budget = max(0.0, equity_open * pending_target - shares * open_px)
                            budget = min(budget, cash)
                            qty = _round_lot(budget / (fill_px * (1.0 + config.commission_rate)), config.lot_size)
                            while qty > 0:
                                notional = qty * fill_px
                                comm = _calc_commission(notional, config.commission_rate, config.min_commission)
                                if notional + comm <= cash + 1e-9:
                                    break
                                qty = max(0.0, qty - max(1, config.lot_size))
                            if qty > 0:
                                notional = qty * fill_px
                                comm = _calc_commission(notional, config.commission_rate, config.min_commission)
                                slip_cost = qty * (fill_px - open_px)
                                cash -= notional + comm
                                shares += qty
                                res.trades.append({
                                    'day': day, 'signal_day': pending_signal_day,
                                    'side': 'buy', 'shares': qty,
                                    'open_price': open_px, 'fill_price': fill_px,
                                    'notional': notional, 'commission': comm,
                                    'slippage_cost': slip_cost,
                                    'cash_after': cash, 'shares_after': shares,
                                    'target_weight': pending_target,
                                })
                                pending_target = None
                                pending_signal_day = None
                            else:
                                pending_target = None
                                pending_signal_day = None
                    else:
                        side = 'sell'
                        if _check_price_limit(side, open_px, ref_close, config.price_limit_pct, config.limit_eps):
                            res.blocked_orders.append({
                                'day': day, 'signal_day': pending_signal_day,
                                'target_weight': pending_target, 'reason': 'limit_down',
                            })
                        else:
                            fill_px = open_px * (1.0 - config.slippage_rate)
                            if pending_target == 0.0:
                                qty = shares
                            else:
                                target_val = equity_open * pending_target
                                excess_val = max(0.0, shares * open_px - target_val)
                                qty = _round_lot(excess_val / open_px, config.lot_size)
                                qty = min(qty, shares)
                            if qty > 0:
                                notional = qty * fill_px
                                comm = _calc_commission(notional, config.commission_rate, config.min_commission)
                                slip_cost = qty * (open_px - fill_px)
                                cash += notional - comm
                                shares -= qty
                                if shares < 1e-9:
                                    shares = 0.0
                                res.trades.append({
                                    'day': day, 'signal_day': pending_signal_day,
                                    'side': 'sell', 'shares': qty,
                                    'open_price': open_px, 'fill_price': fill_px,
                                    'notional': notional, 'commission': comm,
                                    'slippage_cost': slip_cost,
                                    'cash_after': cash, 'shares_after': shares,
                                    'target_weight': pending_target,
                                })
                            pending_target = None
                            pending_signal_day = None
                else:
                    pending_target = None
                    pending_signal_day = None

        # 4) 收盘估值
        if bar is not None:
            last_close = float(bar['close'])
        mark_px = last_close if last_close is not None else 0.0
        pos_value = shares * mark_px
        equity = cash + pos_value
        weight = (pos_value / equity) if equity > 0 else 0.0
        res.daily.append({
            'day': day,
            'is_tradable': 1 if bar is not None else 0,
            'close': mark_px if last_close is not None else None,
            'cash': cash,
            'shares': shares,
            'position_value': pos_value,
            'equity': equity,
            'weight': weight,
        })

        # 5) 收盘后生成下一个交易日目标仓位（strict known_at = D 15:00+08:00）
        if day < config.end_day:
            w = float(signal_fn(day, close_known, data))
            if not math.isfinite(w) or w < 0.0 or w > 1.0:
                raise ValueError(f'{strategy_id} 在 {day} 返回非法目标仓位: {w}')
            res.signals.append({'day': day, 'known_at': close_known, 'target_weight': w})
            pending_target = w
            pending_signal_day = day

    return res
