"""M2 在线采集与原子发布（仅 `ms.pit fetch` 使用；离线 verify/rebuild 绝不导入本模块发起网络请求）。"""
from __future__ import annotations

import hashlib
import io
import json
import math
import os
import secrets as _pysecrets
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from ms.probe.redact import redact_text, redact_url, resolve_secrets

from .blobs import write_blob
from .ingest import (collect_announcement_pages, is_dividend_candidate_title, is_split_candidate_title)
from .timeutil import BJ_TZ, norm_yyyymmdd

ROOT_DIR = Path(__file__).resolve().parents[2]
DEFAULT_HOME = ROOT_DIR / 'data' / 'pit'

SOURCES = [
    {'source_id': 'sse_official', 'name': '上交所官方行情与基金公告/日K', 'operator': '上海证券交易所',
     'agency': 'sse', 'access_mode': 'free_no_key', 'redistribution_allowed': 0,
     'copyright_holder': '上海证券交易所', 'terms_url': 'https://www.sse.com.cn/',
     'notes': 'yunhq dayk 原始日线（份/元）与 commonQuery 基金公告 PDF；PDF URL 原文记录'},
    {'source_id': 'csindex_official', 'name': '中证指数官方基本信息与行情', 'operator': '中证指数有限公司',
     'agency': 'csindex', 'access_mode': 'free_no_key', 'redistribution_allowed': 0,
     'copyright_holder': '中证指数有限公司', 'terms_url': 'https://www.csindex.com.cn/',
     'notes': 'index-basic-info 提供 basicDate/publishDate；index-perf 的 tradingValue 乘 1e8 换算为元'},
    {'source_id': 'baostock', 'name': 'BaoStock 小窗口隔离核对', 'operator': 'BaoStock（证券宝）',
     'agency': 'baostock', 'access_mode': 'free_no_key', 'redistribution_allowed': 0,
     'copyright_holder': 'BaoStock', 'terms_url': 'http://baostock.com/',
     'notes': '隔离子进程 + 8s socket 超时的小窗口数据，用于停牌 tradestatus=0 零量行分层'},
    {'source_id': 'fred_api', 'name': 'FRED/ALFRED API（免费 key）', 'operator': 'Federal Reserve Bank of St. Louis',
     'agency': 'fred_api_host', 'access_mode': 'free_key', 'redistribution_allowed': 0,
     'copyright_holder': "各底层序列版权方（Moody's / Board of Governors 等）", 'terms_url': 'https://fred.stlouisfed.org/legal/',
     'notes': 'v1 接口 api_key 查询参数仅在内存传递，manifest URL 一律 api_key=REDACTED；系列级版权与可用时刻见 series_meta'},
]

ETF_INSTRUMENTS = [
    ('sh510050', '510050', '上证50ETF华夏', 'etf', 'sse_official', 'sse'),
    ('sh510300', '510300', '沪深300ETF华泰柏瑞', 'etf', 'sse_official', 'sse'),
    ('sh510500', '510500', '中证500ETF南方', 'etf', 'sse_official', 'sse'),
    ('sh518880', '518880', '黄金ETF华安', 'etf', 'sse_official', 'sse'),
]


class FetchError(Exception):
    pass


