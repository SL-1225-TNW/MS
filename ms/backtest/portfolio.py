"""M3 多资产 PIT 组合回测引擎（先卖后买、分红折算、停牌/涨跌停拦截、独立审计）与实验 B 基准。"""
from __future__ import annotations

import argparse
import csv
import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from ms.pit.store import PitStore

from .engine import PitBacktestData, _calc_commission, _check_price_limit, _round_lot

ROOT_DIR = Path(__file__).resolve().parents[2]
PIT_CURRENT = ROOT_DIR / 'data' / 'pit' / 'current.json'
EXP_B_OUT = ROOT_DIR / 'runs' / 'm3-exp-b'


@dataclass(frozen=True)
class PortfolioConfig:
    tickers: tuple[str, ...]
    start_day: str
    end_day: str
    initial_cash: float = 1_000_000.0
    commission_rate: float = 0.0002
    min_commission: float = 0.0
    slippage_rate: float = 0.0005
    lot_size: int = 100
    price_limit_pct: float | None = 0.10
    rebalance_band: float = 0.03
    limit_eps: float = 1e-4
    decision_time: str = '18:00:00+08:00'


@dataclass
class PortfolioResult:
    strategy_id: str
    config: PortfolioConfig
    daily: list[dict] = field(default_factory=list)
    trades: list[dict] = field(default_factory=list)
    actions_applied: list[dict] = field(default_factory=list)
    blocked_orders: list[dict] = field(default_factory=list)
    signals: list[dict] = field(default_factory=list)


PortfolioSignalFn = Callable[[str, str, bool, dict[str, PitBacktestData]], dict[str, float] | None]


def _month_end_flags(days: list[str]) -> set[str]:
    """返回每个自然月在给定交易日列表中的最后一个交易日。"""
    ends: set[str] = set()
    for i, d in enumerate(days):
        if i == len(days) - 1 or d[:7] != days[i + 1][:7]:
            ends.add(d)
    return ends


def _validate_weights(weights: dict[str, float], tickers: tuple[str, ...]) -> dict[str, float]:
    out = {t: float(weights.get(t, 0.0)) for t in tickers}
    total = 0.0
    for t, w in out.items():
        if not math.isfinite(w) or w < -1e-12:
            raise ValueError(f'{t} 目标权重非法: {w}')
        if w < 0.0:
            out[t] = 0.0
        total += out[t]
    if total > 1.0 + 1e-6:
        raise ValueError(f'目标权重之和超过 1.0（禁止杠杆）: {total:.6f}')
    return out


