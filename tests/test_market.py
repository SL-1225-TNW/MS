import json
import unittest
from datetime import datetime

from ms.market import Quote, coverage, quotes, parse_em, parse_qq, reconcile, parse_actions
from ms.sources import CN


class MarketTests(unittest.TestCase):
    def setUp(self):
        self.day = '2019-12-02'
        self.a = Quote((999, 1000, 1002, 998), 1000, 100000)
        self.b = Quote((999, 1001, 1002, 998), 1000, 100000)
        self.row = (self.day, ['.999', '1', '1.002', '.998'], 1000, 1000)

    def test_units(self):
        self.assertEqual(quotes([self.row], 'em')[self.day], self.a)

    def test_reject_duplicate(self):
        with self.assertRaisesRegex(ValueError, '重复'):
            quotes([self.row, self.row], 'em')

    def test_reject_invalid_date(self):
        with self.assertRaises(ValueError):
            quotes([('2019-02-30', *self.row[1:])], 'em')

    def test_bad_hilo_or_volume(self):
        for prices, volume in [((4, 1, 3, 1), 1), ((1, 2, 2, 1), 0), ((1, 2, 2, 2), 1)]:
            with self.assertRaises(ValueError):
                Quote(prices, volume, None)

    def test_units_mismatch(self):
        with self.assertRaisesRegex(ValueError, '均价'):
            Quote(self.a.prices, 10, 100000)

    def test_invalid_amount_and_precision(self):
        for x in ('NaN', '0', '1.0001', '-1', 'inf'):
            with self.assertRaises(ValueError):
                quotes([(self.day, [1, x, 2, 1], 100, 100)], 'em')

    def test_wrong_security(self):
        data = {'rc':0, 'data':{'code':'510300'}}
        with self.assertRaises(ValueError):
            parse_em(json.dumps(data))

    def test_qq_invalid_rows_quarantined(self):
        bad = []
        rows = [['2019-12-02','1.01','1','1','0.9','16'],
                ['2019-12-03','1','1','1','0.9','16']]
        payload = json.dumps({'code':0,'data':{'sh510050':{'day':rows}}})
        safe = parse_qq({'qq2019':payload}, bad)
        self.assertEqual(list(safe), ['2019-12-03'])
        self.assertEqual(bad[0]['date'], self.day)

    def test_consensus_whole_candle(self):
        d = self.day
        final, report = reconcile([d], {'em':{d:self.a}, 'sina':{d:self.b}, 'qq':{d:self.b}})
        self.assertEqual(final[d], (self.b,'sina','sina+qq'))
        self.assertEqual(report['price_differences'], 1)

    def test_no_vote_no_imputation(self):
        d = self.day
        for other in [{d:self.b},{}]:
            final, report = reconcile([d], {'em':{d:self.a}, 'sina':other, 'qq':{}})
            self.assertFalse(final)
            self.assertEqual(report['unresolved'], [d])

    def test_non_trading_day(self):
        with self.assertRaisesRegex(ValueError, '非交易日'):
            reconcile([self.day], {'em':{'2019-12-01':self.a}})

    def test_gap(self):
        result = coverage(list('abcdefg'), set('adf'))
        self.assertEqual(result, {'expected':7, 'valid':3, 'max_gap':2, 'missing':list('bceg')})

    def sample_event(self):
        page = """<title>基金(510050)分红</title>
        <table>每10份分红<tbody><tr><td>2019年</td><td>2019-11-29</td><td>2019-12-02</td>
        <td>每10份派现金0.4700元</td><td>2019-12-05</td></tr></tbody></table>
        <table>拆分折算日<tbody><tr><td>2005年</td><td>2005-02-04</td></tr></tbody></table>"""
        def ms(s):
            return int(datetime.fromisoformat(s).replace(tzinfo=CN).timestamp()*1000)
        nav = [{'x':ms('2019-11-29'), 'y':1, 'unitMoney':''},
               {'x':ms(self.day), 'y':.953, 'unitMoney':'分红', 'equityReturn':0}]
        return {'actions':page.encode(), 'nav':('var fS_code="510050";Data_netWorthTrend='+json.dumps(nav)+';').encode()}

    def test_dividend_ex_date_not_pay_date(self):
        self.assertEqual(parse_actions(self.sample_event(),[self.day]),
                         {self.day:('2019-11-29',47000,'2019-12-05')})

    def test_wrong_cash_is_blocked(self):
        raw = self.sample_event()
        raw['actions'] = raw['actions'].replace(b'0.4700',b'0.4800')
        with self.assertRaisesRegex(ValueError,'分红与净值'):
            parse_actions(raw,[self.day])

    def test_split_is_blocked(self):
        raw = self.sample_event()
        raw['actions'] = raw['actions'].replace(b'2005-02-04', b'2010-02-04')
        with self.assertRaisesRegex(ValueError,'拆分'):
            parse_actions(raw,[self.day])
