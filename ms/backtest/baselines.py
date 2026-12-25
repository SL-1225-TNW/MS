"""实验 C 事前锁定的 6 组简单基准策略（零调参，严格使用 known_at）。"""
from __future__ import annotations

import math

from .engine import PitBacktestData, SignalFn


def make_buy_hold() -> SignalFn:
    return lambda day, known_at, data: 1.0


def make_fixed_weight(weight: float) -> SignalFn:
    if not (0.0 <= weight <= 1.0):
        raise ValueError(f'fixed weight 必须在 [0, 1] 内: {weight}')
    w = float(weight)
    return lambda day, known_at, data: w


def make_sma_trend(window: int = 200) -> SignalFn:
    """含息总回报指数 >= 此前 window 日（含当日）均线 → 1.0，否则 0.0。"""
    def _sig(day: str, known_at: str, data: PitBacktestData) -> float:
        adj = data.adjusted_bars(known_at=known_at, end_day=day)
        if len(adj) < window:
            return 0.0
        vals = [r['tr_index'] for r in adj[-window:]]
        ma = sum(vals) / window
        return 1.0 if vals[-1] >= ma else 0.0
    return _sig


def make_vol_target(target_ann_vol: float = 0.15, window: int = 20) -> SignalFn:
    """过去 window 日含息收益样本标准差年化波动率，目标仓位 clip(target/sigma, 0, 1)。"""
    def _sig(day: str, known_at: str, data: PitBacktestData) -> float:
        adj = data.adjusted_bars(known_at=known_at, end_day=day)
        rets = [r['tr_gross'] - 1.0 for r in adj if r['tr_gross'] is not None]
        if len(rets) < window:
            return 0.0
        tail = rets[-window:]
        mean = sum(tail) / window
        var = sum((x - mean) ** 2 for x in tail) / (window - 1)
        sigma = math.sqrt(var) * math.sqrt(252.0)
        if sigma <= 1e-8:
            return 1.0
        return max(0.0, min(1.0, target_ann_vol / sigma))
    return _sig


def _percentile_rank(window_vals: list[float], latest: float) -> float:
    """经验分位：过去（含当日）值中 <= latest 的占比。"""
    le = sum(1 for v in window_vals if v <= latest)
    return le / len(window_vals)


def make_baa10y_risk(lookback: int = 252, high_pct: float = 0.80, low_pct: float = 0.40) -> SignalFn:
    """取 known_at 可见的最新 BAA10Y，按过去 lookback 个已观测日分位定三档仓位。"""
    def _sig(day: str, known_at: str, data: PitBacktestData) -> float:
        rows = data.macro('BAA10Y', known_at=known_at, non_null=True)
        if len(rows) < lookback:
            return 0.0
        vals = [float(r['value']) for r in rows[-lookback:]]
        pct = _percentile_rank(vals, vals[-1])
        if pct >= high_pct:
            return 0.0
        if pct < low_pct:
            return 1.0
        return 0.5
    return _sig


def make_baa10y_plus_sma(lookback: int = 252, sma_window: int = 200) -> SignalFn:
    baa = make_baa10y_risk(lookback=lookback)
    sma = make_sma_trend(window=sma_window)

    def _sig(day: str, known_at: str, data: PitBacktestData) -> float:
        w_baa = baa(day, known_at, data)
        if w_baa <= 0.0:
            return 0.0
        return w_baa if sma(day, known_at, data) > 0.0 else 0.0
    return _sig


def experiment_c_strategies() -> list[tuple[str, SignalFn]]:
    return [
        ('buy_hold', make_buy_hold()),
        ('fixed_50', make_fixed_weight(0.5)),
        ('sma_200', make_sma_trend(200)),
        ('vol_target_15', make_vol_target(0.15, 20)),
        ('baa10y_risk', make_baa10y_risk(252, 0.80, 0.40)),
        ('baa10y_plus_sma', make_baa10y_plus_sma(252, 200)),
    ]
