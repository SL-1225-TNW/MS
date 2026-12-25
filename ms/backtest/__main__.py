"""M3 回测 CLI：在已发布的只读 M2 PIT 数据库上运行实验 C 基准对照与独立审计。"""
from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path

from ms.pit.store import PitStore

from .audit import audit_result, compute_metrics
from .baselines import experiment_c_strategies, make_fixed_weight
from .engine import BacktestConfig, PitBacktestData, run_backtest

ROOT_DIR = Path(__file__).resolve().parents[2]
PIT_CURRENT = ROOT_DIR / 'data' / 'pit' / 'current.json'
OUT_DIR = ROOT_DIR / 'runs' / 'm3-exp-c'


def _default_pit_db() -> tuple[str, Path]:
    cur = json.loads(PIT_CURRENT.read_text(encoding='utf-8'))
    batch = cur['batch']
    return batch, ROOT_DIR / 'data' / 'pit' / 'releases' / batch / 'pit.sqlite'


def _write_csv(path: Path, rows: list[dict]):
    if not rows:
        return
    with path.open('w', encoding='utf-8', newline='') as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)


def cmd_run_exp_c(args) -> int:
    batch, db_path = _default_pit_db()
    if args.db:
        db_path = Path(args.db)
        batch = db_path.parent.name

    out_dir = Path(args.out) if args.out else OUT_DIR
    out_dir.mkdir(parents=True, exist_ok=True)

    cfg = BacktestConfig(
        ticker=args.ticker,
        start_day=args.start,
        end_day=args.end,
        initial_cash=1_000_000.0,
        commission_rate=0.0002,
        min_commission=0.0,
        slippage_rate=0.0005,
        lot_size=100,
        price_limit_pct=0.10,
        rebalance_band=0.05,
    )

    splits = {
        'full': (args.start, args.end),
        'is_2015_2020': (args.start, '2020-12-31'),
        'oos_2021_2026': ('2021-01-01', args.end),
    }

    report: dict = {
        'experiment': 'm3-exp-c',
        'pit_batch': batch,
        'config': cfg.__dict__,
        'splits': splits,
        'strategies': {},
        'audit_all_ok': True,
    }

    with PitStore(db_path, readonly=True) as store:
        data = PitBacktestData(store, cfg.ticker, end_day=cfg.end_day, macro_series=('BAA10Y',))
        for sid, fn in experiment_c_strategies():
            res = run_backtest(sid, fn, data, cfg)
            aud = audit_result(res)
            if not aud['ok']:
                report['audit_all_ok'] = False

            entry = {
                'audit': aud,
                'metrics': {name: compute_metrics(res, start_day=s, end_day=e) for name, (s, e) in splits.items()},
            }

            # 同平均仓位静态对照组（公平对照）
            if sid not in ('buy_hold', 'fixed_50'):
                avg_w = entry['metrics']['full']['avg_weight']
                matched = run_backtest(f'static_matched_{sid}', make_fixed_weight(avg_w), data, cfg)
                matched_aud = audit_result(matched)
                if not matched_aud['ok']:
                    report['audit_all_ok'] = False
                entry['static_matched'] = {
                    'weight': avg_w,
                    'audit_ok': matched_aud['ok'],
                    'metrics': {name: compute_metrics(matched, start_day=s, end_day=e) for name, (s, e) in splits.items()},
                }

            report['strategies'][sid] = entry
            _write_csv(out_dir / f'{sid}_daily.csv', res.daily)
            _write_csv(out_dir / f'{sid}_trades.csv', res.trades)

    (out_dir / 'summary.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f'batch={batch} ticker={cfg.ticker} range={cfg.start_day}..{cfg.end_day} audit_all_ok={report["audit_all_ok"]}')
    for split_name in ('full', 'is_2015_2020', 'oos_2021_2026'):
        print(f'\n=== {split_name} ===')
        print(f'{"strategy":<18} {"total":>8} {"cagr":>8} {"vol":>7} {"sharpe":>7} {"maxDD":>8} {"calmar":>7} {"avgW":>6} {"turn":>6} {"trades":>6}')
        for sid, entry in report['strategies'].items():
            m = entry['metrics'][split_name]
            print(
                f'{sid:<18} {m["total_return"]*100:>7.2f}% {m["cagr"]*100:>7.2f}% {m["ann_vol"]*100:>6.2f}% '
                f'{m["sharpe_rf0"]:>7.3f} {m["max_drawdown"]*100:>7.2f}% {m["calmar"]:>7.3f} '
                f'{m["avg_weight"]:>6.2f} {m["ann_turnover_one_way"]:>6.2f} {m["trade_count"]:>6}'
            )
    return 0 if report['audit_all_ok'] else 1


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog='python -m ms.backtest')
    sub = p.add_subparsers(dest='cmd')
    r = sub.add_parser('run-exp-c', help='运行 M3/M4 实验 C（只读 M2 库，零调参）')
    r.add_argument('--db', default=None)
    r.add_argument('--out', default=None)
    r.add_argument('--ticker', default='sh510300')
    r.add_argument('--start', default='2015-07-01')
    r.add_argument('--end', default='2026-12-25')
    args = p.parse_args(argv)
    if args.cmd in (None, 'run-exp-c'):
        if args.cmd is None:
            args = p.parse_args(['run-exp-c'])
        return cmd_run_exp_c(args)
    raise ValueError(f'未知子命令: {args.cmd}')


if __name__ == '__main__':
    raise SystemExit(main())