def run_portfolio_backtest(
    strategy_id: str,
    signal_fn: PortfolioSignalFn,
    data_map: dict[str, PitBacktestData],
    config: PortfolioConfig,
) -> PortfolioResult:
    """执行多资产 PIT 组合回测（先卖后买、严格 T+1 开盘执行）。"""
    if not config.tickers:
        raise ValueError('tickers 不能为空')
    if config.initial_cash <= 0:
        raise ValueError('initial_cash 必须为正数')

    all_open = sorted({d for t in config.tickers for d in data_map[t].open_days if config.start_day <= d <= config.end_day})
    if not all_open:
        raise ValueError(f'区间 {config.start_day}..{config.end_day} 内无交易日')

    month_ends = _month_end_flags(all_open)
    res = PortfolioResult(strategy_id=strategy_id, config=config)

    cash = float(config.initial_cash)
    shares: dict[str, float] = {t: 0.0 for t in config.tickers}
    last_close: dict[str, float | None] = {t: None for t in config.tickers}
    applied_groups: dict[str, set[str]] = {t: set() for t in config.tickers}

    # 初始化 start_day 之前最后一个交易日的收盘价
    pre_known = f'{config.start_day}T09:00:00+08:00'
    for t in config.tickers:
        pre = [b for b in data_map[t].tradable_bars(known_at=pre_known, end_day=config.end_day) if b['day'] < config.start_day]
        if pre:
            last_close[t] = float(pre[-1]['close'])

    pending_weights: dict[str, float] | None = None
    pending_signal_day: str | None = None

    for day in all_open:
        morning_known = f'{day}T09:30:00+08:00'  # 与 M2 公告日期级保守可用时刻 09:30+08:00 对齐（盘前已确定除权除息）
        close_known = f'{day}T{config.decision_time}'

        # 1) 各持仓标的早晨公司行动
        day_cash_div: dict[str, float] = {t: 0.0 for t in config.tickers}
        day_ratio: dict[str, float] = {t: 1.0 for t in config.tickers}
        for t in config.tickers:
            if shares[t] <= 0:
                continue
            acts = [a for a in data_map[t].actions(known_at=morning_known, end_day=day)
                    if a['ex_day'] == day and a['action_group'] not in applied_groups[t]]
            for a in acts:
                applied_groups[t].add(a['action_group'])
                c_ps = float(a['cash_per_share'] or 0.0)
                ratio = float(a['ratio'])
                div_amt = shares[t] * c_ps
                sb = shares[t]
                if c_ps != 0.0:
                    cash += div_amt
                    day_cash_div[t] += c_ps
                if ratio != 1.0:
                    shares[t] *= ratio
                    day_ratio[t] *= ratio
                res.actions_applied.append({
                    'day': day, 'ticker': t, 'action_group': a['action_group'],
                    'kind': a['kind'], 'cash_per_share': c_ps, 'ratio': ratio,
                    'shares_before': sb, 'shares_after': shares[t],
                    'cash_received': div_amt, 'known_at': morning_known,
                })

        # 2) 当日各标的可交易行情
        bars_today: dict[str, dict | None] = {}
        for t in config.tickers:
            tb = [b for b in data_map[t].tradable_bars(known_at=close_known, end_day=day) if b['day'] == day]
            bars_today[t] = tb[-1] if tb else None

        # 3) 执行挂单（严格先卖后买）
        if pending_weights is not None:
            open_px_map: dict[str, float] = {}
            for t in config.tickers:
                b = bars_today[t]
                open_px_map[t] = float(b['open']) if b is not None else float(last_close[t] or 0.0)

            equity_open = cash + sum(shares[t] * open_px_map[t] for t in config.tickers)
            sells: list[tuple[str, float, float]] = []
            buys: list[tuple[str, float, float]] = []

            for t in config.tickers:
                tw = pending_weights[t]
                b = bars_today[t]
                px = open_px_map[t]
                if b is None:
                    if abs(tw * equity_open - shares[t] * px) > equity_open * config.rebalance_band:
                        res.blocked_orders.append({
                            'day': day, 'ticker': t, 'signal_day': pending_signal_day,
                            'target_weight': tw, 'reason': 'halted',
                        })
                    continue
                cur_w = (shares[t] * px / equity_open) if equity_open > 0 else 0.0
                diff = tw - cur_w
                force_exit = (tw == 0.0 and shares[t] > 0)
                if abs(diff) <= config.rebalance_band and not force_exit:
                    continue
                if diff < 0 or force_exit:
                    sells.append((t, tw, equity_open * tw))
                else:
                    buys.append((t, tw, equity_open * tw))

            # 先卖
            for t, tw, target_val in sells:
                b = bars_today[t]
                assert b is not None
                open_px = float(b['open'])
                lc = last_close[t]
                ref_close = ((lc - day_cash_div[t]) / day_ratio[t]) if (lc is not None and day_ratio[t] > 0) else lc
                if _check_price_limit('sell', open_px, ref_close, config.price_limit_pct, config.limit_eps):
                    res.blocked_orders.append({
                        'day': day, 'ticker': t, 'signal_day': pending_signal_day,
                        'target_weight': tw, 'reason': 'limit_down',
                    })
                    continue
                fill_px = open_px * (1.0 - config.slippage_rate)
                if tw == 0.0:
                    qty = shares[t]
                else:
                    excess_val = max(0.0, shares[t] * open_px - target_val)
                    qty = min(shares[t], _round_lot(excess_val / open_px, config.lot_size))
                if qty > 0:
                    notional = qty * fill_px
                    comm = _calc_commission(notional, config.commission_rate, config.min_commission)
                    slip = qty * (open_px - fill_px)
                    cash += notional - comm
                    shares[t] -= qty
                    if shares[t] < 1e-9:
                        shares[t] = 0.0
                    res.trades.append({
                        'day': day, 'ticker': t, 'signal_day': pending_signal_day,
                        'side': 'sell', 'shares': qty, 'open_price': open_px, 'fill_price': fill_px,
                        'notional': notional, 'commission': comm, 'slippage_cost': slip,
                        'cash_after': cash, 'shares_after': shares[t], 'target_weight': tw,
                    })

            # 后买（按剩余现金严格约束，绝不透支）
            for t, tw, target_val in buys:
                b = bars_today[t]
                assert b is not None
                open_px = float(b['open'])
                lc = last_close[t]
                ref_close = ((lc - day_cash_div[t]) / day_ratio[t]) if (lc is not None and day_ratio[t] > 0) else lc
                if _check_price_limit('buy', open_px, ref_close, config.price_limit_pct, config.limit_eps):
                    res.blocked_orders.append({
                        'day': day, 'ticker': t, 'signal_day': pending_signal_day,
                        'target_weight': tw, 'reason': 'limit_up',
                    })
                    continue
                fill_px = open_px * (1.0 + config.slippage_rate)
                budget = min(cash, max(0.0, target_val - shares[t] * open_px))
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
                    slip = qty * (fill_px - open_px)
                    cash -= notional + comm
                    shares[t] += qty
                    res.trades.append({
                        'day': day, 'ticker': t, 'signal_day': pending_signal_day,
                        'side': 'buy', 'shares': qty, 'open_price': open_px, 'fill_price': fill_px,
                        'notional': notional, 'commission': comm, 'slippage_cost': slip,
                        'cash_after': cash, 'shares_after': shares[t], 'target_weight': tw,
                    })

            pending_weights = None
            pending_signal_day = None

        # 4) 收盘估值
        pos_values: dict[str, float] = {}
        for t in config.tickers:
            b = bars_today[t]
            if b is not None:
                last_close[t] = float(b['close'])
            px = float(last_close[t] or 0.0)
            pos_values[t] = shares[t] * px
        total_pos = sum(pos_values.values())
        equity = cash + total_pos
        row: dict = {
            'day': day,
            'cash': cash,
            'position_value': total_pos,
            'equity': equity,
            'total_weight': (total_pos / equity) if equity > 0 else 0.0,
        }
        for t in config.tickers:
            row[f'shares_{t}'] = shares[t]
            row[f'close_{t}'] = last_close[t]
            row[f'weight_{t}'] = (pos_values[t] / equity) if equity > 0 else 0.0
        res.daily.append(row)

        # 5) 收盘后生成下一个交易日目标权重（None 表示不调仓）
        if day < config.end_day:
            raw_w = signal_fn(day, close_known, day in month_ends, data_map)
            if raw_w is not None:
                vw = _validate_weights(raw_w, config.tickers)
                res.signals.append({'day': day, 'known_at': close_known, 'weights': vw})
                pending_weights = vw
                pending_signal_day = day

    return res


