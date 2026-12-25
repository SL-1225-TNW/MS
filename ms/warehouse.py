"""每个批次一个不可覆盖的 SQLite 文件。"""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from statistics import median

from .market import check_calendar, parse_actions, parse_em, parse_qq, parse_sina, reconcile
from .sources import SYMBOL, END, START, digest, encoded, now, read_raw, stamp, write_json

SCHEMA = """
CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE sources(source TEXT PRIMARY KEY, url TEXT NOT NULL, captured_at TEXT, sha256 TEXT);
CREATE TABLE sessions(day TEXT PRIMARY KEY, exchange TEXT NOT NULL);
CREATE TABLE quotes(
 day TEXT REFERENCES sessions, source TEXT REFERENCES sources,
 open_milli INTEGER NOT NULL, close_milli INTEGER NOT NULL,
 high_milli INTEGER NOT NULL, low_milli INTEGER NOT NULL,
 volume_shares INTEGER NOT NULL, amount_fen INTEGER,
 PRIMARY KEY(day,source));
CREATE TABLE bars(
 day TEXT PRIMARY KEY REFERENCES sessions, symbol TEXT NOT NULL, source TEXT NOT NULL,
 agreeing TEXT NOT NULL, assumed_available_at TEXT NOT NULL, status TEXT NOT NULL,
 FOREIGN KEY(day,source) REFERENCES quotes(day,source));
CREATE TABLE dividends(
 ex_day TEXT PRIMARY KEY REFERENCES sessions, record_day TEXT NOT NULL,
 cash_micro INTEGER NOT NULL, pay_day TEXT NOT NULL);
CREATE TABLE exclusions(source TEXT, day TEXT, reason TEXT NOT NULL, PRIMARY KEY(source,day));
CREATE VIEW market AS SELECT b.day,b.symbol,q.open_milli/1000.0 AS open,
 q.high_milli/1000.0 AS high,q.low_milli/1000.0 AS low,q.close_milli/1000.0 AS close,
 q.volume_shares,q.amount_fen/100.0 AS amount_yuan,coalesce(d.cash_micro,0)/1000000.0 AS dividend,
 b.source,b.agreeing,b.assumed_available_at,b.status,s.captured_at,s.sha256
 FROM bars b JOIN quotes q USING(day,source) JOIN sources s USING(source)
 LEFT JOIN dividends d ON b.day=d.ex_day;
"""


def inputs(con, until=END):
    return con.execute("""
        SELECT b.day,q.close_milli,coalesce(d.cash_micro,0) FROM bars b
        JOIN quotes q USING(day,source)
        LEFT JOIN dividends d ON b.day=d.ex_day WHERE b.day<=? ORDER BY b.day
    """, (until,)).fetchall()


