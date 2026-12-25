"""单域串行、有限重试、隔离快照和可恢复采集。"""
import json
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from urllib.parse import urlparse
from ms.sources import CN, ROOT, now, stamp, digest, write_json
from .catalog import endpoints, last_completed

HOME = ROOT/'data'/'quotes'
LIMIT = 10*1024*1024


def check_envelope(url,raw):
    """阻止 HTTP 200 的截断响应或网站错误页进入正式输入。"""
    if not raw:
        raise ValueError('空响应')
    host=urlparse(url).hostname
    if host in {'yunhq.sse.com.cn','www.szse.cn','web.ifzq.gtimg.cn','www.csindex.com.cn','q.stock.sohu.com'}:
        obj=json.loads(raw)
        if not obj or host=='www.szse.cn' and isinstance(obj,list) and obj[0].get('error'):
            raise ValueError('接口未返回记录')
        if host=='web.ifzq.gtimg.cn' and (obj.get('code')!=0 or not obj.get('data')):
            raise ValueError('腾讯接口异常')
        if host=='www.csindex.com.cn' and (str(obj.get('code'))!='200' or not obj.get('data')):
            raise ValueError('中证指数接口异常')
        if host=='q.stock.sohu.com' and (not isinstance(obj,list) or not obj[0].get('hq')):
            raise ValueError('搜狐接口异常')
    elif host=='fundf10.eastmoney.com':
        if '每10份分红'.encode() not in raw or '拆分折算日'.encode() not in raw:
            raise ValueError('分红表缺失')
    elif host=='fund.eastmoney.com' and b'Data_netWorthTrend' not in raw:
        raise ValueError('净值序列缺失')
    elif host=='finance.sina.com.cn' and not raw.startswith((b'var KLC_K2_',b'var datelist=')):
        raise ValueError('新浪历史响应结构异常')
    elif host=='hq.sinajs.cn' and b'var hq_str_' not in raw:
        raise ValueError('未返回收盘快照')


def download(url):
    import requests
    attempts = []
    for i in range(3):
        attempt = {'at':now()}
        attempts.append(attempt)
        try:
            headers = {'Referer':'https://finance.sina.com.cn/'} if url.startswith('https://hq.sinajs.cn/') else {}
            with requests.get(url,timeout=(5,14),allow_redirects=False,stream=True,headers=headers) as response:
                attempt['http'] = response.status_code
                if response.status_code != 200:
                    raise ValueError('HTTP '+str(response.status_code))
                buf = bytearray()
                for part in response.iter_content(65536):
                    buf.extend(part)
                    if len(buf)>LIMIT:
                        raise ValueError('体积超限')
                check_envelope(url,buf)
                return bytes(buf), attempts
        except (requests.RequestException,ValueError,TypeError,AttributeError,KeyError) as exc:
            attempt['error'] = type(exc).__name__
            if isinstance(exc,requests.exceptions.SSLError) or attempt.get('http') in (400,401,403,404,429,501):
                break
            if i<2:
                time.sleep(1.5 * (2**i))
    return None, attempts


def payload(entry,root=HOME):
    sha = entry['sha256']
    if len(sha)!=64 or any(c not in 'abcdef0123456789' for c in sha):
        raise ValueError('原始文件标识非法')
    raw = (root/'blobs'/sha).read_bytes()
    if digest(raw)!=sha:
        raise ValueError('原始输入校验失败')
    return raw


def save_blob(raw,root):
    sha = digest(raw)
    path = root/'blobs'/sha
    if not path.exists() or digest(path.read_bytes())!=sha:
        tmp=path.with_suffix('.'+stamp())
        tmp.write_bytes(raw)
        tmp.replace(path)
    return sha


def collect(root=HOME,previous=None,full=False,resume=False):
    end = last_completed(datetime.now(CN))
    batch = stamp()
    path = root/'snapshots'/batch
    path.mkdir(parents=True)
    (path/'parts').mkdir()
    (root/'blobs').mkdir(exist_ok=True)
    print('行情批次',batch,end,flush=True)
    entries = {}
    manifest = dict(batch=batch,end=end,started=now(),sources=entries)
    write_json(path/'request.json',{'batch':batch,'end':end,'started':manifest['started']})
    prior_urls={}
    if previous:
        manifest['parent']=previous['batch']
        if previous.get('end') and previous['end']<=end:
            prior_urls=endpoints(previous['end'])
    hosts={}
    for name,url in endpoints(end).items():
        hosts.setdefault(urlparse(url).hostname, []).append((name,url))
    lock=threading.Lock()
    def store(k,info):
        with lock:
            entries[k]=info
            write_json(path/'parts'/(k+'.json'),info)
    def worker(host,pairs):
        failures=0
        for name,url in pairs:
            prior=(previous or {}).get('sources',{}).get(name,{})
            safe_cache=False
            exact=prior.get('url')==url
            if (exact or prior.get('url')==prior_urls.get(name,'-')) and 'sha256' in prior:
                try:
                    payload(prior,root)
                    safe_cache=True
                except (OSError,ValueError):
                    pass
            archived=('_qq' in name and not url.endswith(end+',640,')) or '_daily' in name
            if (safe_cache and exact and not prior.get('origin_url') and prior['state']!='fallback'
                    and (archived and not full or (resume and prior['captured'][:10]==now()[:10]))):
                store(name,{**prior,'state':'resumed' if resume else 'archive','attempts':[]})
                continue
            if failures>=2:
                raw,attempts=None,[]
            else:
                raw,attempts=download(url)
                time.sleep(.38)
            info={'url':url,'attempts':attempts}
            if raw:
                failures=0
                info.update(sha256=save_blob(raw,root),captured=now(),state='fresh')
            else:
                failures+=1
                info['state']='failed' if attempts else 'circuit'
                info['failure']=info['state']
                if attempts and attempts[-1].get('http') in (401,403,429):
                    failures=2
                if safe_cache:
                    info.update(sha256=prior['sha256'],captured=prior['captured'],state='fallback')
                    info['origin_url']=prior.get('origin_url',prior['url'])
            store(name,info)
        print(host,len(pairs),'完成',flush=True)
    try:
        with ThreadPoolExecutor(max_workers=5) as pool:
            tasks=[pool.submit(worker,h,pairs) for h,pairs in hosts.items()]
            for f in tasks:
                f.result()
    except Exception as exc:
        raise RuntimeError(f'采集中断，可续取批次 {batch}，{exc}') from exc
    manifest['finished']=now()
    write_json(path/'manifest.json',manifest)
    return manifest
