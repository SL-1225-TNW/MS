"""M3 回测引擎离线单元测试：覆盖 PIT 等价性、T+1 成交、分红折算、停牌/涨跌停拦截、成本守恒与篡改检测。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from ms.backtest.audit import audit_result, compute_metrics
from ms.backtest.engine import BacktestConfig, PitBacktestData, run_backtest
from ms.pit.store import PitStore
from ms.pit.timeutil import epoch


def _make_mini_pit(tmp_dir: Path) -> Path:
    db_path = tmp_dir / 'pit.sqlite'
    st = PitStore.create(db_path)
    try:
        st.insert_rows('blobs', [
            {
                'sha256': 'a' * 64,
                'size_bytes': 10,
                'media_type': 'application/json',
                'role': 'test',
                'created_at': '2026-12-25T20:00:00+08:00',
            }
        ])
        st.insert_rows('sources', [
            {
                'source_id': 'sse_dayk',
                'name': 'SSE',
                'operator': 'SSE',
                'agency': 'sse',
                'access_mode': 'http',
                'redistribution_allowed': 0,
                'copyright_holder': 'SSE',
                'terms_url': None,
                'notes': '',
            },
            {
                'source_id': 'fred_api',
                'name': 'FRED',
                'operator': 'FRB St Louis',
                'agency': 'fred',
                'access_mode': 'api',
                'redistribution_allowed': 0,
                'copyright_holder': 'Moodys',
                'terms_url': None,
                'notes': '',
            },
        ])
        st.insert_rows('instruments', [
            {
                'ticker': 'sh510300',
                'code': '510300',
                'name': '沪深300ETF',
                'kind': 'etf',
                'exchange': 'SSE',
                'currency': 'CNY',
                'listing_day': '2024-01-02',
                'base_day': None,
                'publish_day': None,
                'classification_scheme': None,
                'scheme_effective_day': None,
                'price_source_id': 'sse_dayk',
                'agency': 'sse',
                'unit_scale_hint': 1.0,
            }
        ])
        st.insert_rows('series_meta', [
            {
                'series_id': 'BAA10Y',
                'name': 'BAA10Y',
                'source_id': 'fred_api',
                'agency': 'fred',
                'timezone': 'America/Chicago',
                'frequency': 'daily',
                'units': 'pct',
                'release_time_local': '16:03',
                'release_rule_note': 'D+1 16:03 CST/CDT',
                'vintage_coverage_start': '2014-01-27',
                'value_kind': 'level',
                'default_availability_basis': 'official_release',
                'copyright_holder': 'Moodys',
                'redistribution_allowed': 0,
            }
        ])
        cal_days = ['2024-01-02', '2024-01-03', '2024-01-04', '2024-01-05', '2024-01-08', '2024-01-09']
        st.insert_rows('calendar', [
            {'market': 'SSE', 'day': d, 'is_open': 1, 'note': '', 'source_id': 'sse_dayk'}
            for d in cal_days
        ])
        bars = [
            ('2024-01-02', 10.0, 10.2, 9.9, 10.0, 1000.0, 10000.0, 'normal'),
            ('2024-01-03', 10.0, 10.5, 9.9, 10.2, 1000.0, 10200.0, 'normal'),
            ('2024-01-04', 10.2, 10.2, 10.2, 10.2, 0.0, 0.0, 'halt'),
            ('2024-01-05', 10.0, 10.4, 9.9, 10.2, 1000.0, 10200.0, 'normal'),
            ('2024-01-08', 11.3, 11.3, 10.5, 11.0, 1000.0, 11000.0, 'normal'),
            ('2024-01-09', 5.5, 5.8, 5.4, 5.6, 2000.0, 11200.0, 'normal'),
        ]
        st.insert_rows('raw_bars', [
            {
                'ticker': 'sh510300',
                'day': d,
                'open': o, 'high': h, 'low': l, 'close': c,
                'volume': v, 'amount': amt,
                'trade_status': stt,
                'adjustment': 'raw',
                'backfilled': 0,
                'quality_flag': 'ok',
                'revision_seq': 1,
                'announced_at': f'{d}T15:00:00+08:00',
                'available_at': f'{d}T15:00:00+08:00',
                'announced_ts': epoch(f'{d}T15:00:00+08:00'),
                'available_ts': epoch(f'{d}T15:00:00+08:00'),
                'utc_offset_minutes': 480,
                'captured_at': '2026-12-25T20:00:00+08:00',
                'availability_basis': 'exchange_rule',
                'source_id': 'sse_dayk',
                'agency': 'sse',
                'blob_sha256': 'a' * 64,
            }
            for d, o, h, l, c, v, amt, stt in bars
        ])
        st.insert_rows('corporate_actions', [
            {
                'action_group': 'div_20240105',
                'ticker': 'sh510300',
                'kind': 'cash_dividend',
                'revision_seq': 1,
                'record_day': '2024-01-04',
                'official_ex_day': '2024-01-05',
                'ex_day': '2024-01-05',
                'pay_day': '2024-01-08',
                'cash_per_share': 0.20,
                'ratio': 1.0,
                'terms_complete': 1,
                'announced_at': '2024-01-03T00:00:00+08:00',
                'announced_ts': epoch('2024-01-03T00:00:00+08:00'),
                'available_at': '2024-01-03T09:30:00+08:00',
                'available_ts': epoch('2024-01-03T09:30:00+08:00'),
                'announcement_time_precision': 'date',
                'availability_basis': 'conservative_rule',
                'announcement_url': 'https://example.com/div.pdf',
                'announcement_sha256': 'a' * 64,
                'text_sha256': 'a' * 64,
                'text_extract_tool': 'test',
                'verification_status': 'pdf_only',
                'include_in_pit_default': 1,
                'captured_at': '2026-12-25T20:00:00+08:00',
                'source_id': 'sse_dayk',
                'agency': 'sse',
            },
            {
                'action_group': 'split_20240109',
                'ticker': 'sh510300',
                'kind': 'split',
                'revision_seq': 1,
                'record_day': '2024-01-08',
                'official_ex_day': '2024-01-09',
                'ex_day': '2024-01-09',
                'pay_day': None,
                'cash_per_share': 0.0,
                'ratio': 2.0,
                'terms_complete': 1,
                'announced_at': '2024-01-08T00:00:00+08:00',
                'announced_ts': epoch('2024-01-08T00:00:00+08:00'),
                'available_at': '2024-01-08T09:30:00+08:00',
                'available_ts': epoch('2024-01-08T09:30:00+08:00'),
                'announcement_time_precision': 'date',
                'availability_basis': 'conservative_rule',
                'announcement_url': 'https://example.com/split.pdf',
                'announcement_sha256': 'a' * 64,
                'text_sha256': 'a' * 64,
                'text_extract_tool': 'test',
                'verification_status': 'pdf_only',
                'include_in_pit_default': 1,
                'captured_at': '2026-12-25T20:00:00+08:00',
                'source_id': 'sse_dayk',
                'agency': 'sse',
            },
        ])
        st.insert_rows('macro_vintages', [
            {
                'series_id': 'BAA10Y',
                'effective_day': '2024-01-02',
                'value': 1.85,
                'missing_raw': None,
                'vintage_day': '2024-01-03',
                'realtime_start': '2024-01-03',
                'realtime_end': '9999-12-31',
                'revision_seq': 1,
                'announced_at': '2024-01-03T16:03:00-06:00',
                'announced_ts': epoch('2024-01-03T16:03:00-06:00'),
                'available_at': '2024-01-03T16:03:00-06:00',
                'available_ts': epoch('2024-01-03T16:03:00-06:00'),
                'utc_offset_minutes': -360,
                'captured_at': '2026-12-25T20:00:00+08:00',
                'availability_basis': 'official_release',
                'output_type': '3',
                'units': 'lin',
                'value_kind': 'level',
                'source_id': 'fred_api',
                'agency': 'fred',
                'blob_sha256': 'a' * 64,
            }
        ])
    finally:
        st.close()
    return db_path


class BacktestTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = _make_mini_pit(Path(self._tmp.name))

    def tearDown(self):
        self._tmp.cleanup()

    def test_pit_view_matches_store_and_blocks_future_macro(self):
        with PitStore(self.db_path, readonly=True) as st:
            data = PitBacktestData(st, 'sh510300', end_day='2024-01-09', macro_series=('BAA10Y',))
            self.assertEqual(data.macro('BAA10Y', known_at='2024-01-03T15:00:00+08:00'), [])
            self.assertEqual(st.query_as_of('macro', known_at='2024-01-03T15:00:00+08:00', series_ids=['BAA10Y']), [])
            m1 = data.macro('BAA10Y', known_at='2024-01-04T15:00:00+08:00')
            m2 = st.query_as_of('macro', known_at='2024-01-04T15:00:00+08:00', series_ids=['BAA10Y'])
            self.assertEqual(len(m1), 1)
            self.assertEqual(m1[0]['value'], m2[0]['value'])
            a_before = data.actions(known_at='2024-01-02T15:00:00+08:00')
            a_after = data.actions(known_at='2024-01-03T15:00:00+08:00')
            self.assertEqual(len(a_before), 0)
            self.assertEqual(len(a_after), 1)

    def test_t_plus_1_dividend_split_and_halt(self):
        cfg = BacktestConfig(
            ticker='sh510300',
            start_day='2024-01-02',
            end_day='2024-01-09',
            initial_cash=100_000.0,
            commission_rate=0.0002,
            slippage_rate=0.0005,
            lot_size=100,
            price_limit_pct=0.10,
            rebalance_band=0.01,
        )

        def sig(day, known_at, data):
            if day == '2024-01-02':
                return 1.0
            return 0.0

        with PitStore(self.db_path, readonly=True) as st:
            data = PitBacktestData(st, 'sh510300', end_day='2024-01-09')
            res = run_backtest('test_halt_div', sig, data, cfg)

        self.assertEqual(len(res.trades), 2)
        self.assertEqual(res.trades[0]['day'], '2024-01-03')
        self.assertEqual(res.trades[0]['signal_day'], '2024-01-02')
        self.assertEqual(res.blocked_orders[0]['day'], '2024-01-04')
        self.assertEqual(res.blocked_orders[0]['reason'], 'halted')
        self.assertEqual(len(res.actions_applied), 1)
        self.assertEqual(res.actions_applied[0]['kind'], 'cash_dividend')
        self.assertEqual(res.trades[1]['day'], '2024-01-05')
        aud = audit_result(res)
        self.assertTrue(aud['ok'], aud['errors'])
        m = compute_metrics(res)
        self.assertEqual(m['trade_count'], 2)

    def test_limit_up_and_split_conservation(self):
        cfg = BacktestConfig(
            ticker='sh510300',
            start_day='2024-01-02',
            end_day='2024-01-09',
            initial_cash=100_000.0,
            commission_rate=0.0,
            slippage_rate=0.0,
            lot_size=100,
            price_limit_pct=0.10,
            rebalance_band=0.01,
        )

        def sig(day, known_at, data):
            return 1.0 if day >= '2024-01-05' else 0.0

        with PitStore(self.db_path, readonly=True) as st:
            data = PitBacktestData(st, 'sh510300', end_day='2024-01-09')
            res = run_backtest('test_limit', sig, data, cfg)

        self.assertTrue(any(b['reason'] == 'limit_up' and b['day'] == '2024-01-08' for b in res.blocked_orders))
        self.assertEqual(res.trades[0]['day'], '2024-01-09')
        self.assertTrue(audit_result(res)['ok'])

    def test_split_doubles_shares_while_holding(self):
        cfg = BacktestConfig(
            ticker='sh510300',
            start_day='2024-01-02',
            end_day='2024-01-09',
            initial_cash=100_000.0,
            commission_rate=0.0,
            slippage_rate=0.0,
            lot_size=100,
            price_limit_pct=0.10,
            rebalance_band=0.05,
        )
        with PitStore(self.db_path, readonly=True) as st:
            data = PitBacktestData(st, 'sh510300', end_day='2024-01-09')
            res = run_backtest('hold', lambda d, k, dt: 1.0, data, cfg)

        s_before = [r for r in res.daily if r['day'] == '2024-01-08'][0]['shares']
        s_after = [r for r in res.daily if r['day'] == '2024-01-09'][0]['shares']
        self.assertAlmostEqual(s_after, s_before * 2.0, places=6)
        self.assertTrue(audit_result(res)['ok'])

    def test_audit_catches_tampered_same_day_fill(self):
        cfg = BacktestConfig(
            ticker='sh510300', start_day='2024-01-02', end_day='2024-01-05',
            initial_cash=100_000.0, commission_rate=0.0, slippage_rate=0.0,
        )
        with PitStore(self.db_path, readonly=True) as st:
            data = PitBacktestData(st, 'sh510300', end_day='2024-01-05')
            res = run_backtest('hold', lambda d, k, dt: 1.0, data, cfg)

        res.trades[0]['signal_day'] = res.trades[0]['day']
        aud = audit_result(res)
        self.assertFalse(aud['ok'])
        self.assertGreater(aud['error_count'], 0)


if __name__ == '__main__':
    unittest.main()
