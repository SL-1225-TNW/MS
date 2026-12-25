"""离线确定性建库器：只依赖 (manifest: dict, blobs_dir: Path)。

联网 fetch 下载原始字节存为 SHA-256 blob 后写入 manifest，再调用本模块建库；
离线 rebuild 在临时目录用同一 manifest 与 blobs 重跑本模块，逐表逐行哈希必须完全一致。
"""
from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

from .blobs import read_blob_verified, sha256_bytes
from .ingest import (collect_announcement_pages, compact_pdf_text, is_dividend_candidate_title,
                     is_split_candidate_title, parse_baostock_payload, parse_csi_basic_info,
                     parse_csi_index_perf, parse_dividend_pdf, parse_fred_vintagedates,
                     parse_fred_wide_changes, parse_split_pdf, parse_sse_dayk)
from .schema import SCHEMA_VERSION
from .store import PitStore
from .timeutil import assert_day, cn_announcement_times, epoch, norm_yyyymmdd


def _d_range(start_day: str, end_day: str):
    d0 = date.fromisoformat(start_day)
    d1 = date.fromisoformat(end_day)
    while d0 <= d1:
        yield d0.isoformat()
        d0 += timedelta(days=1)


_HASH_ORDER = {
    'meta': 'key', 'blobs': 'sha256', 'sources': 'source_id', 'instruments': 'ticker',
    'calendar': 'market, day', 'series_meta': 'series_id',
}


def table_hashes(con) -> dict[str, dict]:
    from .schema import ALL_TABLES
    out = {}
    for t in ALL_TABLES:
        order = _HASH_ORDER.get(t, 'id')
        rows = con.execute(f'SELECT * FROM {t} ORDER BY {order}').fetchall()
        payload = json.dumps([list(r) for r in rows], ensure_ascii=False, separators=(',', ':'))
        out[t] = {'rows': len(rows), 'sha256': sha256_bytes(payload.encode('utf-8'))}
    return out


class _UF:
    def __init__(self, n: int):
        self.p = list(range(n))

    def find(self, x: int) -> int:
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def union(self, a: int, b: int):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[max(ra, rb)] = min(ra, rb)


def _resolve_ex_day(normal_days_sorted: list[str], record_day: str | None, official_ex_day: str | None,
                    kind: str = 'cash_dividend') -> str:
    if record_day:
        for d in normal_days_sorted:
            if d > record_day:
                return d
    if official_ex_day:
        # 拆分/折算：官方份额拆分日常为“日终登记”，且可能当日停牌，故取严格大于 official_ex_day 的首个正常交易日；
        # 现金分红：除息日本身即为开盘生效交易日，取 >= official_ex_day。
        for d in normal_days_sorted:
            if (kind == 'split' and d > official_ex_day) or (kind != 'split' and d >= official_ex_day):
                return d
    raise ValueError(f'无法从已知交易行情确定公司行动价格生效交易日（kind={kind}, record_day={record_day}, official_ex_day={official_ex_day}）')


