"""按源校验标的、单位和时间。价格用万分之一元或万分之一点表示。"""
import json
import re
import math
from datetime import date, datetime
from decimal import Decimal
from typing import NamedTuple
from ms.sources import CN
from .catalog import ASSETS, FIRST, SPLITS


class Candle(NamedTuple):
    o: int
    h: int
    l: int
    c: int
    volume: int | None
    amount: float | None


def normal_day(x):
    return date.fromisoformat(str(x)).isoformat()


def number(x):
    n = float(str(x).replace(',', ''))
    if not math.isfinite(n):
        raise ValueError('非有限数值')
    return n


def price(x):
    n = Decimal(str(x).replace(',', ''))*10_000
    if not n.is_finite() or n <= 0 or n != int(n):
        raise ValueError('价格或精度异常')
    return int(n)


def candle(row, fund):
    d, o, h, l, c, v, a = row
    o,h,l,c = map(price, (o,h,l,c))
    if not l <= min(o,c) <= max(o,c) <= h:
        raise ValueError('开收盘越界')
    vol = round(number(v)) if v is not None else None
    amt = round(number(a), 2) if a is not None else None
    if vol is not None and vol <= 0 or amt is not None and amt <= 0:
        raise ValueError('量额不为正')
    if fund and vol and amt and not l-10 <= amt*10_000/vol <= h+10:
        raise ValueError('成交均价越界')
    return Candle(o,h,l,c,vol,amt)


def unpack_sina(raw, errors):
    import py_mini_racer
    from akshare.stock.cons import hk_js_decode
    values = {}
    with py_mini_racer.MiniRacer() as js:
        js.eval(hk_js_decode,timeout_sec=5)
        for k,b in raw.items():
            if k.endswith('_sina') or k in ('sh000001','sz399001','calendar'):
                var = 'datelist' if k=='calendar' else 'KLC_K2_'+k[:8]
                m = re.match(rb'var '+var.encode()+rb'="([A-Za-z0-9+/=]+)"', b)
                if m is None:
                    errors[k]='新浪变量标识不符'
                    continue
                try:
                    values[k]=js.call('d',m[1].decode('ascii'),timeout_sec=10,max_memory=128_000_000)
                except Exception as e:
                    errors[k]='新浪解析失败 '+type(e).__name__
    return values


def sse(raw,code):
    obj=json.loads(raw)
    if obj['code'] != code or obj['total'] != len(obj['kline']) or obj['begin'] != 0:
        raise ValueError('上交所标的或总数不符')
    return obj['kline']


def sohu(raw,code):
    obj=json.loads(raw)[0]
    if obj['code']!=code or obj['status']!=0:
        raise ValueError('搜狐标的或状态不符')
    return obj['hq']


def calendar(raw,unpacked,end,errors):
    streams = {
        'calendar':lambda:[x[:10] for x in unpacked['calendar']],
        'sh000001':lambda:[x['date'][:10] for x in unpacked['sh000001']],
        'sz399001':lambda:[x['date'][:10] for x in unpacked['sz399001']],
        'calendar_sh':lambda:[x[0] for x in sse(raw['calendar_sh'],'000001')],
        'calendar_sz':lambda:[x[0] for x in sohu(raw['calendar_sz'],'zs_399001')],
    }
    sources = {}
    for k, read in streams.items():
        if k not in raw:
            continue
        try:
            days = [normal_day(x) for x in read()]
            days = [x for x in days if FIRST<=x<=end]
            if not days or days != sorted(set(days)) or any(date.fromisoformat(d).weekday()>4 for d in days):
                raise ValueError('日历顺序、重复或周末异常')
            sources[k]=set(days)
        except (KeyError,IndexError,TypeError,ValueError) as e:
            errors[k]='日历异常 '+str(e)[:80]
    # 至少一份公告日历或交易所交易记录，外加实际指数行情。
    if not ('calendar' in sources or 'calendar_sh' in sources) or len(sources)<2:
        raise ValueError('交易日历交叉验证不足')
    expected = sources.get('calendar',sources.get('calendar_sh'))
    if not expected or min(expected)!=FIRST:
        raise ValueError('交易日历起点缺失')
    for k,days in sources.items():
        if days-expected:
            raise ValueError(f'{k} 与交易日历冲突 {sorted(days-expected)[:3]}')
    missing = [d for d in expected if sum(d in s for s in sources.values())<2]
    if missing:
        raise ValueError(f'有交易日尚无行情佐证 {sorted(missing)[:3]}')
    return sorted(expected), {k:len(days) for k,days in sources.items()}


