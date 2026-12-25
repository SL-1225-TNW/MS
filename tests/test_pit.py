"""M2 ms.pit 离线单元测试：禁 socket、隔离 .env，验证 PIT 契约与 M1 第 8 节十组验收逻辑。"""
from __future__ import annotations

import copy
import json
import os
import shutil
import socket
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ms.pit import store as store_mod
from ms.pit.audit import acceptance_suite, rebuild_to_db, verify_db_invariants, verify_release
from ms.pit.blobs import write_blob
from ms.pit.builder import build_from_manifest
from ms.pit.ingest import (collect_announcement_pages, compact_pdf_text, is_dividend_candidate_title,
                           is_split_candidate_title, parse_baostock_payload, parse_csi_index_perf,
                           parse_dividend_pdf, parse_fred_vintagedates, parse_fred_wide_changes,
                           parse_split_pdf, parse_sse_dayk)
from ms.pit.schema import ALL_TABLES, APPEND_ONLY_TABLES, SCHEMA_VERSION
from ms.pit.store import PitStore
from ms.pit.timeutil import (_us_dst_fallback_offset_min, assert_day, cn_bar_times, epoch,
                             explicit_times, local_wall_time, parse_instant)


def jbytes(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False).encode('utf-8')


def sse_dayk_payload(code: str, rows: list[list]) -> bytes:
    return jbytes({'code': code, 'total': len(rows), 'begin': 0, 'end': len(rows), 'kline': rows})


def day_int(iso: str) -> int:
    return int(iso.replace('-', ''))


def ymd_cn(iso: str) -> str:
    y, m, d = iso.split('-')
    return f'{int(y)}年{int(m)}月{int(d)}日'


def div_text(record_day='2026-11-30', ex_day='2026-12-01', pay_day='2026-12-05', cash10='0.520') -> bytes:
    # 包含章节标题与括号注释，模拟真实 PDF 布局（验证不误取标题后其他字段日期）
    txt = (f'收益分配公告 （一）权益登记日 除息日 发放日 本次分红方案（单位：元/10份基金份额）{cash10} '
           f'二、与分红相关的其他信息 权益登记日 {ymd_cn(record_day)} 除息日 {ymd_cn(ex_day)} '
           f'现金红利发放日 {ymd_cn(pay_day)} 权益登记日下午交易所交易结束后登记在册持有人。')
    return txt.encode('utf-8')


class PitTestBase(unittest.TestCase):
    def setUp(self):
        self._s1 = mock.patch.object(socket, 'socket', side_effect=AssertionError('禁止测试联网'))
        self._s2 = mock.patch.object(socket, 'create_connection', side_effect=AssertionError('禁止测试联网'))
        self._s1.start()
        self._s2.start()
        self.addCleanup(self._s1.stop)
        self.addCleanup(self._s2.stop)
        self._env = mock.patch.dict(os.environ, {}, clear=True)
        self._env.start()
        self.addCleanup(self._env.stop)
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.tmp = Path(self._td.name)

    def open_store(self, path):
        st = PitStore(path, readonly=False)
        self.addCleanup(st.close)
        return st


# ---------------- 纯时间与解析函数测试 ----------------