class _Http:
    def __init__(self, max_http: int = 350, min_interval_s: float = 1.25, secrets_map: dict | None = None):
        import requests
        self.s = requests.Session()
        self.s.headers.update({'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36 MS-PIT-Builder/1.0'})
        self.max_http = max_http
        self.made = 0
        self.min_interval = min_interval_s
        self.last_host_ts: dict[str, float] = {}
        self.secrets_map = secrets_map or {}
        self.http_log: list[dict] = []

    def _pace(self, host: str, host_interval: float | None):
        gap = host_interval if host_interval is not None else self.min_interval
        prev = self.last_host_ts.get(host, 0.0)
        wait = gap - (time.monotonic() - prev)
        if wait > 0:
            time.sleep(wait)
        self.last_host_ts[host] = time.monotonic()

    def get(self, url: str, *, params: dict | None = None, headers: dict | None = None,
            byte_cap: int = 32_000_000, min_interval_s: float | None = None, timeout=(5, 45)) -> tuple[bytes, str, str]:
        import requests as _rq
        cur_url = url
        cur_params = params
        last_err = None
        for attempt in range(2):  # 最多两次尝试（仅超时或 502/503/504 做第二次），401/403/429 一律不重试
            hop = 0
            url_try = cur_url
            params_try = cur_params
            host = urlparse(url_try).hostname or ''
            try:
                while True:
                    if self.made >= self.max_http:
                        raise FetchError(f'达到全局 HTTP 预算上限 {self.max_http}，停止采集（不发布半成品）')
                    self._pace(host, min_interval_s)
                    self.made += 1
                    cap_at = datetime.now(BJ_TZ).isoformat(timespec='seconds')
                    t0 = time.monotonic()
                    r = self.s.get(url_try, params=params_try, headers=headers, timeout=timeout,
                                   verify=True, allow_redirects=False, stream=True)
                    try:
                        status = r.status_code
                        if status in (301, 302, 303, 307, 308) and r.headers.get('Location'):
                            if hop >= 2:
                                raise FetchError(f'重定向次数超限: {url}')
                            loc = r.headers['Location']
                            nxt = _rq.compat.urljoin(url_try, loc)
                            host_next = urlparse(nxt).hostname or ''
                            if not nxt.startswith('https://') or host_next not in (host, 'static.sse.com.cn'):
                                raise FetchError(f'拒绝非预期重定向: {url_try} -> {nxt}')
                            url_try = nxt
                            host = host_next
                            params_try = None
                            hop += 1
                            continue
                        chunks = []
                        n = 0
                        for ch in r.iter_content(65536):
                            chunks.append(ch)
                            n += len(ch)
                            if n > byte_cap:
                                raise FetchError(f'响应超过字节上限 {byte_cap}: {url_try}（已读 {n} 字节）')
                        raw = b''.join(chunks)
                        resp_url = getattr(r, 'url', None) or url_try
                    finally:
                        r.close()
                    elapsed_ms = int((time.monotonic() - t0) * 1000)
                    self.http_log.append({'url': redact_url(resp_url), 'http_status': status,
                                          'bytes': len(raw), 'elapsed_ms': elapsed_ms, 'state': 'fresh',
                                          'attempt': attempt + 1, 'captured_at': cap_at})
                    if status == 200:
                        low8 = raw[:8000].lower()
                        if b'__verify' in low8 or b'verify your browser' in low8:
                            raise FetchError(f'检测到浏览器验证挑战页，按规则停止且不绕过: {url}')
                        return raw, cap_at, redact_url(resp_url)
                    # 非 200：502/503/504 允许外层第二次尝试；401/403/429 绝不重试直接失败
                    if status in (502, 503, 504) and attempt == 0:
                        last_err = FetchError(f'HTTP {status}（将等待后礼貌重试一次）: {url}')
                        break
                    raise FetchError(f'HTTP {status}（不重试、不绕过反爬/限流）: {url}')
            except FetchError as e:
                if str(e).startswith('HTTP ') and ('HTTP 502' in str(e) or 'HTTP 503' in str(e) or 'HTTP 504' in str(e)):
                    last_err = e
                else:
                    raise
            except _rq.exceptions.RequestException as e:
                kind = type(e).__name__
                self.http_log.append({'url': redact_url(url_try), 'state': 'error', 'attempt': attempt + 1,
                                      'error': redact_text(f'{kind}: {e}', self.secrets_map)[:180],
                                      'captured_at': datetime.now(BJ_TZ).isoformat(timespec='seconds')})
                if attempt == 0 and ('Timeout' in kind or 'Connection' in kind):
                    last_err = FetchError(f'瞬时网络错误（将等待 6s 后以更长读超时重试一次）: {redact_text(kind, self.secrets_map)}')
                else:
                    raise FetchError(f'网络请求失败 {redact_url(cur_url)}: {redact_text(f"{kind}: {e}", self.secrets_map)[:150]}') from e
            if attempt == 0:
                time.sleep(6.0)
                timeout = (5, 75)  # 第二次尝试放宽读超时到 75s，限速与预算检查依然生效
        raise last_err or FetchError(f'请求失败: {redact_url(cur_url)}')


