from dataclasses import dataclass
from datetime import date, timedelta
from ms.sources import SINA

@dataclass(frozen=True)
class Asset:
    ticker: str
    title: str
    start: str
    partner: str

    @property
    def code(self):
        return self.ticker[2:]

    @property
    def is_fund(self):
        return self.code[0] in '15'

    @property
    def venue(self):
        return '上海' if self.ticker.startswith('sh') else '深圳'

PAIRS = [
    ('sh000300','沪深300','2005-04-08','sh510300','沪深300ETF华泰柏瑞','2012-05-28'),
    ('sh000905','中证500','2007-01-15','sh510500','中证500ETF南方','2013-03-15'),
    ('sz399006','创业板指','2010-06-01','sz159915','创业板ETF易方达','2011-12-09'),
    ('sh000688','科创50','2020-07-23','sh588000','科创50ETF华夏','2020-11-16'),
    ('sh000016','上证50','2004-01-02','sh510050','上证50ETF华夏','2005-02-23'),
]
ASSETS = {i:Asset(i,n,s,f) for i,n,s,f,_,_ in PAIRS}
ASSETS.update({f:Asset(f,t,d,i) for i,_,_,f,t,d in PAIRS})
FIRST = min(a.start for a in ASSETS.values())
HALTS = {'sh510500': {'2015-04-13','2015-04-14'}, 'sz159915': {'2021-02-08'}}
# 公告登记日 -> 首个新份额口径交易日及每份转换数量
SPLITS = {'sh510500': {'2015-04-14': ('2015-04-15',0.28032483),
                        '2022-08-26': ('2022-08-29',1.14539)}}
# 第一次数据核对发现的历史分歧与缺量日，向深交所日表逐项复查。
CHECKS = {
    'sz399006':'2016-02-04 2016-02-29 2016-08-22 2016-09-02 2016-09-08 2016-10-17'.split(),
    'sz159915':('2011-12-13 2011-12-14 2011-12-15 2014-04-23 2016-01-04 '
                '2023-12-12 2023-12-14 2023-12-15 2024-11-01').split()
}


def sina(symbol):
    return SINA + symbol + '/hisdata_klc2/klc_kl.js'


def endpoints(end):
    urls = {'calendar':SINA+'klc_td_sh.txt', 'sh000001':sina('sh000001'), 'sz399001':sina('sz399001')}
    def sse(code):
        return ('https://yunhq.sse.com.cn:32042/v1/sh1/dayk/'+code+
                '?select=date,open,high,low,close,volume,amount&begin=0&end=-1')
    def sohu(code,start):
        return (f'https://q.stock.sohu.com/hisHq?code={code}&start={start.replace("-","")}'
                f'&end={end.replace("-","")}&order=A&period=d')
    urls['calendar_sh'] = sse('000001')
    urls['calendar_sz'] = sohu('zs_399001', FIRST)
    urls['closing'] = 'https://hq.sinajs.cn/list='+','.join(ASSETS)
    for t,a in ASSETS.items():
        urls[t+'_sina'] = sina(t)
        if a.is_fund:
            urls[t+'_actions'] = f'https://fundf10.eastmoney.com/fhsp_{a.code}.html'
            urls[t+'_nav'] = f'https://fund.eastmoney.com/pingzhongdata/{a.code}.js'
        if t.startswith('sh'):
            urls[t+'_sse'] = sse(a.code)
            if not a.is_fund:
                urls[t+'_csi'] = ('https://www.csindex.com.cn/csindex-home/perf/index-perf?'
                                  f'indexCode={a.code}&startDate={a.start.replace("-","")}'
                                  f'&endDate={end.replace("-","")}')
        else:
            urls[t+'_szse'] = ('https://www.szse.cn/api/market/ssjjhq/getHistoryData?'
                               f'marketId=1&code={a.code}&cycleType=32')
            urls[t+'_sohu'] = sohu(('cn_' if a.is_fund else 'zs_')+a.code,a.start)
            for d in CHECKS[t]:
                urls[t+'_daily'+d] = ('https://www.szse.cn/api/report/ShowReport/data?SHOWTYPE=JSON'
                                       f'&CATALOGID=1815_stock&TABKEY=tab{2 if a.is_fund else 7}'
                                       f'&txtDMorJC={a.code}&txtBeginDate={d}')
    for year in range(int(end[:4])//2*2,int(FIRST[:4])-1,-2):
        for t,a in ASSETS.items():
            left, right = max(a.start, f'{year}-01-01'),min(end,f'{year+1}-12-31')
            if right >= left:
                urls[t+f'_qq{year}'] = ('https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?'
                                        f'param={t},day,{left},{right},640,')
    return urls


def last_completed(stamp):
    # 北京时间 18:00 前不接收当天日线。交易日由日历再确定。
    return (stamp.date()-timedelta(days=int(stamp.hour<18))).isoformat()