def build_from_manifest(manifest: dict, blobs_dir: Path | str, out_db: Path | str) -> dict:
    blobs_dir = Path(blobs_dir)
    if int(manifest.get('schema_version', 0)) != SCHEMA_VERSION:
        raise ValueError(f'manifest schema_version 不符: {manifest.get("schema_version")}')
    for sub in ('sources', 'instruments', 'bar_steps', 'series_meta', 'macro_steps'):
        if sub not in manifest:
            raise ValueError(f'manifest 缺少字段 {sub}')

    # 1. 收集所有声明的 blob 并逐一离线校验 SHA-256；同时收集角色与媒体类型
    blob_info: dict[str, tuple[str, str, str, int]] = {}

    def reg(sha: str, role: str, media_type: str, created_at: str):
        raw = read_blob_verified(blobs_dir, sha)  # 哈希不符立即失败
        info = (role, media_type, created_at, len(raw))
        if sha not in blob_info:
            blob_info[sha] = info
        elif blob_info[sha][0] != role and role in ('pdf_text', 'announcement_pdf'):
            pass

    cal_step = manifest['calendar']
    reg(cal_step['blob_sha256'], 'calendar_sse_dayk', 'application/json', cal_step['captured_at'])
    for sha in manifest.get('csi_info_blobs', {}).values():
        reg(sha, 'csi_basic_info', 'application/json', manifest['finished_at'])
    for step in manifest['bar_steps']:
        reg(step['blob_sha256'], 'raw_bars_payload', 'application/json', step['captured_at'])
    for step in manifest.get('announcement_windows', []):
        for pg in step['pages']:
            reg(pg['blob_sha256'], 'announcement_page_json', 'application/json', pg['captured_at'])
    for url, ev in manifest.get('pdf_evidence', {}).items():
        reg(ev['pdf_blob_sha256'], 'announcement_pdf', 'application/pdf', ev['captured_at'])
        reg(ev['text_sha256'], 'pdf_text', 'text/plain', ev['captured_at'])
    for sm in manifest.get('series_meta_blobs', {}).values():
        reg(sm['vintagedates_blob_sha256'], 'fred_vintagedates', 'application/json', sm['captured_at'])
    for step in manifest['macro_steps']:
        reg(step['blob_sha256'], 'fred_observations_json', 'application/json', step['captured_at'])

    # blobs 目录不允许存在孤儿文件（防止离线重建混入未声明材料）
    on_disk = {p.name for p in Path(blobs_dir).iterdir() if p.is_file()}
    if on_disk != set(blob_info.keys()):
        raise ValueError(f'blobs 目录存在未在 manifest 声明的文件或缺失文件: extra={len(on_disk - set(blob_info))}, missing={len(set(blob_info) - on_disk)}')

    store = PitStore.create(out_db)
    try:
        con = store._con
        # sources / instruments
        src_rows = sorted(manifest['sources'], key=lambda r: r['source_id'])
        store.insert_rows('sources', src_rows)
        store.insert_rows('blobs', [
            {'sha256': sha, 'size_bytes': info[3], 'media_type': info[1], 'role': info[0], 'created_at': info[2]}
            for sha, info in sorted(blob_info.items())
        ])

        # calendar 从 SSE 000001 原始 dayk blob 提取开市日集合
        cal_raw = read_blob_verified(blobs_dir, cal_step['blob_sha256'])
        cal_obj = json.loads(cal_raw.decode('utf-8'))
        if str(cal_obj.get('code')) != cal_step['index_code']:
            raise ValueError('日历基准指数代码不符')
        open_days = {norm_yyyymmdd(r[0]) for r in cal_obj['kline']}
        asof = assert_day(manifest['asof'])
        cal_rows = []
        for day in _d_range(cal_step['start_day'], asof):
            is_open = 1 if day in open_days else 0
            cal_rows.append({'market': cal_step['market'], 'day': day, 'is_open': is_open,
                             'note': 'SSE 000001 开市日' if is_open else '非开市日（休市/周末/节假日）',
                             'source_id': cal_step['source_id']})
        store.insert_rows('calendar', cal_rows)

        # instruments：指数 publish_day / base_day 直接从 CSI 基本信息 blob 重算（不信二手手填）
        inst_map = {}
        for ins in manifest['instruments']:
            row = dict(ins)
            sha_info = manifest.get('csi_info_blobs', {}).get(row['ticker'])
            if sha_info:
                info = parse_csi_basic_info(read_blob_verified(blobs_dir, sha_info), code=row['code'])
                row['base_day'] = info['base_day']
                row['publish_day'] = info['publish_day']
                if row.get('name') in (None, '', row['code']):
                    row['name'] = info['name']
            if row['publish_day'] and row['base_day']:
                pass
            inst_map[row['ticker']] = row
        store.insert_rows('instruments', [inst_map[k] for k in sorted(inst_map)])

        # raw_bars + quarantine
        bars_all, quar_all = [], []
        for step in sorted(manifest['bar_steps'], key=lambda s: (s['ticker'], s['source_id'], s['kind'], s['blob_sha256'])):
            raw = read_blob_verified(blobs_dir, step['blob_sha256'])
            ins = inst_map[step['ticker']]
            pub = ins['publish_day']
            kw = dict(ticker=step['ticker'], captured_at=step['captured_at'],
                      source_id=step['source_id'], agency=step['agency'],
                      blob_sha256=step['blob_sha256'], open_days=open_days)
            if step['kind'] == 'sse_dayk':
                b, q = parse_sse_dayk(raw, code=ins['code'], publish_day=pub, **kw)
            elif step['kind'] == 'csi_index_perf':
                b, q = parse_csi_index_perf(raw, code=ins['code'], publish_day=pub, **kw)
            elif step['kind'] == 'baostock':
                b, q = parse_baostock_payload(raw, **kw)
            else:
                raise ValueError(f'未知 bar step kind: {step["kind"]}')
            bars_all.extend(b)
            quar_all.extend(q)

        # 同源同日重复行处理：值完全相同则去重，不同则保留首条并把其余隔离进 duplicate_conflict
        by_src_day: dict[tuple[str, str, str], list[dict]] = {}
        for b in bars_all:
            by_src_day.setdefault((b['ticker'], b['day'], b['source_id']), []).append(b)
        dedup_bars = []
        for key in sorted(by_src_day):
            grp = by_src_day[key]
            grp_sorted = sorted(grp, key=lambda r: (r['open'], r['high'], r['low'], r['close'], r['volume']))
            keep = grp_sorted[0]
            dedup_bars.append(keep)
            for extra in grp_sorted[1:]:
                q = {'ticker': key[0], 'day': key[1], 'category': 'duplicate_conflict',
                     'reason': '同源同日出现不同数值的重复 K 线，已隔离',
                     'row_sha256': sha256_bytes(json.dumps(extra, sort_keys=True).encode('utf-8')),
                     'raw_json': json.dumps(extra, ensure_ascii=False, sort_keys=True),
                     'source_id': key[2], 'captured_at': keep['captured_at'], 'blob_sha256': keep['blob_sha256']}
                quar_all.append(q)
        bars_all = dedup_bars

        # 按 (ticker, day) 给跨源/多版本编号 revision_seq 并排序插入；
        # 同一 available_ts 下优先级 normal > halt > unknown（编号越大越优先，与 query_as_of 的 ORDER BY revision_seq DESC 对齐）
        prio_rank = {'unknown': 0, 'halt': 1, 'normal': 2}
        by_td: dict[tuple[str, str], list[dict]] = {}
        for b in bars_all:
            by_td.setdefault((b['ticker'], b['day']), []).append(b)
        final_bars = []
        for td in sorted(by_td):
            grp = sorted(by_td[td], key=lambda r: (r['available_ts'], prio_rank.get(r['trade_status'], 0), r['source_id']))
            for idx, r in enumerate(grp, start=1):
                rr = dict(r)
                rr['revision_seq'] = idx
                final_bars.append(rr)
        store.insert_rows('raw_bars', final_bars)

        # corporate_actions：由公告分页 blob + PDF 文本 blob 完全离线推导
        ann_by_ticker: dict[str, dict[str, dict]] = {}
        window_stats = []
        for win in sorted(manifest.get('announcement_windows', []), key=lambda w: (w['ticker'], w['year'])):
            pages = []
            for pg in sorted(win['pages'], key=lambda p: p['page_no']):
                pages.append((pg['blob_sha256'], read_blob_verified(blobs_dir, pg['blob_sha256'])))
            anns = collect_announcement_pages(pages, expected_code=win['code'])
            window_stats.append({'ticker': win['ticker'], 'year': win['year'], 'pages': len(pages),
                                 'total_anns': len(anns)})
            tmap = ann_by_ticker.setdefault(win['ticker'], {})
            for a in anns:
                tmap[a['url']] = a

        pdf_ev = manifest.get('pdf_evidence', {})
        parsed_cands = []
        unparsed_or_missing_pdf = []
        for ticker in sorted(ann_by_ticker):
            for url, a in sorted(ann_by_ticker[ticker].items(), key=lambda kv: (kv[1]['sse_date'], kv[0])):
                kind_hint = None
                if is_dividend_candidate_title(a['title']):
                    kind_hint = 'cash_dividend'
                elif is_split_candidate_title(a['title']):
                    kind_hint = 'split'
                if not kind_hint:
                    continue
                ev = pdf_ev.get(url)
                if not ev:
                    unparsed_or_missing_pdf.append({'ticker': ticker, 'url': url, 'title': a['title'],
                                                    'ssedate': a['sse_date'], 'reason': '候选公告 PDF 未下载或无文本证据，不进入 PIT 默认链'})
                    continue
                pdf_raw = read_blob_verified(blobs_dir, ev['pdf_blob_sha256'])
                if not pdf_raw.startswith(b'%PDF-'):
                    raise ValueError(f'公告证据文件不是有效 PDF 头: {url}')
                text_raw = read_blob_verified(blobs_dir, ev['text_sha256'])
                compact = compact_pdf_text(text_raw.decode('utf-8'))
                parsed = parse_dividend_pdf(compact) if kind_hint == 'cash_dividend' else parse_split_pdf(compact)
                has_date_anchor = parsed.get('record_day') is not None or parsed.get('official_ex_day') is not None
                # 拆分计划/提示公告允许只有公式与日期（ratio=None -> terms_complete=0 早期版本）；
                # 现金分红则必须有数值现金与日期锚点才进入公司行动版本链
                ok_cand = has_date_anchor and (kind_hint == 'split' or parsed.get('cash_per_share') is not None)
                if not ok_cand:
                    unparsed_or_missing_pdf.append({'ticker': ticker, 'url': url, 'title': a['title'],
                                                    'ssedate': a['sse_date'],
                                                    'reason': 'PDF 缺少锚定日期（或现金分红缺少现金金额），不进入公司行动'})
                    continue
                t_times = cn_announcement_times(a['sse_date'])
                row = {**parsed, **t_times, 'ticker': ticker, 'kind': kind_hint,
                       'url': url, 'title': a['title'], 'ssedate': a['sse_date'],
                       'pdf_blob_sha256': ev['pdf_blob_sha256'], 'text_sha256': ev['text_sha256'],
                       'text_extract_tool': ev['text_extract_tool'],
                       'captured_at': ev['captured_at'], 'source_id': ev['source_id'],
                       'agency': ev['agency']}
                parsed_cands.append(row)

        # 用并查集把同一公司行动的多份公告（计划、实施、结果）合并为 action_group 的多个 revision
        by_tk: dict[tuple[str, str], list[dict]] = {}
        for c in parsed_cands:
            by_tk.setdefault((c['ticker'], c['kind']), []).append(c)
        normal_days_by_t: dict[str, list[str]] = {}
        for b in final_bars:
            if b['trade_status'] == 'normal':
                normal_days_by_t.setdefault(b['ticker'], []).append(b['day'])
        for t in normal_days_by_t:
            normal_days_by_t[t] = sorted(set(normal_days_by_t[t]))

        ref_actions = manifest.get('reference_actions', [])
        require_cc = set(manifest.get('expected_checks', {}).get('require_cross_checked_tickers', []))
        ca_rows = []
        ref_matched_keys: set[tuple] = set()
        mismatch_details = []

        for (ticker, kind) in sorted(by_tk):
            items = sorted(by_tk[(ticker, kind)], key=lambda r: (r['available_ts'], r['url']))
            uf = _UF(len(items))
            for i in range(len(items)):
                for j in range(i + 1, len(items)):
                    d1 = {x for x in (items[i]['record_day'], items[i]['official_ex_day']) if x}
                    d2 = {x for x in (items[j]['record_day'], items[j]['official_ex_day']) if x}
                    if d1 & d2:
                        uf.union(i, j)
            groups: dict[int, list[dict]] = {}
            for i in range(len(items)):
                groups.setdefault(uf.find(i), []).append(items[i])
            grp_list = sorted(groups.values(), key=lambda g: min(
                (x for r in g for x in (r['record_day'], r['official_ex_day']) if x)))

            for grp in grp_list:
                dates_all = sorted({x for r in grp for x in (r['record_day'], r['official_ex_day']) if x})
                if not dates_all:
                    continue
                grp_key = dates_all[0]
                action_group = f'{ticker}:{kind}:{grp_key}'
                # 先做字段携带：随时间推进，未重述字段继承此前已知非空值
                acc = {'record_day': None, 'official_ex_day': None, 'pay_day': None,
                       'cash_per_share': None, 'ratio': None}
                tmp_rows = []
                for rev_seq, r in enumerate(grp, start=1):
                    for k in acc:
                        if r.get(k) is not None:
                            acc[k] = r[k]
                    rec_d = acc['record_day']
                    off_ex = acc['official_ex_day']
                    ex_day = _resolve_ex_day(normal_days_by_t.get(ticker, []), rec_d, off_ex, kind)
                    cash = acc['cash_per_share'] if kind == 'cash_dividend' else (0.0 if acc['ratio'] is not None else None)
                    ratio = (1.0 if cash is not None else None) if kind == 'cash_dividend' else acc['ratio']
                    # ex_day 已由真实正常交易 bar 解析保证非空；条款完整只需现金/比例数值本身已公告
                    if kind == 'cash_dividend':
                        terms_complete = int(cash is not None)
                    else:
                        terms_complete = int(ratio is not None)
                    row = {
                        'action_group': action_group, 'ticker': ticker, 'kind': kind, 'revision_seq': rev_seq,
                        'record_day': rec_d, 'official_ex_day': off_ex, 'ex_day': ex_day,
                        'pay_day': acc['pay_day'], 'cash_per_share': cash, 'ratio': ratio,
                        'terms_complete': terms_complete,
                        'announced_at': r['announced_at'], 'announced_ts': r['announced_ts'],
                        'available_at': r['available_at'], 'available_ts': r['available_ts'],
                        'announcement_time_precision': 'date',
                        'availability_basis': r['availability_basis'],
                        'announcement_url': r['url'], 'announcement_sha256': r['pdf_blob_sha256'],
                        'text_sha256': r['text_sha256'], 'text_extract_tool': r['text_extract_tool'],
                        'captured_at': r['captured_at'], 'source_id': r['source_id'], 'agency': r['agency'],
                    }
                    tmp_rows.append(row)

                # 与 ms/quotes 已核验公司行动交叉核对（如有参考数据）
                ref_kind = '分红' if kind == 'cash_dividend' else '折算'
                cand_refs = [r for r in ref_actions if r['ticker'] == ticker and r['kind'] == ref_kind]
                final_ex = tmp_rows[-1]['ex_day']
                hit_ref = None
                for ref in cand_refs:
                    if ref['effective'] == final_ex:
                        hit_ref = ref
                        break
                cluster_status = 'pdf_only'
                if hit_ref is not None:
                    rkey = (ticker, hit_ref['kind'], hit_ref['effective'])
                    ref_matched_keys.add(rkey)
                    # 取本簇最后一条 terms_complete=1 的修订与参考数值比对
                    complete_revs = [r for r in tmp_rows if r['terms_complete'] == 1]
                    last_c = complete_revs[-1] if complete_revs else None
                    cash_ok = last_c is not None and abs((last_c['cash_per_share'] or 0.0) - float(hit_ref['cash'])) <= 1e-6
                    ratio_ok = last_c is not None and abs(float(last_c['ratio'] or 0.0) - float(hit_ref['ratio'])) <= 1e-4
                    if last_c is not None and cash_ok and ratio_ok:
                        cluster_status = 'cross_checked'
                    else:
                        cluster_status = 'mismatch_quarantined'
                        mismatch_details.append({'action_group': action_group, 'reference': hit_ref,
                                                 'parsed_last': last_c and {'ex_day': last_c['ex_day'], 'cash': last_c['cash_per_share'], 'ratio': last_c['ratio']}})
                for r in tmp_rows:
                    r['verification_status'] = cluster_status
                    inc = 1 if r['terms_complete'] == 1 else 0
                    if ticker in require_cc and cluster_status != 'cross_checked':
                        inc = 0
                    if cluster_status == 'mismatch_quarantined':
                        inc = 0
                    r['include_in_pit_default'] = inc
                ca_rows.extend(tmp_rows)

        unmatched_refs = []
        for r in ref_actions:
            rkey = (r['ticker'], r['kind'], r['effective'])
            if rkey not in ref_matched_keys:
                unmatched_refs.append(r)

        ca_rows.sort(key=lambda r: (r['action_group'], r['revision_seq']))
        store.insert_rows('corporate_actions', ca_rows)

        # series_meta & macro_vintages
        s_meta_rows = []
        for s in sorted(manifest['series_meta'], key=lambda x: x['series_id']):
            row = dict(s)
            vd_ev = manifest.get('series_meta_blobs', {}).get(row['series_id'])
            if vd_ev:
                vds = parse_fred_vintagedates(read_blob_verified(blobs_dir, vd_ev['vintagedates_blob_sha256']),
                                              series_id=row['series_id'])
                row['vintage_coverage_start'] = vds[0]
            s_meta_rows.append(row)
        store.insert_rows('series_meta', s_meta_rows)
        s_meta_map = {s['series_id']: s for s in s_meta_rows}

        m_rows: dict[tuple[str, str, str], dict] = {}
        for step in sorted(manifest['macro_steps'], key=lambda s: (s['series_id'], s['blob_sha256'])):
            if step.get('output_type', '3') != '3':
                raise ValueError('M2 版本入库只接受 output_type=3 宽表（防 output_type=1 压平版本差异）')
            raw = read_blob_verified(blobs_dir, step['blob_sha256'])
            rows = parse_fred_wide_changes(raw, series_id=step['series_id'], series_meta=s_meta_map[step['series_id']],
                                           captured_at=step['captured_at'], source_id=step['source_id'],
                                           agency=step['agency'], blob_sha256=step['blob_sha256'])
            for r in rows:
                k = (r['series_id'], r['effective_day'], r['vintage_day'])
                if k in m_rows and (m_rows[k]['value'] != r['value'] or m_rows[k]['missing_raw'] != r['missing_raw']):
                    raise ValueError(f'跨分片同一 vintage 值冲突: {k}')
                m_rows[k] = r
        by_se: dict[tuple[str, str], list[dict]] = {}
        for r in m_rows.values():
            by_se.setdefault((r['series_id'], r['effective_day']), []).append(r)
        final_macro = []
        for se in sorted(by_se):
            grp = sorted(by_se[se], key=lambda r: r['vintage_day'])
            for idx, r in enumerate(grp, start=1):
                rr = dict(r)
                rr['revision_seq'] = idx
                final_macro.append(rr)
        store.insert_rows('macro_vintages', final_macro)

        # quarantine 去重并稳定排序
        qmap = {}
        for q in quar_all:
            k = (q['ticker'], q['day'], q['category'], q['source_id'], q['row_sha256'])
            qmap.setdefault(k, q)
        store.insert_rows('quarantine', [qmap[k] for k in sorted(qmap, key=lambda k: tuple('' if x is None else str(x) for x in k))])

        store.set_meta({
            'schema_version': str(SCHEMA_VERSION),
            'batch': manifest['batch'],
            'asof': asof,
            'built_at': manifest['finished_at'],
            'git_commit': manifest.get('git_commit', ''),
            'schema_note': 'PIT append-only；研究读取唯一入口 PitStore.query_as_of(known_at=...)',
        })

        quality = {
            'db_quality': compute_db_quality(con, manifest),
            'derivation': {
                'announcement_window_stats': window_stats,
                'unmatched_reference_actions': unmatched_refs,
                'unparsed_or_missing_pdf_candidates': unparsed_or_missing_pdf,
                'mismatch_cross_checks': mismatch_details,
            },
        }
        return quality
    finally:
        store.close()


