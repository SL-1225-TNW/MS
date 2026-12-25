"""离线回归。网络只用桩；另用本机快照做交叉核对。"""
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest.mock import patch, MagicMock

from ms.quotes import download as dl
from ms.quotes.catalog import ASSETS, HALTS, SPLITS, last_completed
from ms.quotes.parse import Candle, candle, price, close_quotes, feed
from ms.quotes.resolve import choose,compatible
from ms.quotes.warehouse import (chain, identifier, eligible, verify, manifest,
                                  same_relations, connect, load)
from ms.quotes.__main__ import writer
from ms.quotes.publish import current, publish, PAGE
from ms.sources import CN, digest


class QuoteChecks(unittest.TestCase):
    def test_dates(self):
        self.assertEqual(last_completed(datetime(2026,12,25,17,59,tzinfo=CN)),'2026-12-24')
        self.assertEqual(last_completed(datetime(2026,12,25,18,tzinfo=CN)),'2026-12-25')

    def test_pairs(self):
        self.assertEqual(len(ASSETS),10)
        for key,a in ASSETS.items():
            self.assertEqual(ASSETS[a.partner].partner,key)
            self.assertNotEqual(ASSETS[a.partner].is_fund,a.is_fund)
        self.assertEqual(ASSETS['sh000300'].partner,'sh510300')
        self.assertEqual(ASSETS['sh000905'].partner,'sh510500')
        self.assertEqual(ASSETS['sz399006'].partner,'sz159915')
        self.assertEqual(ASSETS['sh000688'].partner,'sh588000')

    def test_snapshot_id(self):
        for v in ['../old','C:/test','20261225-204341-a7577f69/..','']:
            with self.assertRaises(ValueError):
                identifier(v)

    def test_precision(self):
        self.assertEqual(price('3,814.822'),38148220)
        self.assertTrue(compatible(price('3814.822'),price('3814.82'),False))
        self.assertFalse(compatible(price('3814.822'),price('3814.918'),False))
        self.assertFalse(compatible(price(.752),price(.753),True))
        for v in ['0','-8','nan','inf','0.00001']:
            with self.assertRaises(ValueError):
                price(v)

    def test_invalid_rows(self):
        for row in [(1,2,1,1,0,100),(1,2,1,1,100,0),(1,2,1,1,100,300),(1,1,1,2,100,100)]:
            with self.assertRaises(ValueError):
                candle(('d',*row),True)

    def test_wrong_ticker(self):
        bad=json.dumps({'code':'510500','total':0,'begin':0,'kline':[]})
        with self.assertRaisesRegex(ValueError,'标的'):
            list(feed('sse',ASSETS['sh510300'],bad,{}))

    def test_intraday_not_close(self):
        f=['1']*32
        f[30]='2026-12-25'
        f[31]='14:59:59'
        b=('var hq_str_sh510300="'+','.join(f)+'";').encode()
        self.assertFalse(close_quotes(b))
        self.assertIn('sh510300',close_quotes(b.replace(b'14:59:59',b'15:00:00')))

    def test_calendar_quarantine(self):
        self.assertEqual(len(HALTS['sh510500']),2)
        self.assertIn('2021-02-08',HALTS['sz159915'])

    def test_split_on_first_post_split_bar(self):
        d,r=SPLITS['sh510500']['2022-08-26']
        self.assertEqual(d,'2022-08-29')
        ret,wealth=chain(7.22,6.3,0,r,1.)
        self.assertAlmostEqual(ret,6.3*1.14539/7.22-1)
        self.assertLess(abs(ret),.002)
        self.assertAlmostEqual(1+ret,wealth)
        self.assertAlmostEqual(chain(2.243,7.818,0,.28032483,1.)[0],-.022919,places=3)

    def test_chain(self):
        self.assertEqual(chain(None,1,0,1,1),(None,1))
        self.assertEqual(chain(1,.95,.05,1,2),(0,2))
        with self.assertRaisesRegex(ValueError,'单日'):
            chain(1,8,0,1,1)

    def test_vendor_deduplication(self):
        a=Candle(20000,21000,19000,20500,300,600)
        self.assertEqual(choose({'sina':a,'closing':a},True).full,('sina',))
        self.assertEqual(choose({'sina':a,'closing':a,'qq':a},True).full,('sina','qq'))

    def test_select_whole_candle_and_official(self):
        a=Candle(20000,21000,19000,20500,300,600)
        b=a._replace(o=20100)
        self.assertEqual(choose({'sina':b,'sse':a,'qq':a},True).bar,a)
        selection=choose({'sina':b,'sse':a,'qq':b},True)
        self.assertEqual(selection.source,'sse')
        self.assertEqual(len(selection.full),1)
        self.assertEqual(len(selection.close),3)
        self.assertEqual(len(selection.disputes),2)

    def test_agreement_required(self):
        meta={'sources':{'calendar':{'state':'fresh'},'calendar_sh':{'state':'fresh'}}}
        summary={'assets':{'sh000300':dict(n=3,close_ok=3,ohlc_ok=2,vol_ok=3,amount_ok=3)}}
        with self.assertRaisesRegex(ValueError,'双源'):
            eligible(summary,meta)

    def test_all_cache_block(self):
        with self.assertRaisesRegex(ValueError,'缓存'):
            eligible({}, {'sources':{'calendar':{'state':'fallback'}}})