class TestTimeAndParsers(PitTestBase):
    def test_strict_tz_and_day_validation(self):
        with self.assertRaises(ValueError):
            parse_instant('2026-12-25T18:00:00')
        with self.assertRaises(ValueError):
            parse_instant('2026-12-25')
        self.assertEqual(epoch('2026-12-25T06:03:00+08:00'), epoch('2026-12-24T22:03:00Z'))
        with self.assertRaises(ValueError):
            assert_day('2026-02-29')
        self.assertEqual(assert_day('2028-02-29'), '2028-02-29')

    def test_explicit_times_order_and_basis(self):
        with self.assertRaises(ValueError):
            explicit_times('2026-01-05T18:00:00+08:00', '2026-01-05T09:00:00+08:00', 'official_release')
        with self.assertRaises(ValueError):
            explicit_times('2026-01-05T10:00:00+08:00', '2026-01-05T11:00:00+08:00', 'unknown_basis')

    def test_us_chicago_dst_and_fallback(self):
        _, iso_w, off_w = local_wall_time('2026-12-24', '16:03', 'America/Chicago')
        self.assertEqual((iso_w, off_w), ('2026-12-24T16:03:00-06:00', -360))
        self.assertEqual(epoch(iso_w), epoch('2026-12-25T06:03:00+08:00'))
        _, iso_s, off_s = local_wall_time('2026-07-15', '16:03', 'America/Chicago')
        self.assertEqual((iso_s, off_s), ('2026-07-15T16:03:00-05:00', -300))
        from datetime import datetime
        self.assertEqual(_us_dst_fallback_offset_min('America/Chicago', datetime(2026, 3, 7, 16, 3)), -360)
        self.assertEqual(_us_dst_fallback_offset_min('America/Chicago', datetime(2026, 3, 9, 16, 3)), -300)
        self.assertEqual(_us_dst_fallback_offset_min('America/New_York', datetime(2026, 1, 15, 9, 30)), -300)
        self.assertEqual(_us_dst_fallback_offset_min('America/New_York', datetime(2026, 7, 15, 9, 30)), -240)

    def test_cn_bar_times_exchange_rule_not_capture_time(self):
        t = cn_bar_times('2026-12-25')
        self.assertEqual(t['announced_at'], '2026-12-25T15:00:00+08:00')
        self.assertEqual(t['available_at'], '2026-12-25T18:00:00+08:00')
        self.assertEqual(t['availability_basis'], 'exchange_rule')

    def test_sse_dayk_parser_and_truncation_guard(self):
        rows = [
            [20200114, 2.0, 2.1, 1.9, 2.05, 10000, 20500],
            [20200115, 2.05, 2.05, 2.05, 2.05, 0, 0],  # 零成交平值
            [20200118, 2.05, 2.1, 2.0, 2.1, 5000, 10250],  # 非交易日周六 -> 隔离
        ]
        raw = sse_dayk_payload('510050', rows)
        bars, q = parse_sse_dayk(raw, ticker='sh510050', code='510050', publish_day='2005-04-08',
                                 captured_at='2026-12-25T23:00:00+08:00', source_id='sse_official', agency='sse',
                                 blob_sha256='a' * 64, open_days={'2020-01-14', '2020-01-15'})
        self.assertEqual(len(bars), 2)
        self.assertEqual(bars[0]['trade_status'], 'normal')
        self.assertEqual(bars[1]['quality_flag'], 'suspicious_flat_zero')
        self.assertEqual(bars[1]['trade_status'], 'unknown')
        self.assertEqual(len(q), 1)
        self.assertEqual(q[0]['category'], 'non_trading_day')
        self.assertEqual(q[0]['day'], '2020-01-18')
        self.assertTrue(all(b['volume'] > 0 for b in bars if b['trade_status'] == 'normal'))

        # 截断：声明 total=500 却只给 2 行
        bad = jbytes({'code': '510050', 'total': 500, 'begin': 0, 'end': 2, 'kline': rows[:2]})
        with self.assertRaises(ValueError):
            parse_sse_dayk(bad, ticker='sh510050', code='510050', publish_day=None,
                           captured_at='2026-12-25T23:00:00+08:00', source_id='sse_official', agency='sse',
                           blob_sha256='b' * 64, open_days={'2020-01-14'})

    def test_csi_parser_pseudo_first_row_and_base_day_none_ohlc(self):
        obj = {'code': '200', 'data': [
            {'indexCode': '000990', 'tradeDate': '20050101', 'open': 996.55, 'high': 996.55, 'low': 984.41,
             'close': 984.82, 'tradingVol': 35633410.0, 'tradingValue': 2.13},
            {'indexCode': '000990', 'tradeDate': '20050104', 'open': 996.55, 'high': 996.55, 'low': 984.41,
             'close': 984.82, 'tradingVol': 35633410.0, 'tradingValue': 2.13},
            {'indexCode': '000990', 'tradeDate': '20050105', 'open': None, 'high': None, 'low': None,
             'close': 990.0, 'tradingVol': 1.0, 'tradingValue': 0.01},
        ]}
        bars, q = parse_csi_index_perf(jbytes(obj), ticker='sh000990', code='000990', publish_day='2004-01-01',
                                       captured_at='2026-12-25T23:00:00+08:00', source_id='csindex_official',
                                       agency='csindex', blob_sha256='c' * 64,
                                       open_days={'2005-01-04', '2005-01-05'})
        self.assertEqual(len(bars), 1)
        self.assertEqual(bars[0]['day'], '2005-01-04')
        self.assertAlmostEqual(bars[0]['amount'], 2.13e8)
        self.assertEqual({x['category'] for x in q}, {'non_trading_day', 'incomplete_ohlc'})

        # 指数代码不匹配立即拒绝，绝不混入
        obj['data'][1]['indexCode'] = '000300'
        with self.assertRaises(ValueError):
            parse_csi_index_perf(jbytes(obj), ticker='sh000990', code='000990', publish_day=None,
                                 captured_at='2026-12-25T23:00:00+08:00', source_id='csindex_official',
                                 agency='csindex', blob_sha256='c' * 64, open_days={'2005-01-04'})

    def test_baostock_halt_rows_zero_volume(self):
        payload = {'kind': 'baostock_raw', 'queries': [{
            'code': 'sh.510500', 'error_code': '0',
            'fields': ['date', 'open', 'high', 'low', 'close', 'volume', 'amount', 'tradestatus'],
            'rows': [['2015-04-13', '2.2430', '2.2430', '2.2430', '2.2430', '0', '0.0000', '0'],
                     ['2015-04-15', '8.1000', '8.2000', '8.0000', '8.1500', '123456', '1000000.5', '1']],
        }]}
        bars, q = parse_baostock_payload(jbytes(payload), ticker='sh510500', captured_at='2026-12-25T23:00:00+08:00',
                                         source_id='baostock', agency='baostock', blob_sha256='d' * 64,
                                         open_days={'2015-04-13', '2015-04-15'})
        self.assertEqual(q, [])
        self.assertEqual(bars[0]['trade_status'], 'halt')
        self.assertEqual(bars[0]['volume'], 0.0)
        self.assertEqual(bars[0]['amount'], 0.0)
        self.assertEqual(bars[1]['trade_status'], 'normal')

    def test_fred_wide_changes_sparse_delta_and_missing(self):
        s_meta = {'timezone': 'America/Chicago', 'release_time_local': '16:03', 'units': 'lin',
                  'default_availability_basis': 'official_release', 'value_kind': 'level'}
        obj = {'observations': [
            {'date': '2025-01-01', 'INDPRO_20250318': '103.435', 'INDPRO_20250416': '103.3418'},
            {'date': '2025-02-01', 'INDPRO_20250318': '.'},  # '.' 显式缺失，20250416 未修订（缺列）
            {'date': '2025-03-01', 'INDPRO_20250416': '103.8892'},
        ]}
        # 注意宽表列名应匹配 series_id
        s_meta2 = dict(s_meta)
        rows = parse_fred_wide_changes(jbytes(obj), series_id='INDPRO', series_meta=s_meta2,
                                       captured_at='2026-12-25T23:00:00+08:00', source_id='fred_api',
                                       agency='board_gov', blob_sha256='e' * 64)
        by_key = {(r['effective_day'], r['vintage_day']): r for r in rows}
        self.assertEqual(len(rows), 4)
        # 显式断言具体键
        self.assertEqual(by_key[('2025-01-01', '2025-03-18')]['value'], 103.435)
        self.assertIsNone(by_key[('2025-02-01', '2025-03-18')]['value'])
        self.assertEqual(by_key[('2025-02-01', '2025-03-18')]['missing_raw'], '.')
        self.assertEqual(by_key[('2025-03-01', '2025-04-16')]['value'], 103.8892)
        # 2025-03-18 16:03 CDT? 3月18日已进入夏令时 UTC-5 -> 北京 2025-03-19 05:03
        self.assertEqual(by_key[('2025-01-01', '2025-03-18')]['available_at'], '2025-03-18T16:03:00-05:00')

    def test_dividend_and_split_pdf_text_parsers(self):
        t1 = compact_pdf_text(div_text().decode('utf-8'))
        d = parse_dividend_pdf(t1)
        self.assertEqual(d['record_day'], '2026-11-30')
        self.assertEqual(d['official_ex_day'], '2026-12-01')
        self.assertEqual(d['pay_day'], '2026-12-05')
        self.assertAlmostEqual(d['cash_per_share'], 0.052, places=8)
        self.assertTrue(d['cash_complete'])

        self.assertTrue(is_dividend_candidate_title('上证50交易型开放式指数证券投资基金利润分配公告'))
        self.assertTrue(is_dividend_candidate_title('上证50交易型开放式指数证券投资基金收益分配公告'))
        self.assertFalse(is_dividend_candidate_title('上证50ETF2025年收益分配方案提示性公告'))
        self.assertFalse(is_dividend_candidate_title('上证50ETF2025年年度报告'))

        impl_2015 = ('关于中证500交易型开放式指数证券投资基金实施基金份额折算及相关业务安排的公告'
                     '一、基金份额的折算（一）权益登记日、份额折算日（除权日）'
                     '权益登记日（T日）：2015年4月13日。份额折算日（除权日、T+1日）：2015年4月14日。'
                     '（三）折算比例假设权益登记日中证500指数收盘点位为I，折算比例的计算公式为：折算比例=(X/Y)÷(I/1000)，以四舍五入的方法保留小数点后8位。')
        s1 = parse_split_pdf(compact_pdf_text(impl_2015))
        self.assertIsNone(s1['ratio'])  # 实施公告只有公式，比例未知
        self.assertEqual(s1['record_day'], '2015-04-13')
        self.assertEqual(s1['official_ex_day'], '2015-04-14')
        self.assertFalse(s1['cash_complete'])

        res_2015 = ('关于中证500交易型开放式指数证券投资基金份额折算结果及恢复交易和申购赎回公告'
                    '以2015年4月13日为权益登记日实施了基金份额折算。一、折算结果权益登记日当日，中证500指数收盘值为8122.893点，'
                    '根据基金份额折算公式，基金份额折算比例为0.28032483，折算后基金份额总额为831,467,244份，并于2015年4月14日完成了变更登记。')
        s2 = parse_split_pdf(compact_pdf_text(res_2015))
        self.assertAlmostEqual(s2['ratio'], 0.28032483, places=10)
        self.assertEqual(s2['record_day'], '2015-04-13')
        self.assertTrue(s2['cash_complete'])

        res_2022 = ('关于中证500交易型开放式指数证券投资基金基金份额拆分结果的公告'
                    '本基金本次基金份额拆分比例为1.14539。份额拆分日（2022年8月26日）日终，中国证券登记结算有限责任公司根据基金管理人的委托，按照上述比例进行拆分。')
        s3 = parse_split_pdf(compact_pdf_text(res_2022))
        self.assertAlmostEqual(s3['ratio'], 1.14539, places=8)
        self.assertEqual(s3['official_ex_day'], '2022-08-26')

    def test_announcement_pagination_and_code_mismatch(self):
        def page_obj(tot, rows):
            return (jbytes({'pageHelp': {'total': tot, 'data': rows}}), '2026-12-25T23:00:00+08:00')
        rows1 = [{'SECURITY_CODE': '510050', 'TITLE': 't', 'SSEDATE': '2026-11-25', 'URL': f'/u/{i}.pdf'} for i in range(30)]
        p1raw = jbytes({'pageHelp': {'total': 50, 'data': rows1}})
        rows2 = [{'SECURITY_CODE': '510050', 'TITLE': 't2', 'SSEDATE': '2026-11-26', 'URL': f'/u/{i}.pdf'} for i in range(30, 50)]
        p2raw = jbytes({'pageHelp': {'total': 50, 'data': rows2}})
        anns = collect_announcement_pages([( 'a' * 64, p1raw), ('b' * 64, p2raw)], expected_code='510050')
        self.assertEqual(len(anns), 50)
        self.assertEqual(anns[0]['url'], 'https://www.sse.com.cn/u/0.pdf')
        # 少给第二页：total=50 实收 30 -> 拒绝
        with self.assertRaises(ValueError):
            collect_announcement_pages([('a' * 64, p1raw)], expected_code='510050')
        # 混入非目标代码 -> 拒绝
        badp = jbytes({'pageHelp': {'total': 1, 'data': [{'SECURITY_CODE': '510010', 'TITLE': 'x', 'SSEDATE': '2026-11-25', 'URL': '/x.pdf'}]}})
        with self.assertRaises(ValueError):
            collect_announcement_pages([('c' * 64, badp)], expected_code='510050')


