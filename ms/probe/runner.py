"""探测批次调度、预算/限速/熔断、交叉核对、汇总构建与离线校验。

所有函数只写指定 root/data/source-probes/<batch>/，绝不触碰正式库与 runs。
fetch_fn / worker_fn / sleep_fn / clock_fn 可注入以便零网络测试。
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import time
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import urlparse

from .parsers import ParseFail, apply_expect_flags, base_result, parse_bytes
from .redact import collect_probe_secrets, redact_text, redact_url, resolve_secrets, sanitize_public_params, scrub_bytes, write_json_atomic
from .registry import load_registry, validate_registry
from .report import apply_markers

BJ_TZ = timezone(timedelta(hours=8))
BATCH_RE = re.compile(r'^[0-9]{8}-[0-9]{6}-[a-f0-9]{8}$')
ROOT_DIR = Path(__file__).resolve().parents[2]
HOME = ROOT_DIR / 'data' / 'source-probes'
DEFAULT_REG = ROOT_DIR / 'configs' / 'data-sources.json'
NON_OUTAGE_STATUSES = {'ok', 'expected_rejection', 'permission_denied_by_tier'}
TRANSIENT_STATUS = {502, 503, 504}
ANTI_BOT_BYTE_MARKERS = [
    b'__verify', b'verify your browser', b'captcha', b'access denied',
    '滑块验证'.encode('utf-8'), '安全验证'.encode('utf-8'), '人机验证'.encode('utf-8'),
]
STATUS_ORDER = ['ok', 'expected_rejection', 'permission_denied_by_tier', 'pending_key', 'rate_limited',
                'auth_or_forbidden', 'anti_bot_blocked', 'soft_block', 'envelope_error', 'http_error',
                'network_error', 'timeout', 'ssl_error', 'byte_cap_exceeded', 'no_data', 'worker_failed',
                'failed_vendor_install', 'circuit_open_skipped', 'budget_cap_reached']


class BudgetExceeded(Exception):
    pass


class _CallFailed(Exception):
    def __init__(self, kind: str, message: str, http_status=None):
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.http_status = http_status


def digest_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def valid_batch(name: str) -> str:
    if not isinstance(name, str) or not BATCH_RE.match(name):
        raise ValueError(f'非法批次号: {name}')
    return name


def _new_batch_id() -> str:
    return datetime.now(BJ_TZ).strftime('%Y%m%d-%H%M%S-') + digest_bytes(os.urandom(16))[:8]


@contextmanager
def writer_lock(home: Path):
    home.mkdir(parents=True, exist_ok=True)
    with (home / 'writer.lock').open('a+b') as f:
        if f.tell() == 0:
            f.write(b'0')
            f.flush()
        f.seek(0)
        if os.name == 'nt':
            import msvcrt
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise RuntimeError('已有数据源探测在运行') from exc
        else:
            import fcntl
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise RuntimeError('已有数据源探测在运行') from exc
        try:
            yield
        finally:
            f.seek(0)
            if os.name == 'nt':
                import msvcrt
                try:
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            else:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_UN)


def spec_fingerprint(p: dict) -> str:
    keys = ('id', 'transport', 'url', 'params', 'body', 'data', 'extractor', 'extractor_args', 'expect',
            'worker_kind', 'worker_queries', 'worker_payload', 'prefetch', 'key_env', 'auth_header', 'key_in_body', 'key_in_query')
    sub = {k: p[k] for k in keys if k in p}
    if 'body' in sub:
        sub['body'] = sanitize_public_params(sub['body'])
    if 'data' in sub:
        sub['data'] = sanitize_public_params(sub['data'])
    return digest_bytes(json.dumps(sub, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8'))


def probe_note_for_pending(p: dict) -> str:
    k = p.get('key_env')
    return f'未联网（pending_key）：需在 .env 配置 {k} 后加 --with-keys --sources <source_id> --reuse-from <主批次> 合并运行'


def _env_names_for(registry) -> list[str]:
    names = set()
    for s in registry['sources']:
        if (s.get('auth') or {}).get('env'):
            names.add(s['auth']['env'])
        for p in s.get('probes', []):
            if p.get('key_env'):
                names.add(p['key_env'])
    return sorted(names)


def load_secrets(registry, dotenv_path: Path) -> dict[str, str]:
    return collect_probe_secrets(registry, dotenv_path=dotenv_path)


def default_fetch(*args, **kwargs):
    from .http_client import request_once
    return request_once(*args, **kwargs)


def _status_from_http(http_status: int, body: bytes, content_type: str, extractor: str | None) -> str | None:
    if http_status == 429:
        return 'rate_limited'
    if http_status in (401, 403):
        return 'auth_or_forbidden'
    if http_status >= 400:
        return 'http_error'
    head = body[:1000].lower()
    is_html = b'<html' in head or b'<!doctype' in head or b'<script' in head[:200]
    if is_html:
        low = body[:20000].lower()
        if any(m in low for m in ANTI_BOT_BYTE_MARKERS):
            return 'anti_bot_blocked'
        if extractor not in ('html_tables', 'text_notes'):
            return 'soft_block'
    return None


def _status_from_exception_kind(kind: str) -> str:
    return {
        'timeout': 'timeout', 'ssl_error': 'ssl_error', 'byte_cap_exceeded': 'byte_cap_exceeded',
        'network_error': 'network_error', 'redirect_external': 'redirect_external',
        'redirect_exceeded': 'http_error',
    }.get(kind, 'network_error')


def _clean_public_extra(extra: dict) -> dict:
    return {k: v for k, v in (extra or {}).items() if not str(k).startswith('_')}


def _clean_result(res: dict) -> dict:
    r = {k: v for k, v in res.items() if not k.startswith('_')}
    r['extra'] = _clean_public_extra(r.get('extra'))
    return r


def _base_res_meta(p: dict) -> dict:
    return {
        'probe_id': p['id'], 'label': p.get('label', p['id']), 'category': p.get('category'),
        'transport': p['transport'], 'status': 'ok', 'state': 'fresh',
        'captured_at': None, 'http_status': None, 'elapsed_ms': 0, 'bytes': 0,
        'blob_sha256': None, 'spec_sha256': spec_fingerprint(p), 'message': '', 'note': '',
        'extra': {},
    }


class _Engine:
    def __init__(self, root_home: Path, registry: dict, batch_dir: Path, manifest: dict,
                 secrets: dict[str, str], with_keys: bool, max_requests: int,
                 fetch_fn=None, worker_fn=None, sleep_fn=None, clock_fn=None,
                 dotenv_path: Path | None = None, baostock_vendor: Path | None = None):
        self.home = root_home
        self.reg = registry
        self.dir = batch_dir
        self.manifest = manifest
        self.secrets = secrets
        self.with_keys = with_keys
        self.max_requests = max_requests
        self.fetch_fn = fetch_fn if fetch_fn is not None else default_fetch
        self.worker_fn = worker_fn if worker_fn is not None else self._subprocess_worker
        self.sleep_fn = sleep_fn if sleep_fn is not None else time.sleep
        self.clock_fn = clock_fn if clock_fn is not None else time.monotonic
        self.dotenv_path = dotenv_path
        self.baostock_vendor = baostock_vendor or (self.home / '_vendor' / 'baostock')
        self.requests_made = 0
        self.blobs = set()
        self.last_any = None
        self.last_host = {}
        self.failures = {}
        self.group_limit = {}
        for s in registry['sources']:
            for p in s.get('probes', []):
                if p.get('breaker_group'):
                    g = p['breaker_group']
                    lim = 1 if p.get('strict_breaker') else 2
                    self.group_limit[g] = min(self.group_limit.get(g, 2), lim)
        for sub in ('blobs', 'results', 'specs', 'sandbox'):
            (self.dir / sub).mkdir(parents=True, exist_ok=True)
        self.pacing = self.reg.get('probe_defaults', {})

    def _group_of(self, p: dict, url: str) -> str:
        return p.get('breaker_group') or (urlparse(url).hostname or '')

    def _limit_of(self, g: str) -> int:
        return self.group_limit.get(g, 2)

    def _host_min_interval(self, host: str, p: dict) -> float:
        per_host = self.pacing.get('per_host_interval_s', {})
        base = float(per_host.get(host, self.pacing.get('per_host_min_interval_s', 2.0)))
        if p.get('min_host_interval_s') is not None:
            base = max(base, float(p['min_host_interval_s']))
        return base

    def _wait(self, host: str, p: dict) -> None:
        now = self.clock_fn()
        w_any = max(0.0, 1.0 - (now - self.last_any)) if self.last_any is not None else 0.0
        last_h = self.last_host.get(host)
        w_host = max(0.0, self._host_min_interval(host, p) - (now - last_h)) if last_h is not None else 0.0
        w = max(w_any, w_host)
        if w > 0:
            self.sleep_fn(w)
        t2 = self.clock_fn()
        self.last_any = t2
        self.last_host[host] = t2

    def _save_blob(self, clean_bytes: bytes) -> str:
        sha = digest_bytes(clean_bytes)
        p = self.dir / 'blobs' / sha
        if not p.exists():
            tmp = self.dir / 'blobs' / ('.' + sha + '.tmp')
            tmp.write_bytes(clean_bytes)
            os.replace(tmp, p)
        self.blobs.add(sha)
        return sha

    def _http_call(self, method: str, url: str, p: dict, params=None, json_body=None, form_data=None, headers=None, byte_cap=None):
        host = urlparse(url).hostname or ''
        g = self._group_of(p, url)
        if self.failures.get(g, 0) >= self._limit_of(g):
            raise RuntimeError('CIRCUIT_OPEN:' + g)
        if self.requests_made >= self.max_requests:
            raise BudgetExceeded()
        self._wait(host, p)
        bc = byte_cap or p.get('byte_cap') or self.pacing.get('byte_cap', 2_000_000)
        self.requests_made += 1
        try:
            resp = self.fetch_fn(method, url, params=params, json_body=json_body, form_data=form_data,
                                 headers=headers, byte_cap=bc)
        except Exception as e:
            kind = getattr(e, 'kind', 'exception')
            msg = redact_text(str(e), self.secrets)
            hs = getattr(e, 'http_status', None)
            self.manifest['http_log'].append({
                'method': method, 'url': redact_url(url), 'host': host, 'http_status': hs,
                'sha256': None, 'size': int(getattr(e, 'partial_bytes', 0) or 0),
                'captured_at': datetime.now(BJ_TZ).isoformat(timespec='seconds'),
                'state': 'error', 'error_kind': kind, 'error_message': msg[:240],
            })
            raise _CallFailed(kind, msg, hs)
        clean, sn, sb = scrub_bytes(resp['body'], self.secrets)
        sha = self._save_blob(clean)
        self.manifest['http_log'].append({
            'method': method, 'url': redact_url(resp.get('url') or url), 'host': host,
            'http_status': resp['status_code'], 'sha256': sha, 'size': len(clean),
            'captured_at': resp.get('captured_at') or datetime.now(BJ_TZ).isoformat(timespec='seconds'),
            'state': 'fresh', 'secret_scrubbed': bool(sb),
        })
        return resp['status_code'], clean, sha, resp.get('content_type', ''), resp.get('elapsed_ms', 0), resp.get('captured_at')

    def _subprocess_worker(self, payload: dict, sandbox_dir: Path, timeout_s: int) -> tuple[int, bytes, str]:
        clean_env = {k: v for k, v in os.environ.items()
                     if not (k.endswith('_KEY') or k.endswith('_TOKEN'))}
        clean_env['PYTHONPATH'] = str(ROOT_DIR)
        try:
            proc = subprocess.run([sys.executable, '-X', 'utf8', '-m', 'ms.probe.worker'],
                                  input=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=str(sandbox_dir),
                                  timeout=timeout_s, env=clean_env)
            return proc.returncode, proc.stdout, proc.stderr.decode('utf-8', errors='replace')
        except subprocess.TimeoutExpired:
            return -1, b'', f'子进程超时（>{timeout_s}s）'


def _run_http_probe(engine: _Engine, p: dict) -> dict:
    expect = p.get('expect') or {}
    res = _base_res_meta(p)
    token = None
    if p.get('key_env'):
        k = p['key_env']
        token = engine.secrets.get(k) or (resolve_secrets([k], dotenv_path=engine.dotenv_path).get(k) if engine.dotenv_path else None)
        if not engine.with_keys or not token:
            r = base_result('pending_key', probe_note_for_pending(p))
            r['note'] = probe_note_for_pending(p)
            return _merge_public(res, r)

    headers = dict(p.get('headers') or {})
    if token and (p.get('auth_header') or ('bearer' if not p.get('key_in_body') else None)) == 'bearer':
        headers['Authorization'] = 'Bearer ' + token
    body = copy.deepcopy(p.get('body')) if p.get('body') is not None else None
    data = copy.deepcopy(p.get('data')) if p.get('data') is not None else None
    if token and p.get('key_in_body'):
        target = data if p['transport'] == 'http_post_form' else body
        if target is None:
            if p['transport'] == 'http_post_form':
                data = {}
            else:
                body = {}
            target = data if p['transport'] == 'http_post_form' else body
        target[p['key_in_body']] = token

    query_params = copy.deepcopy(p.get('params')) if p.get('params') is not None else None
    if token and p.get('key_in_query'):
        query_params = dict(query_params or {})
        query_params[p['key_in_query']] = token

    method = {'http_get': 'GET', 'http_post_json': 'POST', 'http_post_form': 'POST'}[p['transport']]
    strict = bool(p.get('strict_breaker')) or engine._limit_of(engine._group_of(p, p['url'])) == 1
    max_attempts = 1 if strict or method != 'GET' else int(p.get('max_attempts', 2))
    url = p['url']
    extractor = p.get('extractor')
    g = engine._group_of(p, url)

    for attempt in range(max_attempts):
        try:
            hs, raw, sha, ct, elapsed, cap_at = engine._http_call(
                method, url, p, params=query_params, json_body=body, form_data=data,
                headers=headers, byte_cap=p.get('byte_cap'))
        except BudgetExceeded:
            r = base_result('budget_cap_reached', '达到全局请求预算上限，未发出该请求')
            return _merge_public(res, r)
        except RuntimeError as e:
            if str(e).startswith('CIRCUIT_OPEN:'):
                return _merge_public(res, base_result('circuit_open_skipped', '同源熔断已触发，未发出请求'))
            raise
        except _CallFailed as cf:
            engine.failures[g] = engine.failures.get(g, 0) + 1
            if attempt + 1 < max_attempts and (cf.kind == 'timeout' or cf.http_status in TRANSIENT_STATUS) and engine.requests_made < engine.max_requests:
                engine.sleep_fn(10.0)
                continue
            r = base_result(_status_from_exception_kind(cf.kind), cf.message)
            r['http_status'] = cf.http_status
            return _merge_public(res, r)

        res['http_status'] = hs
        res['blob_sha256'] = sha
        res['bytes'] = len(raw)
        res['elapsed_ms'] = elapsed
        res['captured_at'] = cap_at
        env_status = _status_from_http(hs, raw, ct, extractor)
        if env_status is not None:
            if env_status not in NON_OUTAGE_STATUSES:
                engine.failures[g] = engine.failures.get(g, 0) + 1
            snippet = redact_text(raw[:220].decode('utf-8', errors='replace'), engine.secrets) if (hs >= 400 or env_status == 'rate_limited') else ''
            r = base_result(env_status, (f'HTTP {hs} ' + snippet).strip())
            if snippet:
                r['extra']['body_preview'] = snippet
            return _merge_public(res, r)

        try:
            parsed = parse_bytes(extractor, raw, p.get('extractor_args') or {}, expect)
        except Exception as e:
            engine.failures[g] = engine.failures.get(g, 0) + 1
            r = base_result('envelope_error', f'{type(e).__name__}: {redact_text(str(e), engine.secrets)[:180]}')
            return _merge_public(res, r)

        st = parsed.get('status', 'ok')
        if st in ('envelope_error', 'no_data') and expect.get('expect_envelope_error'):
            st = 'expected_rejection'
            parsed['status'] = st
            parsed['message'] = '按预期检出并拦截的格式陷阱响应（原状态 envelope/no_data）'
        if st in NON_OUTAGE_STATUSES:
            engine.failures[g] = 0
        elif st not in ('no_data', 'pending_key'):
            engine.failures[g] = engine.failures.get(g, 0) + 1
        series = parsed.pop('_series', None)
        msg = redact_text(parsed.pop('message', ''), engine.secrets)
        merged = _merge_public(res, parsed)
        merged['message'] = msg
        if series is not None:
            merged['_series_mem'] = series
        return merged
    return _merge_public(res, base_result('network_error', '未知重试退出'))


def _merge_public(res: dict, r: dict) -> dict:
    out = dict(res)
    out.update(r)
    return out


def _run_worker_probe(engine: _Engine, p: dict) -> dict:
    expect = p.get('expect') or {}
    kind = p['worker_kind']
    res = _base_res_meta(p)
    res['captured_at'] = datetime.now(BJ_TZ).isoformat(timespec='seconds')
    try:
        payload = dict(p.get('worker_payload') or {})
        payload['kind'] = kind
        if p.get('prefetch'):
            pf = p['prefetch']
            hs, raw, sha, ct, elapsed, cap_at = engine._http_call('GET', pf['url'], p, params=pf.get('params'),
                                                                  headers=pf.get('headers'), byte_cap=pf.get('byte_cap'))
            res['prefetch_sha256'] = sha
            res['http_status'] = hs
            res['captured_at'] = cap_at
            if hs != 200:
                return _merge_public(res, base_result(_status_from_http(hs, raw, ct, None) or 'http_error', f'预取响应 HTTP {hs}'))
            payload['file_path'] = str((engine.dir / 'blobs' / sha).resolve())
        if kind == 'baostock':
            vendor = engine.baostock_vendor
            if not (vendor / 'baostock').exists():
                return _merge_public(res, base_result('failed_vendor_install', f'隔离目录未发现 baostock 包: {vendor}'))
            payload['vendor'] = str(vendor.resolve())
            payload['queries'] = p['worker_queries']
        timeout_s = int(p.get('worker_timeout_s', 120 if kind == 'baostock' else 60))
        t0 = engine.clock_fn()
        rc, out_bytes, err_text = engine.worker_fn(payload, engine.dir / 'sandbox', timeout_s)
        res['elapsed_ms'] = int((engine.clock_fn() - t0) * 1000)
        clean, sn, sb = scrub_bytes(out_bytes, engine.secrets)
        sha = engine._save_blob(clean)
        res['blob_sha256'] = sha
        res['bytes'] = len(clean)
        if not clean.strip():
            return _merge_public(res, base_result('worker_failed', f'worker 退出码 {rc}: {redact_text(err_text, engine.secrets)[:200]}'))
        w = json.loads(clean.decode('utf-8'))

        if kind == 'baostock':
            qs = w.get('queries') or []
            summaries = [{k: v for k, v in q.items() if k != 'series'} for q in qs]
            idx = int((p.get('extractor_args') or {}).get('primary_query', 0))
            if not qs or idx >= len(qs):
                return _merge_public(res, base_result('worker_failed', 'worker 未返回查询结果'))
            q0 = qs[idx]
            r = base_result('ok' if (q0.get('ok') and w.get('ok')) else 'worker_failed', str(q0.get('error_msg') or w.get('login_error_msg') or '')[:200])
            r['row_count'] = q0.get('row_count', 0)
            r['min_day'], r['max_day'] = q0.get('min_day'), q0.get('max_day')
            r['zero_volume_rows'] = q0.get('zero_volume_rows', 0)
            r['missing_values'] = q0.get('missing_close', 0)
            r['series_sha256'] = q0.get('series_sha256')
            r['extra'] = {
                'queries': summaries, 'login_error_code': w.get('login_error_code'), 'login_elapsed_ms': w.get('login_elapsed_ms'),
                'socket_timeout_s': w.get('socket_timeout_s'), 'baostock_version': w.get('baostock_version'),
                'tradestatus_counts': q0.get('tradestatus_counts'), 'all_strings': q0.get('all_strings'),
            }
            r['samples'] = (q0.get('sample_first2') or []) + (q0.get('sample_last2') or [])
            apply_expect_flags(r, expect)
            merged = _merge_public(res, r)
            merged['extra'].update(_clean_public_extra(r['extra']))
            merged['_series_mem'] = [(x[0], x[1], x[2]) for x in (q0.get('series') or [])]
            return merged

        if kind == 'sina_klc':
            r = base_result('ok' if w.get('ok') else 'worker_failed', str(w.get('error_msg', '')))
            r['row_count'] = w.get('row_count', 0)
            r['min_day'], r['max_day'] = w.get('min_day'), w.get('max_day')
            r['series_sha256'] = w.get('series_sha256')
            r['samples'] = (w.get('sample_first2') or []) + (w.get('sample_last2') or [])
            apply_expect_flags(r, expect)
            merged = _merge_public(res, r)
            merged['extra'].update(_clean_public_extra(r['extra']))
            merged['_series_mem'] = w.get('series') or []
            return merged

        r = base_result('ok' if w.get('ok') else 'worker_failed', str(w.get('error_msg') or '')[:250])
        r['row_count'] = int(w.get('row_count') if 'row_count' in w else len(w.get('signatures') or {}))
        r['min_day'], r['max_day'] = w.get('min_day'), w.get('max_day')
        r['extra']['worker_report'] = {k: v for k, v in w.items() if k != 'series'}
        return _merge_public(res, r)
    except BudgetExceeded:
        return _merge_public(res, base_result('budget_cap_reached', '达到全局请求预算上限，未发出请求'))
    except RuntimeError as e:
        if str(e).startswith('CIRCUIT_OPEN:'):
            return _merge_public(res, base_result('circuit_open_skipped', '同源熔断已触发，未发出请求'))
        raise
    except Exception as e:
        return _merge_public(res, base_result('worker_failed', f'{type(e).__name__}: {redact_text(str(e), engine.secrets)}'))


def _series_map(series):
    m = {}
    for row in series or []:
        d = row[0]
        if d and row[1] is not None:
            m[d] = (float(row[1]), float(row[2]) if len(row) > 2 and row[2] is not None else None)
    return m


def run_post_checks(mem_results: dict[str, dict], reg: dict) -> None:
    index = {}
    for sid, bundle in mem_results.items():
        for r in bundle['probes']:
            if '_series_mem' in r:
                index[(sid, r['probe_id'])] = _series_map(r['_series_mem'])

    for s in reg['sources']:
        sid = s['id']
        if sid not in mem_results:
            continue
        by_pid = {r['probe_id']: r for r in mem_results[sid]['probes']}
        for p in s.get('probes', []):
            r = by_pid.get(p['id'])
            if r is None:
                continue
            ex = p.get('expect') or {}
            notes = []

            def ref_map(spec):
                return index.get((spec['source_id'], spec['probe_id']), {})

            if ex.get('compare_volume_with'):
                ref = ref_map(ex['compare_volume_with'])
                cur = _series_map(r.get('_series_mem'))
                ratios = [ref[d][1] / cur[d][1] for d in ref if d in cur and cur[d][1] and ref[d][1]]
                if ratios:
                    med = statistics.median(ratios)
                    near1 = sum(1 for x in ratios if 0.99 <= x <= 1.01) / len(ratios)
                    near100 = sum(1 for x in ratios if 99.0 <= x <= 101.0) / len(ratios)
                    hint = 1 if near1 > 0.9 else (100 if near100 > 0.9 else None)
                    r['extra']['volume_unit_check'] = {
                        'overlap_days': len(ratios), 'median_ref_over_this': round(med, 6),
                        'near_1_frac': round(near1, 4), 'near_100_frac': round(near100, 4), 'unit_scale_hint': hint,
                    }
                    notes.append(f"成交量单位核对：重叠 {len(ratios)} 天，参考/本源中位比 {med:.4f}，scale_hint={hint}")
            if ex.get('compare_adjustment_with'):
                ref = ref_map(ex['compare_adjustment_with'])
                cur = _series_map(r.get('_series_mem'))
                common = sorted(set(ref) & set(cur))
                diff = [d for d in common if abs(ref[d][0] - cur[d][0]) > 0.005]
                if common:
                    info = {'common_days': len(common), 'close_diff_days': len(diff),
                            'close_diff_frac': round(len(diff) / len(common), 4),
                            'first_common_day': common[0], 'first_ref_close': ref[common[0]][0], 'first_this_close': cur[common[0]][0]}
                    r['extra']['adjustment_check'] = info
                    notes.append(f"复权对比：{len(diff)}/{len(common)} 天收盘价不同（首日 参考 {ref[common[0]][0]} vs 本序列 {cur[common[0]][0]}）")
            if ex.get('compare_value_with'):
                ref = ref_map(ex['compare_value_with'])
                cur = _series_map(r.get('_series_mem'))
                common = sorted(set(ref) & set(cur))
                if common:
                    diffs = [abs(ref[d][0] - cur[d][0]) for d in common]
                    exact = sum(1 for x in diffs if x < 1e-6) / len(diffs)
                    r['extra']['value_cross_check'] = {'overlap_days': len(common), 'exact_match_frac': round(exact, 4),
                                                      'max_abs_diff': round(max(diffs), 6)}
                    notes.append(f"数值交叉核对：{len(common)} 个共同日完全一致比例 {exact:.1%}，最大差 {max(diffs):.4g}")
            if ex.get('compare_premium_with'):
                ref = ref_map(ex['compare_premium_with'])
                cur = _series_map(r.get('_series_mem'))
                common = sorted(set(ref) & set(cur))
                tail = common[-20:]
                prems = [ref[d][0] / cur[d][0] - 1 for d in tail if cur[d][0]]
                if prems:
                    r['extra']['premium_20_common_days'] = {
                        'n': len(prems), 'min': round(min(prems), 4),
                        'median': round(statistics.median(prems), 4), 'max': round(max(prems), 4),
                    }
                    notes.append(f"场内价/净值近20共同日溢折率 min/中位/max = {min(prems):.2%}/{statistics.median(prems):.2%}/{max(prems):.2%}")
            if notes:
                r['note'] = (r.get('note') + '；' if r.get('note') else '') + '；'.join(notes)


def build_summary(registry: dict, manifest: dict, results_by_source: dict) -> dict:
    by_source = {}
    flat = []
    total_counts = {}
    for s in registry['sources']:
        sid = s['id']
        bundle = results_by_source.get(sid, {'probes': []})
        ordered_pids = [p['id'] for p in s.get('probes', [])]
        probes = sorted(bundle['probes'], key=lambda r: ordered_pids.index(r['probe_id']) if r['probe_id'] in ordered_pids else 999)
        sc = {}
        for r in probes:
            sc[r['status']] = sc.get(r['status'], 0) + 1
            total_counts[r['status']] = total_counts.get(r['status'], 0) + 1
        oks = [r for r in probes if r['status'] == 'ok']
        days_min = [r['min_day'] for r in oks if r.get('min_day')]
        days_max = [r['max_day'] for r in oks if r.get('max_day')]
        if probes:
            parts = [f'{k} {sc[k]}' for k in STATUS_ORDER if k in sc] + [f'{k} {sc[k]}' for k in sorted(sc) if k not in STATUS_ORDER]
            text = f"{len(probes)} 项：" + '，'.join(parts)
        else:
            text = '文档调研（未在线探测）'
        by_source[sid] = {
            'status_counts': sc, 'status_counts_text': text,
            'min_day': min(days_min) if days_min else None, 'max_day': max(days_max) if days_max else None,
            'total_probes': len(probes),
        }
        for r in probes:
            metrics = {k: r.get(k) for k in ('row_count', 'min_day', 'max_day', 'missing_values', 'total_reported',
                                            'page_size_reported', 'zero_volume_rows', 'pre_publish_rows',
                                            'possible_truncation', 'history_depth_verified', 'series_sha256', 'message')}
            ex = r.get('extra') or {}
            metrics['distinct_dates_count'] = ex.get('distinct_dates_count')
            metrics['report_period_end'] = ex.get('report_period_end')
            metrics['headers'] = ex.get('headers')
            flat.append({
                'source_id': sid, 'probe_id': r['probe_id'], 'status': r['status'], 'state': r.get('state', 'fresh'),
                'http_status': r.get('http_status'), 'blob_sha256': r.get('blob_sha256'),
                'captured_at': r.get('captured_at'), 'note': r.get('note', ''), 'metrics': metrics,
            })
    return {
        'schema_version': 1,
        'batch': manifest['batch'],
        'generated_at': manifest['finished_at'],
        'registry_sha256': manifest['registry_sha256'],
        'requests_made': manifest['requests_made'],
        'max_requests': manifest['max_requests'],
        'selected_sources': manifest['selected_sources'],
        'status_counts': {k: total_counts[k] for k in sorted(total_counts)},
        'probes_flat': flat,
        'by_source': by_source,
    }


def _git_commit() -> str:
    try:
        out = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=str(ROOT_DIR), stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, timeout=10)
        if out.returncode == 0:
            return out.stdout.decode('ascii').strip()
    except Exception:
        pass
    return 'unknown'


def run_batch(registry_path: Path | str = DEFAULT_REG, root_home: Path = HOME,
              max_requests: int | None = None, with_keys: bool = False, sources: str | list | None = None,
              reuse_from: str | None = None, baostock_vendor: Path | None = None,
              fetch_fn=None, worker_fn=None, sleep_fn=None, clock_fn=None, lock: bool = True,
              dotenv_path: Path | None = None) -> dict:
    registry_path = Path(registry_path)
    registry = load_registry(registry_path)
    validate_registry(registry, registry_path.read_text(encoding='utf-8'))
    if reuse_from:
        valid_batch(reuse_from)
    max_req = int(max_requests or registry.get('probe_defaults', {}).get('default_global_max_requests', 150))
    hard_cap = int(registry.get('probe_defaults', {}).get('hard_global_max_requests', 220))
    if max_req < 1 or max_req > hard_cap:
        raise ValueError(f'max_requests 必须在 1..{hard_cap} 之间')

    all_ids = [s['id'] for s in registry['sources']]
    if sources:
        sel = [x.strip() for x in (sources.split(',') if isinstance(sources, str) else sources) if x.strip()]
        unknown = set(sel) - set(all_ids)
        if unknown:
            raise ValueError(f'未知 source id: {sorted(unknown)}')
        selected_ids = [i for i in all_ids if i in set(sel)]
    else:
        selected_ids = all_ids

    batch_id = _new_batch_id()
    batch_dir = root_home / batch_id
    batch_dir.mkdir(parents=True, exist_ok=False)

    old_results = {}
    if reuse_from:
        for rp in (root_home / reuse_from / 'results').glob('*.json'):
            data = json.loads(rp.read_text(encoding='utf-8'))
            old_results[rp.stem] = {r['probe_id']: r for r in data['probes']}

    manifest = {
        'batch': batch_id, 'started': datetime.now(BJ_TZ).isoformat(timespec='seconds'), 'finished_at': None,
        'finished': False, 'registry_sha256': digest_bytes(registry_path.read_bytes()),
        'git_commit': _git_commit(), 'python_version': sys.version.split()[0],
        'max_requests': max_req, 'requests_made': 0, 'with_keys': bool(with_keys),
        'selected_sources': selected_ids, 'reused_from': reuse_from, 'http_log': [], 'blobs': [],
    }
    dotenv = Path(dotenv_path) if dotenv_path is not None else (ROOT_DIR / '.env')
    secrets = load_secrets(registry, dotenv)

    ctx_cm = writer_lock(root_home) if lock else nullcontext()
    with ctx_cm:
        engine = _Engine(root_home, registry, batch_dir, manifest, secrets, with_keys, max_req,
                         fetch_fn=fetch_fn, worker_fn=worker_fn, sleep_fn=sleep_fn, clock_fn=clock_fn,
                         dotenv_path=dotenv, baostock_vendor=baostock_vendor)
        mem_results = {}
        for s in registry['sources']:
            sid = s['id']
            if sid not in selected_ids:
                continue
            plist = []
            for p in s.get('probes', []):
                csha = spec_fingerprint(p)
                reused = None
                old_r = (old_results.get(sid) or {}).get(p['id']) if reuse_from else None
                now_will_run_with_key = bool(p.get('key_env') and with_keys and (secrets.get(p['key_env']) or resolve_secrets([p['key_env']], dotenv_path=dotenv).get(p['key_env'])))
                transient_retryable = ('pending_key', 'budget_cap_reached', 'circuit_open_skipped', 'network_error', 'ssl_error',
                                       'worker_failed', 'timeout', 'failed_vendor_install')
                force_expect_check = bool((p.get('expect') or {}).get('expect_envelope_error'))
                if old_r and not force_expect_check and old_r.get('spec_sha256') == csha and old_r.get('status') not in transient_retryable and not now_will_run_with_key:
                    shas = [x for x in (old_r.get('blob_sha256'), old_r.get('prefetch_sha256')) if x]
                    ok_all = all((root_home / reuse_from / 'blobs' / sha).exists() and
                                 digest_bytes((root_home / reuse_from / 'blobs' / sha).read_bytes()) == sha for sha in shas)
                    if ok_all:
                        for sha in shas:
                            src = root_home / reuse_from / 'blobs' / sha
                            dst = batch_dir / 'blobs' / sha
                            if not dst.exists():
                                shutil.copyfile(src, dst)
                            engine.blobs.add(sha)
                        reused = copy.deepcopy(old_r)
                        reused['state'] = 'archive'
                        reused['reused_from'] = reuse_from
                        reused['note'] = (reused.get('note') + '；' if reused.get('note') else '') + f'archive 复用自 {reuse_from}（保留原采集时间 {reused.get("captured_at")}）'
                        reused.pop('_series_mem', None)
                if reused is not None:
                    plist.append(reused)
                    continue
                r = _run_http_probe(engine, p) if p['transport'].startswith('http_') else _run_worker_probe(engine, p)
                plist.append(r)
            mem_results[sid] = {'source_id': sid, 'probes': plist}

        # 合并工作流（如 --sources fred_api --reuse-from 主批次）：未选中的来源也必须以 archive 形式带入新批次，
        # 否则汇总表会把未选中来源误标成“文档调研（未在线探测）”。
        if reuse_from:
            for s in registry['sources']:
                sid = s['id']
                if sid in mem_results or sid not in old_results:
                    continue
                plist = []
                for p in s.get('probes', []):
                    old_r = old_results[sid].get(p['id'])
                    if not old_r:
                        continue
                    shas = [x for x in (old_r.get('blob_sha256'), old_r.get('prefetch_sha256')) if x]
                    ok_all = all((root_home / reuse_from / 'blobs' / sha).exists() and
                                 digest_bytes((root_home / reuse_from / 'blobs' / sha).read_bytes()) == sha for sha in shas)
                    if not ok_all:
                        continue
                    for sha in shas:
                        src = root_home / reuse_from / 'blobs' / sha
                        dst = batch_dir / 'blobs' / sha
                        if not dst.exists():
                            shutil.copyfile(src, dst)
                        engine.blobs.add(sha)
                    r = copy.deepcopy(old_r)
                    r['state'] = 'archive'
                    r['reused_from'] = reuse_from
                    plist.append(r)
                if plist:
                    mem_results[sid] = {'source_id': sid, 'probes': plist}

        effective_selected = [s['id'] for s in registry['sources'] if s['id'] in mem_results]
        manifest['selected_sources'] = effective_selected
        run_post_checks(mem_results, registry)
        results_clean = {sid: {'source_id': sid, 'probes': [_clean_result(r) for r in b['probes']]} for sid, b in mem_results.items()}
        for sid, b in results_clean.items():
            write_json_atomic(batch_dir / 'results' / f'{sid}.json', b, secrets)

        manifest['requests_made'] = engine.requests_made
        manifest['finished_at'] = datetime.now(BJ_TZ).isoformat(timespec='seconds')
        manifest['finished'] = True
        manifest['blobs'] = sorted(engine.blobs)
        write_json_atomic(batch_dir / 'manifest.json', manifest, secrets)
        summary = build_summary(registry, manifest, results_clean)
        write_json_atomic(batch_dir / 'summary.json', summary, secrets)

    verify_batch(registry_path=registry_path, root_home=root_home, batch=batch_id, doc_path=None)
    return {'batch': batch_id, 'dir': batch_dir, 'summary': summary, 'manifest': manifest}


def verify_batch(registry_path: Path | str = DEFAULT_REG, root_home: Path = HOME, batch: str | None = None,
                 doc_path: Path | str | None = None) -> dict:
    valid_batch(batch or '')
    registry_path = Path(registry_path)
    registry = load_registry(registry_path)
    bdir = root_home / batch
    manifest = json.loads((bdir / 'manifest.json').read_text(encoding='utf-8'))
    if manifest.get('finished') is not True:
        raise ValueError('批次 manifest.finished 不为 true')
    if manifest.get('batch') != batch:
        raise ValueError('manifest.batch 与目录名不一致')
    reg_sha = digest_bytes(registry_path.read_bytes())
    if manifest.get('registry_sha256') != reg_sha:
        raise ValueError('manifest.registry_sha256 与当前注册表不一致')

    blobs_dir = bdir / 'blobs'
    disk_blobs = {p.name for p in blobs_dir.iterdir() if p.is_file() and not p.name.startswith('.')}
    if disk_blobs != set(manifest.get('blobs', [])):
        raise ValueError('磁盘 blob 集合与 manifest.blobs 不一致')
    for sha in manifest['blobs']:
        raw = (blobs_dir / sha).read_bytes()
        if digest_bytes(raw) != sha:
            raise ValueError(f'blob 哈希损坏: {sha}')

    secrets = collect_probe_secrets(registry, dotenv_path=ROOT_DIR / '.env')
    for f in bdir.rglob('*'):
        if f.is_file():
            _, _, hit = scrub_bytes(f.read_bytes(), secrets)
            if hit:
                raise ValueError(f'批次文件检出未脱敏密钥: {f.name}')

    bres_dir = bdir / 'results'
    results_by_source = {p.stem: json.loads(p.read_text(encoding='utf-8')) for p in sorted(bres_dir.glob('*.json'))}
    if set(results_by_source) != set(manifest['selected_sources']):
        raise ValueError('results 文件集合与 selected_sources 不一致')
    for sid, bundle in results_by_source.items():
        for r in bundle['probes']:
            for k in ('blob_sha256', 'prefetch_sha256'):
                sha = r.get(k)
                if sha and sha not in manifest['blobs']:
                    raise ValueError(f'结果引用的 blob 未登记: {sha}')

    stored_summary = json.loads((bdir / 'summary.json').read_text(encoding='utf-8'))
    rebuilt_summary = build_summary(registry, manifest, results_by_source)
    if stored_summary != rebuilt_summary:
        raise ValueError('summary.json 与 manifest/results 重算不一致')

    if doc_path is not None:
        dp = Path(doc_path)
        txt = dp.read_text(encoding='utf-8')
        expect_txt = apply_markers(txt, registry, stored_summary)
        if expect_txt != txt:
            raise ValueError('报告中自动表格与 summary.json 不一致，请重新 render')
    return {'ok': True, 'batch': batch, 'probes': len(rebuilt_summary['probes_flat'])}


def render_doc(registry_path: Path | str = DEFAULT_REG, root_home: Path = HOME, batch: str | None = None,
               doc_path: Path | str | None = None, check: bool = False) -> bool:
    verify_batch(registry_path, root_home, batch, doc_path=None)
    registry = load_registry(registry_path)
    summary = json.loads((root_home / batch / 'summary.json').read_text(encoding='utf-8'))
    dp = Path(doc_path)
    txt = dp.read_text(encoding='utf-8')
    new_txt = apply_markers(txt, registry, summary)
    if check:
        if new_txt != txt:
            raise ValueError('文档标记块内容非最新')
        return True
    if new_txt != txt:
        tmp = dp.with_suffix('.tmp')
        tmp.write_text(new_txt, encoding='utf-8')
        os.replace(tmp, dp)
    verify_batch(registry_path, root_home, batch, doc_path=dp)
    return True