def audit_portfolio(res: PortfolioResult, tol: float = 1e-5) -> dict:
    """从零逐笔重放多资产现金、每标的份额与总净值。"""
    errors: list[str] = []
    trades_by_day: dict[str, list[dict]] = {}
    for tr in res.trades:
        if tr['signal_day'] is not None and tr['signal_day'] >= tr['day']:
            errors.append(f"未来/同日成交: {tr['ticker']} sig={tr['signal_day']} >= day={tr['day']}")
        if tr['shares'] <= 0:
            errors.append(f"非正份额: {tr}")
        trades_by_day.setdefault(tr['day'], []).append(tr)

    acts_by_day: dict[str, list[dict]] = {}
    for a in res.actions_applied:
        acts_by_day.setdefault(a['day'], []).append(a)

    cash = float(res.config.initial_cash)
    shares = {t: 0.0 for t in res.config.tickers}

    for row in res.daily:
        d = row['day']
        for a in acts_by_day.get(d, []):
            t = a['ticker']
            cash += shares[t] * float(a['cash_per_share'])
            shares[t] *= float(a['ratio'])
        for tr in trades_by_day.get(d, []):
            t = tr['ticker']
            if tr['side'] == 'buy':
                cash -= float(tr['notional']) + float(tr['commission'])
                shares[t] += float(tr['shares'])
            elif tr['side'] == 'sell':
                cash += float(tr['notional']) - float(tr['commission'])
                shares[t] -= float(tr['shares'])
                if abs(shares[t]) < 1e-9:
                    shares[t] = 0.0
            if cash < -tol:
                errors.append(f"{d} 现金为负: {cash:.4f}")
            if shares[t] < -tol:
                errors.append(f"{d} {t} 持股为负: {shares[t]:.4f}")

        if abs(cash - row['cash']) > tol:
            errors.append(f"{d} 现金不一致: audit={cash:.6f} vs engine={row['cash']:.6f}")
        eq = cash
        for t in res.config.tickers:
            if abs(shares[t] - row[f'shares_{t}']) > tol:
                errors.append(f"{d} {t} 持股不一致: audit={shares[t]:.6f} vs engine={row[f'shares_{t}']:.6f}")
            px = float(row[f'close_{t}']) if row[f'close_{t}'] is not None else 0.0
            eq += shares[t] * px
        if abs(eq - row['equity']) > tol:
            errors.append(f"{d} 净值不一致: audit={eq:.6f} vs engine={row['equity']:.6f}")

    return {'ok': len(errors) == 0, 'error_count': len(errors), 'errors': errors}