def _run_baostock_small_window(vendor_dir: Path) -> tuple[bytes, str]:
    if not (vendor_dir / 'baostock').exists():
        raise FetchError(f'隔离 BaoStock 目录不存在: {vendor_dir}（请先按 M1 方式 pip --no-deps --target 安装到该目录）')
    script = r"""
import contextlib, io, json, socket, sys
sys.path.insert(0, sys.argv[1])
import baostock as bs
socket.setdefaulttimeout(8.0)
out = {'kind': 'baostock_raw', 'version': getattr(bs, '__version__', '0.9.4'), 'queries': []}
buf = io.StringIO()
with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
    try:
        lg = bs.login()
        out['login_error_code'] = str(lg.error_code)
        if str(lg.error_code) != '0':
            out['login_error'] = [lg.error_code, lg.error_msg]
        else:
            rs = bs.query_history_k_data_plus('sh.510500', 'date,open,high,low,close,volume,amount,tradestatus',
                                              start_date='2015-04-10', end_date='2015-04-16',
                                              frequency='d', adjustflag='3')
            rows = []
            while rs.next() and len(rows) < 100:
                rows.append(rs.get_row_data())
            out['queries'].append({'code': 'sh.510500', 'start_date': '2015-04-10', 'end_date': '2015-04-16',
                                   'error_code': rs.error_code, 'error_msg': rs.error_msg,
                                   'fields': list(rs.fields), 'rows': rows})
    finally:
        try:
            bs.logout()
        except Exception:
            pass
out['captured_log_tail'] = buf.getvalue()[-200:]
sys.stdout.write(json.dumps(out, ensure_ascii=False))
"""
    env = {'PATH': os.environ.get('PATH', ''), 'SystemRoot': os.environ.get('SystemRoot', ''),
           'PYTHONIOENCODING': 'utf-8'}
    p = subprocess.run([sys.executable, '-X', 'utf8', '-c', script, str(vendor_dir)],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=45, cwd=str(ROOT_DIR), env=env)
    cap = datetime.now(BJ_TZ).isoformat(timespec='seconds')
    if p.returncode != 0 or not p.stdout.strip():
        raise FetchError(f'BaoStock 子进程失败 rc={p.returncode}: {p.stderr.decode("utf-8", errors="replace")[-400:]}')
    obj = json.loads(p.stdout.decode('utf-8'))
    qs = obj.get('queries') or []
    if not qs or str(qs[0].get('error_code')) != '0' or not qs[0].get('rows'):
        raise FetchError(f'BaoStock 查询失败或空行: {str(obj)[:300]}')
    return p.stdout, cap


def _read_quotes_reference() -> tuple[list[dict], dict]:
    import sqlite3
    cur_p = ROOT_DIR / 'data' / 'quotes' / 'current.json'
    if not cur_p.exists():
        return [], {}
    cur = json.loads(cur_p.read_text(encoding='utf-8'))
    db = ROOT_DIR / 'data' / 'quotes' / 'releases' / cur['batch'] / 'market.sqlite'
    con = sqlite3.connect(f'file:{db}?mode=ro', uri=True)
    try:
        rows = [{'ticker': r[0], 'kind': r[1], 'record_day': r[2], 'effective': r[3], 'cash': r[4], 'ratio': r[5]}
                for r in con.execute("SELECT ticker, kind, record_day, effective, cash, ratio FROM actions WHERE ticker IN ('sh510050','sh510500') ORDER BY ticker, effective").fetchall()]
    finally:
        con.close()
    return rows, {'source': 'ms/quotes 已核验 actions（只读交叉核对，不复制其入库值）', 'batch': cur['batch']}


def _sse_ann_params(code: str, sd: str, ed: str, page_no: int) -> dict:
    return {
        'isPagination': 'true', 'sqlId': 'COMMON_PL_JJXX_JJGG_NEW_L', 'type': 'inParams',
        'pageHelp.pageSize': '50', 'pageHelp.pageNo': str(page_no), 'pageHelp.beginPage': str(page_no),
        'pageHelp.cacheSize': '1', 'pageHelp.endPage': str(page_no),
        'SECURITY_CODE': code, 'START_DATE': sd, 'END_DATE': ed, 'TITLE': '', 'DATE_DESC': '1',
    }


class _Journal:
    """逐步落盘断点日志：每完成一个下载单元立即追加并 flush；resume 时逐一核对 blob 文件 SHA-256。"""

    def __init__(self, path: Path, blobs_dir: Path):
        self.path = path
        self.blobs_dir = blobs_dir
        self.map: dict[str, dict] = {}
        if path.exists():
            for line in path.read_text(encoding='utf-8').splitlines():
                if not line.strip():
                    continue
                e = json.loads(line)
                if self._blobs_valid(e.get('blobs', [])):
                    self.map[e['key']] = e['data']

    def _blobs_valid(self, shas: list[str]) -> bool:
        for sha in shas:
            p = self.blobs_dir / sha
            if not p.is_file() or hashlib.sha256(p.read_bytes()).hexdigest() != sha:
                return False
        return True

    def run(self, key: str, producer):
        if key in self.map:
            return self.map[key], True
        data, shas = producer()
        with self.path.open('a', encoding='utf-8') as f:
            f.write(json.dumps({'key': key, 'data': data, 'blobs': sorted(set(shas))}, ensure_ascii=False) + '\n')
            f.flush()
            os.fsync(f.fileno())
        return data, False