def populate(con, calendar, feeds, events, final, rejected, manifest):
    con.execute('PRAGMA foreign_keys=ON')
    con.executescript(SCHEMA)
    con.executemany('INSERT INTO sources VALUES(?,?,?,?)', [
        (n, m['url'], m.get('captured'), m.get('sha256')) for n, m in manifest['sources'].items()])
    con.executemany('INSERT INTO sessions VALUES(?,?)', [(d, 'XSHG') for d in calendar])
    for name, feed in feeds.items():
        for dt, q in feed.items():
            source = 'qq' + str(2005 + (int(dt[:4])-2005)//2*2) if name == 'qq' else name
            con.execute('INSERT INTO quotes VALUES(?,?,?,?,?,?,?,?)',
                        (dt, source, *q.prices, q.volume, q.amount_fen))
    con.executemany('INSERT INTO bars VALUES(?,?,?,?,?,?)',
                    [(d, SYMBOL, source, votes, d + 'T18:00:00+08:00', 'observed_positive_volume')
                     for d, (_, source, votes) in final.items()])
    con.executemany('INSERT INTO exclusions VALUES(?,?,?)',
                    [(r['source'], r['date'], r['reason']) for r in rejected])
    con.executemany('INSERT INTO dividends VALUES(?,?,?,?)', [(d, *ev) for d, ev in events.items()])
    con.executemany('INSERT INTO metadata VALUES(?,?)', [
        ('symbol', SYMBOL), ('start', START), ('end', END),
        ('input_sha256', digest(encoded(inputs(con)))), ('manifest_sha256', digest(encoded(manifest))),
        ('availability', '18:00 Asia/Shanghai is an assumption, not a point-in-time archive'),
        ('built', now())])
    if con.execute('PRAGMA foreign_key_check').fetchall() or con.execute('PRAGMA integrity_check').fetchone() != ('ok',):
        raise ValueError('SQLite 完整性检查未通过')


def directory(base, name):
    return base/'data'/'warehouse'/name


def build(base, snapshot):
    path = base/'data'/'raw'/snapshot
    raw, manifest = read_raw(path)
    missing = {'em', 'sina', 'calendar', 'index', 'actions', 'nav'} - raw.keys()
    if missing:
        raise ValueError('缺少必要来源 ' + ', '.join(sorted(missing)))
    if any(entry.get('captured', '9999') < END+'T18:00:00+08:00' for entry in manifest['sources'].values()):
        raise ValueError('采集早于计划截止日收盘')
    sina, calendar, index = parse_sina(raw)
    check_calendar(calendar, index)
    events = parse_actions(raw, calendar)
    rejected = []
    feeds = {'em': parse_em(raw['em']), 'sina': sina, 'qq': parse_qq(raw, rejected)}
    final, quality = reconcile(calendar, feeds)
    quality.update(rejected=rejected, dividends=len(events), snapshot=snapshot,
                   unavailable=[k for k in manifest['sources'] if k not in raw])
    if 'recovery' in manifest:
        fresh = [d for d, (_, _, votes) in final.items() if 'sina' in votes and 'qq' in votes]
        quality['recovery'] = {**manifest['recovery'], 'fresh_consensus': len(fresh),
                               'requires_cached_source': sorted(set(calendar)-set(fresh))}
    if quality['unresolved']:
        failed = base/'data'/'failures'
        failed.mkdir(parents=True, exist_ok=True)
        write_json(failed/(snapshot+'-'+stamp()+'.json'), quality)
        raise ValueError(f"有 {len(quality['unresolved'])} 天未达两源一致，停止入库")
    quality['initial_250_median_yuan'] = median(final[d][0].amount_fen/100 for d in calendar[:250])
    dest = directory(base, snapshot)
    if dest.exists():
        raise ValueError(f'已有仓库 {snapshot}，不能覆盖')
    stage = dest.parent/('.building-'+stamp())
    stage.mkdir(parents=True)
    db = stage/'market.sqlite'
    with closing(sqlite3.connect(db)) as con, con:
        populate(con, calendar, feeds, events, final, rejected, manifest)
    write_json(stage/'quality.json', quality)
    write_json(stage/'checksums.json', {p.name: digest(p.read_bytes()) for p in (db, stage/'quality.json')})
    os.rename(stage, dest)
    return quality


def verify(base, snapshot):
    _, manifest = read_raw(base/'data'/'raw'/snapshot)
    path = directory(base, snapshot)
    checks = json.loads((path/'checksums.json').read_bytes())
    for name in ['market.sqlite', 'quality.json']:
        if digest((path/name).read_bytes()) != checks[name]:
            raise ValueError(name+' 校验失败')
    quality = json.loads((path/'quality.json').read_bytes())
    if manifest.get('recovery') and any(quality['recovery'][k] != v for k,v in manifest['recovery'].items()):
        raise ValueError('恢复来源标记不一致')
    with closing(readonly(path)) as con:
        meta = dict(con.execute('SELECT * FROM metadata'))
        dates = [x[0] for x in con.execute('SELECT day FROM sessions ORDER BY day')]
        bars = inputs(con)
        if (con.execute('PRAGMA integrity_check').fetchone() != ('ok',)
                or con.execute('PRAGMA foreign_key_check').fetchall()
                or dates != [r[0] for r in bars] or not dates or dates[0] != START or dates[-1] != END
                or digest(encoded(manifest)) != meta['manifest_sha256']
                or digest(encoded(bars)) != meta['input_sha256']
                or quality['calendar']['valid'] != len(bars) or quality['unresolved']):
            raise ValueError('快照、交易日或模型输入校验失败')
    return meta, quality, dates


def readonly(path):
    return sqlite3.connect((path/'market.sqlite').resolve().as_uri()+'?mode=ro', uri=True)
