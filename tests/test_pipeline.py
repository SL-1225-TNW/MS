import io
import json
import shutil
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from ms.__main__ import execute, registered, valid_name
from ms.audit import audit
from ms.run import run
from ms.sensitivity import check_feeds
from ms.sources import PLAN, ROOT, read_raw, recover_em
from ms.warehouse import directory, readonly, verify


class GuardTests(unittest.TestCase):
    def test_snapshot_path(self):
        for x in ['..','C:/private', '../data', '', '20261225-204500-12345678/..']:
            with self.assertRaises(ValueError):
                valid_name(x)

    def test_no_network_on_default(self):
        with tempfile.TemporaryDirectory() as tmp, patch('ms.__main__.fetch') as network:
            with self.assertRaisesRegex(ValueError,'尚无已登记'):
                execute(Path(tmp),'replay')
            network.assert_not_called()


@unittest.skipUnless(registered(ROOT), '需要本地已登记快照')
class PipelineTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.snap = registered(ROOT)
        self.raw = Path('data/raw')/self.snap
        for p in [self.raw, Path('data/warehouse')/self.snap, Path('runs')/PLAN['id']]:
            shutil.copytree(ROOT/p, self.base/p)
        self.db = directory(self.base,self.snap)

    def test_offline_replay(self):
        with patch('ms.__main__.fetch') as network, redirect_stdout(io.StringIO()):
            path = execute(self.base,'replay')
            network.assert_not_called()
        html = path.read_text(encoding='utf-8')
        self.assertNotIn('/*PAYLOAD*/',html)
        self.assertIn('未通过验证',html)
        self.assertIn('封存段',html)
        self.assertNotIn('https://',html)

    def test_reject_changed_raw(self):
        (self.base/self.raw/'em.raw').write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError,'原始响应'):
            read_raw(self.base/self.raw)

    def test_recovery_lineage(self):
        failed = '20000101-000000-11111111'
        path = self.base/'data'/'raw'/failed
        shutil.copytree(self.base/self.raw,path)
        manifest = json.loads((path/'manifest.json').read_bytes())
        manifest['sources']['em'] = {'url':manifest['sources']['em']['url'],'attempts':[{'error':'simulated'}]}
        (path/'manifest.json').write_text(json.dumps(manifest),encoding='utf-8')
        name = recover_em(self.base,failed,self.snap)
        raw, meta = read_raw(self.base/'data'/'raw'/name)
        self.assertEqual(meta['recovery']['em_snapshot'],self.snap)
        self.assertEqual(meta['recovery']['failed_snapshot'],failed)
        self.assertNotIn('em',read_raw(path)[0])
        self.assertEqual(raw['em'],read_raw(self.base/self.raw)[0]['em'])

    def test_reject_unnecessary_recovery(self):
        with self.assertRaisesRegex(ValueError,'恢复仅适用'):
            recover_em(self.base,self.snap,self.snap)

    def test_recovery_never_scored(self):
        with patch('ms.run.verify', return_value=({}, {'recovery':{}}, [])):
            with self.assertRaisesRegex(ValueError,'只用于核对'):
                run(self.base,self.snap)

    def test_reject_substituted_url(self):
        m = self.base/self.raw/'manifest.json'
        obj = json.loads(m.read_bytes())
        obj['sources']['em']['url'] = 'https://example.org'
        m.write_text(json.dumps(obj),encoding='utf-8')
        with self.assertRaisesRegex(ValueError,'来源'):
            read_raw(m.parent)

    def test_reject_changed_db(self):
        with (self.db/'market.sqlite').open('ab') as f:
            f.write(b'changed')
        with self.assertRaisesRegex(ValueError,'校验失败'):
            verify(self.base,self.snap)

    def test_reject_changed_plan(self):
        with patch('ms.run.PLAN',{**PLAN, 'event_return':-.05}):
            with self.assertRaisesRegex(ValueError,'变化'):
                run(self.base,self.snap)

    def test_reject_changed_scores(self):
        path = self.base/'runs'/PLAN['id']/'evidence'/'windows.csv'
        path.write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError,'归档不一致'):
            run(self.base,self.snap)
        self.assertEqual(path.read_bytes(),b'changed')

    def test_real_data_audit_detects_wrong_label(self):
        folder, quality, result, rows = run(self.base,self.snap)
        self.assertEqual(audit(self.db,PLAN,result,rows),len(rows))
        rows[-1]['event'] ^= 1
        with self.assertRaisesRegex(ValueError,'复算分歧'):
            audit(self.db,PLAN,result,rows)

    def test_db_read_only_and_complete(self):
        import sqlite3
        with closing(readonly(self.db)) as con:
            with self.assertRaises(sqlite3.OperationalError):
                con.execute("UPDATE bars SET status='edited'")
            n = con.execute('SELECT COUNT(*) FROM sessions').fetchone()[0]
            self.assertEqual(con.execute('SELECT COUNT(*) FROM market').fetchone()[0], n)
            self.assertEqual(con.execute('SELECT COUNT(*) FROM bars WHERE agreeing NOT LIKE ?',
                                         ('%+%',)).fetchone()[0],0)
            self.assertFalse(con.execute('SELECT day FROM market WHERE close<=0 OR volume_shares<=0').fetchall())

    def test_sensitivity_excludes_holdout(self):
        _, _, result, windows = run(self.base,self.snap)
        _, _, dates = verify(self.base,self.snap)
        check = check_feeds(self.db, dates, result, windows)
        self.assertEqual(check['cutoff'],result['partitions']['validation']['last'])
        self.assertFalse(check['holdout_scored'])
        for feed in check['feeds']:
            if feed['status']=='ok':
                self.assertEqual(feed['validation']['n'],result['validation']['n'])
                self.assertLess(feed['validation']['last'],result['partitions']['sealed']['first'])
