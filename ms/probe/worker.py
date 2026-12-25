"""隔离子进程工作器。只通过 stdin 接收 JSON，stdout 只输出一个 JSON 信封，不写网络数据库。"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import re
import sys
from datetime import date, datetime, timedelta, timezone

BJ_TZ = timezone(timedelta(hours=8))


def _bs_query(bs, q: dict) -> dict:
    kind = q.get('kind', 'kdata')
    if kind == 'calendar':
        rs = bs.query_trade_dates(start_date=q['start_date'], end_date=q['end_date'])
    else:
        rs = bs.query_history_k_data_plus(
            q['code'], q['fields'], start_date=q['start_date'], end_date=q['end_date'],
            frequency=q.get('frequency', 'd'), adjustflag=q.get('adjustflag', '3'),
        )
    fields = list(rs.fields or q.get('fields', '').split(','))
    rows = []
    truncated = False
    while rs.next():
        rows.append(rs.get_row_data())
        if len(rows) >= 20000:
            truncated = True
            break
    days, series, lines = [], [], []
    zero_vol = 0
    ts_counts = {}
    missing_close = 0
    for row in rows:
        rec = dict(zip(fields, row))
        d = rec.get('date', '')
        try:
            c = float(rec['close']) if rec.get('close') not in (None, '', 'None') else None
        except (ValueError, TypeError):
            c = None
            missing_close += 1
        try:
            v = float(rec['volume']) if rec.get('volume') not in (None, '', 'None') else None
        except (ValueError, TypeError):
            v = None
        if v == 0:
            zero_vol += 1
        ts = str(rec.get('tradestatus', ''))
        if ts:
            ts_counts[ts] = ts_counts.get(ts, 0) + 1
        days.append(d)
        series.append([d, c, v])
        lines.append(f"{d}|{rec.get('open')}|{rec.get('high')}|{rec.get('low')}|{rec.get('close')}|{rec.get('volume')}")
    vdays = [d for d in days if d]
    return {
        'ok': str(rs.error_code) == '0', 'error_code': rs.error_code, 'error_msg': str(rs.error_msg)[:200],
        'fields': fields, 'row_count': len(rows), 'truncated_at_20000': truncated,
        'min_day': min(vdays) if vdays else None, 'max_day': max(vdays) if vdays else None,
        'zero_volume_rows': zero_vol, 'missing_close': missing_close, 'tradestatus_counts': ts_counts,
        'all_strings': all(isinstance(x, str) for r in rows[:50] for x in r) if rows else None,
        'series_sha256': hashlib.sha256('\n'.join(lines).encode('utf-8')).hexdigest(),
        'sample_first2': [s[:5] for s in series[:2]], 'sample_last2': [s[:5] for s in series[-2:]],
        'series': series,
    }


def run_baostock(payload: dict) -> dict:
    import socket
    import time
    vendor = payload['vendor']
    sys.path.insert(0, vendor)
    buf = io.StringIO()
    old_timeout = socket.getdefaulttimeout()
    socket.setdefaulttimeout(float(payload.get('socket_timeout_s', 10.0)))
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            import baostock as bs
            out = {'kind': 'baostock', 'socket_timeout_s': socket.getdefaulttimeout(),
                   'baostock_version': getattr(bs, '__version__', '0.9.4'), 'queries': []}
            try:
                t0 = time.monotonic()
                lg = bs.login()
                out['login_elapsed_ms'] = int((time.monotonic() - t0) * 1000)
                out['login_error_code'] = getattr(lg, 'error_code', None)
                out['login_error_msg'] = getattr(lg, 'error_msg', '')
            except Exception as e:
                out['ok'] = False
                out['login_error_msg'] = f'{type(e).__name__}: {e}'
                return out
            try:
                if str(lg.error_code) != '0':
                    out['ok'] = False
                    return out
                for q in payload['queries']:
                    tq = time.monotonic()
                    try:
                        qr = _bs_query(bs, q)
                        qr['id'] = q.get('id')
                        qr['elapsed_ms'] = int((time.monotonic() - tq) * 1000)
                        out['queries'].append(qr)
                    except Exception as e:
                        out['queries'].append({'id': q.get('id'), 'ok': False, 'error_code': 'exception',
                                               'error_msg': f'{type(e).__name__}: {e}'[:250], 'row_count': 0,
                                               'elapsed_ms': int((time.monotonic() - tq) * 1000), 'series': []})
                out['ok'] = any(q.get('ok') for q in out['queries'])
            finally:
                try:
                    bs.logout()
                except Exception:
                    pass
    finally:
        socket.setdefaulttimeout(old_timeout)
    return out


def run_sina_klc(payload: dict) -> dict:
    path = payload['file_path']
    raw = open(path, 'rb').read()
    m = re.match(rb'var KLC_K2_[A-Za-z0-9_]+="([A-Za-z0-9+/=]+)"', raw)
    if not m:
        return {'ok': False, 'kind': 'sina_klc', 'error_type': 'EnvelopeError', 'error_msg': '新浪变量标识不符', 'file_sha256': hashlib.sha256(raw).hexdigest()}
    import py_mini_racer
    from akshare.stock.cons import hk_js_decode
    with contextlib.redirect_stdout(io.StringIO()):
        with py_mini_racer.MiniRacer() as js:
            js.eval(hk_js_decode, timeout_sec=5)
            vals = js.call('d', m.group(1).decode('ascii'), timeout_sec=20, max_memory=128_000_000)
    days = [str(x.get('date', ''))[:10] for x in vals]
    closes = []
    for x in vals:
        try:
            closes.append(float(x.get('close')))
        except (ValueError, TypeError):
            closes.append(None)
    vdays = [d for d in days if d]
    return {
        'ok': True, 'kind': 'sina_klc', 'row_count': len(vals),
        'min_day': min(vdays) if vdays else None, 'max_day': max(vdays) if vdays else None,
        'series_sha256': hashlib.sha256('\n'.join(f'{d}|{c}' for d, c in zip(days, closes)).encode('utf-8')).hexdigest(),
        'sample_first2': [[d, c] for d, c in list(zip(days, closes))[:2]],
        'sample_last2': [[d, c] for d, c in list(zip(days, closes))[-2:]],
        'series': list(zip(days, closes, [None] * len(days))),
        'source_file_sha256': hashlib.sha256(raw).hexdigest(),
    }


def run_akshare_meta(payload: dict) -> dict:
    import inspect
    import akshare as ak
    names = ['fund_etf_hist_em', 'index_zh_a_hist', 'stock_zh_a_hist', 'fund_etf_fund_info_em', 'hk_js_decode']
    sigs = {}
    for n in names:
        fn = getattr(ak, n, None)
        if fn is None:
            sigs[n] = None
        else:
            try:
                sigs[n] = str(inspect.signature(fn))
            except (TypeError, ValueError):
                sigs[n] = 'builtin'
    return {'ok': True, 'kind': 'akshare_meta', 'akshare_version': getattr(ak, '__version__', 'unknown'), 'signatures': sigs}


def run_akshare_call(payload: dict) -> dict:
    import akshare as ak
    fn = getattr(ak, payload['func'])
    df = fn(**payload['kwargs'])
    cols = list(df.columns)
    n = int(df.shape[0])
    first_d = last_d = None
    if n and '日期' in cols:
        first_d = str(df.iloc[0]['日期'])[:10]
        last_d = str(df.iloc[-1]['日期'])[:10]
    sample = df.head(2).astype(str).to_dict(orient='records') if n else []
    return {'ok': True, 'kind': 'akshare_call', 'func': payload['func'], 'akshare_version': getattr(ak, '__version__', 'unknown'),
            'row_count': n, 'min_day': first_d, 'max_day': last_d, 'columns': cols, 'sample_first2': sample}


KINDS = {
    'baostock': run_baostock,
    'sina_klc': run_sina_klc,
    'akshare_meta': run_akshare_meta,
    'akshare_call': run_akshare_call,
}


def main():
    try:
        payload = json.loads(sys.stdin.read() or '{}')
        kind = payload.get('kind')
        if kind not in KINDS:
            out = {'ok': False, 'error_type': 'ValueError', 'error_msg': f'未知 worker kind: {kind}'}
        else:
            try:
                out = KINDS[kind](payload)
            except Exception as e:
                out = {'ok': False, 'kind': kind, 'error_type': type(e).__name__, 'error_msg': str(e)[:400]}
    except Exception as e:
        out = {'ok': False, 'error_type': type(e).__name__, 'error_msg': str(e)[:300]}
    sys.__stdout__.write(json.dumps(out, ensure_ascii=False, allow_nan=False))
    sys.__stdout__.flush()


if __name__ == '__main__':
    main()
