"""M2 独立审计与验收：完整性、append-only 触发器、密钥扫描、离线 rebuild 逐行一致与十组 PIT 验收。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
from pathlib import Path

from ms.probe.redact import BYTE_KV_PATTERN, parse_env_file

from .blobs import read_blob_verified, sha256_bytes
from .builder import build_from_manifest, compute_db_quality, table_hashes
from .schema import ALL_TABLES, APPEND_ONLY_TABLES, SCHEMA_VERSION
from .store import PitStore
from .timeutil import cn_bar_times, explicit_times, local_wall_time

_URL_KEY_RE = re.compile(rb'[?&]api_key=([^&\s"\'<>]+)')


def collect_audit_secrets(dotenv_path: Path | None = None, extra_secrets: dict | None = None) -> dict[str, str]:
    out = {}
    for k, v in (os.environ or {}).items():
        if (k.endswith('_API_KEY') or k.endswith('_TOKEN')) and isinstance(v, str) and len(v) >= 8:
            out[k] = v
    dp = Path(dotenv_path) if dotenv_path is not None else (Path(__file__).resolve().parents[2] / '.env')
    if dp.exists():
        for k, v in parse_env_file(dp).items():
            if (k.endswith('_API_KEY') or k.endswith('_TOKEN')) and v and len(v) >= 8:
                out[k] = v
    for k, v in (extra_secrets or {}).items():
        if v and len(v) >= 8:
            out[k] = v
    return out


def scan_secret_leaks(release_dir: Path, secrets: dict[str, str]) -> list[str]:
    problems = []
    files = [release_dir / 'manifest.json', release_dir / 'quality.json', release_dir / 'pit.sqlite']
    if (release_dir / 'journal.jsonl').exists():
        files.append(release_dir / 'journal.jsonl')
    files += sorted((release_dir / 'blobs').glob('*'))
    for f in files:
        if not f.is_file():
            problems.append(f'缺少文件: {f.name}')
            continue
        raw = f.read_bytes()
        for k, v in secrets.items():
            if v.encode('utf-8') in raw:
                problems.append(f'密钥值 {k} 泄漏进文件 {f.name}')
        for m in _URL_KEY_RE.finditer(raw):
            val = m.group(1)
            if val not in (b'REDACTED', b'%3CREDACTED%3E', b'<REDACTED>'):
                problems.append(f'文件 {f.name} 存在未脱敏 api_key 参数')
                break
        # blob 中不允许残留 api_key=<12位以上明文>
        if f.parent.name == 'blobs' and BYTE_KV_PATTERN.search(raw):
            # BYTE_KV_PATTERN 仅匹配 api_key=，不区分大小写与否均可再确认
            for bm in re.finditer(rb'api_key=([A-Za-z0-9]{12,})', raw, re.I):
                if bm.group(1) != b'REDACTED':
                    problems.append(f'blob {f.name} 含疑似明文 api_key= 值')
                    break
    return problems


def verify_db_invariants(db_path: Path, blobs_dir: Path) -> list[str]:
    """对正式库文件做只读结构与因果约束检查，返回违规列表（空列表=通过）。"""
    problems = []
    st = PitStore(db_path, readonly=True)
    try:
        con = st._con
        ic = con.execute('PRAGMA integrity_check').fetchone()[0]
        if ic != 'ok':
            problems.append(f'integrity_check 失败: {ic}')
        fk = con.execute('PRAGMA foreign_key_check').fetchall()
        if fk:
            problems.append(f'foreign_key_check 有 {len(fk)} 条违规')
        uv = con.execute('PRAGMA user_version').fetchone()[0]
        if uv != SCHEMA_VERSION:
            problems.append(f'PRAGMA user_version={uv} 不符 {SCHEMA_VERSION}')

        # 触发器齐全性
        trig_names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall()}
        for t in APPEND_ONLY_TABLES:
            for suf in ('no_update', 'no_delete'):
                if f'{t}_{suf}' not in trig_names:
                    problems.append(f'缺少 append-only 触发器: {t}_{suf}')

        # 原始层 PIT / 停牌 / 复权 / 回溯约束
        q = lambda sql, *a: con.execute(sql, a).fetchone()[0]
        if q("SELECT COUNT(*) FROM raw_bars WHERE adjustment <> 'raw'"):
            problems.append('raw_bars 存在非原始不复权价格')
        cal_markets = [r[0] for r in con.execute('SELECT DISTINCT market FROM calendar').fetchall()]
        for mkt in cal_markets:
            bad = q('SELECT COUNT(*) FROM raw_bars WHERE day NOT IN (SELECT day FROM calendar WHERE market=? AND is_open=1)', mkt)
            if bad:
                problems.append(f'raw_bars 有 {bad} 行落在非开市日（market={mkt}）')
                break
        if q("SELECT COUNT(*) FROM raw_bars WHERE trade_status='normal' AND volume <= 0"):
            problems.append('存在 normal 但 volume<=0 的 K 线')
        if q("SELECT COUNT(*) FROM raw_bars WHERE trade_status='halt' AND volume <> 0"):
            problems.append('存在 halt 但 volume<>0 的 K 线')
        bad_bf = q('SELECT COUNT(*) FROM raw_bars r JOIN instruments i ON i.ticker=r.ticker '
                   'WHERE (i.publish_day IS NOT NULL AND r.day < i.publish_day AND r.backfilled <> 1) '
                   'OR (r.backfilled = 1 AND (i.publish_day IS NULL OR r.day >= i.publish_day))')
        if bad_bf:
            problems.append(f'backfilled 标记与 publish_day 不一致: {bad_bf} 行')
        if q('SELECT COUNT(*) FROM raw_bars WHERE available_ts < announced_ts'):
            problems.append('raw_bars 存在 available_at 早于 announced_at')
        for (av,) in con.execute('SELECT DISTINCT available_at FROM raw_bars LIMIT 50').fetchall():
            try:
                from .timeutil import epoch
                epoch(av)
            except ValueError as e:
                problems.append(str(e))

        # corporate_actions 默认 PIT 链证据与公告时间窗口
        bad_ca = 0
        for r in con.execute('SELECT * FROM corporate_actions WHERE include_in_pit_default=1').fetchall():
            d = dict(r)
            if d['terms_complete'] != 1 or d['verification_status'] not in ('pdf_only', 'cross_checked'):
                bad_ca += 1
            if not str(d['announcement_url']).startswith('https://'):
                bad_ca += 1
            try:
                pdf = read_blob_verified(blobs_dir, d['announcement_sha256'])
                read_blob_verified(blobs_dir, d['text_sha256'])
                if not pdf.startswith(b'%PDF-'):
                    bad_ca += 1
            except Exception:
                bad_ca += 1
            from .timeutil import epoch
            ex_open_ts = epoch(d['ex_day'] + 'T09:30:00+08:00')
            if not (d['announced_ts'] <= ex_open_ts and d['announced_ts'] <= d['available_ts']):
                bad_ca += 1
            if d['announced_at'][:10] > d['ex_day']:
                bad_ca += 1
        if bad_ca:
            problems.append(f'默认 PIT 公司行动有 {bad_ca} 处证据链或公告窗口违规')

        if q("SELECT COUNT(*) FROM macro_vintages WHERE value IS NULL AND missing_raw IS NULL"):
            problems.append('macro_vintages 存在空值却无 missing_raw 标记')
        if q("SELECT COUNT(*) FROM macro_vintages WHERE value IS NOT NULL AND (value != value OR value > 1e15 OR value < -1e15)"):
            problems.append('macro_vintages 存在异常浮点值')
    finally:
        st.close()
    return problems


def _test_triggers_on_copy(db_path: Path) -> list[str]:
    problems = []
    with tempfile.TemporaryDirectory(prefix='ms-pit-trig-') as td:
        cp = Path(td) / 'copy.sqlite'
        shutil.copy2(db_path, cp)
        con = sqlite3.connect(str(cp))
        try:
            existing_blob = con.execute('SELECT sha256 FROM blobs LIMIT 1').fetchone()
            blob_sha = existing_blob[0] if existing_blob else 'f' * 64
            src_id = con.execute('SELECT source_id FROM sources LIMIT 1').fetchone()[0]
            # 确保至少一行可测试 UPDATE/DELETE
            if not con.execute('SELECT 1 FROM raw_bars LIMIT 1').fetchone():
                pass
            for t in APPEND_ONLY_TABLES:
                cnt = con.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0]
                if cnt == 0:
                    continue
                for op in (f'UPDATE {t} SET rowid = rowid', f'DELETE FROM {t} WHERE rowid IN (SELECT rowid FROM {t} LIMIT 1)'):
                    try:
                        con.execute('BEGIN')
                        con.execute(op)
                        con.rollback()
                        problems.append(f'触发器未拦截: {op}')
                    except sqlite3.IntegrityError:
                        con.rollback()
                    except sqlite3.OperationalError as e:
                        con.rollback()
                        # append-only RAISE(ABORT) 在 sqlite3 中应抛 IntegrityError
                        if 'append-only' in str(e):
                            problems.append(f'触发器抛了非 IntegrityError 类型: {e}')
                        else:
                            raise
            # 额外验证只读 PitStore 连接无法写入
            st = PitStore(cp, readonly=True)
            try:
                st._con.execute('INSERT INTO calendar(market, day, is_open, source_id) VALUES (?, ?, ?, ?)',
                                ('CN', '2099-01-01', 0, src_id))
                st._con.commit()
                problems.append('只读 PitStore 连接竟然成功写入了 calendar')
            except sqlite3.OperationalError:
                st._con.rollback()
            finally:
                st.close()
        finally:
            con.close()
    return problems


def rebuild_to_db(release_dir: Path | str, out_db: Path | str) -> dict:
    release_dir = Path(release_dir)
    manifest = json.loads((release_dir / 'manifest.json').read_text(encoding='utf-8'))
    return build_from_manifest(manifest, release_dir / 'blobs', out_db)


def verify_release(release_dir: Path | str, *, rebuild: bool = True,
                   dotenv_path: Path | None = None, extra_secrets: dict | None = None) -> dict:
    release_dir = Path(release_dir)
    manifest = json.loads((release_dir / 'manifest.json').read_text(encoding='utf-8'))
    quality = json.loads((release_dir / 'quality.json').read_text(encoding='utf-8'))
    db_path = release_dir / 'pit.sqlite'

    inv = verify_db_invariants(db_path, release_dir / 'blobs')
    if inv:
        raise AssertionError('数据库结构/PIT 约束校验失败: ' + '; '.join(inv[:10]))

    trig = _test_triggers_on_copy(db_path)
    if trig:
        raise AssertionError('append-only 或只读约束测试失败: ' + '; '.join(trig[:10]))

    secrets = collect_audit_secrets(dotenv_path=dotenv_path, extra_secrets=extra_secrets)
    leaks = scan_secret_leaks(release_dir, secrets)
    if leaks:
        raise AssertionError('密钥/脱敏泄漏检查失败: ' + '; '.join(leaks[:10]))

    st = PitStore(db_path, readonly=True)
    try:
        db_q_now = compute_db_quality(st._con, manifest)
    finally:
        st.close()
    if json.dumps(db_q_now, sort_keys=True, ensure_ascii=False) != json.dumps(quality['db_quality'], sort_keys=True, ensure_ascii=False):
        raise AssertionError('quality.json 的 db_quality 与数据库当前内容重算不一致（可能篡改）')

    max_miss = manifest.get('expected_checks', {}).get('max_missing_source_days', {})
    for t, lim in max_miss.items():
        got = quality['db_quality']['per_instrument'].get(t, {}).get('missing_source_days')
        if got is None or got > lim:
            raise AssertionError(f'{t} 来源漏数天数 {got} 超过门槛 {lim}')

    acc = acceptance_suite(db_path, manifest, release_dir / 'blobs')
    failed = {k: v for k, v in acc['checks'].items() if not v['ok']}
    if failed:
        raise AssertionError('M2 验收套件未通过项: ' + json.dumps(failed, ensure_ascii=False)[:1500])

    rebuilt_hashes = None
    if rebuild:
        with tempfile.TemporaryDirectory(prefix='ms-pit-rebuild-') as td:
            out_db = Path(td) / 'rebuilt.sqlite'
            rq = rebuild_to_db(release_dir, out_db)
            r_inv = verify_db_invariants(out_db, release_dir / 'blobs')
            if r_inv:
                raise AssertionError(f'离线重建库自身校验失败: {r_inv[:5]}')
            r_acc = acceptance_suite(out_db, manifest, release_dir / 'blobs')
            if not r_acc['ok']:
                raise AssertionError('离线重建库验收未通过')
            st1, st2 = PitStore(db_path, readonly=True), PitStore(out_db, readonly=True)
            try:
                h1 = table_hashes(st1._con)
                h2 = table_hashes(st2._con)
                if h1 != h2 or h1 != quality['db_quality']['table_hashes']:
                    diff_t = [t for t in h1 if h1.get(t) != h2.get(t)]
                    raise AssertionError(f'离线重建逐表行哈希不一致: {diff_t}')
                rebuilt_hashes = h2
            finally:
                st1.close()
                st2.close()
            if json.dumps(rq, sort_keys=True, ensure_ascii=False) != json.dumps(quality, sort_keys=True, ensure_ascii=False):
                raise AssertionError('离线重建生成的完整 quality.json（含推导诊断）与发布版不一致')

    return {'ok': True, 'batch': manifest['batch'], 'db_path': str(db_path),
            'table_hashes': rebuilt_hashes or quality['db_quality']['table_hashes'],
            'acceptance_checks_passed': sum(1 for v in acc['checks'].values() if v['ok'])}


# ---------------- M1 第 8 节十组验收套件 ----------------

def acceptance_suite(db_path: Path | str, manifest: dict | None = None,
                     blobs_dir: Path | str | None = None) -> dict:
    db_path = Path(db_path)
    manifest = manifest or {}
    checks: dict[str, dict] = {}

    def check(name: str, fn):
        try:
            detail = fn()
            checks[name] = {'ok': True, 'detail': detail if detail is not None else 'ok'}
        except Exception as e:
            checks[name] = {'ok': False, 'detail': f'{type(e).__name__}: {str(e)[:400]}'}

    st = PitStore(db_path, readonly=True)

    def real_1_3_interface_contract():
        # query_as_of 不传 known_at 必须 TypeError；naive 时间必须 ValueError；全部返回行 available_ts <= known_ts
        try:
            st.query_as_of('bars')  # type: ignore[call-arg]
            raise AssertionError('未传 known_at 未抛 TypeError')
        except TypeError:
            pass
        for bad_k in ('2026-12-25T18:00:00', '2026-12-25', 'not-a-time'):
            try:
                st.query_as_of('bars', known_at=bad_k)
                raise AssertionError(f'naive/非法 known_at 未拦截: {bad_k}')
            except ValueError:
                pass
        k = '2020-06-15T18:00:00+08:00'
        for ds in ('bars', 'tradable_bars', 'actions', 'macro', 'holdings'):
            for r in st.query_as_of(ds, known_at=k):
                assert r['available_ts'] <= epoch_check(k), (ds, r['available_at'])

    def real_item2_corporate_pdf_chain():
        ca_default = st.query_as_of('actions', known_at='2027-01-01T00:00:00+08:00')
        assert ca_default, '默认 PIT 公司行动为空'
        exp = (manifest or {}).get('expected_checks', {})
        for d in exp.get('required_action_values', []):
            hit = []
            for r in ca_default:
                if r['ticker'] != d['ticker'] or r['kind'] != d['kind']:
                    continue
                if d.get('ex_day') is not None and r['ex_day'] != d['ex_day']:
                    continue
                if 'cash_per_share' in d and abs((r['cash_per_share'] or 0) - d['cash_per_share']) >= 1e-6:
                    continue
                if 'ratio' in d and abs((r['ratio'] or 0) - d['ratio']) >= 1e-8:
                    continue
                hit.append(r)
            assert hit, f'未在默认 PIT 链找到预期公司行动: {d}'
        ref_actions = (manifest or {}).get('reference_actions', [])
        req_cc = set(exp.get('require_cross_checked_tickers', []))
        if req_cc:
            for t in sorted(req_cc):
                ref_div = [r for r in ref_actions if r['ticker'] == t and r['kind'] == '分红']
                ref_spl = [r for r in ref_actions if r['ticker'] == t and r['kind'] == '折算']
                got_div = [r for r in ca_default if r['ticker'] == t and r['kind'] == 'cash_dividend']
                got_spl = [r for r in ca_default if r['ticker'] == t and r['kind'] == 'split']
                assert len(got_div) == len(ref_div) and ref_div, f'{t} 分红覆盖不齐: {len(got_div)} vs {len(ref_div)}'
                assert len(got_spl) == len(ref_spl), f'{t} 折算覆盖不齐: {len(got_spl)} vs {len(ref_spl)}'
        # 510500 2015 折算计划版比例未知 -> 结果版给出精确比例的 vintage 实证
        if req_cc and 'sh510500' in req_cc:
            at_plan = st.query_as_of('actions', known_at='2015-04-04T18:00:00+08:00',
                                     tickers=['sh510500'], include_unverified=True)
            spl_plan = [r for r in at_plan if r['kind'] == 'split' and r['ex_day'] == '2015-04-15']
            assert spl_plan, '2015-04-04 未查到 510500 折算计划版本'
            assert all(r['terms_complete'] == 0 for r in spl_plan), f'计划版不应已知精确比例: {spl_plan}'
            spl_default_plan = st.query_as_of('actions', known_at='2015-04-04T18:00:00+08:00', tickers=['sh510500'])
            assert all(r['ex_day'] != '2015-04-15' for r in spl_default_plan), '比例未知时不得进入默认复权链'
            at_res = st.query_as_of('actions', known_at='2015-04-16T18:00:00+08:00', tickers=['sh510500'])
            spl_res = [r for r in at_res if r['kind'] == 'split' and r['ex_day'] == '2015-04-15']
            assert len(spl_res) == 1 and abs(spl_res[0]['ratio'] - 0.28032483) < 1e-9, f'结果版比例不符: {spl_res}'
        if 'sh510050' in req_cc:
            # 2026-12-02 除息分红公告 SSEDATE=2026-11-25，conservative available_at = 09:30+08:00
            a09 = st.query_as_of('actions', known_at='2026-11-25T09:00:00+08:00', tickers=['sh510050'])
            a10 = st.query_as_of('actions', known_at='2026-11-25T10:00:00+08:00', tickers=['sh510050'])
            assert len(a09) == 18 and max(x['ex_day'] for x in a09) == '2025-12-17', f'09:00 可见分红数异常: {len(a09)}'
            assert len(a10) == 19 and max(x['ex_day'] for x in a10) == '2026-12-02', f'10:00 可见分红数异常: {len(a10)}'
            # 真实库动态复权公式核验：除息日 2026-12-02 close=2.909, prev=2.965, cash=0.052
            adj_rows = st.query_adjusted_bars('sh510050', '2026-11-30', '2026-12-03', known_at='2026-12-05T18:00:00+08:00')
            d02 = [r for r in adj_rows if r['day'] == '2026-12-02'][0]
            assert abs(d02['close_raw'] - 2.909) < 1e-12
            assert abs(d02['tr_gross'] - (2.909 + 0.052) / 2.965) < 1e-12
            assert abs(d02['adj_factor'] - 2.965 / (2.965 - 0.052)) < 1e-12
        return {'default_actions': len(ca_default), 'reference_covered_tickers': sorted(req_cc)}

    def real_item5_halt_layering():
        req = (manifest or {}).get('expected_checks', {}).get('required_halt_days', {})
        if not req:
            return '无 halt 要求配置，跳过'
        for t, days in req.items():
            for d in days:
                raw = st.query_as_of('bars', known_at='2026-12-26T00:00:00+08:00', tickers=[t], start_day=d, end_day=d)
                hrows = [r for r in raw if r['trade_status'] == 'halt']
                assert hrows and all(r['volume'] == 0 and (r['amount'] or 0) == 0 for r in hrows), f'{t} {d} 缺 halt 行'
                tr = st.query_as_of('tradable_bars', known_at='2026-12-26T00:00:00+08:00', tickers=[t], start_day=d, end_day=d)
                assert tr == [], f'{t} {d} 停牌行混入 tradable_bars'
        return f'校验停牌日 {sum(len(v) for v in req.values())} 个'

    def real_item6_publish_day_filter():
        exp = (manifest or {}).get('expected_checks', {})
        t = exp.get('star50_ticker', 'sh000688')
        if t not in [r[0] for r in st._con.execute('SELECT ticker FROM instruments').fetchall()]:
            return '未包含科创50标的，跳过'
        pub = st._con.execute('SELECT publish_day FROM instruments WHERE ticker=?', (t,)).fetchone()[0]
        assert pub, f'{t} publish_day 为空'
        k_pre = '2020-01-15T18:00:00+08:00'
        q_tr = st.query_as_of('tradable_bars', known_at=k_pre, tickers=[t], start_day='2020-01-15', end_day='2020-01-15')
        assert q_tr == [], f'{t} 发布日前默认 tradable_bars 泄漏回溯点位'
        q_bars = st.query_as_of('bars', known_at=k_pre, tickers=[t], start_day='2020-01-15', end_day='2020-01-15')
        assert q_bars == [], f'{t} 发布日前默认 bars 泄漏回溯点位'
        q_incl = st.query_as_of('bars', known_at=k_pre, tickers=[t], start_day='2020-01-15', end_day='2020-01-15',
                                include_backfilled=True)
        assert q_incl and all(r['backfilled'] == 1 for r in q_incl), f'{t} include_backfilled=True 应返回 backfilled=1'
        pub_day_rows = st.query_as_of('tradable_bars', known_at=pub + 'T18:00:00+08:00', tickers=[t], start_day=pub, end_day=pub)
        assert pub_day_rows and all(r['backfilled'] == 0 for r in pub_day_rows), f'{t} 发布日当天未正常返回'
        return f'{t} publish_day={pub}，发布前回溯查询默认 0 行、显式 include_backfilled 可见且全部打标'

    def real_item8_quarantine_and_units():
        req_q = (manifest or {}).get('expected_checks', {}).get('required_quarantine', [])
        for rq in req_q:
            rows = st._con.execute('SELECT COUNT(*) FROM quarantine WHERE ticker=? AND day=? AND category=?',
                                   (rq['ticker'], rq['day'], rq['category'])).fetchone()[0]
            assert rows >= 1, f'quarantine 缺少预期记录 {rq}'
            in_raw = st._con.execute('SELECT COUNT(*) FROM raw_bars WHERE ticker=? AND day=?',
                                     (rq['ticker'], rq['day'])).fetchone()[0]
            assert in_raw == 0, f'被隔离行进入了 raw_bars: {rq}'
        # 单位一致性：ETF 平均成交额/成交量 应与收盘价同一量级（检验手/股、万元/元、亿/元换算）
        for (t,) in st._con.execute("SELECT ticker FROM instruments WHERE kind='etf' ORDER BY ticker").fetchall():
            row = st._con.execute('''SELECT COUNT(*), AVG(amount/volume), AVG(close) FROM raw_bars
                                     WHERE ticker=? AND trade_status='normal' AND volume>0 AND amount IS NOT NULL
                                       AND day >= '2024-01-01' ''', (t,)).fetchone()
            if row and row[0] > 100:
                ratio = row[1] / row[2]
                assert 0.2 <= ratio <= 5.0, f'{t} 单位换算异常：均额/均量 / 均价 = {ratio:.4f}'
        return f'预期隔离 {len(req_q)} 项全部在 quarantine 且不在 raw_bars；ETF 量额/价格单位比例校验通过'

    def real_item4_10_macro_alfred():
        exp = (manifest or {}).get('expected_checks', {})
        if not exp.get('check_alfred_baa10y'):
            return '未配置 ALFRED BAA10Y 实数据断言，跳过'
        vcs = st._con.execute("SELECT vintage_coverage_start FROM series_meta WHERE series_id='BAA10Y'").fetchone()[0]
        assert vcs == '2014-01-27', f'BAA10Y vintage_coverage_start={vcs} 与实测版本起点 2014-01-27 不符'
        m05 = st.query_latest_macro('BAA10Y', known_at='2026-12-25T05:00:00+08:00')
        m07 = st.query_latest_macro('BAA10Y', known_at='2026-12-25T07:00:00+08:00')
        assert m05 and m05['effective_day'] == '2026-12-22' and abs(m05['value'] - 1.58) < 1e-9, f'05:00 可见观测错误: {m05}'
        assert m07 and m07['effective_day'] == '2026-12-23' and abs(m07['value'] - 1.58) < 1e-9, f'07:00 可见观测错误: {m07}'
        # 版本盲区标记：known_at 早于 2014-01-27 时 vintage_unverified 必须为 1
        early = st.query_as_of('macro', known_at='2008-06-01T12:00:00+08:00', series_ids=['BAA10Y'])
        if early:
            assert all(r['vintage_unverified'] == 1 for r in early)
        # DGS10 在 2026-12-25 圣诞美股休市（A股开市）不得引用 12-26 才发布的数据
        dgs = st.query_latest_macro('DGS10', known_at='2026-12-25T18:00:00+08:00')
        if dgs:
            assert dgs['effective_day'] <= '2026-12-24', f'圣诞休市日引用了未来观测: {dgs}'
            assert epoch_check(dgs['available_at']) <= epoch_check('2026-12-25T18:00:00+08:00')
        # INDPRO 真实修订：同一 2025-01-01 在不同 known_at 得到不同版本值且历史版本均保留
        ind_early = st.query_as_of('macro', known_at='2025-03-20T23:59:00+08:00', series_ids=['INDPRO'], start_day='2025-01-01', end_day='2025-01-01')
        ind_late = st.query_as_of('macro', known_at='2025-12-01T23:59:00+08:00', series_ids=['INDPRO'], start_day='2025-01-01', end_day='2025-01-01')
        # 注意 INDPRO 序列 available_at 使用 conservative_rule（版本日美中时间 23:59），因此 2025-03-20 23:59 Chicago = 北京 2025-03-21 12:59
        ind_early2 = st.query_as_of('macro', known_at='2025-03-21T18:00:00+08:00', series_ids=['INDPRO'], start_day='2025-01-01', end_day='2025-01-01')
        assert ind_early2 and abs(ind_early2[0]['value'] - 103.435) < 1e-6, f'INDPRO 早期版本应为 103.435: {ind_early2}'
        assert ind_late and abs(ind_late[0]['value'] - 100.0647) < 1e-6, f'INDPRO 晚期修订版应为 100.0647: {ind_late}'
        all_ind = st._con.execute("SELECT COUNT(*) FROM macro_vintages WHERE series_id='INDPRO' AND effective_day='2025-01-01'").fetchone()[0]
        assert all_ind >= 5, f'INDPRO 历史修订版本未全部保留（仅 {all_ind} 条）'
        return {'BAA10Y_05_latest': m05['effective_day'], 'BAA10Y_07_latest': m07['effective_day'],
                'DGS10_xmas_latest': dgs['effective_day'] if dgs else None, 'INDPRO_versions_kept': all_ind}

    # ---------------- 临时副本注入标准向量测试 ----------------

    def run_injected_on_temp_copy():
        with tempfile.TemporaryDirectory(prefix='ms-pit-vec-') as td:
            cp = Path(td) / 'copy.sqlite'
            shutil.copy2(db_path, cp)
            wb = PitStore(cp, readonly=False)
            try:
                con = wb._con
                src_id = con.execute('SELECT source_id FROM sources LIMIT 1').fetchone()[0]
                blob_sha = con.execute('SELECT sha256 FROM blobs LIMIT 1').fetchone()[0]
                # 基础日历注入 2025-2026 工作日（CN 市场若用其他 market 不影响）
                from datetime import date as _date, timedelta as _td
                for y0, y1 in ((2025, 1), (2026, 3)):
                    d = _date(y0, 1, 1)
                    end = _date(y1, 12, 31)
                    while d <= end:
                        iso = d.isoformat()
                        con.execute('INSERT OR IGNORE INTO calendar(market, day, is_open, note, source_id) VALUES (?, ?, ?, ?, ?)',
                                    ('CN', iso, 1 if d.weekday() < 5 else 0, '测试向量日历', src_id))
                        d += _td(days=1)

                def mk_inst(ticker):
                    con.execute('''INSERT INTO instruments(ticker, code, name, kind, exchange, currency, listing_day, publish_day,
                                   price_source_id, agency, unit_scale_hint) VALUES (?, ?, ?, 'etf', 'SSE', 'CNY', '2020-01-01', NULL, ?, 'test', 1.0)''',
                                (ticker, ticker[-6:], ticker, src_id))

                def mk_bar(ticker, day, close, avail_iso, rev=1):
                    t = explicit_times(avail_iso, avail_iso, 'official_release')
                    con.execute('''INSERT INTO raw_bars(ticker, day, open, high, low, close, volume, amount, trade_status, adjustment,
                                   backfilled, quality_flag, revision_seq, announced_at, available_at, announced_ts, available_ts,
                                   utc_offset_minutes, captured_at, availability_basis, source_id, agency, blob_sha256)
                                   VALUES (?, ?, ?, ?, ?, ?, 1000, 10000, 'normal', 'raw', 0, 'ok', ?, ?, ?, ?, ?, 480, ?, 'official_release', ?, 'test', ?)''',
                                (ticker, day, close, close * 1.01, close * 0.99, close, rev,
                                 t['announced_at'], t['available_at'], t['announced_ts'], t['available_ts'],
                                 avail_iso, src_id, blob_sha))

                def mk_macro(sid, eff, val, vd, avail_iso):
                    t = explicit_times(avail_iso, avail_iso, 'official_release')
                    con.execute('''INSERT INTO macro_vintages(series_id, effective_day, value, missing_raw, vintage_day,
                                   revision_seq, announced_at, announced_ts, available_at, available_ts, utc_offset_minutes,
                                   captured_at, availability_basis, output_type, units, value_kind, source_id, agency, blob_sha256)
                                   VALUES (?, ?, ?, NULL, ?, 1, ?, ?, ?, ?, 0, ?, 'official_release', '3', 'lin', 'level', ?, 'test', ?)''',
                                (sid, eff, val, vd, t['announced_at'], t['announced_ts'], t['available_at'], t['available_ts'],
                                 avail_iso, src_id, blob_sha))

                # 1) 持仓 period_end vs announced_at
                mk_inst('TESTHOLD1')
                th = explicit_times('2025-10-25T10:00:00+08:00', '2025-10-25T10:00:00+08:00', 'official_release')
                con.execute('''INSERT INTO fund_holdings(fund_code, period_end, effective_day, stock_code, weight_pct, shares_wan,
                               market_value_wan, revision_seq, announced_at, announced_ts, available_at, available_ts,
                               availability_basis, captured_at, source_id, agency, blob_sha256)
                               VALUES ('TESTFUND', '2025-09-30', '2025-09-30', '600000', 2.5, 10, 50, 1, ?, ?, ?, ?, 'official_release', ?, ?, 'test', ?)''',
                            (th['announced_at'], th['announced_ts'], th['available_at'], th['available_ts'], th['available_at'], src_id, blob_sha))

                # 2) 同有效日两版本 append-only
                mk_inst('TESTPIT1')
                mk_bar('TESTPIT1', '2026-01-05', 10.0, '2026-01-05T18:00:00+08:00', rev=1)
                mk_bar('TESTPIT1', '2026-01-05', 10.5, '2026-01-08T18:00:00+08:00', rev=2)

                # 4) 圣诞后发布宏观行
                con.execute("INSERT INTO series_meta(series_id, name, source_id, agency, timezone, frequency, units) VALUES ('TESTMACRO_X', 't', ?, 'test', 'America/Chicago', 'D', 'pct')", (src_id,))
                mk_macro('TESTMACRO_X', '2026-12-25', 4.2, '2026-12-26', '2026-12-26T06:00:00+08:00')
                mk_macro('TESTMACRO_X', '2026-12-24', 4.1, '2026-12-25', '2026-12-25T06:00:00+08:00')

                # 7) 未来分红动态复权标的
                mk_inst('TESTDIV')
                mk_bar('TESTDIV', '2026-01-05', 10.0, '2026-01-05T18:00:00+08:00')
                mk_bar('TESTDIV', '2026-01-06', 9.1, '2026-01-06T18:00:00+08:00')
                con.commit()

                # 断言 A：持仓 10-01 不可见、10-25 公告后可见
                assert wb.query_as_of('holdings', known_at='2025-10-01T18:00:00+08:00', tickers=['TESTFUND']) == []
                assert wb.query_as_of('holdings', known_at='2025-10-25T09:59:00+08:00', tickers=['TESTFUND']) == []
                h_ok = wb.query_as_of('holdings', known_at='2025-10-25T10:01:00+08:00', tickers=['TESTFUND'])
                assert len(h_ok) == 1 and h_ok[0]['available_at'] == '2025-10-25T10:00:00+08:00'

                # 断言 B：10.0 与 10.5 两版本都保留，as-of 正确切换
                raw_cnt = con.execute("SELECT COUNT(*) FROM raw_bars WHERE ticker='TESTPIT1' AND day='2026-01-05'").fetchone()[0]
                assert raw_cnt == 2, f'历史版本被覆盖，只剩 {raw_cnt} 行'
                v1 = wb.query_as_of('bars', known_at='2026-01-06T12:00:00+08:00', tickers=['TESTPIT1'], start_day='2026-01-05', end_day='2026-01-05')
                v2 = wb.query_as_of('bars', known_at='2026-01-09T12:00:00+08:00', tickers=['TESTPIT1'], start_day='2026-01-05', end_day='2026-01-05')
                assert len(v1) == 1 and v1[0]['close'] == 10.0
                assert len(v2) == 1 and v2[0]['close'] == 10.5

                # 断言 C：圣诞已休市，12-26 才发布的 12-25 值不可见；跨市场时区边界函数检查
                cx = wb.query_as_of('macro', known_at='2026-12-25T18:00:00+08:00', series_ids=['TESTMACRO_X'])
                assert len(cx) == 1 and cx[0]['effective_day'] == '2026-12-24'
                ts_c, iso_c, off_c = local_wall_time('2026-12-24', '16:03', 'America/Chicago')
                assert off_c == -360 and iso_c == '2026-12-24T16:03:00-06:00', (iso_c, off_c)
                _, iso_s, off_s = local_wall_time('2026-07-15', '16:03', 'America/Chicago')
                assert off_s == -300 and iso_s == '2026-07-15T16:03:00-05:00'
                assert iso_c == '2026-12-24T16:03:00-06:00' and ts_c == epoch_check('2026-12-25T06:03:00+08:00')

                # 断言 D：未来分红公告不改变旧 known_at 的复权因子/总回报，公告后按公式更新且原始价不变
                t_old = '2026-01-10T18:00:00+08:00'
                before = wb.query_adjusted_bars('TESTDIV', '2026-01-05', '2026-01-06', known_at=t_old)
                assert len(before) == 2 and before[1]['adj_factor'] == 1.0 and abs(before[1]['tr_gross'] - 0.91) < 1e-12
                # 在旧 known_at 之后才公告的新分红
                ta = explicit_times('2026-01-12T10:00:00+08:00', '2026-01-12T10:00:00+08:00', 'official_release')
                con.execute('''INSERT INTO corporate_actions(action_group, ticker, kind, revision_seq, record_day, official_ex_day,
                               ex_day, pay_day, cash_per_share, ratio, terms_complete, announced_at, announced_ts, available_at,
                               available_ts, availability_basis, announcement_url, announcement_sha256, text_sha256,
                               text_extract_tool, verification_status, include_in_pit_default, captured_at, source_id, agency)
                               VALUES ('TESTDIV:cash_dividend:2026-01-05', 'TESTDIV', 'cash_dividend', 1, '2026-01-05', '2026-01-06',
                               '2026-01-06', '2026-01-12', 1.0, 1.0, 1, ?, ?, ?, ?, 'official_release',
                               'https://example.com/fake-test-div.pdf', ?, ?, 'unit-test-fixture', 'cross_checked', 1, ?, ?, 'test')''',
                            (ta['announced_at'], ta['announced_ts'], ta['available_at'], ta['available_ts'],
                             blob_sha, blob_sha, ta['available_at'], src_id))
                con.commit()
                after_old = wb.query_adjusted_bars('TESTDIV', '2026-01-05', '2026-01-06', known_at=t_old)
                assert after_old == before, '旧 known_at 的复权结果因后插入分红而改变！'
                after_new = wb.query_adjusted_bars('TESTDIV', '2026-01-05', '2026-01-06', known_at='2026-01-13T18:00:00+08:00')
                assert after_new[1]['close_raw'] == 9.1, '原始不复权价被改动'
                assert abs(after_new[1]['tr_gross'] - (9.1 * 1 + 1.0) / 10.0) < 1e-12, f"tr_gross 未按公式更新: {after_new[1]['tr_gross']}"
                assert abs(after_new[1]['adj_factor'] - 10.0 / 9.0) < 1e-12, f"adj_factor 不符: {after_new[1]['adj_factor']}"

                # 断言 E：append-only 触发器对全部 5 张表 UPDATE/DELETE 硬拦截
                trig_tables = []
                for t in APPEND_ONLY_TABLES:
                    cnt = con.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0]
                    if cnt == 0:
                        continue
                    trig_tables.append(t)
                    for stmt in (f'UPDATE {t} SET rowid=rowid WHERE rowid IN (SELECT rowid FROM {t} LIMIT 1)',
                                 f'DELETE FROM {t} WHERE rowid IN (SELECT rowid FROM {t} LIMIT 1)'):
                        try:
                            con.execute(stmt)
                            raise AssertionError(f'append-only 表 {t} 未拦截 {stmt}')
                        except sqlite3.IntegrityError:
                            pass
                return {'injected_items': [1, 3, 4, 5, 7], 'trigger_tables_tested': sorted(trig_tables)}
            finally:
                wb.close()

    check('item1_3_query_contract_enforced', real_1_3_interface_contract)
    check('item2_corporate_action_pdf_chain_and_vintage', real_item2_corporate_pdf_chain)
    check('item5_halt_volume0_layering', real_item5_halt_layering)
    check('item6_index_publish_day_vs_backfill', real_item6_publish_day_filter)
    check('item7_8_units_and_quarantine_silent_failures', real_item8_quarantine_and_units)
    check('item4_10_alfred_vintages_timezone_holiday', real_item4_10_macro_alfred)
    check('injected_vectors_items_1_3_4_5_7_and_triggers', run_injected_on_temp_copy)

    st.close()
    return {'ok': all(v['ok'] for v in checks.values()), 'checks': checks}


def epoch_check(s: str) -> int:
    from .timeutil import epoch
    return epoch(s)
