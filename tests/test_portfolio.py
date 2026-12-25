"""M3 多资产组合引擎离线测试：先卖后买现金守恒、跨资产停牌、拆分与独立审计篡改拦截。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from ms.backtest.engine import PitBacktestData
from ms.backtest.portfolio import PortfolioConfig, audit_portfolio, run_portfolio_backtest
from ms.pit.store import PitStore
from ms.pit.timeutil import epoch


def _make_two_asset_pit(tmp_dir: Path) -> Path:
    db_path = tmp_dir / 'pit.sqlite'
    st = PitStore.create(db_path)
    try:
        st.insert_rows('blobs', [
            {'sha256': 'b' * 64, 'size_bytes': 10, 'media_type': 'application/json', 'role': 'test', 'created_at': '2026-12-25T20:00:00+08:00'}
        ])
        st.insert_rows('sources', [
            {'source_id': 'sse_dayk', 'name': 'SSE', 'operator': 'SSE', 'agency': 'sse', 'access_mode': 'http', 'redistribution_allowed': 0, 'copyright_holder': 'SSE', 'terms_url': None, 'notes': ''}
        ])
        st.insert_rows('instruments', [
            {'ticker': 'A', 'code': 'A', 'name': 'Asset A', 'kind': 'etf', 'exchange': 'SSE', 'currency': 'CNY', 'listing_day': '2024-01-02', 'base_day': None, 'publish_day': None, 'classification_scheme': None, 'scheme_effective_day': None, 'price_source_id': 'sse_dayk', 'agency': 'sse', 'unit_scale_hint': 1.0},
            {'ticker': 'B', 'code': 'B', 'name': 'Asset B', 'kind': 'etf', 'exchange': 'SSE', 'currency': 'CNY', 'listing_day': '2024-01-02', 'base_day': None, 'publish_day': None, 'classification_scheme': None, 'scheme_effective_day': None, 'price_source_id': 'sse_dayk', 'agency': 'sse', 'unit_scale_hint': 1.0},
        ])
        days = ['2024-01-02', '2024-01-03', '2024-01-04', '2024-01-05']
        st.insert_rows('calendar', [{'market': 'CN', 'day': d, 'is_open': 1, 'note': '', 'source_id': 'sse_dayk'} for d in days])
        rows = []
        for t, spec in [
            ('A', [('2024-01-02', 10.0, 10.0, 'normal'), ('2024-01-03', 10.0, 10.0, 'normal'), ('2024-01-04', 10.0, 10.0, 'normal'), ('2024-01-05', 10.0, 10.0, 'normal')]),
            ('B', [('2024-01-02', 5.0, 5.0, 'normal'), ('2024-01-03', 5.0, 5.0, 'normal'), ('2024-01-04', 5.0, 5.0, 'halt'), ('2024-01-05', 2.5, 2.5, 'normal')]),
        ]:
            for d, o, c, stt in spec:
                rows.append({
                    'ticker': t, 'day': d, 'open': o, 'high': max(o, c), 'low': min(o, c), 'close': c,
                    'volume': 0.0 if stt == 'halt' else 1000.0, 'amount': 0.0 if stt == 'halt' else 10000.0,
                    'trade_status': stt, 'adjustment': 'raw', 'backfilled': 0, 'quality_flag': 'ok', 'revision_seq': 1,
                    'announced_at': f'{d}T18:00:00+08:00', 'available_at': f'{d}T18:00:00+08:00',
                    'announced_ts': epoch(f'{d}T18:00:00+08:00'), 'available_ts': epoch(f'{d}T18:00:00+08:00'),
                    'utc_offset_minutes': 480, 'captured_at': '2026-12-25T20:00:00+08:00',
                    'availability_basis': 'exchange_rule', 'source_id': 'sse_dayk', 'agency': 'sse', 'blob_sha256': 'b' * 64,
                })
        st.insert_rows('raw_bars', rows)
        # B 在 2024-01-05 拆分 2-for-1（01-04 公告）
        st.insert_rows('corporate_actions', [
            {
                'action_group': 'b_split', 'ticker': 'B', 'kind': 'split', 'revision_seq': 1,
                'record_day': '2024-01-04', 'official_ex_day': '2024-01-05', 'ex_day': '2024-01-05', 'pay_day': None,
                'cash_per_share': 0.0, 'ratio': 2.0, 'terms_complete': 1,
                'announced_at': '2024-01-04T00:00:00+08:00', 'announced_ts': epoch('2024-01-04T00:00:00+08:00'),
                'available_at': '2024-01-04T09:30:00+08:00', 'available_ts': epoch('2024-01-04T09:30:00+08:00'),
                'announcement_time_precision': 'date', 'availability_basis': 'conservative_rule',
                'announcement_url': 'https://example.com/s.pdf', 'announcement_sha256': 'b' * 64, 'text_sha256': 'b' * 64,
                'text_extract_tool': 'test', 'verification_status': 'pdf_only', 'include_in_pit_default': 1,
                'captured_at': '2026-12-25T20:00:00+08:00', 'source_id': 'sse_dayk', 'agency': 'sse',
            }
        ])
    finally:
        st.close()
    return db_path


class PortfolioTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = _make_two_asset_pit(Path(self._tmp.name))

    def tearDown(self):
        self._tmp.cleanup()

    def test_sell_before_buy_halt_and_split_audit(self):
        cfg = PortfolioConfig(
            tickers=('A', 'B'), start_day='2024-01-02', end_day='2024-01-05',
            initial_cash=100_000.0, commission_rate=0.0002, slippage_rate=0.0005, rebalance_band=0.01,
        )

        # 01-02 收盘 100% A → 01-03 开盘买入 A
        # 01-03 收盘 100% B → 01-04 开盘卖 A，但 B 停牌拦截
        # 01-04 收盘 100% B → 01-05 开盘买入 B（已拆分到 2.5）
        def sig(day, known_at, is_me, data_map):
            if day == '2024-01-02':
                return {'A': 1.0, 'B': 0.0}
            return {'A': 0.0, 'B': 1.0}

        with PitStore(self.db_path, readonly=True) as st:
            dm = {t: PitBacktestData(st, t, end_day='2024-01-05', macro_series=()) for t in ('A', 'B')}
            res = run_portfolio_backtest('rotate', sig, dm, cfg)

        self.assertTrue(any(b['ticker'] == 'B' and b['day'] == '2024-01-04' and b['reason'] == 'halted' for b in res.blocked_orders))
        self.assertEqual([t['side'] for t in res.trades], ['buy', 'sell', 'buy'])
        self.assertTrue(audit_portfolio(res)['ok'])

    def test_leverage_rejected(self):
        cfg = PortfolioConfig(tickers=('A', 'B'), start_day='2024-01-02', end_day='2024-01-05')
        with PitStore(self.db_path, readonly=True) as st:
            dm = {t: PitBacktestData(st, t, end_day='2024-01-05', macro_series=()) for t in ('A', 'B')}
            with self.assertRaises(ValueError):
                run_portfolio_backtest('bad', lambda d, k, m, dm: {'A': 0.6, 'B': 0.6}, dm, cfg)

    def test_audit_catches_tampered_shares(self):
        cfg = PortfolioConfig(tickers=('A', 'B'), start_day='2024-01-02', end_day='2024-01-05', commission_rate=0.0, slippage_rate=0.0)
        with PitStore(self.db_path, readonly=True) as st:
            dm = {t: PitBacktestData(st, t, end_day='2024-01-05', macro_series=()) for t in ('A', 'B')}
            res = run_portfolio_backtest('ew', lambda d, k, m, dm: {'A': 0.5, 'B': 0.5} if d == '2024-01-02' else None, dm, cfg)
        res.daily[-1]['shares_A'] += 100.0
        self.assertFalse(audit_portfolio(res)['ok'])


if __name__ == '__main__':
    unittest.main()