def compute_db_quality(con, manifest: dict) -> dict:
    asof = manifest['asof']
    per_inst = {}
    tickers = [r[0] for r in con.execute('SELECT ticker FROM instruments ORDER BY ticker').fetchall()]
    cal_open_rows = con.execute('SELECT day FROM calendar WHERE market=? AND is_open=1 ORDER BY day',
                                (manifest['calendar']['market'],)).fetchall()
    cal_open_all = {r[0] for r in cal_open_rows}
    for t in tickers:
        pub = con.execute('SELECT publish_day FROM instruments WHERE ticker=?', (t,)).fetchone()[0]
        bar_days = [r[0] for r in con.execute('SELECT DISTINCT day FROM raw_bars WHERE ticker=? ORDER BY day', (t,)).fetchall()]
        normal_days = {r[0] for r in con.execute("SELECT DISTINCT day FROM raw_bars WHERE ticker=? AND trade_status='normal'", (t,)).fetchall()}
        halt_days = {r[0] for r in con.execute("SELECT DISTINCT day FROM raw_bars WHERE ticker=? AND trade_status='halt'", (t,)).fetchall()} - normal_days
        start_ref = bar_days[0] if bar_days else asof
        floor_day = max(x for x in (start_ref, pub) if x is not None)
        expected_open = [d for d in sorted(cal_open_all) if floor_day <= d <= asof]
        expected_set = set(expected_open)
        covered_days = (normal_days | halt_days) & expected_set
        missing_days = sorted(expected_set - covered_days)
        bt_rows = con.execute('SELECT COUNT(*) FROM raw_bars WHERE ticker=? AND backfilled=1', (t,)).fetchone()[0]
        pre_pub_rows = con.execute('SELECT COUNT(*) FROM raw_bars WHERE ticker=? AND (? IS NOT NULL AND day < ?)', (t, pub, pub)).fetchone()[0] if pub else 0
        q_count = con.execute('SELECT COUNT(*) FROM quarantine WHERE ticker=?', (t,)).fetchone()[0]
        per_inst[t] = {
            'publish_day': pub, 'floor_day': floor_day,
            'calendar_open_days_expected': len(expected_open),
            'normal_bar_days_distinct': len(normal_days & expected_set),
            'halt_days_distinct': len(halt_days & expected_set),
            'halt_day_list_sample': sorted(halt_days & expected_set)[:10],
            'covered_trading_or_halt_days': len(covered_days),
            'missing_source_days': len(missing_days),
            'missing_days_sample': missing_days[:10],
            'backfilled_rows': bt_rows, 'pre_publish_rows_in_raw_bars': pre_pub_rows,
            'quarantine_rows': q_count,
        }

    q_by_cat = {r[0]: r[1] for r in con.execute('SELECT category, COUNT(*) FROM quarantine GROUP BY category ORDER BY category').fetchall()}
    ca_summary = []
    for r in con.execute('''SELECT ticker, kind, terms_complete, include_in_pit_default, verification_status, COUNT(*)
                            FROM corporate_actions GROUP BY 1,2,3,4,5 ORDER BY 1,2,3,4,5''').fetchall():
        ca_summary.append({'ticker': r[0], 'kind': r[1], 'terms_complete': r[2],
                           'include_in_pit_default': r[3], 'verification_status': r[4], 'rows': r[5]})

    return {
        'batch': manifest['batch'],
        'asof': asof,
        'schema_version': SCHEMA_VERSION,
        'per_instrument': per_inst,
        'quarantine_by_category': q_by_cat,
        'corporate_action_summary': ca_summary,
        'table_hashes': table_hashes(con),
    }