# ---------------- mini 完整库构建 + audit/rebuild/验收测试 ----------------

def make_mini_release(base: Path, *, extra_env_secrets: dict | None = None) -> tuple[Path, dict]:
    rel = base / 'mini_release'
    if rel.exists():
        shutil.rmtree(rel)
    blobs_dir = rel / 'blobs'
    blobs_dir.mkdir(parents=True)

    def put(raw: bytes) -> str:
        sha, _s, _h = write_blob(blobs_dir, raw, scrub=False)
        return sha

    # 日历：用 2020-01-01..2020-01-10 加 2026 年末若干天的合成 000001 dayk（仅提取 open_days，价格无关）
    import datetime as _dt
    open_iso = []
    d = _dt.date(2020, 1, 1)
    while d <= _dt.date(2020, 7, 31):
        if d.weekday() < 5:
            open_iso.append(d.isoformat())
        d += _dt.timedelta(days=1)
    # 额外加入 2026-12 若干交易日供 ETF 数据
    d = _dt.date(2026, 11, 1)
    while d <= _dt.date(2026, 12, 25):
        if d.weekday() < 5:
            open_iso.append(d.isoformat())
        d += _dt.timedelta(days=1)
    cal_rows = [[day_int(x), 3000, 3010, 2990, 3005, 1e8, 1e11] for x in open_iso]
    cal_sha = put(sse_dayk_payload('000001', cal_rows))

    sources = [
        {'source_id': 'sse_official', 'name': 'SSE', 'operator': 'SSE', 'agency': 'sse', 'access_mode': 'free_no_key',
         'redistribution_allowed': 0, 'copyright_holder': 'SSE', 'terms_url': 'https://www.sse.com.cn/', 'notes': ''},
        {'source_id': 'csindex_official', 'name': 'CSI', 'operator': 'CSI', 'agency': 'csindex', 'access_mode': 'free_no_key',
         'redistribution_allowed': 0, 'copyright_holder': 'CSI', 'terms_url': 'https://www.csindex.com.cn/', 'notes': ''},
        {'source_id': 'baostock', 'name': 'BaoStock', 'operator': 'BaoStock', 'agency': 'baostock', 'access_mode': 'free_no_key',
         'redistribution_allowed': 0, 'copyright_holder': 'BaoStock', 'terms_url': 'http://baostock.com/', 'notes': ''},
        {'source_id': 'fred_api', 'name': 'FRED', 'operator': 'FRB', 'agency': 'fred_api_host', 'access_mode': 'free_key',
         'redistribution_allowed': 0, 'copyright_holder': 'FRB', 'terms_url': 'https://fred.stlouisfed.org/legal/', 'notes': ''},
    ]

    insts = [
        {'ticker': 'sh510001', 'code': '510001', 'name': '测试ETF', 'kind': 'etf', 'exchange': 'SSE', 'currency': 'CNY',
         'listing_day': None, 'base_day': None, 'publish_day': None, 'classification_scheme': None,
         'scheme_effective_day': None, 'price_source_id': 'sse_official', 'agency': 'sse', 'unit_scale_hint': 1.0},
        {'ticker': 'sh000688', 'code': '000688', 'name': '科创50', 'kind': 'index', 'exchange': 'SSE', 'currency': 'CNY',
         'listing_day': None, 'base_day': None, 'publish_day': '2020-07-23', 'classification_scheme': 'CSI',
         'scheme_effective_day': None, 'price_source_id': 'csindex_official', 'agency': 'csindex', 'unit_scale_hint': 1.0},
        {'ticker': 'sh000990', 'code': '000990', 'name': '全指消费', 'kind': 'index', 'exchange': 'SSE', 'currency': 'CNY',
         'listing_day': None, 'base_day': None, 'publish_day': '2004-01-01', 'classification_scheme': 'CSI',
         'scheme_effective_day': None, 'price_source_id': 'csindex_official', 'agency': 'csindex', 'unit_scale_hint': 1.0},
    ]
    # ETF 在 2020-01-14、15、17 三天正常，16 停牌（BaoStock 提供 halt）
    etf_sse = [[20200114, 10.0, 10.1, 9.9, 10.0, 100000, 1000000],
               [20200115, 10.0, 10.2, 9.9, 10.1, 120000, 1210000],
               [20200117, 9.0, 9.2, 8.9, 9.1, 150000, 1365000]]
    bar_steps = [
        {'kind': 'sse_dayk', 'ticker': 'sh510001', 'source_id': 'sse_official', 'agency': 'sse',
         'blob_sha256': put(sse_dayk_payload('510001', etf_sse)), 'captured_at': '2026-12-25T22:00:00+08:00'},
    ]
    bs_payload = {'kind': 'baostock_raw', 'queries': [{
        'code': 'sh.510001', 'error_code': '0',
        'fields': ['date', 'open', 'high', 'low', 'close', 'volume', 'amount', 'tradestatus'],
        'rows': [['2020-01-16', '9.0500', '9.0500', '9.0500', '9.0500', '0', '0.0000', '0']],
    }]}
    bar_steps.append({'kind': 'baostock', 'ticker': 'sh510001', 'source_id': 'baostock', 'agency': 'baostock',
                      'blob_sha256': put(jbytes(bs_payload)), 'captured_at': '2026-12-25T22:01:00+08:00'})

    info_688 = put(jbytes({'code': '200', 'data': {'indexCode': '000688', 'indexShortNameCn': '科创50',
                                                  'basicDate': '2019-12-31', 'publishDate': '2020-07-23'}}))
    info_990 = put(jbytes({'code': '200', 'data': {'indexCode': '000990', 'indexShortNameCn': '全指消费',
                                                  'basicDate': '2004-01-01', 'publishDate': '2004-01-01'}}))
    csi_info_blobs = {'sh000688': info_688, 'sh000990': info_990}

    perf_688 = {'code': '200', 'data': [
        {'indexCode': '000688', 'tradeDate': '20191231', 'open': None, 'high': None, 'low': None, 'close': 1000.0, 'tradingVol': 1e7, 'tradingValue': 1.0},
        {'indexCode': '000688', 'tradeDate': '20200115', 'open': 1020, 'high': 1030, 'low': 1010, 'close': 1025, 'tradingVol': 1e7, 'tradingValue': 2.0},
        {'indexCode': '000688', 'tradeDate': '20200723', 'open': 1500, 'high': 1510, 'low': 1490, 'close': 1505, 'tradingVol': 1e8, 'tradingValue': 10.0},
    ]}
    perf_990 = {'code': '200', 'data': [
        {'indexCode': '000990', 'tradeDate': '20050101', 'open': 996.55, 'high': 996.55, 'low': 984.41, 'close': 984.82, 'tradingVol': 3.5e7, 'tradingValue': 2.13},
        {'indexCode': '000990', 'tradeDate': '20200115', 'open': 1200, 'high': 1210, 'low': 1190, 'close': 1205, 'tradingVol': 4e7, 'tradingValue': 5.0},
    ]}
    bar_steps.extend([
        {'kind': 'csi_index_perf', 'ticker': 'sh000688', 'source_id': 'csindex_official', 'agency': 'csindex',
         'blob_sha256': put(jbytes(perf_688)), 'captured_at': '2026-12-25T22:02:00+08:00'},
        {'kind': 'csi_index_perf', 'ticker': 'sh000990', 'source_id': 'csindex_official', 'agency': 'csindex',
         'blob_sha256': put(jbytes(perf_990)), 'captured_at': '2026-12-25T22:03:00+08:00'},
    ])
    # 让 2020-01-15..07-23 之间的日历开市日对 CSI 不判 missing 的干扰？mini 对 missing_source_days 不硬卡 0 即可

    # 公告窗口（1 年 1 页）与 PDF 文本：1 笔分红（record_day 2020-01-14 -> ex_day 2020-01-15? normal day 2020-01-15 存在）
    pdf_text = div_text(record_day='2020-01-14', ex_day='2020-01-15', pay_day='2020-01-20', cash10='1.000')
    # 现金每股 = 1.0/10 = 0.1；prev close on 2020-01-14 = 10.0，除息参考 9.9
    sse_ann_url = 'https://www.sse.com.cn/disclosure/fund/announcement/c/new/2020-01-10/510001_div.pdf'
    ann_blob = jbytes({'pageHelp': {'total': 1, 'pageSize': 50, 'data': [
        {'SECURITY_CODE': '510001', 'TITLE': '测试ETF收益分配公告', 'SSEDATE': '2020-01-10', 'URL': sse_ann_url.replace('https://www.sse.com.cn', '')}
    ]}})
    ann_windows = [{'ticker': 'sh510001', 'code': '510001', 'year': 2020,
                    'pages': [{'page_no': 1, 'blob_sha256': put(ann_blob), 'captured_at': '2026-12-25T22:05:00+08:00'}]}]
    psha = put(b'%PDF-1.4\n%fake-mini-pdf-bytes-for-offline-unit-test\n')
    tsha = put(pdf_text)
    pdf_evidence = {sse_ann_url: {'pdf_blob_sha256': psha, 'text_sha256': tsha, 'text_extract_tool': 'unit-test',
                                  'captured_at': '2026-12-25T22:06:00+08:00', 'source_id': 'sse_official', 'agency': 'sse'}}

    # 简单宏观序列（不走 BAA10Y 特检）
    series_meta = [{'series_id': 'TEST_S', 'name': '测试序列', 'source_id': 'fred_api', 'agency': 'board_gov',
                    'timezone': 'America/Chicago', 'frequency': 'daily', 'units': 'lin', 'release_time_local': '16:03',
                    'release_rule_note': 'test', 'vintage_coverage_start': '2014-01-27', 'value_kind': 'level',
                    'default_availability_basis': 'official_release', 'copyright_holder': 'none', 'redistribution_allowed': 0}]
    fred_wide = put(jbytes({'observations': [{'date': '2026-12-20', 'TEST_S_20261221': '1.20', 'TEST_S_20261223': '1.50'}]}))
    macro_steps = [{'series_id': 'TEST_S', 'output_type': '3', 'source_id': 'fred_api', 'agency': 'board_gov',
                    'blob_sha256': fred_wide, 'captured_at': '2026-12-25T22:07:00+08:00'}]

    manifest = {
        'manifest_version': 1, 'schema_version': 1, 'batch': '20990101-000000-minitest', 'asof': '2020-01-20',
        'started_at': '2026-12-25T22:00:00+08:00', 'finished_at': '2026-12-25T22:10:00+08:00',
        'git_commit': '0' * 40, 'python_version': '3.14',
        'sources': sources, 'instruments': insts,
        'calendar': {'market': 'CN', 'source_id': 'sse_official', 'blob_sha256': cal_sha,
                     'captured_at': '2026-12-25T21:59:00+08:00', 'start_day': '2020-01-01', 'index_code': '000001'},
        'csi_info_blobs': csi_info_blobs, 'bar_steps': bar_steps,
        'announcement_windows': ann_windows, 'pdf_evidence': pdf_evidence,
        'series_meta': series_meta, 'series_meta_blobs': {}, 'macro_steps': macro_steps,
        'reference_actions': [{'ticker': 'sh510001', 'kind': '分红', 'record_day': '2020-01-14',
                               'effective': '2020-01-15', 'cash': 0.1, 'ratio': 1.0}],
        'reference_actions_provenance': {'unit_test': True},
        'expected_checks': {
            'require_cross_checked_tickers': ['sh510001'],
            'star50_ticker': 'sh000688',
            'check_alfred_baa10y': False,
            'required_halt_days': {'sh510001': ['2020-01-16']},
            'required_quarantine': [
                {'ticker': 'sh000990', 'day': '2005-01-01', 'category': 'non_trading_day'},
                {'ticker': 'sh000688', 'day': '2019-12-31', 'category': 'incomplete_ohlc'},
            ],
            'required_action_values': [{'ticker': 'sh510001', 'kind': 'cash_dividend', 'ex_day': '2020-01-15', 'cash_per_share': 0.1}],
            'max_missing_source_days': {},
        },
    }
    # 修正 asof：日历仅到 2020-07-31 与 2026-12-25，manifest asof 用 2020-07-31 避免日历范围不一致？calendar 生成到 2020-07-31 与 2026 段，
    # compute_db_quality 在 start_day='2020-01-01' 到 asof 间按日展开并核对 is_open；asof='2020-07-31' 均在范围内即可。
    manifest['asof'] = '2020-07-31'
    q = build_from_manifest(manifest, blobs_dir, rel / 'pit.sqlite')
    (rel / 'quality.json').write_text(json.dumps(q, ensure_ascii=False, indent=2, sort_keys=True), encoding='utf-8')
    (rel / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    return rel, manifest


class TestMiniPipelineAndAudit(PitTestBase):
    def test_mini_build_verify_rebuild_and_acceptance_all_pass(self):
        rel, manifest = make_mini_release(self.tmp)
        res = verify_release(rel, rebuild=True, dotenv_path=self.tmp / 'nonexistent.env')
        self.assertTrue(res['ok'])
        self.assertGreaterEqual(res['acceptance_checks_passed'], 7)
        # 指定 macro 查询验证 FRED 宽表 vintage 顺序切换
        with PitStore(rel / 'pit.sqlite', readonly=True) as st:
            r1 = st.query_as_of('macro', known_at='2026-12-21T16:00:00-06:00', series_ids=['TEST_S'])
            # available_at 是 16:03，16:00 时尚不可见 -> 0 行；16:04 可见 1.20；12-23 16:04 可见 1.50
            self.assertEqual(r1, [])
            r2 = st.query_as_of('macro', known_at='2026-12-21T16:04:00-06:00', series_ids=['TEST_S'])
            self.assertEqual(r2[0]['value'], 1.20)
            # 2026-12-23 16:03 美中（UTC-6）= 北京 2026-12-24 06:03：05:00 仍是旧值，07:00 才是新值
            r3a = st.query_as_of('macro', known_at='2026-12-24T05:00:00+08:00', series_ids=['TEST_S'])
            self.assertEqual(r3a[0]['value'], 1.20)
            r3 = st.query_as_of('macro', known_at='2026-12-24T07:00:00+08:00', series_ids=['TEST_S'])
            self.assertEqual(r3[0]['value'], 1.50)
            # 原始日线行数：3 SSE normal + 1 BaoStock halt = 4；tradable_bars 3
            all_b = st.query_as_of('bars', known_at='2026-12-25T18:00:00+08:00', tickers=['sh510001'])
            self.assertEqual(len(all_b), 4)
            tr_b = st.query_as_of('tradable_bars', known_at='2026-12-25T18:00:00+08:00', tickers=['sh510001'])
            self.assertEqual(len(tr_b), 3)
            # 分红复权：ex_day 2020-01-15 close 10.1，prev close 10.0，cash 0.1 -> tr_gross=(10.1+0.1)/10=1.02
            adj = st.query_adjusted_bars('sh510001', '2020-01-14', '2020-01-17', known_at='2020-01-20T18:00:00+08:00')
            d15 = [r for r in adj if r['day'] == '2020-01-15'][0]
            self.assertAlmostEqual(d15['tr_gross'], (10.1 + 0.1) / 10.0, places=12)
            self.assertAlmostEqual(d15['adj_factor'], 10.0 / (10.0 - 0.1), places=12)
            self.assertAlmostEqual(d15['close_raw'], 10.1, places=12)

    def test_rebuild_cli_refuses_release_dir(self):
        from ms.pit.__main__ import main
        rel, _ = make_mini_release(self.tmp)
        home = rel.parent
        # 手动构造 home/releases/<batch> 结构以模拟正式布局
        h2 = self.tmp / 'fakehome'
        dst = h2 / 'releases' / '20990101-000000-minitest'
        shutil.copytree(rel, dst)
        with self.assertRaises(SystemExit):
            main(['rebuild', '--home', str(h2), '--batch', '20990101-000000-minitest', '--out', str(dst / 'out.sqlite')])

    def test_tamper_blob_detected_and_rebuild_offline(self):
        rel, _ = make_mini_release(self.tmp)
        # 1) 篡改 blob 字节 -> SHA 不符 -> verify 抛错
        p = rel / 'blobs'
        victim = sorted(p.iterdir())[0]
        orig = victim.read_bytes()
        try:
            victim.write_bytes(orig + b'tamper')
            with self.assertRaises(Exception):
                verify_release(rel, rebuild=True, dotenv_path=self.tmp / 'no.env')
        finally:
            victim.write_bytes(orig)
        # 原库未受影响，verify 再次通过
        verify_release(rel, rebuild=False, dotenv_path=self.tmp / 'no.env')

    def test_tamper_db_value_caught_even_if_trigger_dropped(self):
        rel, _ = make_mini_release(self.tmp)
        # 模拟恶意篡改者先 DROP TRIGGER 再改值：verify 的触发器缺失检查 / rebuild 行哈希比对必须拦截
        con = sqlite3.connect(str(rel / 'pit.sqlite'))
        try:
            con.execute('DROP TRIGGER raw_bars_no_update')
            con.execute('UPDATE raw_bars SET close = high WHERE ticker = ?', ('sh510001',))
            con.commit()
        finally:
            con.close()
        with self.assertRaises(AssertionError):
            verify_release(rel, rebuild=True, dotenv_path=self.tmp / 'no.env')

    def test_tamper_quality_json_detected(self):
        rel, _ = make_mini_release(self.tmp)
        qp = rel / 'quality.json'
        q = json.loads(qp.read_text(encoding='utf-8'))
        first_t = sorted(q['db_quality']['per_instrument'].keys())[0]
        q['db_quality']['per_instrument'][first_t]['missing_source_days'] += 99
        qp.write_text(json.dumps(q, ensure_ascii=False, indent=2, sort_keys=True), encoding='utf-8')
        with self.assertRaises(AssertionError):
            verify_release(rel, rebuild=False, dotenv_path=self.tmp / 'no.env')

    def test_orphan_blob_and_secret_leak_detected(self):
        rel, _ = make_mini_release(self.tmp)
        # 孤儿 blob
        (rel / 'blobs' / 'orphan_file').write_bytes(b'unreferenced')
        with self.assertRaises(Exception):
            rebuild_to_db(rel, self.tmp / 'rb.sqlite')
        (rel / 'blobs' / 'orphan_file').unlink()
        # 模拟 key 意外泄漏到 manifest（由扫描器用 extra_secrets 捕获）
        secret = 'SECRETKEYABCDEF1234567890XYZ'
        mf = rel / 'manifest.json'
        mtxt = mf.read_text(encoding='utf-8')
        mf.write_text(mtxt.replace('"mini_release"', f'"{secret}"', 1) if 'mini_release' in mtxt else mtxt + f'\n{secret}', encoding='utf-8')
        # JSON 合法性若破坏会抛 JSONDecodeError；保持合法 JSON 尾部附加字段测试：
        if True:
            m = json.loads(mtxt)
            m['leak_test_note'] = secret
            mf.write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding='utf-8')
        with self.assertRaises(AssertionError) as ctx:
            verify_release(rel, rebuild=False, dotenv_path=self.tmp / 'no.env', extra_secrets={'FRED_API_KEY': secret})
        self.assertIn('泄漏', str(ctx.exception))

    def test_unmatched_reference_blocks_publish_verification(self):
        rel, manifest = make_mini_release(self.tmp)
        manifest['reference_actions'].append({'ticker': 'sh510001', 'kind': '分红', 'record_day': '2020-06-01',
                                              'effective': '2020-06-02', 'cash': 0.2, 'ratio': 1.0})
        # 重算构建使 unmatched_reference_actions 非空
        (rel / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
        q = build_from_manifest(manifest, rel / 'blobs', rel / 'pit.sqlite')
        (rel / 'quality.json').write_text(json.dumps(q, ensure_ascii=False, indent=2, sort_keys=True), encoding='utf-8')
        with self.assertRaises(AssertionError) as ctx:
            verify_release(rel, rebuild=False, dotenv_path=self.tmp / 'no.env')
        self.assertIn('item2_corporate_action_pdf_chain_and_vintage', str(ctx.exception))


# ---------------- 触发器、只读连接与约束补充测试 ----------------

class TestStoreConstraints(PitTestBase):
    def test_readonly_connection_blocks_raw_sql_and_append_triggers(self):
        rel, _ = make_mini_release(self.tmp)
        db = rel / 'pit.sqlite'
        ro = PitStore(db, readonly=True)
        self.addCleanup(ro.close)
        with self.assertRaises(sqlite3.OperationalError):
            ro._con.execute("DELETE FROM calendar")
        ro.close()
        rw = PitStore(db, readonly=False)
        try:
            trig_names = {r[0] for r in rw._con.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall()}
            for t in APPEND_ONLY_TABLES:
                self.assertIn(f'{t}_no_update', trig_names)
                self.assertIn(f'{t}_no_delete', trig_names)
            tested = 0
            for t in APPEND_ONLY_TABLES:
                cnt = rw._con.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0]
                if cnt == 0:
                    continue
                tested += 1
                for op in (f'UPDATE {t} SET rowid=rowid', f'DELETE FROM {t} WHERE rowid IN (SELECT rowid FROM {t} LIMIT 1)'):
                    with self.assertRaises(sqlite3.IntegrityError, msg=f'{t}: {op}'):
                        rw._con.execute(op)
                    rw._con.rollback()
            self.assertGreaterEqual(tested, 4)
        finally:
            rw.close()

    def test_fk_and_insert_or_replace_forbidden(self):
        st = PitStore.create(self.tmp / 't.sqlite')
        self.addCleanup(st.close)
        # 违反外键的 bar（未知 ticker / 未知 source / 未知 blob）
        t = cn_bar_times('2026-01-05')
        row = {'ticker': 'NO_SUCH', 'day': '2026-01-05', 'open': 1, 'high': 1, 'low': 1, 'close': 1, 'volume': 1,
               'amount': 1, 'trade_status': 'normal', 'adjustment': 'raw', 'backfilled': 0, 'quality_flag': 'ok',
               'revision_seq': 1, **t, 'captured_at': '2026-01-05T18:00:00+08:00', 'source_id': 'NO_SRC', 'agency': 'x',
               'blob_sha256': 'a' * 64}
        with self.assertRaises(sqlite3.IntegrityError):
            st.insert_rows('raw_bars', [row])
        # 源码中严禁出现 INSERT OR REPLACE / ON CONFLICT
        import inspect
        src = inspect.getsource(store_mod.PitStore.insert_rows)
        code_only = '\n'.join(l for l in src.splitlines() if not l.strip().startswith('#'))
        self.assertNotIn('INSERT OR REPLACE', code_only)
        self.assertNotIn('ON CONFLICT', code_only)