class DownloadChecks(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        (self.root/'blobs').mkdir()
        self.url='https://web.ifzq.gtimg.cn/appstock/example'
        self.raw=b'{"code":0,"data":{"sh510300":{}}}'
        self.sha=dl.save_blob(self.raw,self.root)

    def test_writer_lock(self):
        with writer(self.root):
            with self.assertRaises(RuntimeError):
                with writer(self.root):
                    pass
        with writer(self.root):
            pass

    def test_content_address(self):
        self.assertEqual(dl.payload({'sha256':self.sha},self.root),self.raw)
        (self.root/'blobs'/self.sha).write_bytes(b'bad')
        with self.assertRaisesRegex(ValueError,'校验失败'):
            dl.payload({'sha256':self.sha},self.root)

    def test_reject_error_page(self):
        for b in [b'foo',b'',b'<html>',b'{"code":501,"data":null}',b'{}']:
            with self.assertRaises(ValueError):
                dl.check_envelope(self.url,b)

    def reply(self,status,data):
        response=MagicMock()
        response.__enter__.return_value=response
        response.status_code=status
        response.iter_content.return_value=[data]
        return response

    def test_429_not_retried(self):
        with patch('requests.get',return_value=self.reply(429,b'')) as get:
            self.assertIsNone(dl.download(self.url)[0])
            get.assert_called_once()

    def test_retry_then_success(self):
        with patch('requests.get',side_effect=[self.reply(503,b''),self.reply(200,self.raw)]),patch('time.sleep'):
            data,attempts=dl.download(self.url)
        self.assertEqual(data,self.raw)
        self.assertEqual([r['http'] for r in attempts],[503,200])

    def simulated(self,prior,urls):
        with patch.object(dl,'endpoints',return_value=urls),patch.object(dl,'download',
                    return_value=(None,[dict(http=503)])) as probe,patch('time.sleep'),redirect_stdout(io.StringIO()):
            m=dl.collect(self.root,previous=prior)
        return m,probe.call_count

    def test_circuit(self):
        m,count=self.simulated(None,{str(i):self.url for i in range(5)})
        self.assertEqual(count,2)
        self.assertEqual(m['sources']['4']['state'],'circuit')

    def test_permitted_cache_only(self):
        old={'batch':'test','sources':{'a':{'url':self.url,'state':'fresh','captured':'2026-12-23','sha256':self.sha}}}
        m,_=self.simulated(old,{'a':self.url,'b':self.url})
        self.assertEqual(m['sources']['a']['captured'],'2026-12-23')
        self.assertEqual(m['sources']['a']['state'],'fallback')
        self.assertNotIn('sha256',m['sources']['b'])
        self.assertEqual(load(self.root,m),{'a':self.raw})
        m,_=self.simulated(old,{'a':self.url+'other'})
        self.assertNotIn('sha256',m['sources']['a'])

    def test_corrupt_cache_skipped(self):
        old={'batch':'test','sources':{'a':{'url':self.url,'state':'fresh','captured':'2026-12-23','sha256':self.sha}}}
        (self.root/'blobs'/self.sha).write_bytes(b'damaged')
        m,_=self.simulated(old,{'a':self.url})
        self.assertNotIn('sha256',m['sources']['a'])

    def test_no_publish_on_invalid_input(self):
        report=self.root/'report.html'
        report.write_bytes(b'previous')
        with self.assertRaises(ValueError):
            publish(self.root,'../bad',report)
        self.assertEqual(report.read_bytes(),b'previous')

    def test_publication_rolls_back_if_pointer_fails(self):
        import ms.quotes.publish as p
        temp=self.root/'market'
        temp.mkdir()
        (temp/'quality.json').write_text('{}')
        report=self.root/'report.html'
        report.write_bytes(b'previous')
        orig=p.replace
        def fail_pointer(path,content):
            if path.name=='current.json':
                raise OSError('busy')
            orig(path,content)
        with patch.object(p,'verify',return_value=(temp,{})),patch.object(p,'html',return_value=b'new'),patch.object(p,'manifest'),patch.object(p,'replace',side_effect=fail_pointer):
            with self.assertRaises(OSError):
                publish(self.root,'test',report)
        self.assertEqual(report.read_bytes(),b'previous')


@unittest.skipUnless((dl.HOME/'current.json').exists(),'需本机行情快照')
class QuoteIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.batch=current(dl.HOME)
        dest,cls.summary=verify(dl.HOME,cls.batch)
        cls.db=connect(dest/'market.sqlite')

    @classmethod
    def tearDownClass(cls):
        cls.db.close()

    def test_sql_and_html(self):
        c=self.db
        self.assertEqual(c.execute('SELECT COUNT(*) FROM instruments').fetchone()[0],10)
        self.assertGreaterEqual(c.execute('SELECT COUNT(*) FROM bars').fetchone()[0],38000)
        self.assertEqual(c.execute('SELECT COUNT(*) FROM halts').fetchone()[0],3)
        self.assertEqual(c.execute('SELECT COUNT(*) FROM actions WHERE kind="折算"').fetchone()[0],2)
        self.assertFalse(c.execute('SELECT * FROM bars JOIN halts USING(ticker,day)').fetchall())
        self.assertFalse(c.execute("SELECT * FROM bars WHERE confirmed_by NOT LIKE '%,%'").fetchall())
        self.assertEqual(digest(PAGE.read_bytes()),json.loads((dl.HOME/'current.json').read_bytes())['html'])

    def test_all_real_rows(self):
        for a in self.summary['assets'].values():
            self.assertEqual(a['n'],a['ohlc_ok'])
            self.assertEqual(a['end'],self.summary['asof'])
        rows=self.db.execute("SELECT day,ratio,return_1d FROM bars WHERE ticker='sh510500' AND ratio!=1 ORDER BY day").fetchall()
        self.assertEqual([x[0] for x in rows],['2015-04-15','2022-08-29'])
        self.assertTrue(all(abs(x[2])<.03 for x in rows))

    def test_provenance(self):
        c=self.db
        self.assertTrue(c.execute("SELECT volume>0 FROM bars WHERE ticker='sz159915' AND day='2024-11-01'").fetchone()[0])
        self.assertTrue(c.execute("SELECT open FROM bars WHERE ticker='sh000905' AND day='2007-04-26'").fetchone()[0]>3814.8)
        with self.assertRaises(sqlite3.OperationalError):
            c.execute("UPDATE bars SET close=1")
