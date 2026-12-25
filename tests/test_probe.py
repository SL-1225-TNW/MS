"""ms.probe 离线单元测试：全程禁止 socket 网络，HTTP/worker/时钟/休眠全部注入替身。"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ms.probe import parsers
from ms.probe.redact import collect_probe_secrets, parse_env_file, redact_text, redact_url, resolve_secrets, scrub_bytes
from ms.probe.registry import load_registry, validate_registry
from ms.probe.runner import (HOME, ROOT_DIR, build_summary, render_doc, run_batch, spec_fingerprint, verify_batch)
from ms.probe.http_client import FetchError


def mk_cost(mode):
    if mode.startswith('free_'):
        return {'currency': 'CNY', 'annual_fee_min': 0, 'annual_fee_max': 0, 'quote_only': False, 'credits_required': 0, 'tiers': [], 'pricing_note': ''}
    return {'currency': 'CNY', 'annual_fee_min': 200, 'annual_fee_max': 500, 'quote_only': False, 'credits_required': 2000, 'tiers': ['200元/年'], 'pricing_note': ''}


def mk_probe(pid='p1', url='https://example.com/api', extractor='json_rows', eargs=None, **kw):
    p = {
        'id': pid, 'label': pid, 'category': 'ohlcv', 'transport': 'http_get', 'url': url,
        'extractor': extractor, 'extractor_args': eargs if eargs is not None else {'rows_path': 'data', 'date_key': 'day', 'value_keys': ['close'], 'volume_key': 'vol'},
        'expect': {'full_coverage': True, 'min_rows': 1}, 'max_requests': 1, 'byte_cap': 2_000_000,
    }
    p.update(kw)
    return p


def mk_src(sid='s1', agency='ag1', mode='free_no_key', probes=None, survey=False, **kw):
    s = {
        'id': sid, 'name': sid, 'operator': sid, 'agency': agency, 'upstream_note': '',
        'market_scope': ['cn_etf'], 'categories': {'ohlcv': 'P0'}, 'access_mode': mode, 'auth': None,
        'cost': mk_cost(mode),
        'official_docs': ['https://example.com/docs'],
        'evidence': [{'url': 'https://example.com/docs', 'title': '官方文档', 'kind': 'official_doc', 'checked_at': '2026-12-25', 'note': ''}],
        'license': {'redistribution_allowed': 'unknown', 'raw_commit_allowed': False, 'copyright_holder': sid, 'terms_url': None, 'notes': '仅研究'},
        'limits': {'rpm': None, 'daily_cap': None, 'page_size': None},
        'history_claim': {'start': None, 'depth_note': ''},
        'freshness': {'frequency': '日', 'expected_lag': '盘后', 'timezone': 'Asia/Shanghai', 'available_at_rule': '18:00'},
        'vintage': {'supported': False, 'mechanism': '无', 'revision_note': ''},
        'four_questions': {'q1_source': 'url', 'q2_effective_time': 'day', 'q3_available_at': '18:00', 'q4_revision': '快照'},
        'pit_caveats': [], 'recommended_role': {'tier': 'research_reference', 'pairing_group': None, 'reason': ''},
        'survey_only': survey, 'probes': probes or [],
    }
    if mode.startswith('paid_'):
        s['survey_only'] = True
        s['probes'] = []
    s.update(kw)
    return s


def mk_reg(sources):
    return {
        'schema_version': 1, 'checked_date': '2026-12-25',
        'policy': {'zero_paid_priority': True, 'allow_free_key': True, 'allow_purchase': False, 'public_github': True},
        'probe_defaults': {'byte_cap': 2_000_000, 'per_host_min_interval_s': 2.0, 'default_global_max_requests': 50, 'hard_global_max_requests': 100},
        'sources': sources,
    }


def http_resp(obj_or_bytes, status=200, ctype='application/json'):
    raw = obj_or_bytes if isinstance(obj_or_bytes, bytes) else json.dumps(obj_or_bytes, ensure_ascii=False).encode('utf-8')
    return {'status_code': status, 'url': 'https://mock.local/', 'content_type': ctype, 'body': raw, 'elapsed_ms': 5, 'captured_at': '2026-12-25T21:00:00+08:00'}


def klines(n=5, start_day=1, close=10.0, vol=100):
    rows = []
    for i in range(n):
        d = f'2026-12-{start_day + i:02d}'
        rows.append({'day': d, 'close': close + i, 'vol': vol})
    return {'data': rows}


class ProbeTestBase(unittest.TestCase):
    def setUp(self):
        self._patch_sock = mock.patch.object(socket, 'socket', side_effect=AssertionError('unit tests must not use socket'))
        self._patch_conn = mock.patch.object(socket, 'create_connection', side_effect=AssertionError('no socket'))
        self._patch_sock.start()
        self._patch_conn.start()
        self.addCleanup(self._patch_sock.stop)
        self.addCleanup(self._patch_conn.stop)
        self.tmpctx = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpctx.cleanup)
        self.tmp = Path(self.tmpctx.name)
        self.home = self.tmp / 'home'
        # 测试绝不读取仓库根目录真实 .env（防止真实密钥泄漏进 mock 请求与断言输出）
        _orig_run_batch = run_batch
        def _isolated_run_batch(*args, **kwargs):
            kwargs.setdefault('dotenv_path', self.tmp / 'nonexistent-test.env')
            return _orig_run_batch(*args, **kwargs)
        _patch_rb = mock.patch.dict(globals(), {'run_batch': _isolated_run_batch})
        _patch_rb.start()
        self.addCleanup(_patch_rb.stop)

    def run_with(self, reg, fetch_fn=None, **kw):
        reg_path = self.tmp / 'reg.json'
        reg_path.write_text(json.dumps(reg, ensure_ascii=False), encoding='utf-8')
        kw.setdefault('lock', False)
        return run_batch(registry_path=reg_path, root_home=self.home, fetch_fn=fetch_fn or (lambda *a, **k: http_resp(klines())),
                         **kw)


class TestRegistry(ProbeTestBase):
    def test_valid_minimal_and_invariants(self):
        base = mk_reg([mk_src(probes=[mk_probe()])])
        self.assertTrue(validate_registry(copy.deepcopy(base), json.dumps(base)))
        cases = []

        c = copy.deepcopy(base)
        c['sources'].append(copy.deepcopy(c['sources'][0]))
        cases.append(c)

        c = copy.deepcopy(base)
        c['sources'][0]['official_docs'] = ['http://example.com']
        cases.append(c)

        c = copy.deepcopy(base)
        c['sources'][0]['cost']['annual_fee_min'] = 10
        cases.append(c)

        c = copy.deepcopy(base)
        c['sources'].append(mk_src('paid1', mode='paid_credits'))
        c['sources'][-1]['survey_only'] = False
        cases.append(c)

        c = copy.deepcopy(base)
        c['sources'][0]['license']['raw_commit_allowed'] = True
        cases.append(c)

        c = copy.deepcopy(base)
        c['sources'][0]['probes'][0]['max_requests'] = 5
        cases.append(c)

        c = copy.deepcopy(base)
        c['sources'][0]['probes'][0]['extractor'] = 'eval_code'
        cases.append(c)

        for i, bad in enumerate(cases):
            with self.subTest(case=i), self.assertRaises(ValueError):
                validate_registry(bad, json.dumps(bad))

    def test_hex_token_and_env_secret_in_config_rejected(self):
        base = mk_reg([mk_src(probes=[mk_probe()])])
        with self.assertRaises(ValueError):
            validate_registry(copy.deepcopy(base), 'token = "0123456789abcdef0123456789abcdef"')
        reg_text = json.dumps(base) + ' FAKE_SECRET_99887766'
        with mock.patch.dict(os.environ, {'FRED_API_KEY': 'FAKE_SECRET_99887766'}, clear=True):
            with self.assertRaises(ValueError):
                validate_registry(copy.deepcopy(base), reg_text)


class TestRedact(ProbeTestBase):
    def test_redact_url_text_bytes(self):
        u = redact_url('https://api.example.com/fred?series_id=BAA10Y&api_key=SECRET123456&x=1')
        self.assertNotIn('SECRET123456', u)
        self.assertIn('api_key=REDACTED', u)
        t = redact_text('connect https://x?token=TOK123456789 failed tok: TOK123456789', {'TUSHARE_TOKEN': 'TOK123456789'})
        self.assertNotIn('TOK123456789', t)
        raw, n, hit = scrub_bytes(b'{"echo":"MYSECRET_abcdef123"}', {'K': 'MYSECRET_abcdef123'})
        self.assertTrue(hit and n >= 1)
        self.assertNotIn(b'MYSECRET', raw)

    def test_env_file_not_override_existing(self):
        p = self.tmp / '.env'
        p.write_text('FRED_API_KEY=from_file_abcdef123\nTUSHARE_TOKEN="ts_file_abcdef456"\n', encoding='utf-8')
        with mock.patch.dict(os.environ, {'FRED_API_KEY': 'from_env_abcdef999'}, clear=True):
            sec = resolve_secrets(['FRED_API_KEY', 'TUSHARE_TOKEN'], dotenv_path=p)
            self.assertEqual(sec['FRED_API_KEY'], 'from_env_abcdef999')
            self.assertEqual(sec['TUSHARE_TOKEN'], 'ts_file_abcdef456')


class TestParsers(ProbeTestBase):
    def test_em_null_and_tushare_codes(self):
        r = parsers.parse_bytes('json_rows', b'{"rc":-1,"data":null}', {'rows_path': 'data.klines', 'not_null_path': 'data'}, {})
        self.assertEqual(r['status'], 'rate_limited')
        r = parsers.parse_bytes('tushare_json', json.dumps({'code': 40203, 'msg': '抱歉，您没有权限访问该接口'}).encode(), {}, {})
        self.assertEqual(r['status'], 'permission_denied_by_tier')
        r = parsers.parse_bytes('tushare_json', json.dumps({'code': 40101, 'msg': '请设置token'}).encode(), {}, {'expect_nonzero_code': True})
        self.assertEqual(r['status'], 'expected_rejection')

    def test_truncation_and_full_depth(self):
        args = {'rows_path': 'data', 'date_key': 'day', 'value_keys': ['close'], 'volume_key': 'vol', 'total_path': 'total', 'page_size_path': 'pagesize'}
        exp = {'full_coverage': True, 'min_rows': 500, 'earliest_on_or_before': '2026-12-01'}
        obj = klines(100)
        obj.update({'total': 5300, 'pagesize': 100})
        r = parsers.parse_bytes('json_rows', json.dumps(obj).encode(), args, exp)
        self.assertEqual(r['status'], 'ok')
        self.assertTrue(r['possible_truncation'])
        self.assertFalse(r['history_depth_verified'])

        big = {'data': [{'day': f'2020-01-{(i % 28) + 1:02d}' if False else f'{(i // 28) % 5 + 2020}-{((i // 28) // 12) % 12 + 1:02d}-{i % 28 + 1:02d}', 'close': 1, 'vol': 10} for i in range(5300)], 'total': 5300, 'pagesize': 10000}
        # 用真实连续日期构造 5300 个不重复交易日序列（按月内唯一即可，直接按年-日序号生成合法日期）
        from datetime import date, timedelta
        d0 = date(2005, 1, 4)
        big['data'] = [{'day': (d0 + timedelta(days=i)).isoformat(), 'close': 1, 'vol': 10} for i in range(5300)]
        exp2 = {'full_coverage': True, 'min_rows': 5000, 'earliest_on_or_before': '2005-01-05'}
        r2 = parsers.parse_bytes('json_rows', json.dumps(big).encode(), args, exp2)
        self.assertFalse(r2['possible_truncation'])
        self.assertTrue(r2['history_depth_verified'])
        self.assertEqual(r2['row_count'], 5300)

    def test_backfill_before_publish_day(self):
        raw = json.dumps({'data': [
            {'tradeDate': '20191231', 'close': 100}, {'tradeDate': '20200102', 'close': 101}, {'tradeDate': '20200723', 'close': 102},
        ]}).encode()
        r = parsers.parse_bytes('json_rows', raw, {'rows_path': 'data', 'date_key': 'tradeDate', 'date_format': 'yyyymmdd', 'value_keys': ['close']},
                                {'full_coverage': True, 'min_rows': 1, 'publish_day': '2020-07-23'})
        self.assertEqual(r['pre_publish_rows'], 2)
        self.assertTrue(r['extra']['backfilled_history_flag'])
        self.assertEqual(r['row_count'], 3)

    def test_cninfo_style_page_size_cap_flag(self):
        obj = {'announcements': [{'day': '2026-12-25', 'close': 1}] * 30, 'totalAnnouncement': 1571}
        args = {'rows_path': 'announcements', 'date_key': 'day', 'value_keys': ['close'], 'total_path': 'totalAnnouncement',
                'requested_page_size': 50}
        r = parsers.parse_bytes('json_rows', json.dumps(obj).encode(), args, {'full_coverage': False})
        self.assertEqual(r['row_count'], 30)
        self.assertTrue(r['extra']['page_size_capped'])

    def test_szse_showreport_embedded_date_and_total(self):
        obj = [{'metadata': {'catalogid': '1945', 'subname': '2026-12-25', 'tabkey': 'tab1', 'pagesize': 10, 'recordcount': 786,
                             'cols': {'dqgm': '当前规模<br>（万份）<br>（2026-12-24）'}},
                'data': [{'dqgm': '100'} for _ in range(10)]}]
        r = parsers.parse_bytes('szse_showreport', json.dumps(obj).encode(), {'block_tabkey': 'tab1', 'date_key': None}, {'full_coverage': True, 'min_rows': 700})
        self.assertEqual(r['row_count'], 10)
        self.assertEqual(r['total_reported'], 786)
        self.assertTrue(r['possible_truncation'])
        self.assertEqual(r['min_day'], '2026-12-24')
        self.assertIn('2026-12-25', str(r['extra']['blocks']))

    def test_html_tables_keywords_and_regex(self):
        html = '''<html><body><table><tr><th>年份</th><th>权益登记日</th><th>除息日</th><th>每10份分红</th></tr>
        <tr><td>2025</td><td>2025-12-09</td><td>2025-12-10</td><td>每10份派现金1.2元</td></tr></table>
        截止至：<font>2025-03-31</font></body></html>'''
        r = parsers.parse_bytes('html_tables', html.encode(), {
            'table_contains': '每10份分红', 'keywords': ['每10份分红', '公告日期', '权益登记日'],
            'extra_regex': {'ex_day': r'20\d{2}-\d{2}-\d{2}'}}, {'must_contain': ['每10份分红']})
        self.assertEqual(r['status'], 'ok')
        self.assertTrue(r['extra']['keyword_presence']['每10份分红'])
        self.assertTrue(r['extra']['keyword_presence']['权益登记日'])
        self.assertFalse(r['extra']['keyword_presence']['公告日期'])
        self.assertEqual(r['extra']['ex_day'], '2025-12-09')

    def test_text_notes_labels_and_dates(self):
        txt = b'Title: Test Series\nSource: Board\nDate Range: 2000-01-01 to 2026-12-24\nLast Updated: 2026-12-24 16:03\n'
        r = parsers.parse_bytes('text_notes', txt, {'extract_labels': ['Title', 'Date Range', 'Last Updated']}, {})
        self.assertEqual(r['status'], 'ok')
        self.assertEqual(r['min_day'], '2000-01-01')
        self.assertEqual(r['max_day'], '2026-12-24')
        self.assertIn('Last Updated', r['extra']['excerpt'])

    def test_yahoo_timezone_and_adjclose(self):
        # 1767225600 = 2026-01-01 00:00 UTC；两条时间戳在 EST(-18000) 下日期不同
        obj = {'chart': {'error': None, 'result': [{'meta': {'gmtoffset': -18000, 'exchangeTimezoneName': 'America/New_York', 'firstTradeDate': 921076200},
               'timestamp': [1767265200, 1767351600], 'indicators': {'quote': [{'close': [100.0, 101.0], 'volume': [10, 20]}],
               'adjclose': [{'adjclose': [95.0, 96.5]}]}}]}}
        r = parsers.parse_bytes('yahoo_chart', json.dumps(obj).encode(), {}, {})
        self.assertEqual(r['row_count'], 2)
        self.assertEqual(r['min_day'], '2026-01-01')
        self.assertEqual(r['max_day'], '2026-01-02')
        self.assertEqual(r['extra']['adjclose_diff_days'], 2)


class TestRunnerOffline(ProbeTestBase):
    def test_http200_fake_error_and_antibot(self):
        src = mk_src(probes=[
            mk_probe('p_antibot'),
            mk_probe('p_soft', url='https://other.com/api'),
            mk_probe('p_emnull', url='https://third.com/api'),
        ])
        def fetch(method, url, **kw):
            if 'other' in url:
                return http_resp(b'<html><body>please login</body></html>', 200, 'text/html')
            if 'third' in url:
                return http_resp({'rc': -1, 'data': None})
            return http_resp(b'<html><script src="/__verify"></script>verify your browser</html>', 200, 'text/html')
        out = self.run_with(mk_reg([src]), fetch_fn=fetch)
        by = {r['probe_id']: r for r in out['summary']['probes_flat']}
        self.assertEqual(by['p_antibot']['status'], 'anti_bot_blocked')
        self.assertEqual(by['p_soft']['status'], 'soft_block')
        self.assertEqual(by['p_emnull']['status'], 'rate_limited')
        # soft_block / envelope 失败会触发同源熔断，但三个不同 host 不互相误伤（p_soft 与 p_emnull 都已发出）
        self.assertEqual(out['summary']['requests_made'], 3)

    def test_429_no_retry_and_strict_breaker(self):
        s = mk_src(probes=[
            mk_probe('p1', breaker_group='em_push', strict_breaker=True),
            mk_probe('p2', url='https://push2.eastmoney.com/x', breaker_group='em_push', strict_breaker=True),
        ])
        calls = []
        def fetch(method, url, **kw):
            calls.append(url)
            return http_resp(b'{"msg":"rate limited"}', status=429)
        out = self.run_with(mk_reg([s]), fetch_fn=fetch)
        self.assertEqual(len(calls), 1, '429 不得重试，且 strict 源应一次熔断同组后续请求')
        sts = [p['status'] for p in out['summary']['probes_flat']]
        self.assertEqual(sts, ['rate_limited', 'circuit_open_skipped'])
        verify_batch(self.tmp / 'reg.json', self.home, out['batch'])

    def test_503_retry_once_and_budget_cap(self):
        s = mk_src(probes=[mk_probe(f'p{i}') for i in range(5)])
        calls = []
        def fetch(method, url, **kw):
            calls.append(1)
            if len(calls) == 1:
                return http_resp(b'busy', status=503)
            return http_resp(klines(2))
        out = self.run_with(mk_reg([s]), fetch_fn=fetch, max_requests=4)
        self.assertLessEqual(len(calls), 4, '所有请求（含重试）不得超过预算上限')
        self.assertEqual(out['summary']['requests_made'], 4)
        statuses = [p['status'] for p in out['summary']['probes_flat']]
        self.assertIn('budget_cap_reached', statuses)
        verify_batch(self.tmp / 'reg.json', self.home, out['batch'])

    def test_pacing_sleep(self):
        s = mk_src(probes=[mk_probe('p1'), mk_probe('p2'), mk_probe('p3')])
        clock = [100.0]
        sleeps = []
        def sl(w):
            sleeps.append(w)
            clock[0] += w
        self.run_with(mk_reg([s]), fetch_fn=lambda *a, **k: http_resp(klines(1)), sleep_fn=sl, clock_fn=lambda: clock[0])
        self.assertTrue(any(w >= 1.9 for w in sleeps), '同 host 两次请求应至少触发一次约 2s 的等待')

    def test_secret_scrub_closed_loop(self):
        sec_val = 'SECRET_FRED_abcdef123456789'
        s = mk_src(probes=[
            mk_probe('p1', url='https://api.stlouisfed.org/fred/series/observations'),
            mk_probe('p2', url='https://api.stlouisfed.org/fred/echo'),
        ])
        reg_path = self.tmp / 'reg.json'
        reg_path.write_text(json.dumps(mk_reg([s]), ensure_ascii=False), encoding='utf-8')
        with mock.patch.dict(os.environ, {'FRED_API_KEY': sec_val}, clear=True):
            def fetch(method, url, **kw):
                hdrs = kw.get('headers') or {}
                if url.endswith('observations'):
                    raise FetchError('network_error', f'conn fail url={url}?api_key={sec_val} headers={hdrs}')
                return http_resp(b'{"echo":"' + sec_val.encode() + b'"}')
            out = run_batch(registry_path=reg_path, root_home=self.home, fetch_fn=fetch, lock=False)
            bdir = out['dir']
            for f in bdir.rglob('*'):
                if f.is_file():
                    self.assertNotIn(sec_val.encode(), f.read_bytes(), f'文件泄露了密钥: {f}')
            manifest = json.loads((bdir / 'manifest.json').read_text(encoding='utf-8'))
            self.assertTrue(any(x.get('secret_scrubbed') for x in manifest['http_log']))
            self.assertTrue(verify_batch(reg_path, self.home, out['batch'])['ok'])
            # 故意在批次目录放一个含 secret 的文件，verify 必须拒绝
            (bdir / 'sandbox' / 'leak.txt').write_text(sec_val, encoding='utf-8')
            with self.assertRaises(ValueError):
                verify_batch(reg_path, self.home, out['batch'])

    def test_key_env_pending_and_bearer_header(self):
        p = mk_probe('kp', key_env='FRED_API_KEY', auth_header='bearer')
        s = mk_src(probes=[p], auth={'env': 'FRED_API_KEY'})
        reg = mk_reg([s])
        calls = []
        def fetch(method, url, headers=None, **kw):
            calls.append(headers or {})
            return http_resp({'data': [{'day': '2026-12-24', 'close': 1.5}]})
        with mock.patch.dict(os.environ, {}, clear=True):
            out1 = self.run_with(reg, fetch_fn=fetch, with_keys=True)
            self.assertEqual(calls, [])
            self.assertEqual(out1['summary']['probes_flat'][0]['status'], 'pending_key')
        with mock.patch.dict(os.environ, {'FRED_API_KEY': 'K' * 32}, clear=True):
            out2 = self.run_with(reg, fetch_fn=fetch, with_keys=False)
            self.assertEqual(calls, [])
            out3 = self.run_with(reg, fetch_fn=fetch, with_keys=True)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0].get('Authorization'), 'Bearer ' + 'K' * 32)
            raw_all = b''.join(f.read_bytes() for f in out3['dir'].rglob('*') if f.is_file())
            self.assertNotIn(b'K' * 32, raw_all)

    def test_worker_contract_and_volume_unit_check(self):
        ref_src = mk_src('ref_s', probes=[mk_probe('ref_k', eargs={'rows_path': 'data', 'date_key': 'day', 'value_keys': ['close'], 'volume_key': 'vol'})])
        bs_src = mk_src('bs_s', probes=[{
            'id': 'bs_k', 'label': 'bs', 'category': 'ohlcv', 'transport': 'baostock_worker', 'worker_kind': 'baostock',
            'worker_queries': [{'id': 'q0', 'kind': 'kdata', 'code': 'sh.510050'}], 'extractor_args': {'primary_query': 0},
            'expect': {'full_coverage': True, 'min_rows': 2, 'compare_volume_with': {'source_id': 'ref_s', 'probe_id': 'ref_k'}},
            'max_requests': 1,
        }])
        reg = mk_reg([ref_src, bs_src])
        vendor = self.home / '_vendor' / 'baostock'
        (vendor / 'baostock').mkdir(parents=True)
        def fetch(*a, **kw):
            return http_resp({'data': [{'day': '2026-12-23', 'close': 3.0, 'vol': 1000}, {'day': '2026-12-24', 'close': 3.1, 'vol': 2000}]})
        def worker(payload, sandbox, timeout_s):
            q0 = {'id': 'q0', 'ok': True, 'error_code': '0', 'error_msg': '', 'row_count': 3, 'min_day': '2026-12-22',
                  'max_day': '2026-12-24', 'zero_volume_rows': 1, 'missing_close': 0, 'series_sha256': 'ab' * 32,
                  'tradestatus_counts': {'1': 2, '0': 1},
                  'series': [['2026-12-22', 2.9, 0], ['2026-12-23', 3.0, 10], ['2026-12-24', 3.1, 20]]}
            return 0, json.dumps({'ok': True, 'login_error_code': '0', 'baostock_version': '0.9.4', 'queries': [q0]}).encode(), ''

        # 交叉核对里 ref_s 只有 2 个重叠日且其 volume=1000/2000 对 bs 10/20 比例 100
        out = run_batch(registry_path=self._write_reg(reg), root_home=self.home, worker_fn=worker, fetch_fn=fetch,
                        baostock_vendor=vendor, lock=False)
        bs_r = [r for r in out['summary']['probes_flat'] if r['probe_id'] == 'bs_k'][0]
        self.assertEqual(bs_r['status'], 'ok')
        self.assertEqual(bs_r['metrics']['zero_volume_rows'], 1)
        bdir = out['dir']
        bfile = json.loads((bdir / 'results' / 'bs_s.json').read_text(encoding='utf-8'))['probes'][0]
        self.assertEqual(bfile['extra']['volume_unit_check']['unit_scale_hint'], 100)
        self.assertNotIn('_series_mem', bfile)
        # 篡改 blob 1 字节 -> verify 拒绝
        blob = bdir / 'blobs' / bfile['blob_sha256']
        raw = bytearray(blob.read_bytes())
        raw[0] ^= 1
        blob.write_bytes(bytes(raw))
        with self.assertRaises(ValueError):
            verify_batch(self.tmp / 'reg.json', self.home, out['batch'])

    def _write_reg(self, reg):
        p = self.tmp / 'reg.json'
        p.write_text(json.dumps(reg, ensure_ascii=False), encoding='utf-8')
        return p

    def test_archive_reuse_and_pending_not_stale_reused(self):
        reg = mk_reg([mk_src(probes=[mk_probe('p_ok'), mk_probe('p_key', key_env='FRED_API_KEY', auth_header='bearer')])])
        reg_path = self._write_reg(reg)
        with mock.patch.dict(os.environ, {}, clear=True):
            out1 = run_batch(registry_path=reg_path, root_home=self.home, fetch_fn=lambda *a, **k: http_resp(klines(3)), lock=False)
            calls = []
            out2 = run_batch(registry_path=reg_path, root_home=self.home, reuse_from=out1['batch'],
                             fetch_fn=lambda *a, **k: calls.append(1) or http_resp(klines(3)), lock=False)
            self.assertEqual(calls, [], 'archive 复用不应发任何新 HTTP 请求（pending_key 也不联网）')
            st = out2['summary']['status_counts']
            self.assertEqual(st.get('ok'), 1)
            self.assertEqual(st.get('pending_key'), 1)
            p1 = json.loads((out2['dir'] / 'results' / 's1.json').read_text(encoding='utf-8'))['probes']
            r_ok = [r for r in p1 if r['probe_id'] == 'p_ok'][0]
            self.assertEqual(r_ok['state'], 'archive')
            old_r = json.loads((out1['dir'] / 'results' / 's1.json').read_text(encoding='utf-8'))['probes'][0]
            self.assertEqual(r_ok['captured_at'], old_r['captured_at'])

        # 后来有了免费 key + --with-keys + --reuse-from：p_key 不应复用 pending_key，而要真正发出请求
        with mock.patch.dict(os.environ, {'FRED_API_KEY': 'X' * 32}, clear=True):
            calls2 = []
            out3 = run_batch(registry_path=reg_path, root_home=self.home, reuse_from=out2['batch'], with_keys=True,
                             fetch_fn=lambda *a, **k: calls2.append(1) or http_resp(klines(3)), lock=False)
            self.assertEqual(len(calls2), 1)
            self.assertEqual(out3['summary']['status_counts'].get('ok'), 2)
            self.assertNotIn('pending_key', out3['summary']['status_counts'])

    def test_render_verify_and_tamper_detection(self):
        reg = mk_reg([mk_src(probes=[mk_probe('p1')])])
        out = self.run_with(reg, fetch_fn=lambda *a, **k: http_resp(klines(5)))
        b = out['batch']
        doc = self.tmp / 'm1.md'
        markers = '\n\n'.join(f'<!-- AUTO-PROBE:{n}:BEGIN -->\n占位\n<!-- AUTO-PROBE:{n}:END -->'
                              for n in ('SUMMARY_MATRIX', 'PRIMARY_BACKUP', 'PAID_SOURCES', 'PROBE_RESULTS'))
        doc.write_text('# 报告\n\n' + markers + '\n', encoding='utf-8')

        reg_path = self.tmp / 'reg.json'
        self.assertTrue(render_doc(reg_path, self.home, b, doc))
        self.assertTrue(verify_batch(reg_path, self.home, b, doc)['ok'])
        self.assertTrue(render_doc(reg_path, self.home, b, doc, check=True))

        # 手改标记块内表格 -> verify 与 render --check 都失败
        txt = doc.read_text(encoding='utf-8').replace('s1.p1', 'HACKED')
        doc.write_text(txt, encoding='utf-8')
        with self.assertRaises(ValueError):
            verify_batch(reg_path, self.home, b, doc)
        with self.assertRaises(ValueError):
            render_doc(reg_path, self.home, b, doc, check=True)
        render_doc(reg_path, self.home, b, doc)

        # 干净子进程离线 verify（无网络、无第三方包依赖）
        self.assertTrue(render_doc(reg_path, self.home, b, doc))
        env = {k: v for k, v in os.environ.items() if not k.endswith(('_KEY', '_TOKEN'))}
        proc = subprocess.run([sys.executable, '-X', 'utf8', '-m', 'ms.probe', 'verify', '--batch', b,
                               '--registry', str(reg_path), '--home', str(self.home), '--doc', str(doc)],
                              cwd=str(ROOT_DIR), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode('utf-8', errors='replace'))

        # 篡改 summary.json 计数 -> verify 失败
        sp = self.home / b / 'summary.json'
        s = json.loads(sp.read_text(encoding='utf-8'))
        s['requests_made'] = 999
        sp.write_text(json.dumps(s, ensure_ascii=False), encoding='utf-8')
        with self.assertRaises(ValueError):
            verify_batch(reg_path, self.home, b, doc)
        with self.assertRaises(ValueError):
            render_doc(reg_path, self.home, b, doc)

    def test_post_checks_adjustment_and_premium(self):
        s1 = mk_src('raw_src', probes=[mk_probe('raw_p', eargs={'rows_path': 'data', 'date_key': 'day', 'value_keys': ['close'], 'volume_key': 'vol'})])
        s2 = mk_src('qfq_src', probes=[mk_probe('qfq_p', eargs={'rows_path': 'data', 'date_key': 'day', 'value_keys': ['close'], 'volume_key': 'vol'},
                                                  expect={'full_coverage': True, 'min_rows': 2,
                                                          'compare_adjustment_with': {'source_id': 'raw_src', 'probe_id': 'raw_p'}})])
        def fetch(method, url, **kw):
            if 's1' in str(kw.get('params') or ''):
                pass
            return http_resp(klines(5, close=10.0))
        # 用不同 URL 区分两次返回：qfq 序列早期价格不同
        def fetch2(method, url, **kw):
            if url.endswith('/raw'):
                return http_resp({'data': [{'day': f'2026-12-{20+i}', 'close': 10.0 + i, 'vol': 1} for i in range(5)]})
            return http_resp({'data': [{'day': f'2026-12-{20+i}', 'close': 8.0 + i, 'vol': 1} for i in range(5)]})
        s1['probes'][0]['url'] = 'https://example.com/raw'
        s2['probes'][0]['url'] = 'https://example.com/qfq'
        out = self.run_with(mk_reg([s1, s2]), fetch_fn=fetch2)
        self.assertEqual(out['summary']['status_counts'].get('ok'), 2)
        bfile = json.loads((out['dir'] / 'results' / 'qfq_src.json').read_text(encoding='utf-8'))['probes'][0]
        self.assertEqual(bfile['extra']['adjustment_check']['close_diff_days'], 5)
        self.assertIn('复权对比', bfile['note'])


    def test_tushare_token_body_never_logged(self):
        tok = 'TSSECRET_TOKEN_abcdef123456'
        p = mk_probe('tushare_p', url='https://api.tushare.pro', transport='http_post_json', extractor='tushare_json',
                     body={'api_name': 'fund_daily', 'params': {'ts_code': '510050.SH'}},
                     key_env='TUSHARE_TOKEN', key_in_body='token', eargs={'date_key': 'trade_date', 'date_format': 'yyyymmdd', 'value_keys': ['close']},
                     expect={'full_coverage': False, 'min_rows': 1})
        s = mk_src(probes=[p], access_mode='free_key', auth={'env': 'TUSHARE_TOKEN'})
        seen_bodies = []
        def fetch(method, url, json_body=None, **kw):
            seen_bodies.append(json_body or {})
            return http_resp({'code': 40203, 'msg': '抱歉，积分不足，echo=' + tok})
        with mock.patch.dict(os.environ, {'TUSHARE_TOKEN': tok}, clear=True):
            out = self.run_with(mk_reg([s]), fetch_fn=fetch, with_keys=True)
        self.assertEqual(seen_bodies[0].get('token'), tok)
        for f in out['dir'].rglob('*'):
            if f.is_file():
                self.assertNotIn(tok.encode(), f.read_bytes())
        self.assertEqual(out['summary']['probes_flat'][0]['status'], 'permission_denied_by_tier')

    def test_key_in_query_never_logged(self):
        key = 'a1b2c3d4e5f60718293a4b5c6d7e8f90'
        p = mk_probe('fred_q', url='https://api.stlouisfed.org/fred/series/observations',
                     key_env='FRED_API_KEY', key_in_query='api_key',
                     params={'series_id': 'BAA10Y', 'file_type': 'json'}, eargs={'rows_path': 'observations', 'date_key': 'date', 'value_keys': ['value']})
        s = mk_src('fred_s', probes=[p], access_mode='free_key', auth={'env': 'FRED_API_KEY'})
        seen = []
        def fetch(method, url, params=None, **kw):
            seen.append(dict(params or {}))
            full = url + '?series_id=BAA10Y&api_key=' + key
            return {'status_code': 200, 'url': full, 'body': json.dumps({'observations': [{'date': '1986-01-02', 'value': '2.5'}]}).encode(),
                    'content_type': 'application/json', 'elapsed_ms': 5}
        with mock.patch.dict(os.environ, {'FRED_API_KEY': key}, clear=True):
            out = self.run_with(mk_reg([s]), fetch_fn=fetch, with_keys=True)
        self.assertEqual(seen[0].get('api_key'), key)
        self.assertNotIn('api_key', p['params'])  # 不得污染原规格字典
        self.assertEqual(out['summary']['probes_flat'][0]['status'], 'ok')
        for f in out['dir'].rglob('*'):
            if f.is_file():
                self.assertNotIn(key.encode(), f.read_bytes(), str(f))
        # 校验器禁止 key_in_query 与 auth_header 混用
        bad = mk_probe('bad', key_env='FRED_API_KEY', key_in_query='api_key', auth_header='bearer')
        with self.assertRaises(ValueError):
            validate_registry(mk_reg([mk_src(probes=[bad])]))

    def test_baostock_missing_vendor_skips_subprocess(self):
        p = {'id': 'bs1', 'label': 'bs', 'category': 'ohlcv', 'transport': 'baostock_worker', 'worker_kind': 'baostock',
             'worker_queries': [{'id': 'q0'}], 'extractor_args': {}, 'expect': {}, 'max_requests': 1}
        wcalls = []
        out = self.run_with(mk_reg([mk_src(probes=[p])]), fetch_fn=lambda *a, **k: (_ for _ in ()).throw(AssertionError('no http')),
                            worker_fn=lambda *a, **k: wcalls.append(1) or (0, b'{}', ''), baostock_vendor=self.tmp / 'missing_vendor')
        self.assertEqual(wcalls, [])
        self.assertEqual(out['summary']['probes_flat'][0]['status'], 'failed_vendor_install')
        verify_batch(self.tmp / 'reg.json', self.home, out['batch'])

    def test_sina_prefetch_worker_pipeline(self):
        p = {'id': 'sk1', 'label': 'sk', 'category': 'ohlcv', 'transport': 'akshare_worker', 'worker_kind': 'sina_klc',
             'prefetch': {'url': 'https://finance.sina.com.cn/klc.js'}, 'extractor_args': {}, 'max_requests': 1,
             'expect': {'full_coverage': True, 'min_rows': 2, 'earliest_on_or_before': '2014-01-01'}}
        def worker(payload, sandbox, timeout_s):
            self.assertTrue(pathlib.Path(payload['file_path']).exists())
            return 0, json.dumps({'ok': True, 'kind': 'sina_klc', 'row_count': 3000, 'min_day': '2013-07-29', 'max_day': '2026-12-25',
                                  'series_sha256': 'cd' * 32, 'series': [['2013-07-29', 1.0, None], ['2026-12-25', 8.0, None]]}).encode(), ''
        fetches = []
        out = self.run_with(mk_reg([mk_src(probes=[p])]),
                            fetch_fn=lambda *a, **k: fetches.append(1) or http_resp(b'var KLC_K2_x="abc"', ctype='application/javascript'),
                            worker_fn=worker)
        self.assertEqual(len(fetches), 1)
        pf = out['summary']['probes_flat'][0]
        self.assertEqual(pf['status'], 'ok')
        self.assertTrue(pf['metrics']['history_depth_verified'])
        b = json.loads((out['dir'] / 'results' / 's1.json').read_text(encoding='utf-8'))['probes'][0]
        self.assertIn(b['prefetch_sha256'], json.loads((out['dir'] / 'manifest.json').read_text(encoding='utf-8'))['blobs'])

    def test_no_private_series_keys_in_results_json(self):
        r = parsers.parse_bytes('json_rows', json.dumps(klines(3)).encode(), {'rows_path': 'data', 'date_key': 'day', 'value_keys': ['close'], 'volume_key': 'vol'}, {})
        self.assertIn('_series', r)
        out = self.run_with(mk_reg([mk_src(probes=[mk_probe()])]))
        for f in (out['dir'] / 'results').glob('*.json'):
            raw = f.read_text(encoding='utf-8')
            self.assertNotIn('_series', raw)
            self.assertNotIn('_series_mem', raw)

    def test_reuse_spec_change_refetches(self):
        reg = mk_reg([mk_src(probes=[mk_probe('p1', params={'a': 1})])])
        reg_path = self.tmp / 'reg.json'
        reg_path.write_text(json.dumps(reg, ensure_ascii=False), encoding='utf-8')
        out1 = run_batch(registry_path=reg_path, root_home=self.home, fetch_fn=lambda *a, **k: http_resp(klines(3)), lock=False)
        # 改规格参数后同 registry 文件（manifest.registry_sha256 需匹配当前文件）→ 不复用旧结果
        reg['sources'][0]['probes'][0]['params'] = {'a': 2}
        reg_path.write_text(json.dumps(reg, ensure_ascii=False), encoding='utf-8')
        calls = []
        out2 = run_batch(registry_path=reg_path, root_home=self.home, reuse_from=out1['batch'],
                         fetch_fn=lambda *a, **k: calls.append(1) or http_resp(klines(3)), lock=False)
        self.assertEqual(len(calls), 1)
        st = json.loads((out2['dir'] / 'results' / 's1.json').read_text(encoding='utf-8'))['probes'][0]['state']
        self.assertEqual(st, 'fresh')

    def test_missing_doc_marker_rejected(self):
        from ms.probe.report import apply_markers
        reg = load_registry(ROOT_DIR / 'configs' / 'data-sources.json')
        summary = {'by_source': {s['id']: {'status_counts_text': '', 'min_day': None, 'max_day': None} for s in reg['sources']},
                   'probes_flat': []}
        with self.assertRaises(ValueError):
            apply_markers('只有文字没有标记块', reg, summary)


    def test_partial_sources_merge_carries_over_others_and_expect_envelope(self):
        s1 = mk_src('s_one', probes=[mk_probe('p1')])
        s2 = mk_src('s_two', probes=[mk_probe('p2', url='https://two.example.com/a')])
        reg = mk_reg([s1, s2])
        reg_path = self._write_reg(reg)
        out1 = run_batch(registry_path=reg_path, root_home=self.home, fetch_fn=lambda *a, **k: http_resp(klines(4)), lock=False)
        # 模拟主批次里 p1 是旧的 envelope_error 但规格后来加了 expect_envelope_error：合并只跑 s_two 时，s_one 也被带入
        s1['probes'][0]['expect']['expect_envelope_error'] = True
        s1['probes'][0]['extractor_args']['not_null_path'] = 'result'
        self._write_reg(reg)
        # 另造只含 s_two 的筛选新批次：s_two 规格未变会走 archive；s_one 属于未选中来源走跨批次保留
        calls = []
        out2 = run_batch(registry_path=reg_path, root_home=self.home, reuse_from=out1['batch'], sources='s_two',
                         fetch_fn=lambda *a, **k: calls.append(1) or http_resp({'data': [{'day': '2026-12-24', 'close': 1, 'vol': 1}]}), lock=False)
        # 旧批次结果 p1 的 spec_sha256 因加了 expect 字段改变 → 跨批次保留分支按旧规格原样保留；现验证新合并批次文件完整可校验
        self.assertEqual(len(calls), 0)
        self.assertEqual(set(out2['summary']['by_source'].keys()), {'s_one', 's_two'})
        self.assertIn('s_one', out2['manifest']['selected_sources'])
        self.assertTrue(verify_batch(reg_path, self.home, out2['batch'])['ok'])

    def test_expect_envelope_error_maps_to_expected_rejection(self):
        p = mk_probe('trap', expect={'expect_envelope_error': True, 'allow_empty': True},
                     eargs={'rows_path': 'result', 'not_null_path': 'result'})
        out = self.run_with(mk_reg([mk_src(probes=[p])]), fetch_fn=lambda *a, **k: http_resp({'result': None, 'total': 0}))
        self.assertEqual(out['summary']['probes_flat'][0]['status'], 'expected_rejection')
        b = json.loads((out['dir'] / 'results' / 's1.json').read_text(encoding='utf-8'))['probes'][0]
        self.assertEqual(b['status'], 'expected_rejection')
        self.assertIn('按预期检出', b['message'])


    def test_summary_matrix_license_direction(self):
        from ms.probe.report import render_markers
        s_true = mk_src('lic_true', probes=[])
        s_true['license']['redistribution_allowed'] = True
        s_false = mk_src('lic_false', probes=[])
        s_false['license']['redistribution_allowed'] = False
        reg = mk_reg([s_true, s_false])
        summary = {
            'by_source': {k: {'status_counts_text': '文档调研', 'min_day': None, 'max_day': None} for k in ('lic_true', 'lic_false')},
            'probes_flat': [],
        }
        blocks = render_markers(reg, summary)
        lines = [l for l in blocks['SUMMARY_MATRIX'].splitlines() if l.startswith('| lic_')]
        self.assertIn('允许', lines[0])
        self.assertNotIn('禁止', lines[0])
        self.assertIn('禁止', lines[1])
        self.assertNotIn('允许', lines[1])


if __name__ == '__main__':
    unittest.main()
