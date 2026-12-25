"""M3 独立审计与绩效统计：从零逐笔重放现金/持股/净值，验证守恒、无未来成交与公平对照指标。"""
from __future__ import annotations

import math

from .engine import BacktestResult


def audit_result(res: BacktestResult, tol: float = 1e-5) -> dict:
    """独立重放账本，任何现金/持股/净值不一致或同日违规成交都返回失败项。"""
    errors: list[str] = []
    trades_by_day: dict[str, list[dict]] = {}
    for tr in res.trades:
        if tr['signal_day'] is not None and tr['signal_day'] >= tr['day']:
            errors.append(f"未来/同日成交违规: signal_day={tr['signal_day']} >= trade_day={tr['day']}")
        if tr['shares'] <= 0:
            errors.append(f"非正成交份额: {tr}")
        if tr['commission'] < -1e-9 or tr['slippage_cost'] < -1e-9:
            errors.append(f"负成本异常: {tr}")
        trades_by_day.setdefault(tr['day'], []).append(tr)

    acts_by_day: dict[str, list[dict]] = {}
    for a in res.actions_applied:
        acts_by_day.setdefault(a['day'], []).append(a)

    cash = float(res.config.initial_cash)
    shares = 0.0
    for row in res.daily:
        d = row['day']
        for a in acts_by_day.get(d, []):
            cash += shares * float(a['cash_per_share'])
            shares = shares * float(a['ratio'])
        for tr in trades_by_day.get(d, []):
            if tr['side'] == 'buy':
                cash -= float(tr['notional']) + float(tr['commission'])
                shares += float(tr['shares'])
            elif tr['side'] == 'sell':
                cash += float(tr['notional']) - float(tr['commission'])
                shares -= float(tr['shares'])
                if abs(shares) < 1e-9:
                    shares = 0.0
            else:
                errors.append(f"未知方向: {tr['side']}")
            if cash < -tol:
                errors.append(f"{d} 现金为负: {cash:.4f}")
            if shares < -tol:
                errors.append(f"{d} 持仓为负（违规做空）: {shares:.4f}")

        if abs(cash - row['cash']) > tol:
            errors.append(f"{d} 现金核对不一致: audit={cash:.6f} vs engine={row['cash']:.6f}")
        if abs(shares - row['shares']) > tol:
            errors.append(f"{d} 持股核对不一致: audit={shares:.6f} vs engine={row['shares']:.6f}")
        px = float(row['close']) if row['close'] is not None else 0.0
        eq = cash + shares * px
        if abs(eq - row['equity']) > tol:
            errors.append(f"{d} 净值核对不一致: audit={eq:.6f} vs engine={row['equity']:.6f}")

    return {'ok': len(errors) == 0, 'error_count': len(errors), 'errors': errors}


def compute_metrics(res: BacktestResult, *, start_day: str | None = None, end_day: str | None = None) -> dict:
    """按指定子区间（如 IS/OOS）计算绩效指标。"""
    rows = [
        r for r in res.daily
        if (start_day is None or r['day'] >= start_day)
        and (end_day is None or r['day'] <= end_day)
    ]
    if len(rows) < 2:
        return {'days': len(rows), 'error': 'insufficient_days'}

    equities = [float(r['equity']) for r in rows]
    eq0, eq1 = equities[0], equities[-1]
    total_ret = (eq1 / eq0) - 1.0
    n_days = len(rows) - 1
    years = n_days / 252.0
    cagr = (eq1 / eq0) ** (1.0 / years) - 1.0 if years > 0 and eq0 > 0 else 0.0

    daily_rets = [(equities[i] / equities[i - 1]) - 1.0 for i in range(1, len(equities))]
    mean_r = sum(daily_rets) / len(daily_rets)
    var_r = sum((r - mean_r) ** 2 for r in daily_rets) / max(1, len(daily_rets) - 1)
    ann_vol = math.sqrt(var_r) * math.sqrt(252.0)
    sharpe = (mean_r * 252.0) / ann_vol if ann_vol > 1e-12 else 0.0

    peak = equities[0]
    max_dd = 0.0
    peak_day = rows[0]['day']
    dd_start = peak_day
    dd_end = peak_day
    for r, eq in zip(rows, equities):
        if eq > peak:
            peak = eq
            peak_day = r['day']
        dd = (eq / peak) - 1.0
        if dd < max_dd:
            max_dd = dd
            dd_start = peak_day
            dd_end = r['day']

    calmar = (cagr / abs(max_dd)) if abs(max_dd) > 1e-12 else 0.0
    avg_weight = sum(float(r['weight']) for r in rows) / len(rows)

    d0, d1 = rows[0]['day'], rows[-1]['day']
    sub_trades = [t for t in res.trades if d0 <= t['day'] <= d1]
    traded_notional = sum(float(t['notional']) for t in sub_trades)
    avg_eq = sum(equities) / len(equities)
    ann_turnover = (traded_notional / avg_eq) / years if years > 0 and avg_eq > 0 else 0.0
    total_comm = sum(float(t['commission']) for t in sub_trades)
    total_slip = sum(float(t['slippage_cost']) for t in sub_trades)
    blocked = [b for b in res.blocked_orders if d0 <= b['day'] <= d1]

    return {
        'start_day': d0,
        'end_day': d1,
        'days': len(rows),
        'total_return': round(total_ret, 6),
        'cagr': round(cagr, 6),
        'ann_vol': round(ann_vol, 6),
        'sharpe_rf0': round(sharpe, 4),
        'max_drawdown': round(max_dd, 6),
        'max_dd_period': f'{dd_start}..{dd_end}',
        'calmar': round(calmar, 4),
        'avg_weight': round(avg_weight, 4),
        'trade_count': len(sub_trades),
        'ann_turnover_one_way': round(ann_turnover, 4),
        'total_commission': round(total_comm, 2),
        'total_slippage': round(total_slip, 2),
        'blocked_order_count': len(blocked),
    }
