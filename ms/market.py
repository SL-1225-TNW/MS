"""源适配和核对。价格保存为整数厘，分红保存为百万分之一元。"""
from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from itertools import groupby

from .sources import CN, START, END, SYMBOL

OHLC = ("open", "close", "high", "low")


def day(value):
    if date.fromisoformat(value).isoformat() != value:
        raise ValueError(f"日期格式错误 {value}")
    return value


def units(x, scale):
    val = Decimal(str(x)) * scale
    if not val.is_finite() or val <= 0 or val != int(val):
        raise ValueError(f"金额或精度异常 {x}")
    return int(val)


@dataclass(frozen=True)
class Quote:
    prices: tuple[int, int, int, int]
    volume: int
    amount_fen: int | None

    def __post_init__(self):
        o, c, h, l = self.prices
        if not 0 < l <= min(o, c) <= max(o, c) <= h or self.volume <= 0:
            raise ValueError(f"OHLC 或成交量非法 {self}")
        if self.amount_fen is not None:
            vwap = self.amount_fen * 10 / self.volume
            if not l - 1 <= vwap <= h + 1:
                raise ValueError(f"成交均价超出日内价格范围 {self}")


def quotes(rows, name, rejected=None):
    result = {}
    seen = set()
    for dt, prices, volume, amount in rows:
        if not START <= day(dt) <= END:
            continue
        if dt in seen:
            raise ValueError(f"{name} 日期重复 {dt}")
        seen.add(dt)
        try:
            result[dt] = Quote(tuple(units(v, 1000) for v in prices), units(volume, 1),
                               units(amount, 100) if amount is not None else None)
        except ValueError as e:
            if rejected is not None:
                rejected.append({'source': name, 'date': dt, 'reason': str(e)})
                continue
            raise ValueError(f'{name} {dt} {e}') from e
    if not result:
        raise ValueError(f'{name} 无有效记录')
    return result


def parse_em(payload):
    obj = json.loads(payload)
    data = obj['data']
    if obj['rc'] != 0 or data['code'] != SYMBOL or data['market'] != 1 or data['decimal'] != 3:
        raise ValueError('东方财富标的或精度异常')
    rows = [r.split(',') for r in data['klines']]
    if any(len(r) != 11 for r in rows):
        raise ValueError('东方财富日线列数变化')
    return quotes(((r[0], r[1:5], Decimal(r[5])*100, r[6]) for r in rows), 'em')


def parse_qq(raw, rejected=None):
    rows = []
    for name in sorted(raw):
        if name.startswith('qq'):
            obj = json.loads(raw[name])
            if obj['code'] != 0:
                raise ValueError('腾讯行情响应异常')
            part = obj['data']['sh510050']['day']
            if any(not int(name[2:]) <= int(r[0][:4]) <= int(name[2:])+1 for r in part):
                raise ValueError('腾讯分片年份错误')
            rows.extend(part)
    return quotes(((r[0], r[1:5], Decimal(r[5])*100, None) for r in rows), 'qq', rejected) if rows else {}


def parse_sina(raw):
    import py_mini_racer
    from akshare.stock.cons import hk_js_decode

    # 仅调用本地库自带的数据解包函数，网络内容严格按字符串参数传入。
    with py_mini_racer.MiniRacer() as js:
        js.eval(hk_js_decode, timeout_sec=5)

        def unpack(key, var):
            match = re.match(rb'var ' + var + rb'="([A-Za-z0-9+/=]+)"', raw[key])
            if not match:
                raise ValueError(f'{key} 标识错误')
            return js.call('d', match[1].decode('ascii'), timeout_sec=10, max_memory=128_000_000)

        bars = unpack('sina', b'KLC_K2_sh510050')
        sessions = unpack('calendar', b'datelist')
        index = unpack('index', b'KLC_K2_sh000001')
    table = quotes(((r['date'][:10], [r[k] for k in OHLC], r['volume'], r['amount'])
                    for r in bars), 'sina')
    calendar = [day(s[:10]) for s in sessions if START <= s[:10] <= END]
    benchmark = [day(r['date'][:10]) for r in index if START <= r['date'][:10] <= END]
    return table, calendar, benchmark


def check_calendar(calendar, benchmark):
    if not calendar or calendar[0] != START or calendar[-1] != END:
        raise ValueError('日历首尾未覆盖研究区间')
    if calendar != sorted(set(calendar)) or calendar != benchmark:
        raise ValueError('交易日历重复、乱序或与上证指数实际日期不符')
    if any(date.fromisoformat(x).weekday() >= 5 for x in calendar):
        raise ValueError('发现周末记录')
    # 上交所 2026 年休市安排，另见 docs/sources.md。
    closed = [(101, 103), (215, 223), (404, 406), (501, 505), (619, 621), (925, 927), (1001, 1007)]
    expected = []
    d = date(2026, 1, 1)
    while d <= date.fromisoformat(END):
        if d.weekday() < 5 and not any(l <= d.month*100+d.day <= h for l, h in closed):
            expected.append(d.isoformat())
        d += timedelta(days=1)
    if [s for s in calendar if s.startswith('2026')] != expected:
        raise ValueError('2026 年交易日历与上交所休市安排冲突')


