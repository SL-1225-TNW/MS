"""用整数收盘价与每份分红回放风险概率。验证段结束后即停止。"""
from __future__ import annotations

import random
from bisect import bisect_right
from decimal import Decimal, localcontext
from math import ceil, floor
from statistics import fmean, stdev


def partitions(dates, plan):
    a, b, c = plan['split_percent']
    n = len(dates)
    if min(a, b, c) < 1 or a+b+c != 100 or n < 100:
        raise ValueError('分段或样本数量错误')
    x, y = n*a//100, n*(a+b)//100
    return {'development': dates[:x], 'validation': dates[x:y], 'sealed': dates[y:]}


def boundaries(dates, plan):
    return {s: {'first': t[0], 'last': t[-1], 'sessions': len(t)}
            for s, t in partitions(dates, plan).items()}


def daily_factors(bars):
    """假设除息日收盘按收盘价再投资，未模拟到账等待期。第 0 天无收益。"""
    if any(c <= 0 or cash < 0 for _, c, cash in bars):
        raise ValueError('价格或现金分红错误')
    with localcontext() as ctx:
        ctx.prec = 40
        return [Decimal(1)] + [Decimal(c*1000+cash)/(bars[i-1][1]*1000)
                               for i, (_, c, cash) in enumerate(bars) if i]


def realized_vol(factors, lookback):
    returns = [float(f-1) for f in factors]
    return [None if i < lookback else stdev(returns[i-lookback+1:i+1])
            for i in range(len(returns))]


def future_loss(factors, t, horizon, threshold):
    if t < 0 or t+horizon >= len(factors):
        raise ValueError('标签未成熟')
    with localcontext() as ctx:
        ctx.prec = 40
        value, worst = Decimal(1), Decimal('Infinity')
        for f in factors[t+1:t+horizon+1]:
            value *= f
            worst = min(worst, value-1)
        return float(worst), int(worst <= Decimal(str(threshold)))


def smooth(pos, n):
    return (pos+1)/(n+2)


def generate(bars, dates, plan):
    parts = partitions(dates, plan)
    if [b[0] for b in bars] != parts['development'] + parts['validation']:
        raise ValueError('研究输入应连续、完整且不含封存段')
    if dates != sorted(set(dates)):
        raise ValueError('日历乱序或重复')
    w, ref, h = plan['lookback'], plan['reference'], plan['horizon']
    if w < 2 or ref < 1 or h < 1 or not 0 < plan['high_quantile'] < 1:
        raise ValueError('实验参数错误')
    cut = len(parts['development'])
    factors = daily_factors(bars)
    vol = realized_vol(factors, w)
    pending = []
    groups = {False: [0, 0], True: [0, 0]}
    forecasts, purged = [], []
    for t in range(w+ref, len(bars), h):
        if t+h >= len(bars) or t < cut <= t+h:
            purged.append(dates[t])
            continue
        # 只在标签成熟后更新估计，包括今天收盘刚成熟的上一窗口。
        while pending and pending[0][0] <= t:
            _, flag, label = pending.pop(0)
            groups[flag][0] += label
            groups[flag][1] += 1
        percentile = bisect_right(sorted(vol[t-ref:t]), vol[t])/ref
        high = percentile >= plan['high_quantile']
        pos, n = groups[high]
        all_pos, total = (sum(v) for v in zip(*groups.values()))
        baseline, predicted = smooth(all_pos, total), smooth(pos, n)
        stage = 'development' if t < cut else 'validation'
        # 先计算预测，再读取未来路径。未来标签不作为当期特征。
        worst, label = future_loss(factors, t, h, plan['event_return'])
        pending.append((t+h, high, label))
        forecasts.append({
            'day': dates[t], 'maturity': dates[t+h], 'stage': stage,
            'volatility': vol[t], 'percentile': percentile, 'high': high,
            'history': total, 'in_group': n, 'base': baseline, 'model': predicted,
            'worst': worst, 'event': label, 'scored': total >= plan['min_history'],
            'gain': (baseline-label)**2 - (predicted-label)**2,
        })
    return forecasts, purged


def interval(deltas, plan):
    size = plan['block_windows']
    n = len(deltas)
    if n < 2*size:
        return None
    rng = random.Random(plan['seed'])
    means = []
    for _ in range(plan['replicates']):
        sample = []
        while len(sample) < n:
            start = rng.randrange(n)
            sample.extend(deltas[(start+j) % n] for j in range(size))
        means.append(fmean(sample[:n]))
    means.sort()
    return [means[floor(.025*(len(means)-1))], means[ceil(.975*(len(means)-1))]]


def score(forecasts, stage, plan):
    rows = [r for r in forecasts if r['stage'] == stage and r['scored']]
    if not rows:
        raise ValueError('有效窗口不足')
    tp = sum(r['event'] for r in rows if r['high'])
    fn = sum(r['event'] for r in rows if not r['high'])
    n = len(rows)
    high = sum(r['high'] for r in rows)
    fp, tn = high-tp, n-high-fn
    ci = interval([r['gain'] for r in rows], plan)
    reasons = []
    if min(tp+fn, fp+tn) < plan['min_events']:
        reasons.append('事件或非事件少于最低样本数')
    if min(high, n-high) < plan['min_per_group']:
        reasons.append('分组样本不足')
    if tp * (n-high) <= fn * high:
        reasons.append('高波动组事件率没有更高')
    if not ci or ci[0] <= 0:
        reasons.append('Brier 改善的区间下界未大于 0')
    return {
        'n': n, 'events': tp+fn, 'high': high, 'tp': tp, 'fp': fp, 'tn': tn, 'fn': fn,
        'first': rows[0]['day'], 'last': rows[-1]['maturity'],
        'base_brier': fmean((r['base']-r['event'])**2 for r in rows),
        'model_brier': fmean((r['model']-r['event'])**2 for r in rows),
        'gain': fmean(r['gain'] for r in rows), 'ci': ci, 'reasons': reasons, 'passed': not reasons,
    }


def research(bars, dates, plan):
    forecasts, purged = generate(bars, dates, plan)
    result = {'partitions': boundaries(dates, plan), 'purged': purged,
              'warmup_windows': sum(not r['scored'] for r in forecasts),
              'holdout_scored': False}
    for stage in ('development', 'validation'):
        result[stage] = score(forecasts, stage, plan)
    return result, forecasts
