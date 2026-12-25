"""只接受固定 HTTPS 来源。原始响应按采集批次保存，不覆盖旧快照。"""
from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
CN = timezone(timedelta(hours=8))
CONFIG = ROOT / 'configs' / 'vol20-v1.json'
PLAN = json.loads(CONFIG.read_text(encoding='utf-8'))
START, END = PLAN['start'], PLAN['end']
SYMBOL = PLAN['symbol']
if SYMBOL != '510050' or PLAN['exchange'] != 'XSHG':
    raise ValueError('此适配器只支持沪市 510050')
SINA = "https://finance.sina.com.cn/realstock/company/"
EM = ("https://push2his.eastmoney.com/api/qt/stock/kline/get?"
      "secid=1.510050&fields1=f1,f2,f3,f4,f5,f6&fields2=f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61"
      f"&klt=101&fqt=0&beg={START.replace('-', '')}&end={END.replace('-', '')}")
URLS = {
    'em': EM,
    'sina': SINA + "sh510050/hisdata_klc2/klc_kl.js",
    'calendar': SINA + "klc_td_sh.txt",
    'actions': "https://fundf10.eastmoney.com/fhsp_510050.html",
    'nav': "https://fund.eastmoney.com/pingzhongdata/510050.js",
    'index': SINA + "sh000001/hisdata_klc2/klc_kl.js",
}
for year in range(2005, 2027, 2):
    begin, end = max(START, f'{year}-01-01'), min(END, f'{year+1}-12-31')
    URLS[f'qq{year}'] = ("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?"
                         f"param=sh510050,day,{begin},{end},640,")


def now():
    return datetime.now(CN).isoformat(timespec="seconds")


def stamp():
    return datetime.now(CN).strftime("%Y%m%d-%H%M%S") + '-' + uuid4().hex[:8]


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def encoded(obj):
    return (json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=2,
                       allow_nan=False) + '\n').encode('utf-8')


def write_json(path, obj):
    tmp = path.with_suffix('.tmp-' + uuid4().hex)
    tmp.write_bytes(encoded(obj))
    os.replace(tmp, path)


def fetch(base):
    import requests

    path = base / 'data' / 'raw' / stamp()
    path.mkdir(parents=True)
    print('采集批次', path.name, flush=True)
    sources = {}
    manifest = {'symbol': SYMBOL, 'started': now(), 'sources': sources}
    for name, url in URLS.items():
        if name.startswith('qq'):
            time.sleep(0.5)
        entry = {'url': url, 'attempts': []}
        sources[name] = entry
        for i in range(3):
            attempt = {'time': now()}
            entry['attempts'].append(attempt)
            try:
                with requests.get(url, timeout=(6, 18), allow_redirects=False, stream=True) as r:
                    attempt['status'] = r.status_code
                    if r.status_code != 200:
                        raise ValueError(f'HTTP {r.status_code}')
                    buf = bytearray()
                    for block in r.iter_content(65536):
                        buf.extend(block)
                        if len(buf) > 8_000_000:
                            raise ValueError('响应过大')
                    if not buf:
                        raise ValueError('响应为空')
                (path / (name + '.raw')).write_bytes(buf)
                entry.update(sha256=digest(buf), size=len(buf), captured=now())
                print(name, len(buf), flush=True)
                break
            except (requests.RequestException, ValueError) as e:
                attempt['error'] = type(e).__name__ + ': ' + str(e)[-160:]
                if isinstance(e, requests.exceptions.SSLError) or attempt.get('status') in (401, 403, 429):
                    break
                if i < 2:
                    time.sleep(1.5 * (i + 1))
        if 'sha256' not in entry:
            print(name, '采集失败', flush=True)
        write_json(path / 'manifest.json', manifest)
    manifest['finished'] = now()
    write_json(path / 'manifest.json', manifest)
    return path


def read_raw(path):
    manifest = json.loads((path / 'manifest.json').read_bytes())
    if not manifest.get('finished') or manifest['symbol'] != SYMBOL or set(manifest['sources']) != set(URLS):
        raise ValueError('快照不完整或标的错误')
    raw = {}
    for name, entry in manifest['sources'].items():
        if entry['url'] != URLS[name]:
            raise ValueError(f'{name} 来源与登记不符')
        if 'sha256' not in entry:
            continue
        payload = (path / (name + '.raw')).read_bytes()
        if digest(payload) != entry['sha256'] or len(payload) != entry['size']:
            raise ValueError(f'{name} 原始响应校验失败')
        raw[name] = payload
    return raw, manifest


def recover_em(base, missing, reference):
    """只针对固定历史区间的单源缺失，保留父批次、实际采集时间和旧摘要。"""
    parent = base/'data'/'raw'
    raw, manifest = read_raw(parent/missing)
    previous, old = read_raw(parent/reference)
    if 'recovery' in old or 'recovery' in manifest or set(URLS)-raw.keys() != {'em'} or 'em' not in previous:
        raise ValueError('恢复仅适用于单独缺失东方财富日线、且有完整原始登记的批次')
    path = parent/stamp()
    path.mkdir()
    sources = dict(manifest['sources'])
    sources['em'] = old['sources']['em']
    for name, payload in {**raw, 'em': previous['em']}.items():
        (path/(name+'.raw')).write_bytes(payload)
    write_json(path/'manifest.json', {
        'symbol': SYMBOL, 'started': manifest['started'], 'finished': now(), 'sources': sources,
        'recovery': {'failed_snapshot': missing, 'em_snapshot': reference,
                     'em_captured': sources['em']['captured'], 'recovered_at': now()}})
    return path.name
