import unittest
from decimal import Decimal
from random import Random

from ms.experiment import daily_factors, future_loss, generate, interval, score, smooth, partitions
from ms.sources import PLAN


class ExperimentTests(unittest.TestCase):
    def setUp(self):
        self.dates = [str(i).zfill(4) for i in range(1100)]
        rng = Random(67)
        self.bars = [(d, 1000+rng.randrange(120), 0) for d in self.dates[:880]]
        self.p = {**PLAN,'replicates':200}

    def test_cash_and_exclusion_of_current_day(self):
        bars = [('a',1000,0),('b',950,50000),('c',950,0)]
        self.assertEqual(daily_factors(bars), [1,1,1])

    def test_touches_threshold_then_recovers(self):
        factors = [1,Decimal('0.92'),Decimal('1.2')]
        self.assertEqual(future_loss(factors,0,2,-.08),(-.08,1))

    def test_different_from_peak_to_trough(self):
        factors = [1,Decimal('1.2'),Decimal('0.9')]
        self.assertEqual(future_loss(factors,0,2,-.08),(.08,0))

    def test_reject_unmatured(self):
        with self.assertRaisesRegex(ValueError,'未成熟'):
            future_loss([1],0,1,-.08)

    def test_reject_missing_day_or_holdout(self):
        for bars in (self.bars[:18]+self.bars[19:], self.bars+[(self.dates[880],1000,0)]):
            with self.assertRaisesRegex(ValueError,'封存'):
                generate(bars,self.dates,self.p)

    def test_reject_duplicate_dates(self):
        bad = self.dates[:]
        bad[-1] = bad[-2]
        with self.assertRaisesRegex(ValueError,'乱序'):
            generate(self.bars,bad,self.p)

    def test_no_lookahead(self):
        a,_ = generate(self.bars,self.dates,self.p)
        point = int(a[15]['day'])
        bars = self.bars[:point+1]+[(d,100,0) for d,_,_ in self.bars[point+1:]]
        b,_ = generate(bars,self.dates,self.p)
        self.assertEqual(a[:15],b[:15])
        for key in ('volatility','percentile','high','model','base','history'):
            self.assertEqual(a[15][key],b[15][key])
        self.assertNotEqual(a[15]['worst'],b[15]['worst'])

    def test_maturity_and_splits(self):
        rows,skip = generate(self.bars,self.dates,self.p)
        self.assertEqual(rows[0]['day'],'0272')
        self.assertEqual(rows[1]['base'],smooth(rows[0]['event'],1))
        self.assertEqual(sum(not r['scored'] for r in rows),12)
        self.assertEqual(len(skip),2)
        for i,row in enumerate(rows):
            self.assertEqual(row['history'],i)
            self.assertEqual(int(row['maturity'])-int(row['day']),20)
            self.assertFalse(row['day'] < '0660' <= row['maturity'])
            self.assertLess(row['maturity'],'0880')
        self.assertEqual(len(partitions(self.dates,self.p)['sealed']),220)

    def test_ci_deterministic(self):
        self.assertIsNone(interval([0.1]*7,self.p))
        data = [0.1,-0.1,0.1,0.1]*8
        self.assertEqual(interval(data,self.p),interval(data,self.p))
        self.assertEqual(interval([0.2]*10,self.p),[.2,.2])

    def test_too_few_events(self):
        rows = [dict(stage='validation', scored=True, day='d', maturity='t', high=i%2==0,
                     base=.3,model=.1,event=0,gain=.08) for i in range(30)]
        r = score(rows,'validation',self.p)
        self.assertFalse(r['passed'])
        self.assertEqual((r['tp'],r['fp'],r['fn'],r['tn']),(0,15,0,15))
