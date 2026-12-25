"""独立复核：从 SQLite 视图构造总回报指数，重建窗口与历史频率。"""
from __future__ import annotations

import math
from contextlib import closing

from .warehouse import readonly


def audit(path, plan, results, windows):
    with closing(readonly(path)) as con:
        dates = [x[0] for x in con.execute('SELECT day FROM sessions ORDER BY day')]
        first, second, _ = plan['split_percent']
        cut = len(dates)*first//100
        end = len(dates)*(first+second)//100
        data = con.execute('SELECT day,close,dividend FROM market WHERE day<? ORDER BY day',
                           (dates[end],)).fetchall()
    if dates[:end] != [d for d, _, _ in data] or results['holdout_scored']:
        raise ValueError('复核区间错误')
    wealth = [1.]
    for (_, old, _), (_, price, cash) in zip(data, data[1:]):
        wealth.append(wealth[-1]/old*(price+cash))
    returns = [b/a-1 for a,b in zip(wealth, wealth[1:])]
    w, ref, h = plan['lookback'], plan['reference'], plan['horizon']
    vol = {}
    for i in range(w, end):
        v = returns[i-w:i]
        mean = sum(v)/w
        vol[i] = math.sqrt(sum((x-mean)**2 for x in v)/(w-1))
    expected = [t for t in range(w+ref, end-h, h) if not t < cut <= t+h]
    if len(expected) != len(windows):
        raise ValueError('窗口数量不符')
    past = []
    for t, r in zip(expected, windows):
        rank = sum(vol[j] <= vol[t] for j in range(t-ref, t))/ref
        high = rank >= plan['high_quantile']
        worst = min(wealth[t+1:t+1+h])/wealth[t]-1
        label = int(worst <= plan['event_return'])
        group = [e for g,e in past if high == g]
        ref_p = (1+sum(e for g,e in past))/(2+len(past))
        p = (1+sum(group))/(2+len(group))
        checks = {'volatility': vol[t], 'percentile': rank, 'worst': worst, 'event': label,
                  'base': ref_p, 'model': p, 'gain': (ref_p-label)**2-(p-label)**2}
        if (r['day'] != dates[t] or r['maturity'] != dates[t+h] or r['high'] != high
                or r['scored'] != (len(past) >= plan['min_history'])
                or r['stage'] != ('development' if t < cut else 'validation')
                or any(not math.isclose(r[k], v, abs_tol=1e-10) for k,v in checks.items())):
            raise ValueError(f"复算分歧 {dates[t]}")
        past.append((high, label))
    return len(past)