def compute_portfolio_metrics(res: PortfolioResult, *, start_day: str | None = None, end_day: str | None = None) -> dict:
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
    years = (len(rows) - 1) / 252.0
    cagr = (eq1 / eq0) ** (1.0 / years) - 1.0 if years > 0 else 0.0

    rets = [(equities[i] / equities[i - 1]) - 1.0 for i in range(1, len(equities))]
    mean_r = sum(rets) / len(rets)
    var_r = sum((x - mean_r) ** 2 for x in rets) / max(1, len(rets) - 1)
    ann_vol = math.sqrt(var_r) * math.sqrt(252.0)
    sharpe = (mean_r * 252.0) / ann_vol if ann_vol > 1e-12 else 0.0

    peak = equities[0]
    max_dd = 0.0
    for eq in equities:
        if eq > peak:
            peak = eq
        dd = (eq / peak) - 1.0
        if dd < max_dd:
            max_dd = dd
    calmar = (cagr / abs(max_dd)) if abs(max_dd) > 1e-12 else 0.0

    d0, d1 = rows[0]['day'], rows[-1]['day']
    sub_trades = [t for t in res.trades if d0 <= t['day'] <= d1]
    avg_eq = sum(equities) / len(equities)
    ann_turnover = (sum(float(t['notional']) for t in sub_trades) / avg_eq) / years if years > 0 else 0.0
    total_comm = sum(float(t['commission']) for t in sub_trades)
    total_slip = sum(float(t['slippage_cost']) for t in sub_trades)
    avg_total_w = sum(float(r['total_weight']) for r in rows) / len(rows)

    avg_w_by_t = {
        t: round(sum(float(r[f'weight_{t}']) for r in rows) / len(rows), 3)
        for t in res.config.tickers
    }
    return {
        'start_day': d0, 'end_day': d1, 'days': len(rows),
        'total_return': round(total_ret, 6),
        'cagr': round(cagr, 6),
        'ann_vol': round(ann_vol, 6),
        'sharpe_rf0': round(sharpe, 4),
        'max_drawdown': round(max_dd, 6),
        'calmar': round(calmar, 4),
        'avg_total_weight': round(avg_total_w, 4),
        'avg_weights': avg_w_by_t,
        'trade_count': len(sub_trades),
        'ann_turnover_one_way': round(ann_turnover, 4),
        'total_commission': round(total_comm, 2),
        'total_slippage': round(total_slip, 2),
        'blocked_order_count': len([b for b in res.blocked_orders if d0 <= b['day'] <= d1]),
    }


