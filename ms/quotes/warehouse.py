"""多资产仓库。只发布完整的经核验区间，失败批次不覆盖上一版。"""
import hashlib
import json
import os
import re
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path
from urllib.parse import urlparse
from ms.sources import digest, encoded, now, stamp, write_json
from .catalog import ASSETS, HALTS, endpoints
from .download import HOME, payload
from .resolve import resolve, AGENCY

SCHEMA="""
PRAGMA foreign_keys=ON;
CREATE TABLE instruments(ticker TEXT PRIMARY KEY,code TEXT,name TEXT,kind TEXT,start TEXT,partner TEXT);
CREATE TABLE calendar(day TEXT PRIMARY KEY);
CREATE TABLE halts(ticker TEXT REFERENCES instruments,day TEXT REFERENCES calendar, PRIMARY KEY(ticker,day));
CREATE TABLE sources(id TEXT PRIMARY KEY, url TEXT, captured TEXT, state TEXT, sha256 TEXT, attempts INTEGER);
CREATE TABLE observations(ticker TEXT REFERENCES instruments,day TEXT REFERENCES calendar,
 source TEXT REFERENCES sources,o REAL,h REAL,l REAL,c REAL,volume INTEGER,amount REAL,PRIMARY KEY(ticker,day,source));
CREATE TABLE actions(ticker TEXT REFERENCES instruments,kind TEXT,record_day TEXT,effective TEXT,
 cash REAL,ratio REAL,pay_day TEXT,PRIMARY KEY(ticker,kind,effective));
CREATE TABLE rejected(ticker TEXT,day TEXT,feed TEXT,reason TEXT);
CREATE TABLE bars(ticker TEXT REFERENCES instruments,day TEXT REFERENCES calendar,
 open REAL,high REAL,low REAL,close REAL,volume INTEGER,amount REAL,
 cash REAL,ratio REAL,return_1d REAL,wealth REAL,price_source TEXT REFERENCES sources,
 volume_source TEXT REFERENCES sources,amount_source TEXT REFERENCES sources,
 confirmed_by TEXT,close_confirmed_by TEXT,disagreed TEXT,
 PRIMARY KEY(ticker,day), CHECK(low>0 AND low<=open AND low<=close AND high>=open AND high>=close),
 CHECK(volume>0 AND amount>0 AND wealth>0));
CREATE INDEX market_date ON bars(day,ticker);
CREATE VIEW market AS SELECT i.name,i.code,i.kind,b.*,s.captured AS price_captured,s.state AS price_state
 FROM bars b JOIN instruments i USING(ticker) JOIN sources s ON s.id=b.price_source;
"""


def identifier(name):
    if not isinstance(name,str) or not re.fullmatch(r'[0-9]{8}-[0-9]{6}-[a-f0-9]{8}',name):
        raise ValueError('批次号无效')
    return name


def batch_path(root,name):
    return root/'snapshots'/identifier(name)


def manifest(root,name,partial=False):
    path=batch_path(root,name)
    if not (path/'manifest.json').exists() and partial:
        request=json.loads((path/'request.json').read_bytes())
        if request.get('batch')!=name:
            raise ValueError('无法恢复错误批次')
        return {**request,'sources':{p.stem:json.loads(p.read_bytes()) for p in (path/'parts').glob('*.json')}}
    m=json.loads((path/'manifest.json').read_bytes())
    if m['batch']!=name or not m['finished']:
        raise ValueError('批次未完成')
    if not partial and {k:v['url'] for k,v in m['sources'].items()}!=endpoints(m['end']):
        raise ValueError('来源或请求范围不匹配')
    return m


def load(root,m):
    return {k:payload(v,root) for k,v in m['sources'].items() if 'sha256' in v}