def close_quotes(b):
    rows={}
    for code, body in re.findall(r'var hq_str_([a-z]{2}\d{6})="([^"]*)"',b.decode('gb18030')):
        f=body.split(',')
        if code in ASSETS and len(f)>31 and f[31]>='15:00:00':
            rows[code]=(f[30],f[1],f[4],f[5],f[3],f[8],f[9])
    return rows


def feed(name,asset,b,unpacked):
    ticker=asset.ticker
    if name=='sina':
        for r in unpacked[ticker+'_sina']:
            yield r['date'][:10],r['open'],r['high'],r['low'],r['close'],r['volume'],r.get('amount')
    elif name=='sse':
        for d,o,h,l,c,v,a in sse(b,asset.code):
            yield d,o,h,l,c,v if asset.is_fund else v*100,a
    elif name=='csi':
        obj=json.loads(b)
        if str(obj['code'])!='200' or not obj['data']:
            raise ValueError('中证指数未返回数据')
        for r in obj['data']:
            if r['indexCode']!=asset.code:
                raise ValueError('中证指数标的不符')
            yield r['tradeDate'],r['open'],r['high'],r['low'],r['close'],r['tradingVol'],number(r['tradingValue'])*1e8
    elif name=='szse':
        obj=json.loads(b)
        if obj['code']!='0' or obj['data']['code']!=asset.code:
            raise ValueError('深交所标的或状态不符')
        for r in obj['data']['picupdata']:
            yield r[0],r[1],r[4],r[3],r[2],number(r[7])*100,r[8]
    elif name.startswith('daily'):
        obj=json.loads(b)[0]
        if obj['error'] or len(obj['data'])!=1:
            raise ValueError('深交所日表记录数异常')
        r=obj['data'][0]
        if r.get('zqdm',r.get('zsdm'))!=asset.code or r['jyrq']!=name[5:]:
            raise ValueError('深交所日表代码或日期不符')
        v=number(r['cjgs'])*10_000 if asset.is_fund else None
        amount=number(r['cjje'])*(10_000 if asset.is_fund else 100_000_000)
        yield r['jyrq'],r['ks'],r['zg'],r['zd'],r['ss'],v,amount
    elif name=='sohu':
        for r in sohu(b,('cn_' if asset.is_fund else 'zs_')+asset.code):
            yield r[0],r[1],r[6],r[5],r[2],number(r[7])*100,number(r[8])*10_000
    elif name.startswith('qq'):
        obj=json.loads(b)
        if obj['code']!=0:
            raise ValueError('腾讯状态异常')
        for r in obj['data'][ticker]['day']:
            if int(r[0][:4]) not in (int(name[2:]),int(name[2:])+1):
                raise ValueError('腾讯分片年份不符')
            yield r[0],r[1],r[3],r[4],r[2],number(r[5])*100,None
    else:
        raise ValueError('未知行情源')


def parse_feeds(asset,raw,unpacked,days,errors,rejected):
    ticker=asset.ticker
    by_date={d:{} for d in days}
    suffixes={k.split('_',1)[1]:k for k in raw if k.startswith(ticker+'_')
              and not k.endswith(('_nav','_actions'))}
    if 'closing' in raw:
        suffixes['closing']='closing'
    for key,k in sorted(suffixes.items()):
        try:
            if key=='closing':
                records=[close_quotes(raw[k])[ticker]]
            else:
                records=feed(key,asset,raw[k],unpacked)
            family='qq' if key.startswith('qq') else 'daily' if key.startswith('daily') else key
            parsed={}
            seen=set()
            for row in records:
                d=normal_day(row[0])
                if not days[0]<=d<=days[-1]:
                    continue
                if d not in by_date:
                    rejected.append((ticker,d,key,'非交易日或已知停牌'))
                    continue
                if d in seen or family in by_date[d]:
                    raise ValueError(f'重复日期 {d}')
                seen.add(d)
                try:
                    parsed[d]=candle(row,asset.is_fund)
                except ValueError as e:
                    rejected.append((ticker,d,key,str(e)))
            for d,bar in parsed.items():
                by_date[d][family]=bar
        except (ValueError,TypeError,IndexError,KeyError,ArithmeticError) as e:
            errors[k]=f'行情解析异常 {str(e)[:90]}'
    return by_date