def fetch_batch(*, home: Path = DEFAULT_HOME, max_http: int = 350, skip_fred: bool = False,
                baostock_vendor: Path | None = None, resume_dir: Path | None = None,
                progress=print) -> dict:
    import pypdf
    from pypdf import PdfReader

    home = Path(home).resolve()
    home.mkdir(parents=True, exist_ok=True)
    lock_path = home / 'writer.lock'
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
    except FileExistsError as e:
        raise RuntimeError(f'已有 M2 写入锁（若确认无进程在跑请手动删除 {lock_path}）') from e

    started_now = datetime.now(BJ_TZ)
    if resume_dir is not None:
        staging = Path(resume_dir).resolve()
        if not str(staging).startswith(str(home / '_staging')) or not staging.is_dir():
            raise ValueError(f'resume_dir 必须是 {home / "_staging"} 下已存在的目录: {staging}')
        batch = staging.name
        if (home / 'releases' / batch).exists():
            raise FileExistsError(f'批次 {batch} 已正式发布，不能重复采集覆盖')
        progress(f'[M2] 断点续传模式：复用 {staging} 已通过哈希校验的已完成下载单元 ...')
    else:
        batch = started_now.strftime('%Y%m%d-%H%M%S') + '-' + _pysecrets.token_hex(4)
        staging = home / '_staging' / batch
        (staging / 'blobs').mkdir(parents=True, exist_ok=True)

    blobs_dir = staging / 'blobs'
    blobs_dir.mkdir(parents=True, exist_ok=True)
    journal = _Journal(staging / 'journal.jsonl', blobs_dir)
    secrets_map = resolve_secrets(['FRED_API_KEY'], dotenv_path=ROOT_DIR / '.env')
    if skip_fred:
        secrets_map = {}
    fred_key = secrets_map.get('FRED_API_KEY')

    http = _Http(max_http=max_http, secrets_map=secrets_map)
    reused_units = 0

    def save(raw: bytes) -> str:
        sha, _size, _hit = write_blob(blobs_dir, raw, secrets=secrets_map, scrub=True)
        return sha

    def unit(key, fn):
        nonlocal reused_units
        val, was_reused = journal.run(key, fn)
        if was_reused:
            reused_units += 1
        return val

    try:
        # 1. 日历与日线 bar_steps
        sse_dayk_url = 'https://yunhq.sse.com.cn:32042/v1/sh1/dayk/{}?select=date,open,high,low,close,volume,amount&begin=0&end=-1'
        sse_hdr = {'Referer': 'https://www.sse.com.cn/'}
        cal_step = unit('cal_sse_000001', lambda: _cal_producer(http, sse_dayk_url.format('000001'), sse_hdr, save))

        bar_steps = []

        def make_sse_bar_step(ticker, code):
            raw, cap, _ = http.get(sse_dayk_url.format(code), headers=sse_hdr)
            sha = save(raw)
            step = {'kind': 'sse_dayk', 'ticker': ticker, 'source_id': 'sse_official', 'agency': 'sse',
                    'blob_sha256': sha, 'captured_at': cap}
            return step, [sha]

        for ticker, code, _name, _k, _sid, _ag in ETF_INSTRUMENTS:
            bar_steps.append(unit(f'sse_dayk:{ticker}', lambda t=ticker, c=code: make_sse_bar_step(t, c)))

        bar_steps.append(unit('sse_dayk:sh000300', lambda: make_sse_bar_step('sh000300', '000300')))

        csi_info_blobs = {}
        csi_hdr = {'Referer': 'https://www.csindex.com.cn/'}

        def make_csi_info(t, code):
            raw_i, cap_i, _ = http.get(f'https://www.csindex.com.cn/csindex-home/indexInfo/index-basic-info/{code}',
                                       headers=csi_hdr, byte_cap=2_000_000)
            sha = save(raw_i)
            return {'ticker': t, 'sha': sha, 'captured_at': cap_i}, [sha]

        for t, code in [('sh000300', '000300'), ('sh000688', '000688'), ('sh000990', '000990')]:
            progress(f'[M2] 中证基本信息 {code} ...')
            rec = unit(f'csi_info:{t}', lambda t=t, c=code: make_csi_info(t, c))
            csi_info_blobs[rec['ticker']] = rec['sha']

        def make_csi_perf(t, code, sd):
            raw_p, cap_p, _ = http.get('https://www.csindex.com.cn/csindex-home/perf/index-perf',
                                       params={'indexCode': code, 'startDate': sd, 'endDate': '20261225'},
                                       headers=csi_hdr, byte_cap=12_000_000)
            sha = save(raw_p)
            step = {'kind': 'csi_index_perf', 'ticker': t, 'source_id': 'csindex_official', 'agency': 'csindex',
                    'blob_sha256': sha, 'captured_at': cap_p}
            return step, [sha]

        for t, code, sd in [('sh000688', '000688', '20191201'), ('sh000990', '000990', '20050101')]:
            progress(f'[M2] 中证 index-perf {t} ...')
            bar_steps.append(unit(f'csi_perf:{t}', lambda t=t, c=code, s=sd: make_csi_perf(t, c, s)))

        cal_obj = json.loads((blobs_dir / cal_step['blob_sha256']).read_bytes().decode('utf-8'))
        asof = max(norm_yyyymmdd(r[0]) for r in cal_obj['kline'])

        def bs_prod():
            progress('[M2] BaoStock 隔离小窗口查询 sh.510500 2015-04-10..04-16 ...')
            vendor = Path(baostock_vendor) if baostock_vendor else (ROOT_DIR / 'data' / 'source-probes' / '_vendor' / 'baostock')
            raw_bs, cap_bs = _run_baostock_small_window(vendor)
            sha = save(raw_bs)
            step = {'kind': 'baostock', 'ticker': 'sh510500', 'source_id': 'baostock', 'agency': 'baostock',
                    'blob_sha256': sha, 'captured_at': cap_bs, 'transport': 'baostock_tcp_subprocess'}
            return step, [sha]

        bar_steps.append(unit('baostock:sh510500:20150410', bs_prod))

        instruments = []
        for ticker, code, name, kind, sid, agency in ETF_INSTRUMENTS:
            instruments.append({'ticker': ticker, 'code': code, 'name': name, 'kind': kind, 'exchange': 'SSE',
                                'currency': 'CNY', 'listing_day': None, 'base_day': None, 'publish_day': None,
                                'classification_scheme': None, 'scheme_effective_day': None,
                                'price_source_id': sid, 'agency': agency, 'unit_scale_hint': 1.0})
        instruments.append({'ticker': 'sh000300', 'code': '000300', 'name': '沪深300', 'kind': 'index', 'exchange': 'SSE',
                            'currency': 'CNY', 'listing_day': None, 'base_day': None, 'publish_day': '2005-04-08',
                            'classification_scheme': 'CSI', 'scheme_effective_day': None,
                            'price_source_id': 'sse_official', 'agency': 'sse', 'unit_scale_hint': 1.0})
        for t, code, name in [('sh000688', '000688', '科创50'), ('sh000990', '000990', '全指消费')]:
            instruments.append({'ticker': t, 'code': code, 'name': name, 'kind': 'index', 'exchange': 'SSE',
                                'currency': 'CNY', 'listing_day': None, 'base_day': None, 'publish_day': '2000-01-01',
                                'classification_scheme': 'CSI', 'scheme_effective_day': None,
                                'price_source_id': 'csindex_official', 'agency': 'csindex', 'unit_scale_hint': 1.0})

        # 2. 上交所公告窗口（逐年全分页，单元内立即做 total/代码校验才写 journal）
        ann_windows = []
        all_candidate_urls: dict[str, dict] = {}
        ticker_code_map = {'sh510050': ('510050', 2005), 'sh510500': ('510500', 2013), 'sh518880': ('518880', 2013)}
        for ticker, (code, y0) in ticker_code_map.items():
            for year in range(y0, int(asof[:4]) + 1):
                sd = f'{year}-01-01'
                ed = asof if year == int(asof[:4]) else f'{year}-12-31'

                def ann_win_prod(code=code, sd=sd, ed=ed, ticker=ticker, year=year):
                    def _fetch_pg(pno):
                        raw_a, cap_a, _ = http.get('https://query.sse.com.cn/commonQuery.do',
                                                  params=_sse_ann_params(code, sd, ed, pno),
                                                  headers={'Referer': 'https://www.sse.com.cn/disclosure/fund/announcement/'},
                                                  byte_cap=8_000_000)
                        obj_a = json.loads(raw_a.decode('utf-8'))
                        ph = obj_a.get('pageHelp') or {}
                        if 'total' not in ph:
                            raise FetchError(f'公告响应缺 total: {code} {year}')
                        rows_a = ph.get('data') if ph.get('data') is not None else (ph.get('result') or [])
                        return {'page_no': pno, 'blob_sha256': save(raw_a), 'captured_at': cap_a}, int(ph['total']), rows_a

                    progress(f'[M2] 上交所公告 {code} {year} 第 1 页 ...')
                    pg1, tot, rows1 = _fetch_pg(1)
                    pages = [pg1]
                    shas = [pg1['blob_sha256']]
                    page_count = 1 if tot == 0 else max(1, math.ceil(tot / max(1, len(rows1))))
                    if page_count > 40:
                        raise FetchError(f'公告分页数异常超限: {code} {year} total={tot} page_count={page_count}')
                    for pno in range(2, page_count + 1):
                        progress(f'[M2] 上交所公告 {code} {year} 第 {pno}/{page_count} 页 ...')
                        pgn, _t2, _r2 = _fetch_pg(pno)
                        pages.append(pgn)
                        shas.append(pgn['blob_sha256'])
                    win = {'ticker': ticker, 'code': code, 'year': year, 'pages': pages}
                    # 在写 journal 前立即验证 total 与实收、代码过滤（不通过就不写 journal 且中止本次）
                    collect_announcement_pages([(p['blob_sha256'], (blobs_dir / p['blob_sha256']).read_bytes()) for p in pages],
                                               expected_code=code)
                    return win, shas

                win = unit(f'ann_win:{ticker}:{year}', ann_win_prod)
                ann_windows.append(win)
                pbs = [(p['blob_sha256'], (blobs_dir / p['blob_sha256']).read_bytes()) for p in sorted(win['pages'], key=lambda x: x['page_no'])]
                for a in collect_announcement_pages(pbs, expected_code=code):
                    if is_dividend_candidate_title(a['title']) or is_split_candidate_title(a['title']):
                        all_candidate_urls[a['url']] = a

        # 3. PDF 证据下载（失败项不记 journal，记录 warning，留给交叉核对门决定是否允许发布）
        pdf_ev = {}
        pdf_warnings = []
        urls_sorted = sorted(all_candidate_urls.items(), key=lambda kv: (kv[1]['sse_date'], kv[0]))
        progress(f'[M2] 候选分红/折算公告共 {len(urls_sorted)} 份，下载 PDF 并提取正文 ...')
        for idx, (url, a) in enumerate(urls_sorted, start=1):
            def pdf_prod(url=url):
                praw, pcap, _ = http.get(url, headers={'Referer': 'https://www.sse.com.cn/'},
                                         byte_cap=15_000_000, min_interval_s=1.1)
                if not praw.startswith(b'%PDF-'):
                    raise FetchError('下载内容不是 %PDF- 开头')
                psha = save(praw)
                reader = PdfReader(io.BytesIO(praw))
                text = '\n'.join((pg.extract_text() or '') for pg in reader.pages)
                tsha = save(text.encode('utf-8'))
                ev = {'pdf_blob_sha256': psha, 'text_sha256': tsha,
                      'text_extract_tool': f'pypdf=={pypdf.__version__}', 'captured_at': pcap,
                      'source_id': 'sse_official', 'agency': 'sse', 'pdf_size': len(praw)}
                return {'url': url, 'ev': ev}, [psha, tsha]

            key = f'pdf_ev:{url}'
            try:
                if key not in journal.map:
                    progress(f'[M2] PDF {idx}/{len(urls_sorted)} {a["sse_date"]} {a["title"][:36]}')
                rec = unit(key, pdf_prod)
            except Exception as e:
                pdf_warnings.append({'url': url, 'title': a['title'], 'error': redact_text(str(e), secrets_map)[:240]})
                progress(f'  [警告] PDF 处理失败已记录（不进入默认 PIT 证据链）: {redact_text(str(e), secrets_map)[:120]}')
                continue
            pdf_ev[url] = rec['ev']

        # 4. FRED / ALFRED：1 年粒度 output_type=3 切片（服务端生成快、避免大宽表超时）
        series_meta = []
        series_meta_blobs = {}
        macro_steps = []
        if fred_key and not skip_fred:
            fred_base = 'https://api.stlouisfed.org/fred'

            def fred_get(step_tag, extra, series_id, agency):
                params = {**extra, 'file_type': 'json', 'api_key': fred_key}
                raw_f, cap_f, url_r = http.get(f'{fred_base}/{step_tag}', params=params, byte_cap=60_000_000,
                                               min_interval_s=1.5, timeout=(5, 60))
                sha = save(raw_f)
                return {'sha': sha, 'captured_at': cap_f, 'url_redacted': url_r,
                        'series_id': series_id, 'agency': agency}, [sha]

            rec_vd = unit('fred_vintagedates:BAA10Y', lambda: fred_get('series/vintagedates', {'series_id': 'BAA10Y'}, 'BAA10Y', 'moodys'))
            series_meta_blobs['BAA10Y'] = {'vintagedates_blob_sha256': rec_vd['sha'], 'captured_at': rec_vd['captured_at']}

            # 1 年粒度 realtime 区间：完整覆盖 ALFRED BAA10Y 自 2014-01-27 以来的所有版本变更点（区间互不重叠）
            baa_windows = [('2014-01-27', '2014-12-31')]
            for yy in range(2015, int(asof[:4]) + 1):
                end_d = asof if yy == int(asof[:4]) else f'{yy}-12-31'
                baa_windows.append((f'{yy}-01-01', end_d))
            for rs, re_ in baa_windows:
                progress(f'[M2] FRED BAA10Y output_type=3 realtime {rs}..{re_} ...')
                rec_f = unit(f'fred_obs:BAA10Y:{rs}:{re_}',
                             lambda rs=rs, re_=re_: fred_get(
                                 'series/observations',
                                 {'series_id': 'BAA10Y', 'observation_start': '1986-01-01', 'observation_end': asof,
                                  'realtime_start': rs, 'realtime_end': re_, 'output_type': '3', 'units': 'lin'},
                                 'BAA10Y', 'moodys'))
                macro_steps.append({'series_id': 'BAA10Y', 'output_type': '3', 'source_id': 'fred_api',
                                    'agency': 'moodys', 'blob_sha256': rec_f['sha'], 'captured_at': rec_f['captured_at'],
                                    'url_redacted': rec_f['url_redacted']})

            other_series = [
                ('DGS10', '10-Year Treasury Constant Maturity Rate (DGS10)', 'board_gov_h15', 'daily',
                 {'observation_start': '2026-11-01', 'observation_end': asof, 'realtime_start': '2026-11-01', 'realtime_end': asof}),
                ('INDPRO', 'Industrial Production Index (INDPRO)', 'board_gov_g17', 'monthly',
                 {'observation_start': '2025-01-01', 'observation_end': '2025-06-01', 'realtime_start': '2025-03-01', 'realtime_end': '2025-12-01'}),
            ]
            for sid, name, ag, freq, extra in other_series:
                progress(f'[M2] FRED {sid} output_type=3 ...')
                rec_o = unit(f'fred_obs:{sid}:{extra["realtime_start"]}:{extra["realtime_end"]}',
                             lambda sid=sid, ag=ag, extra=extra: fred_get(
                                 'series/observations', {**extra, 'series_id': sid, 'output_type': '3', 'units': 'lin'}, sid, ag))
                macro_steps.append({'series_id': sid, 'output_type': '3', 'source_id': 'fred_api',
                                    'agency': ag, 'blob_sha256': rec_o['sha'], 'captured_at': rec_o['captured_at'],
                                    'url_redacted': rec_o['url_redacted']})
                series_meta.append({'series_id': sid, 'name': name, 'source_id': 'fred_api', 'agency': ag,
                                    'timezone': 'America/Chicago', 'frequency': freq,
                                    'units': 'lin', 'release_time_local': '23:59',
                                    'release_rule_note': 'conservative 取版本日美中时间 23:59 换算可用时刻（DGS10 为利率非信用利差；INDPRO 验证修订）',
                                    'vintage_coverage_start': None, 'value_kind': 'level',
                                    'default_availability_basis': 'conservative_rule',
                                    'copyright_holder': 'Board of Governors of the Federal Reserve System',
                                    'redistribution_allowed': 0})

            series_meta.insert(0, {
                'series_id': 'BAA10Y', 'name': "Moody's Baa Corporate Bond Yield Relative to 10-Year Treasury (BAA10Y, 单位:百分点)",
                'source_id': 'fred_api', 'agency': 'moodys', 'timezone': 'America/Chicago', 'frequency': 'daily',
                'units': 'lin', 'release_time_local': '16:03',
                'release_rule_note': "官方序列页注记更新时刻约 16:03 America/Chicago；取 vintage_day 16:03 经 zoneinfo 换算（D+1 更新，带 Moody's 版权不可公开再分发）",
                'vintage_coverage_start': None, 'value_kind': 'credit_spread_baa_vs_10y_treasury',
                'default_availability_basis': 'official_release', 'copyright_holder': "Moody's Corporation",
                'redistribution_allowed': 0,
            })
        else:
            progress('[M2] 按参数或缺少 FRED_API_KEY 跳过 FRED 采集')

        ref_actions, ref_prov = _read_quotes_reference()
        finished_at = datetime.now(BJ_TZ).isoformat(timespec='seconds')
        git_commit = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=str(ROOT_DIR)).decode().strip()

        manifest = {
            'manifest_version': 1, 'schema_version': 1, 'batch': batch, 'asof': asof,
            'started_at': started_now.isoformat(timespec='seconds'), 'finished_at': finished_at, 'git_commit': git_commit,
            'python_version': sys.version.split()[0],
            'sources': SOURCES, 'instruments': instruments,
            'calendar': cal_step,
            'csi_info_blobs': csi_info_blobs,
            'bar_steps': bar_steps,
            'announcement_windows': ann_windows,
            'pdf_evidence': pdf_ev,
            'series_meta': series_meta, 'series_meta_blobs': series_meta_blobs, 'macro_steps': macro_steps,
            'reference_actions': ref_actions, 'reference_actions_provenance': ref_prov,
            'expected_checks': {
                'require_cross_checked_tickers': ['sh510050', 'sh510500'],
                'star50_ticker': 'sh000688',
                'check_alfred_baa10y': bool(macro_steps and series_meta and not skip_fred and fred_key),
                'required_halt_days': {'sh510500': ['2015-04-13', '2015-04-14']},
                'required_quarantine': [
                    {'ticker': 'sh000990', 'day': '2005-01-01', 'category': 'non_trading_day'},
                    {'ticker': 'sh000688', 'day': '2019-12-31', 'category': 'incomplete_ohlc'},
                ],
                'required_action_values': [
                    {'ticker': 'sh510500', 'kind': 'split', 'ex_day': '2015-04-15', 'ratio': 0.28032483},
                    {'ticker': 'sh510500', 'kind': 'split', 'ex_day': '2022-08-29', 'ratio': 1.14539},
                    {'ticker': 'sh518880', 'kind': 'split', 'ratio': 0.37761358},
                ],
                'max_missing_source_days': {},
            },
            'http_request_count_new_in_this_process': http.made,
            'resumed_units_from_journal': reused_units,
            'http_log_new_in_this_process': http.http_log,
            'fetch_warnings': pdf_warnings,
        }

        (staging / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
        return publish_staging(staging, home=home, progress=progress)
    finally:
        try:
            lock_path.unlink()
        except FileNotFoundError:
            pass


def _cal_producer(http: _Http, url: str, headers: dict, save) -> tuple[dict, list[str]]:
    progress_msg = '[M2] 下载上交所日历基准 000001 日线 ...'
    print(progress_msg, flush=True)
    raw, cap, _ = http.get(url, headers=headers)
    sha = save(raw)
    step = {'market': 'CN', 'source_id': 'sse_official', 'blob_sha256': sha,
            'captured_at': cap, 'start_day': '1990-12-19', 'index_code': '000001'}
    return step, [sha]


def publish_staging(staging: Path | str, *, home: Path = DEFAULT_HOME, progress=print) -> dict:
    """离线对 staging 目录执行 build_from_manifest + verify_release，通过后原子发布为正式 release。

    可在微调了解析规则后反复离线重跑，不需要重新联网下载已保存的 blob。
    """
    staging = Path(staging).resolve()
    home = Path(home).resolve()
    manifest = json.loads((staging / 'manifest.json').read_text(encoding='utf-8'))
    batch = manifest['batch']
    rel_dir = (home / 'releases' / batch).resolve()
    if staging == rel_dir:
        raise ValueError('publish_staging 只接受 staging 目录，目标 release 已存在时不可覆盖发布')
    if rel_dir.exists():
        raise FileExistsError(f'目标 release 目录已存在（不可变原则，拒绝覆盖）: {rel_dir}')

    progress('[M2] 离线从 manifest+blobs 构建 SQLite ...')
    from .builder import build_from_manifest
    quality = build_from_manifest(manifest, staging / 'blobs', staging / 'pit.sqlite')
    (staging / 'quality.json').write_text(json.dumps(quality, ensure_ascii=False, indent=2, sort_keys=True), encoding='utf-8')

    from .audit import verify_release
    progress('[M2] 执行独立 verify（完整性/触发器/密钥/十组验收/离线临时目录 rebuild 逐行比对）...')
    vres = verify_release(staging, rebuild=True)
    progress(f'[M2] 离线验证全部通过（验收项 {vres["acceptance_checks_passed"]} 项）')

    rel_dir.parent.mkdir(parents=True, exist_ok=True)
    os.rename(staging, rel_dir)
    cur_payload = {'batch': batch, 'asof': manifest['asof'], 'published_at': manifest['finished_at'],
                   'schema_version': 1, 'verify': 'passed'}
    tmp_cur = home / f'current.{batch}.tmp'
    tmp_cur.write_text(json.dumps(cur_payload, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(tmp_cur, home / 'current.json')
    try:
        staging.parent.rmdir()
    except OSError:
        pass
    return {'batch': batch, 'asof': manifest['asof'],
            'http_requests_new_in_last_run': manifest.get('http_request_count_new_in_this_process', 0),
            'resumed_units_from_journal': manifest.get('resumed_units_from_journal', 0),
            'quality_summary': quality['db_quality']['per_instrument'],
            'action_summary': quality['db_quality']['corporate_action_summary'],
            'quarantine': quality['db_quality']['quarantine_by_category'],
            'derivation': quality['derivation'],
            'release_dir': str(rel_dir)}


def current_release_dir(home: Path = DEFAULT_HOME, batch: str | None = None) -> Path:
    home = Path(home)
    if batch:
        b = batch
    else:
        cur_p = home / 'current.json'
        if not cur_p.exists():
            raise FileNotFoundError(f'尚无已发布 M2 数据库（缺少 {cur_p}）')
        b = json.loads(cur_p.read_text(encoding='utf-8'))['batch']
    rel = home / 'releases' / b
    if not rel.is_dir():
        raise FileNotFoundError(f'找不到 M2 release 目录: {rel}')
    return rel