# ---------------- 实验 B 事前锁定 7 组策略 ----------------

def _trailing_stats(adj: list[dict], mom_win: int = 120, vol_win: int = 60) -> tuple[float | None, float | None]:
    mom = None
    if len(adj) > mom_win:
        mom = (adj[-1]['tr_index'] / adj[-1 - mom_win]['tr_index']) - 1.0
    vol = None
    rets = [r['tr_gross'] - 1.0 for r in adj if r['tr_gross'] is not None]
    if len(rets) >= vol_win:
        tail = rets[-vol_win:]
        mean = sum(tail) / vol_win
        var = sum((x - mean) ** 2 for x in tail) / (vol_win - 1)
        vol = math.sqrt(var) * math.sqrt(252.0)
    return mom, vol


def experiment_b_strategies(tickers: tuple[str, ...]) -> list[tuple[str, PortfolioSignalFn]]:
    def bh(target: str) -> PortfolioSignalFn:
        started = {'done': False}
        def _s(day, known_at, is_me, data_map):
            if not started['done']:
                started['done'] = True
                return {t: (1.0 if t == target else 0.0) for t in tickers}
            return None
        return _s

    def ew_monthly() -> PortfolioSignalFn:
        started = {'done': False}
        def _s(day, known_at, is_me, data_map):
            if not started['done'] or is_me:
                started['done'] = True
                w = 1.0 / len(tickers)
                return {t: w for t in tickers}
            return None
        return _s

    def inv_vol(vol_win: int = 60) -> PortfolioSignalFn:
        started = {'done': False}
        def _s(day, known_at, is_me, data_map):
            if started['done'] and not is_me:
                return None
            started['done'] = True
            invs = {}
            for t in tickers:
                adj = data_map[t].adjusted_bars(known_at=known_at, end_day=day)
                _, v = _trailing_stats(adj, 120, vol_win)
                if v is not None and v > 1e-8:
                    invs[t] = 1.0 / v
            if not invs:
                return {t: 1.0 / len(tickers) for t in tickers}
            s = sum(invs.values())
            return {t: invs.get(t, 0.0) / s for t in tickers}
        return _s

    def mom_top1(mom_win: int = 120, abs_filter: bool = False) -> PortfolioSignalFn:
        started = {'done': False}
        def _s(day, known_at, is_me, data_map):
            if started['done'] and not is_me:
                return None
            started['done'] = True
            moms = {}
            for t in tickers:
                adj = data_map[t].adjusted_bars(known_at=known_at, end_day=day)
                m, _ = _trailing_stats(adj, mom_win, 60)
                if m is not None:
                    moms[t] = m
            if not moms:
                return {t: 0.0 for t in tickers}
            best = max(moms, key=lambda k: moms[k])
            if abs_filter and moms[best] <= 0.0:
                return {t: 0.0 for t in tickers}
            return {t: (1.0 if t == best else 0.0) for t in tickers}
        return _s

    def mom_inv_vol(mom_win: int = 120, vol_win: int = 60) -> PortfolioSignalFn:
        started = {'done': False}
        def _s(day, known_at, is_me, data_map):
            if started['done'] and not is_me:
                return None
            started['done'] = True
            invs = {}
            for t in tickers:
                adj = data_map[t].adjusted_bars(known_at=known_at, end_day=day)
                m, v = _trailing_stats(adj, mom_win, vol_win)
                if m is not None and m > 0.0 and v is not None and v > 1e-8:
                    invs[t] = 1.0 / v
            if not invs:
                return {t: 0.0 for t in tickers}
            s = sum(invs.values())
            return {t: invs.get(t, 0.0) / s for t in tickers}
        return _s

    return [
        ('bh_300', bh('sh510300')),
        ('bh_gold', bh('sh518880')),
        ('ew_monthly', ew_monthly()),
        ('inv_vol_60', inv_vol(60)),
        ('mom_top1_120', mom_top1(120, abs_filter=False)),
        ('mom_abs_120', mom_top1(120, abs_filter=True)),
        ('mom_inv_vol', mom_inv_vol(120, 60)),
    ]