def actions(asset,raw,days):
    if not asset.is_fund:
        return {},[],None
    t=asset.ticker
    html=raw[t+'_actions'].decode('utf-8-sig')
    if not re.search(r'<title>[^<]*\('+asset.code+r'\)[^<]*分红',html):
        raise ValueError(t+' 分红页标的不符')
    tables=re.findall(r'<table\b[^>]*>(.*?)</table>',html,re.S)
    def rows(title,empty):
        match=[table for table in tables if title in table]
        if len(match)!=1 or '<tbody>' not in match[0]:
            raise ValueError(t+' 分红结构异常')
        body=match[0].split('<tbody>')[1]
        result=[re.findall(r'<td[^>]*>(.*?)</td>',r,re.S)
                for r in re.findall(r'<tr[^>]*>(.*?)</tr>',body,re.S)]
        if len(result)==1 and len(result[0])==1 and empty in result[0][0]:
            return []
        if not result:
            raise ValueError(t+' 分红表为空')
        return result
    cash={}
    for _,reg,d,text,pay in rows('每10份分红','暂无分红信息'):
        if not days[0]<=normal_day(d)<=days[-1]:
            continue
        m=re.fullmatch(r'每10份派现金([0-9.]+)元',text)
        if not m or d in cash or d not in days or not normal_day(reg)<d<=normal_day(pay):
            raise ValueError(t+' 异常除息日 '+d)
        cash[d]=(reg,price(m[1])/100000,pay)
    splits=[]
    for _,d,kind,text in rows('拆分折算日','暂无拆分'):
        if not days[0]<=normal_day(d)<=days[-1]:
            continue
        active,ratio=SPLITS.get(t,{}).get(d,(None,None))
        if not active or not text.startswith('1:') or abs(number(text[2:])-ratio)>.000051:
            raise ValueError(t+' 尚未核准的份额变化 '+d)
        splits.append((d,active,ratio))
    if {x[0] for x in splits}!={d for d in SPLITS.get(t,{}) if d<=days[-1]}:
        raise ValueError(t+' 已知折算缺失')
    nav=raw[t+'_nav'].decode('utf-8-sig')
    if not re.search(r'var fS_code\s*=\s*"'+asset.code+r'"',nav):
        raise ValueError(t+' 净值代码不符')
    series=json.loads(re.search(r'Data_netWorthTrend\s*=\s*(\[.*?\]);',nav)[1])
    marked=set()
    for i,x in enumerate(series):
        d=datetime.fromtimestamp(x['x']/1000,CN).date().isoformat()
        if days[0]<=d<=days[-1] and x['unitMoney']:
            if '分红' not in x['unitMoney']:
                if d not in SPLITS.get(t,{}):
                    raise ValueError(t+' 净值页出现未知事件 '+d)
                continue
            if d not in cash or d in marked or not i:
                raise ValueError(t+' 净值页分红与公告不符 '+d)
            prior=series[i-1]
            implied=prior['y']*(1+x['equityReturn']/100)-x['y']
            if (datetime.fromtimestamp(prior['x']/1000,CN).date().isoformat()!=cash[d][0]
                    or not math.isfinite(implied) or abs(implied-cash[d][1])>0.00045):
                raise ValueError(t+' 分红金额复核失败 '+d)
            marked.add(d)
    nav_end=datetime.fromtimestamp(series[-1]['x']/1000,CN).date().isoformat()
    if set(cash)!=marked or nav_end < days[-3]:
        raise ValueError(t+' 净值页覆盖不足')
    return cash,splits,nav_end
