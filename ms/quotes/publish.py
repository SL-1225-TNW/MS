"""本地行情中心：自包含 HTML，内嵌历史行及分歧证据，无外部运行依赖。"""
import json
import os
import time
from contextlib import closing
from pathlib import Path
from ms.sources import ROOT, stamp, digest, encoded
from .catalog import ASSETS
from .warehouse import connect, verify, manifest, identifier

WEB=Path(__file__).parent/'web'
PAGE=ROOT/'runs'/'market'/'index.html'


def replace(path,data):
    path.parent.mkdir(parents=True,exist_ok=True)
    temp=path.with_suffix('.tmp-'+stamp())
    temp.write_bytes(data)
    for retry in range(6):
        try:
            os.replace(temp,path)
            return
        except PermissionError:
            if retry>=5:
                raise
            time.sleep(.06*2**retry)


def current(root):
    file=root/'current.json'
    if not file.exists():
        return None
    ref=json.loads(file.read_bytes())
    name=identifier(ref['batch'])
    if digest((root/'releases'/name/'quality.json').read_bytes())!=ref['quality']:
        raise ValueError('当前质量摘要校验不符')
    return name


def dataset(dest,summary,m):
    assets=[]
    with closing(connect(dest/'market.sqlite')) as con:
        for t,a in ASSETS.items():
            rows=con.execute("""SELECT day,open,high,low,close,volume,amount,cash,ratio,
                round(return_1d,10),round(wealth,10),price_source,confirmed_by,disagreed
                FROM bars WHERE ticker=? ORDER BY day""",(t,)).fetchall()
            events=con.execute("""SELECT kind,record_day,effective,cash,ratio,pay_day FROM actions
                WHERE ticker=? ORDER BY effective DESC""",(t,)).fetchall()
            diffs=con.execute("""SELECT q.day,q.source,q.o,q.h,q.l,q.c FROM observations q JOIN bars b
                ON q.day=b.day AND q.ticker=b.ticker WHERE q.ticker=? AND b.disagreed!=''
                AND q.source<>b.price_source ORDER BY q.day DESC,q.source""",(t,)).fetchall()
            assets.append({'id':t,'name':a.title,'code':a.code,'fund':a.is_fund,'peer':a.partner,
                           'bars':rows,'events':events,'diff':diffs})
        excluded=con.execute('SELECT ticker,day,feed,reason FROM rejected ORDER BY day DESC').fetchall()
    return {'q':summary,'assets':assets,'excluded':excluded,
            'feeds':{k:[v['state'],v.get('captured')] for k,v in m['sources'].items()}}


def html(dest,summary,m):
    page=(WEB/'index.html').read_text(encoding='utf8')
    page=page.replace('/*STYLE*/',(WEB/'style.css').read_text(encoding='utf8'))
    page=page.replace('/*SCRIPT*/','\n'.join((WEB/file).read_text(encoding='utf8')
                                            for file in ('charts.js','app.js','events.js')))
    data=json.dumps(dataset(dest,summary,m),ensure_ascii=False,allow_nan=False,
                    separators=(',',':')).replace('<',r'\u003c')
    return page.replace('/*DATA*/',data).encode('utf8')


def publish(root,batch,page=PAGE):
    dest,s=verify(root,batch)
    old=current(root)
    if old:
        prev=json.loads((root/'releases'/old/'quality.json').read_bytes())
        if s['asof']<prev['asof'] or s['finished']<prev['finished']:
            raise ValueError('不允许旧批次替换较新的行情')
    blob=html(dest,s,manifest(root,batch))
    pointer={'batch':batch,'quality':digest((dest/'quality.json').read_bytes()),'html':digest(blob)}
    # 单文件可独立使用。若指针写入出错，恢复用户之前可看的报告。
    previous=page.read_bytes() if page.exists() else None
    replace(page,blob)
    try:
        replace(root/'current.json',encoded(pointer))
    except OSError:
        if previous is not None:
            replace(page,previous)
        raise
    return s
