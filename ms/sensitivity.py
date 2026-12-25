"""事后数据源敏感性检查，不修改登记的模型、参数、窗口或首批结果。"""
from contextlib import closing

from .experiment import research
from .sources import PLAN
from .warehouse import readonly


def check_feeds(path, dates, original, canonical):
    cutoff = original['partitions']['validation']['last']
    rows = []
    with closing(readonly(path)) as con:
        for feed in ('em', 'sina'):
            bars = con.execute("""
                SELECT q.day,q.close_milli,coalesce(d.cash_micro,0) FROM quotes q
                LEFT JOIN dividends d ON d.ex_day=q.day
                WHERE q.source=? AND q.day<=? ORDER BY q.day
            """, (feed,cutoff)).fetchall()
            if [r[0] for r in bars] != [d for d in dates if d <= cutoff]:
                rows.append({'feed':feed, 'status':'incomplete'})
                continue
            results, replay = research(bars,dates,PLAN)
            if [r['day'] for r in canonical] != [r['day'] for r in replay]:
                raise ValueError('敏感性检查的窗口错位')
            pairs = [(a,b) for a,b in zip(canonical,replay) if a['stage']=='validation']
            rows.append({
                'feed': feed, 'status':'ok', 'validation': results['validation'],
                'changed_events': sum(a['event']!=b['event'] for a,b in pairs),
                'changed_groups': sum(a['high']!=b['high'] for a,b in pairs),
                'changed_probabilities': sum(a['model']!=b['model'] for a,b in pairs),
                'max_abs_return_difference': max(abs(a['worst']-b['worst']) for a,b in pairs),
                'changed_dev_events': sum(a['event']!=b['event'] for a,b in zip(canonical,replay)
                                          if a['stage']=='development'),
                'changed_dev_groups': sum(a['high']!=b['high'] for a,b in zip(canonical,replay)
                                          if a['stage']=='development'),
            })
    return {'cutoff':cutoff,'holdout_scored':False,'feeds':rows}
