"""交易所优先，其次取有最多不同机构支持的一整根 K 线。"""
from collections import Counter
from dataclasses import dataclass
from .catalog import ASSETS, HALTS
from .parse import candle, Candle, parse_feeds, actions, calendar, unpack_sina

ORDER=('sse','daily','szse','csi','sina','closing','qq','sohu')
AGENCY={'sse':'sse','daily':'szse','szse':'szse','sina':'sina','closing':'sina','qq':'qq','sohu':'sohu','csi':'csi'}
EXCHANGE={'sse','daily','szse'}


@dataclass
class Pick:
    bar: Candle
    source: str
    volume_source: str
    amount_source: str
    full: tuple
    close: tuple
    disputes: tuple


def compatible(x,y,fund):
    # ETF 三位小数精确匹配；指数有的只提供两位，有的截断到三位。
    return x==y if fund else abs(x-y) <= (50 if x%100==0 or y%100==0 else 10)


def choose(candidates,fund):
    if not candidates:
        raise ValueError('没有有效报价')
    order = [n for n in ORDER if n in candidates]
    def support(key):
        p=candidates[key]
        same=[k for k in order if all(compatible(i,j,fund) for i,j in zip(p[:4],candidates[k][:4]))]
        return same
    def rank(key):
        votes=len({AGENCY[k] for k in support(key)})
        return (key in EXCHANGE,votes)
    source=max(order,key=rank)
    chosen=candidates[source]
    matches=support(source)
    close=tuple(dict.fromkeys(AGENCY[k] for k in order if compatible(chosen.c,candidates[k].c,fund)))
    full=tuple(dict.fromkeys(AGENCY[k] for k in matches))
    other=tuple(k for k in order if k not in matches)
    # 交易所指数日表可能只提供成交额。量额只能来自匹配报价，来源分别标记。
    vs=next((k for k in matches if candidates[k].volume),None)
    amt=next((k for k in matches if candidates[k].amount),None)
    bar=chosen._replace(volume=candidates[vs].volume if vs else None,
                        amount=candidates[amt].amount if amt else None)
    return Pick(bar,source,vs,amt,full,close,other)


def resolve(raw,end):
    errors={}
    rejected=[]
    unpacked=unpack_sina(raw,errors)
    sessions,counts=calendar(raw,unpacked,end,errors)
    summary={'calendar':counts,'asof':sessions[-1],'errors':errors,'assets':{}}
    books={}
    for t,a in ASSETS.items():
        halts=HALTS.get(t,set())
        days=[d for d in sessions if d>=a.start and d not in halts]
        if not days or days[0]!=a.start:
            raise ValueError(t+' 未覆盖起始日')
        sources=parse_feeds(a,raw,unpacked,days,errors,rejected)
        cash,splits,nav_end=actions(a,raw,days)
        selected={}
        for day,group in sources.items():
            if not group:
                raise ValueError(t+' 行情缺失 '+day)
            selected[day]=choose(group,a.is_fund)
        years={}
        for day,p in selected.items():
            y=years.setdefault(day[:4],[0,0,0,0])
            y[0]+=1
            y[1]+=len(p.close)>=2
            y[2]+=len(p.full)>=2
            y[3]+=bool(p.disputes)
        info={
            'start':days[0],'end':days[-1],'n':len(days),
            'halted':sorted(d for d in halts if a.start<=d<=days[-1]),
            'close_ok':sum(len(p.close)>=2 for p in selected.values()),
            'ohlc_ok':sum(len(p.full)>=2 for p in selected.values()),
            'disputes':sum(bool(p.disputes) for p in selected.values()),
            'amount_ok':sum(bool(p.bar.amount) for p in selected.values()),
            'vol_ok':sum(bool(p.bar.volume) for p in selected.values()),
            'exchanges':sum(p.source in EXCHANGE for p in selected.values()),
            'chosen':dict(Counter(p.source for p in selected.values())),
            'available':dict(Counter(k for group in sources.values() for k in group)),
            'dividends':len(cash),'splits':len(splits),'nav_end':nav_end,
            'years':years,'rejected':sum(r[0]==t for r in rejected),
        }
        summary['assets'][t]=info
        books[t]=(sources,selected,cash,splits)
    return sessions,books,rejected,summary