def key(t,d,src):
    if src=='closing':
        return src
    if src=='daily':
        src+=d
    if src=='qq':
        src+=str(int(d[:4])//2*2)
    return t+'_'+src


def chain(prev,close,cash,ratio,wealth):
    if prev is None:
        return None,1.
    factor=(close*ratio+cash)/prev
    if not .65<=factor<=1.35:
        raise ValueError('异常单日变化，请核实拆分或错价')
    return factor-1,wealth*factor


def source_stats(m,summary):
    stats={}
    for k,v in m['sources'].items():
        host=urlparse(v['url']).hostname
        row=stats.setdefault(host,{'n':0,'downloaded':0,'cached':0,'failed':0,'retried':0,
                                   'error':0,'last':'','fallback':0})
        row['n']+=1
        if k in summary['errors']:
            row['error']+=1
        row['retried']+=max(0,len(v['attempts'])-1)
        if 'sha256' not in v:
            row['failed']+=1
        else:
            row['last']=max(row['last'],v['captured'])
            if v['state']=='fresh':
                row['downloaded']+=1
            else:
                row['cached']+=1
                row['fallback']+=v['state']=='fallback'
    return stats


def eligible(summary,m):
    if not any(v['state'] in ('fresh','resumed') for v in m['sources'].values()):
        raise ValueError('所有来源均为旧缓存，保留上一版')
    if not any(m['sources'][k]['state'] in ('fresh','resumed') for k in ('calendar','calendar_sh')):
        raise ValueError('交易日历无法刷新，保留上一版')
    for t,a in summary['assets'].items():
        if min(a['close_ok'],a['ohlc_ok'],a['vol_ok'],a['amount_ok'])!=a['n']:
            raise ValueError(f"{t} 双源四价或量额覆盖不足，保留上一版")
        if ASSETS[t].is_fund:
            for suffix in ('_actions','_nav'):
                info=m['sources'][t+suffix]
                if info['captured'][:10]<summary['asof']:
                    raise ValueError(t+' 分红资料过期')


def write_db(path,m,sessions,books,rejected):
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(SCHEMA)
        db.executemany('INSERT INTO calendar VALUES(?)',[(d,) for d in sessions])
        db.executemany('INSERT INTO sources VALUES(?,?,?,?,?,?)',
            [(k,v.get('origin_url',v['url']),v.get('captured'),v['state'],v.get('sha256'),len(v['attempts']))
             for k,v in sorted(m['sources'].items())])
        db.executemany('INSERT INTO rejected VALUES(?,?,?,?)',rejected)
        for t,(views,selected,cash,splits) in books.items():
            a=ASSETS[t]
            db.execute('INSERT INTO instruments VALUES(?,?,?,?,?,?)',
                       (t,a.code,a.title,'ETF' if a.is_fund else '指数',a.start,a.partner))
            db.executemany('INSERT INTO halts VALUES(?,?)',
                           [(t,d) for d in sorted(HALTS.get(t,set())) if d<=sessions[-1]])
            db.executemany('INSERT INTO actions VALUES(?,?,?,?,?,?,?)',
                           [(t,'分红',reg,d,money,1,pay) for d,(reg,money,pay) in sorted(cash.items())]+
                           [(t,'折算',reg,d,0,r,None) for reg,d,r in sorted(splits)])
            db.executemany('INSERT INTO observations VALUES(?,?,?,?,?,?,?,?,?)',
                ((t,d,key(t,d,k),*(x/10000 for x in b[:4]),b.volume,b.amount)
                 for d,group in views.items() for k,b in sorted(group.items())))
            prev=None
            wealth=1.
            adjust={d:ratio for _,d,ratio in splits}
            rows=[]
            for d,p in selected.items():
                b=p.bar
                money=cash[d][1] if d in cash else 0.
                ratio=adjust.get(d,1.)
                close=b.c/10000
                r,wealth=chain(prev,close,money,ratio,wealth)
                rows.append((t,d,*(x/10000 for x in b[:4]),b.volume,b.amount,money,ratio,r,wealth,
                             key(t,d,p.source),key(t,d,p.volume_source),key(t,d,p.amount_source),
                             ','.join(p.full),','.join(p.close),','.join(p.disputes)))
                prev=close
            db.executemany('INSERT INTO bars VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',rows)
        if db.execute('PRAGMA foreign_key_check').fetchone() or db.execute('PRAGMA integrity_check').fetchone()!=('ok',):
            raise ValueError('行情数据库检查失败')


def connect(path):
    return sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)


def input_hash(db):
    h=hashlib.sha256()
    for table,order in [('calendar',1),('instruments',1),('halts',2),('actions',4),('bars',2),
                        ('observations',3),('rejected',4)]:
        h.update(table.encode())
        by=','.join(str(i+1) for i in range(order))
        for row in db.execute(f'SELECT * FROM {table} ORDER BY {by}'):
            h.update(json.dumps(row,separators=(',',':'),allow_nan=False).encode())
    return h.hexdigest()