def parse_actions(raw, calendar):
    page = raw['actions'].decode('utf-8-sig')
    if not re.search(r'<title>[^<]*\(510050\)[^<]*分红', page):
        raise ValueError('分红页标的错误')
    tables = re.findall(r'<table\b[^>]*>(.*?)</table>', page, re.S)
    def rows(label):
        parts = [t for t in tables if label in t]
        if len(parts) != 1 or '<tbody>' not in parts[0]:
            raise ValueError('分红表结构变化')
        return [re.findall(r'<td[^>]*>(.*?)</td>', r, re.S)
                for r in re.findall(r'<tr[^>]*>(.*?)</tr>', parts[0].split('<tbody>')[1], re.S)]
    events = {}
    for _, record, ex, amount, pay in rows('每10份分红'):
        if not START <= day(ex) <= END:
            continue
        match = re.fullmatch(r'每10份派现金([0-9.]+)元', amount)
        if not match or not day(record) < ex <= day(pay) or ex in events or ex not in calendar:
            raise ValueError(f'分红记录异常 {ex}')
        events[ex] = (record, units(match[1], 100_000), pay)
    splits = rows('拆分折算日')
    if not splits or any(START <= day(x[1]) <= END for x in splits):
        raise ValueError('区间内拆分或拆分信息缺失，需单独实现')
    nav = raw['nav'].decode('utf-8-sig')
    if not re.search(r'var fS_code\s*=\s*"510050"', nav):
        raise ValueError('净值页标的错误')
    values = json.loads(re.search(r'Data_netWorthTrend\s*=\s*(\[.*?\]);', nav)[1])
    marked = set()
    for i, row in enumerate(values):
        d = datetime.fromtimestamp(row['x']/1000, CN).date().isoformat()
        if START <= d <= END and row['unitMoney']:
            if d not in events or d in marked or '分红' not in row['unitMoney'] or not i:
                raise ValueError(f'净值页事件不匹配 {d}')
            previous = values[i-1]
            if datetime.fromtimestamp(previous['x']/1000, CN).date().isoformat() != events[d][0]:
                raise ValueError(f'登记日与上个净值日期不符 {d}')
            implied = previous['y'] * (1 + row['equityReturn']/100) - row['y']
            if abs(implied-events[d][1]/1e6) > 0.0003:
                raise ValueError(f'每份分红与净值推算不符 {d}')
            marked.add(d)
    if not events or marked != set(events):
        raise ValueError('分红事件覆盖不足')
    return events


def coverage(calendar, present):
    missing = [d for d in calendar if d not in present]
    gap = max((len(list(g)) for ok, g in groupby(calendar, key=lambda d: d not in present) if ok),
              default=0)
    return {'expected': len(calendar), 'valid': len(calendar)-len(missing),
            'max_gap': gap, 'missing': missing}


def reconcile(calendar, feeds):
    """两家完整 OHLC 同意才可使用。成交额取同意方，不做量价因子。"""
    sessions = set(calendar)
    for name, source in feeds.items():
        if set(source) - sessions:
            raise ValueError(f'{name} 存在非交易日记录')
    final, details, by_source, conflicts = {}, [], Counter(), []
    for d in calendar:
        available = {n: f[d] for n, f in feeds.items() if d in f}
        scores = Counter(q.prices for q in available.values())
        if not scores or max(scores.values()) < 2:
            conflicts.append(d)
            continue
        prices = scores.most_common(1)[0][0]
        agreeing = [n for n in ('em', 'sina', 'qq') if n in available and available[n].prices == prices]
        chosen = agreeing[0]
        final[d] = (available[chosen], chosen, '+'.join(agreeing))
        by_source['+'.join(agreeing)] += 1
        amounts = [q.amount_fen for q in available.values() if q.amount_fen]
        amount_flag = len(amounts) > 1 and max(amounts)/min(amounts)-1 > 0.0001
        if len(scores) > 1 or len(available) < 3 or amount_flag:
            details.append({'date': d, 'chosen': chosen, 'votes': '+'.join(agreeing),
                            'disagree': len(scores) > 1, 'amount_flag': amount_flag,
                            'prices': {n: list(q.prices) for n, q in available.items()}})
    years = {}
    for y, days in groupby(calendar, key=lambda d: d[:4]):
        days = list(days)
        years[y] = coverage(days, final)
        years[y]['differences'] = sum(r['disagree'] for r in details if r['date'][:4] == y)
    quality = {'calendar': coverage(calendar, final), 'years': years, 'votes': dict(by_source),
               'sources': {k: coverage(calendar, v) for k, v in feeds.items()},
               'price_differences': sum(r['disagree'] for r in details),
               'amount_warnings': sum(r['amount_flag'] for r in details),
               'unresolved': conflicts, 'details': details}
    return final, quality