def _write_csv(path: Path, rows: list[dict]):
    if not rows:
        return
    with path.open('w', encoding='utf-8', newline='') as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)


def run_exp_b_cli(args) -> int:
    cur = json.loads(PIT_CURRENT.read_text(encoding='utf-8'))
    batch = cur['batch']
    db_path = Path(args.db) if args.db else (ROOT_DIR / 'data' / 'pit' / 'releases' / batch / 'pit.sqlite')
    if args.db:
        batch = db_path.parent.name
    out_dir = Path(args.out) if args.out else EXP_B_OUT
    out_dir.mkdir(parents=True, exist_ok=True)

    tickers = ('sh510300', 'sh510500', 'sh518880')
    cfg = PortfolioConfig(
        tickers=tickers,
        start_day=args.start,
        end_day=args.end,
    )
    splits = {
        'full': (args.start, args.end),
        'is_2014_2020': (args.start, '2020-12-31'),
        'oos_2021_2026': ('2021-01-01', args.end),
    }

    report: dict = {
        'experiment': 'm3-exp-b',
        'pit_batch': batch,
        'config': {**cfg.__dict__, 'tickers': list(cfg.tickers)},
        'splits': splits,
        'strategies': {},
        'audit_all_ok': True,
    }

    with PitStore(db_path, readonly=True) as store:
        data_map = {t: PitBacktestData(store, t, end_day=cfg.end_day, macro_series=()) for t in tickers}
        for sid, fn in experiment_b_strategies(tickers):
            res = run_portfolio_backtest(sid, fn, data_map, cfg)
            aud = audit_portfolio(res)
            if not aud['ok']:
                report['audit_all_ok'] = False
            report['strategies'][sid] = {
                'audit': aud,
                'actions_count': len(res.actions_applied),
                'blocked_count': len(res.blocked_orders),
                'metrics': {k: compute_portfolio_metrics(res, start_day=s, end_day=e) for k, (s, e) in splits.items()},
            }
            _write_csv(out_dir / f'{sid}_daily.csv', res.daily)
            _write_csv(out_dir / f'{sid}_trades.csv', res.trades)

    (out_dir / 'summary.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f'batch={batch} tickers={tickers} range={cfg.start_day}..{cfg.end_day} audit_all_ok={report["audit_all_ok"]}')
    for sp in ('full', 'is_2014_2020', 'oos_2021_2026'):
        print(f'\n=== {sp} ===')
        print(f'{"strategy":<15} {"total":>8} {"cagr":>8} {"vol":>7} {"sharpe":>7} {"maxDD":>8} {"calmar":>7} {"avgW":>6} {"turn":>6} {"trades":>6}')
        for sid, entry in report['strategies'].items():
            m = entry['metrics'][sp]
            print(
                f'{sid:<15} {m["total_return"]*100:>7.2f}% {m["cagr"]*100:>7.2f}% {m["ann_vol"]*100:>6.2f}% '
                f'{m["sharpe_rf0"]:>7.3f} {m["max_drawdown"]*100:>7.2f}% {m["calmar"]:>7.3f} '
                f'{m["avg_total_weight"]:>6.2f} {m["ann_turnover_one_way"]:>6.2f} {m["trade_count"]:>6}'
            )
    return 0 if report['audit_all_ok'] else 1


if __name__ == '__main__':
    p = argparse.ArgumentParser(prog='python -m ms.backtest.portfolio')
    p.add_argument('--db', default=None)
    p.add_argument('--out', default=None)
    p.add_argument('--start', default='2014-09-01')
    p.add_argument('--end', default='2026-12-25')
    raise SystemExit(run_exp_b_cli(p.parse_args()))