def audit_db(db,summary):
    if db.execute('PRAGMA integrity_check').fetchone()!=('ok',) or db.execute('PRAGMA foreign_key_check').fetchone():
        raise ValueError('数据库完整性错误')
    issues=db.execute("""
        SELECT b.ticker,b.day FROM bars b LEFT JOIN observations q
        ON q.ticker=b.ticker AND q.day=b.day AND q.source=b.price_source
        WHERE q.c IS NULL OR b.open!=q.o OR b.high!=q.h OR b.low!=q.l OR b.close!=q.c
        OR instr(b.confirmed_by,',')=0 OR b.volume IS NULL OR b.amount IS NULL LIMIT 1
    """).fetchone()
    if issues:
        raise ValueError('报价证据不一致 '+str(issues))
    # 从逐源记录独立计算支持方数量。不能把同一家机构两个接口算两票。
    matching={}
    for t,d,k,o,h,l,c,bo,bh,bl,bc in db.execute("""
        SELECT b.ticker,b.day,q.source,q.o,q.h,q.l,q.c,b.open,b.high,b.low,b.close
        FROM bars b JOIN observations q USING(ticker,day)
    """):
        checks=[]
        for x,y in ((o,bo),(h,bh),(l,bl),(c,bc)):
            tolerance=0 if ASSETS[t].is_fund else (.005 if round(x,2)==x or round(y,2)==y else .001)
            checks.append(abs(x-y)<=tolerance+1e-9)
        if all(checks):
            feed=re.sub('[0-9-]+$','',k.split('_')[-1])
            matching.setdefault((t,d),set()).add(AGENCY[feed])
    for t,d,confirmed in db.execute('SELECT ticker,day,confirmed_by FROM bars'):
        votes=matching.get((t,d),set())
        if len(votes)<2 or votes!=set(confirmed.split(',')):
            raise ValueError(f'{t} {d} 实际匹配来源异常')
    for t,a in ASSETS.items():
        days=[x[0] for x in db.execute('SELECT day FROM calendar WHERE day>=? ORDER BY day',(a.start,))
              if x[0] not in HALTS.get(t,set())]
        obs=list(db.execute('SELECT day,close,cash,ratio,return_1d,wealth FROM bars WHERE ticker=? ORDER BY day',(t,)))
        if days!=[x[0] for x in obs] or len(obs)!=summary['assets'][t]['n'] or days[-1]!=summary['asof']:
            raise ValueError(t+' 有空缺或日期越界')
        for old,new in zip(obs,obs[1:]):
            expected=(new[1]*new[3]+new[2])/old[1]
            if abs(expected-1-new[4])>1e-10 or abs(new[5]/old[5]-expected)>1e-10:
                raise ValueError(t+' 收益链不一致')
    return input_hash(db)


def same_relations(first,second):
    """逐行比较数据库。已入库文件的物理摘要在 verify 中单独校验。"""
    with closing(connect(first)) as a, closing(connect(second)) as b:
        ddl='SELECT type,name,sql FROM sqlite_schema ORDER BY type,name'
        if list(a.execute(ddl))!=list(b.execute(ddl)):
            return False
        for table in ('calendar','instruments','halts','actions','sources','bars','observations','rejected'):
            columns=len(a.execute(f'SELECT * FROM {table} LIMIT 0').description)
            order=','.join(map(str,range(1,columns+1)))
            query=f'SELECT * FROM {table} ORDER BY {order}'
            from itertools import zip_longest
            if any(x!=y for x,y in zip_longest(a.execute(query),b.execute(query))):
                return False
    return True


def prepare(root,m):
    raw=load(root,m)
    sessions,books,rejected,summary=resolve(raw,m['end'])
    summary.update(batch=m['batch'],finished=m['finished'],cutoff=m['end'],
                   hosts=source_stats(m,summary),rejected=len(rejected))
    dest=root/'releases'/identifier(m['batch'])
    if dest.exists():
        raise ValueError('该批次已建库，不能覆盖')
    eligible(summary,m)
    for ticker,(views,selected,_,_) in books.items():
        latest=sessions[-1]
        bar=selected[latest]
        # 不允许旧切片伪装为当日行情。至少两家同价源在当日或以后采集。
        seen={AGENCY[k] for k,b in views[latest].items() if AGENCY[k] in bar.full
              and m['sources'][key(ticker,latest,k)]['captured'][:10]>=latest}
        if len(seen)<2:
            raise ValueError(ticker+' 最新日缺少双源时效证据')
    stage=dest.parent/('.building-'+stamp())
    stage.mkdir(parents=True)
    db=stage/'market.sqlite'
    write_db(db,m,sessions,books,rejected)
    with closing(connect(db)) as con:
        summary['content_hash']=audit_db(con,summary)
    summary['manifest_hash']=digest(encoded(m))
    summary['db_hash']=digest(db.read_bytes())
    write_json(stage/'quality.json',summary)
    os.rename(stage,dest)
    return dest,summary


def verify(root,name,check_raw=True):
    m=manifest(root,name)
    if check_raw:
        load(root,m)
    dest=root/'releases'/name
    s=json.loads((dest/'quality.json').read_bytes())
    if s['batch']!=name or s['manifest_hash']!=digest(encoded(m)) or s['db_hash']!=digest((dest/'market.sqlite').read_bytes()):
        raise ValueError('原始清单或数据库校验失败')
    with closing(connect(dest/'market.sqlite')) as db:
        if audit_db(db,s)!=s['content_hash']:
            raise ValueError('审计摘要不符')
    return dest,s