class TestCliOfflineCommands(PitTestBase):
    def test_rebuild_cli_writes_only_outside_releases_and_matches_rows(self):
        from ms.pit.__main__ import main
        rel, _ = make_mini_release(self.tmp)
        h2 = self.tmp / 'fakehome'
        dst = h2 / 'releases' / '20990101-000000-minitest'
        shutil.copytree(rel, dst)
        out_db = self.tmp / 'out_rebuilt.sqlite'
        import io as _io
        from contextlib import redirect_stdout as _rs
        with _rs(_io.StringIO()):
            rc = main(['rebuild', '--home', str(h2), '--batch', '20990101-000000-minitest', '--out', str(out_db)])
        self.assertEqual(rc, 0)
        self.assertTrue(out_db.exists())
        s1, s2 = PitStore(rel / 'pit.sqlite', readonly=True), PitStore(out_db, readonly=True)
        try:
            from ms.pit.builder import table_hashes
            self.assertEqual(table_hashes(s1._con), table_hashes(s2._con))
        finally:
            s1.close()
            s2.close()

    def test_publish_staging_cli_offline_publish_and_immutable_release(self):
        from ms.pit.__main__ import main
        import io
        from contextlib import redirect_stdout
        home = self.tmp / 'pithome'
        staging = home / '_staging' / '20990101-000000-minitest'
        staging.parent.mkdir(parents=True)
        # 先在别的目录造 mini release 再搬成 staging 布局
        tmp_rel, manifest = make_mini_release(self.tmp / 'seed')
        shutil.move(str(tmp_rel), str(staging))
        with redirect_stdout(io.StringIO()):
            rc = main(['publish-staging', '--dir', str(staging), '--home', str(home)])
        self.assertEqual(rc, 0)
        cur = json.loads((home / 'current.json').read_text(encoding='utf-8'))
        self.assertEqual(cur['batch'], manifest['batch'])
        published = home / 'releases' / manifest['batch']
        self.assertTrue((published / 'pit.sqlite').exists())
        # 再尝试发布同名批次被拒绝（不可变发布原则）
        with self.assertRaises((ValueError, FileExistsError)):
            from ms.pit.online import publish_staging
            publish_staging(published, home=home)  # staging == rel_dir 或目标已存在均拒绝

    def test_cli_query_requires_known_at_argument(self):
        from ms.pit.__main__ import main
        with self.assertRaises(SystemExit):
            main(['query', '--dataset', 'bars', '--tickers', 'sh510050'])  # 缺 --known-at


if __name__ == '__main__':
    unittest.main()
