"""纯标准库解析器白名单。只输出聚合统计、小样本与规范化哈希，全量序列仅在内存 _series 供交叉核对。"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser

BJ_TZ = timezone(timedelta(hours=8))
DATE_RE = re.compile(r'20\d{2}-\d{2}-\d{2}')


class ParseFail(Exception):
    pass


def _segments(path):
    if path is None or path == '':
        return []
    if isinstance(path, (list, tuple)):
        return list(path)
    return str(path).split('.')


def get_path(obj, path, default=None):
    cur = obj
    for seg in _segments(path):
        if isinstance(cur, dict):
            if seg not in cur:
                return default
            cur = cur[seg]
        elif isinstance(cur, list) and str(seg).lstrip('-').isdigit():
            i = int(seg)
            if -len(cur) <= i < len(cur):
                cur = cur[i]
            else:
                return default
        else:
            return default
    return cur


def norm_date(v, fmt='iso'):
    if v is None:
        return None
    try:
        if fmt == 'iso':
            s = str(v)[:10]
            return date.fromisoformat(s).isoformat()
        if fmt == 'yyyymmdd':
            s = re.sub(r'\D', '', str(v))
            if len(s) < 8:
                return None
            return datetime.strptime(s[:8], '%Y%m%d').date().isoformat()
        if fmt == 'ms':
            return datetime.fromtimestamp(float(v) / 1000, tz=BJ_TZ).date().isoformat()
        if fmt == 'mdy':
            return datetime.strptime(str(v).strip(), '%m/%d/%Y').date().isoformat()
    except (ValueError, OSError, OverflowError, TypeError):
        return None
    return str(v)[:10]


def _num(v):
    if isinstance(v, (list, tuple)):
        v = v[0] if v else None
    if v is None or v == '' or v == '.' or v == 'None':
        return None
    try:
        x = float(str(v).replace(',', '').replace('%', ''))
        return x if x == x and abs(x) != float('inf') else None
    except (ValueError, TypeError):
        return None


def _row_val(row, key, fields=None):
    if key is None:
        return None
    if isinstance(row, dict):
        return row.get(key)
    if isinstance(row, list):
        idx = None
        if isinstance(key, int):
            idx = key
        elif fields and key in fields:
            idx = fields.index(key)
        elif str(key).lstrip('-').isdigit():
            idx = int(key)
        if idx is not None and -len(row) <= idx < len(row):
            return row[idx]
    return None


def base_result(status='ok', message=''):
    return {
        'status': status, 'message': message, 'row_count': 0,
        'min_day': None, 'max_day': None, 'missing_values': 0,
        'total_reported': None, 'page_size_reported': None,
        'zero_volume_rows': 0, 'pre_publish_rows': None,
        'possible_truncation': False, 'history_depth_verified': False,
        'series_sha256': None, 'samples': [], 'extra': {},
    }


def apply_expect_flags(r, expect, days_for_pub=None):
    """按已填好的 row_count/min_day/max_day/total_reported 评估截断与历史深度。"""
    expect = expect or {}
    tot = r['total_reported']
    total_short = tot is not None and tot > r['row_count']
    cap_rows = expect.get('page_cap_rows')
    cap_hit = bool(cap_rows and r['row_count'] >= cap_rows)
    min_rows = expect.get('min_rows', 0)
    count_short = r['row_count'] < min_rows
    full_cov = bool(expect.get('full_coverage'))
    r['possible_truncation'] = bool(total_short or cap_hit or (full_cov and count_short))
    r['extra']['row_count_shortfall'] = count_short
    r['extra']['total_shortfall'] = total_short
    pub = expect.get('publish_day') or r['extra'].pop('_publish_day', None)
    if pub and days_for_pub:
        r['pre_publish_rows'] = sum(1 for d in days_for_pub if d and d < pub)
    elif pub and r.get('pre_publish_rows') is not None:
        pass
    if r.get('pre_publish_rows') is not None:
        r['extra']['backfilled_history_flag'] = r['pre_publish_rows'] > 0
        if pub:
            r['extra']['publish_day'] = pub
    if r['status'] == 'ok':
        empty_bad = r['row_count'] == 0 and not expect.get('allow_empty')
        min_day_ok = (not expect.get('earliest_on_or_before')) or (r['min_day'] is not None and r['min_day'] <= expect['earliest_on_or_before'])
        r['history_depth_verified'] = bool(
            not empty_bad and full_cov and r['row_count'] >= min_rows and min_day_ok and not r['possible_truncation']
        )
        if empty_bad:
            r['status'] = 'no_data'
    return r


def finalize(r, expect, days_for_sort, series, lines_for_hash, expect_bool_check=True):
    expect = expect or {}
    r['row_count'] = len(days_for_sort) if days_for_sort and len(days_for_sort) == len(lines_for_hash) else len(lines_for_hash)
    valid_days = [d for d in days_for_sort if d]
    r['min_day'] = min(valid_days) if valid_days else None
    r['max_day'] = max(valid_days) if valid_days else None
    if lines_for_hash:
        r['series_sha256'] = hashlib.sha256('\n'.join(lines_for_hash).encode('utf-8')).hexdigest()
    pub = expect.get('publish_day') or r['extra'].pop('_publish_day', None)
    days_for_pub = days_for_sort if pub else None
    apply_expect_flags(r, expect, days_for_pub)
    if series:
        r['_series'] = series
    return r


def parse_json_rows(raw: bytes, args: dict, expect: dict) -> dict:
    text = raw.decode(args.get('encoding', 'utf-8'), errors='replace')
    if args.get('regex_extract'):
        m = re.search(args['regex_extract'], text, re.S)
        if not m:
            raise ParseFail('regex_extract 未匹配到序列')
        text = m.group(1)
    obj = json.loads(text)
    if isinstance(obj, dict) and obj.get('rc') not in (None, 0, '0') and obj.get('data') is None and obj.get('rc') != '':
        return base_result('rate_limited', f"上游业务码异常 rc={obj.get('rc')} 且 data 为空")

    for rule in args.get('check_paths', []):
        actual = get_path(obj, rule['path'], None)
        if str(actual) != str(rule['equals']):
            return base_result('envelope_error', f"信封字段 {rule['path']}={actual!r} 不符预期 {rule['equals']!r}")

    if args.get('not_null_path') and get_path(obj, args['not_null_path']) is None:
        rc = get_path(obj, 'rc')
        return base_result('rate_limited' if rc not in (None, 0) else 'envelope_error',
                           f"关键节点 {args['not_null_path']} 为 null, rc={rc}")

    rp = args.get('rows_path', '')
    rows = get_path(obj, rp, None) if rp != '' else obj
    if (rows is None or rows == []) and args.get('alt_rows_paths'):
        for alt in args['alt_rows_paths']:
            rows = get_path(obj, alt)
            if rows:
                break
    if rows is None:
        rows = []
    if args.get('single_object'):
        rows = [rows] if isinstance(rows, dict) else (rows if isinstance(rows, list) else [])
    if not isinstance(rows, list):
        raise ParseFail('rows_path 指向的节点不是列表')
    if args.get('strip_html_cells'):
        rows = [ {k: re.sub(r'<[^>]+>', '', str(v)) if isinstance(v, str) else v for k, v in r.items()} if isinstance(r, dict) else r for r in rows]

    fields = get_path(obj, args['fields_path']) if args.get('fields_path') else None
    fmt = args.get('date_format', 'iso')
    dk = args.get('date_key', 'date')
    vks = args.get('value_keys', [])
    vkey = args.get('volume_key')
    close_idx = args.get('close_index', 0)  # value_keys 中作为收盘价的下标
    pub = args.get('publish_day')

    days, series, lines = [], [], []
    zero_vol = 0
    missing = 0
    tradestatus_counts = {}
    time_of_day_secs = set()
    for raw_row in rows:
        row = raw_row
        if isinstance(row, str):
            row = row.split(args['row_split']) if args.get('row_split') else [row]
        d = norm_date(_row_val(row, dk, fields), fmt) if dk is not None else None
        if fmt == 'ms' and dk is not None:
            rv = _row_val(row, dk, fields)
            try:
                time_of_day_secs.add(int((float(rv) / 1000 + 8 * 3600) % 86400))
            except (TypeError, ValueError):
                pass
        vals = []
        for vk in vks:
            val = _row_val(row, vk, fields)
            if isinstance(val, list):
                val = val[0] if val else None
            if val in (None, '', '.', 'None'):
                missing += 1
                vals.append(None)
            else:
                vals.append(val)
        vol = _num(_row_val(row, vkey, fields)) if vkey is not None else None
        if vol == 0:
            zero_vol += 1
        if args.get('tradestatus_key') is not None:
            ts = str(_row_val(row, args['tradestatus_key'], fields))
            tradestatus_counts[ts] = tradestatus_counts.get(ts, 0) + 1
        days.append(d)
        close_val = _num(vals[close_idx]) if close_idx < len(vals) else None
        series.append((d, close_val, vol))
        lines.append(f"{d}|{','.join('' if x is None else str(x) for x in vals)}")

    r = base_result('ok')
    r['missing_values'] = missing
    r['zero_volume_rows'] = zero_vol
    tot_p = args.get('total_path')
    if tot_p:
        tv = get_path(obj, tot_p)
        try:
            r['total_reported'] = int(tv) if tv is not None else None
        except (TypeError, ValueError):
            r['total_reported'] = None
    psize_p = args.get('page_size_path')
    if psize_p:
        pv = get_path(obj, psize_p)
        try:
            pv = int(pv) if pv is not None else None
            r['page_size_reported'] = pv if pv and pv > 0 else None
        except (TypeError, ValueError):
            r['page_size_reported'] = None
    extra = r['extra']
    for name, p in (args.get('extra_paths') or {}).items():
        v = get_path(obj, p)
        if isinstance(v, str) and len(v) > 300:
            v = v[:300] + '...'
        extra[name] = v
    if tradestatus_counts:
        extra['tradestatus_counts'] = tradestatus_counts
    if time_of_day_secs:
        extra['distinct_time_of_day_seconds'] = sorted(time_of_day_secs)[:8]
    r['samples'] = [x for x in lines[:2]] + (['...'] if len(lines) > 4 else []) + ([x for x in lines[-2:]] if len(lines) > 2 else [])
    if args.get('requested_page_size'):
        n_lines = len(lines)
        extra['requested_page_size'] = args['requested_page_size']
        extra['page_size_capped'] = bool(r['page_size_reported'] is None and 0 < n_lines < args['requested_page_size'] and (r['total_reported'] or 0) >= args['requested_page_size'])
    if pub:
        extra['_publish_day'] = pub
    return finalize(r, expect, days, series, lines)


def parse_tushare_json(raw: bytes, args: dict, expect: dict) -> dict:
    obj = json.loads(raw.decode('utf-8', errors='replace'))
    code = obj.get('code')
    if code != 0:
        msg = str(obj.get('msg') or '')
        r = base_result('api_error', msg[:200])
        r['extra']['tushare_code'] = code
        if expect.get('expect_nonzero_code'):
            r['status'] = 'expected_rejection'
        elif '积分' in msg or '权限' in msg or '抱歉' in msg or code in (40001, 40203, 40201):
            r['status'] = 'permission_denied_by_tier'
        return r
    data = obj.get('data') or {}
    fields = data.get('fields') or []
    items = data.get('items') or []
    fake_args = dict(args)
    fake_args.update({'rows_path': 'data.items', 'fields_path': 'data.fields'})
    # 直接复用 json_rows 的映射逻辑
    return parse_json_rows(json.dumps({'data': {'items': items}, 'meta_fields': fields}, ensure_ascii=False).encode('utf-8'),
                           {**fake_args, 'fields_path': 'meta_fields'}, expect)


def parse_csv_series(raw: bytes, args: dict, expect: dict) -> dict:
    text = raw.decode(args.get('encoding', 'utf-8-sig'), errors='replace')
    if text.lstrip().startswith('<'):
        raise ParseFail('CSV 解析收到 HTML 内容')
    date_col = args.get('date_col', 0)
    close_col = args.get('close_col', args.get('value_cols', [1])[0])
    value_cols = args.get('value_cols', [close_col])
    fmt = args.get('date_format', 'iso')
    days, series, lines = [], [], []
    missing = 0
    if isinstance(date_col, str) or isinstance(close_col, str):
        reader = csv.DictReader(io.StringIO(text))
        if not reader.fieldnames or (isinstance(date_col, str) and date_col not in reader.fieldnames):
            raise ParseFail(f'CSV 缺少日期列 {date_col}, 实际表头 {reader.fieldnames}')
        for row in reader:
            if not any((v or '').strip() for v in row.values()):
                continue
            d = norm_date(row.get(date_col), fmt)
            vals = [_num(row.get(c)) for c in value_cols]
            cv = _num(row.get(close_col))
            days.append(d)
            series.append((d, cv, None))
            lines.append(f"{d}|{','.join('' if v is None else str(v) for v in vals)}")
            missing += sum(1 for v in vals if v is None)
    else:
        reader = csv.reader(io.StringIO(text))
        for row in reader:
            if not row or len(row) <= max(date_col, close_col):
                continue
            if len(lines) == 0 and not DATE_RE.match(row[date_col][:10]) and not row[date_col][:2].isdigit():
                # 跳过表头行（如 Date,VALUE 或 observation_date,DGS10）
                try:
                    norm_date(row[date_col], fmt)
                except Exception:
                    pass
                if norm_date(row[date_col], fmt) is None:
                    continue
            d = norm_date(row[date_col], fmt)
            if d is None and not days:
                continue
            vals = [_num(row[c]) if c < len(row) else None for c in value_cols]
            cv = _num(row[close_col]) if close_col < len(row) else None
            days.append(d)
            series.append((d, cv, None))
            lines.append(f"{d}|{','.join('' if v is None else str(v) for v in vals)}")
            missing += sum(1 for v in vals if v is None)
    r = base_result('ok')
    r['missing_values'] = missing
    return finalize(r, expect, days, series, lines)


def parse_yahoo_chart(raw: bytes, args: dict, expect: dict) -> dict:
    obj = json.loads(raw.decode('utf-8', errors='replace'))
    chart = obj.get('chart') or {}
    if chart.get('error'):
        raise ParseFail(f"yahoo chart error: {chart['error']}")
    res = (chart.get('result') or [None])[0]
    if not res:
        raise ParseFail('yahoo chart result 为空')
    meta = res.get('meta') or {}
    ts = res.get('timestamp') or []
    quote = ((res.get('indicators') or {}).get('quote') or [{}])[0]
    closes = quote.get('close') or []
    vols = quote.get('volume') or []
    adj_list = ((res.get('indicators') or {}).get('adjclose') or [{}])[0].get('adjclose') or closes
    gmtoffset = meta.get('gmtoffset', -18000)
    tz = timezone(timedelta(seconds=gmtoffset))
    days, series, lines = [], [], []
    missing = adj_diff = 0
    samples = []
    for i, t in enumerate(ts):
        c = closes[i] if i < len(closes) else None
        a = adj_list[i] if i < len(adj_list) else None
        v = vols[i] if i < len(vols) else None
        d = datetime.fromtimestamp(t, tz).date().isoformat() if t is not None else None
        if c is None:
            missing += 1
        if c is not None and a is not None and abs(c - a) > 1e-6:
            adj_diff += 1
        days.append(d)
        series.append((d, _num(c), _num(v)))
        lines.append(f"{d}|{c}|{a}|{v}")
        if i < 2 or i >= len(ts) - 2:
            samples.append([d, round(c, 4) if c is not None else None, round(a, 4) if a is not None else None])
    r = base_result('ok')
    r['missing_values'] = missing
    r['samples'] = samples
    r['extra']['gmtoffset'] = gmtoffset
    r['extra']['exchange_timezone'] = meta.get('exchangeTimezoneName')
    r['extra']['adjclose_diff_days'] = adj_diff
    r['extra']['first_trade_date'] = datetime.fromtimestamp(meta['firstTradeDate'], tz).date().isoformat() if meta.get('firstTradeDate') else None
    return finalize(r, expect, days, series, lines)


def parse_szse_showreport(raw: bytes, args: dict, expect: dict) -> dict:
    obj = json.loads(raw.decode('utf-8', errors='replace'))
    blocks = obj if isinstance(obj, list) else [obj]
    if args.get('block_tabkey'):
        blocks = [b for b in blocks if (b.get('metadata') or {}).get('tabkey') == args['block_tabkey']]
    if not blocks:
        return base_result('no_data', '没有匹配的 TABKEY 报表块')
    all_rows, meta_summaries, headers_all = [], [], []
    days, lines = [], []
    tot = 0
    psize = None
    embedded_dates = set()
    for b in blocks:
        m = b.get('metadata') or {}
        data = b.get('data') or []
        rc = m.get('recordcount') or 0
        try:
            rc = int(rc)
        except (TypeError, ValueError):
            rc = 0
        tot += max(rc, len(data))
        ps = m.get('pagesize')
        try:
            ps = int(ps) if ps is not None else None
            if ps and ps > 0 and (psize is None or ps < psize):
                psize = ps
        except (TypeError, ValueError):
            pass
        cols = m.get('cols') or {}
        if isinstance(cols, dict):
            for v in cols.values():
                clean = re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', str(v))).strip()
                headers_all.append(clean)
                for dm in DATE_RE.findall(clean):
                    embedded_dates.add(dm)
        meta_summaries.append({
            'tabkey': m.get('tabkey'), 'name': m.get('name'), 'subname': m.get('subname'),
            'recordcount': rc, 'pagesize': ps, 'returned_rows': len(data),
        })
        for row in data:
            all_rows.append(row)
    fmt = args.get('date_format', 'iso')
    dk = args.get('date_key')
    vks = args.get('value_keys', [])
    vkey = args.get('volume_key')
    series = []
    zero_vol = 0
    fallback_subname_dates = sorted({m['subname'] for m in meta_summaries if m.get('subname') and DATE_RE.fullmatch(str(m['subname']))})
    for row in all_rows:
        d = norm_date(_row_val(row, dk), fmt) if dk is not None else None
        if dk is None and embedded_dates:
            d = sorted(embedded_dates)[0]
        elif dk is None and fallback_subname_dates:
            d = fallback_subname_dates[0]
        vals = [_row_val(row, vk) for vk in vks]
        vol = _num(_row_val(row, vkey)) if vkey is not None else None
        if vol == 0:
            zero_vol += 1
        days.append(d)
        series.append((d, _num(vals[0]) if vals else None, vol))
        lines.append(f"{d}|{','.join('' if x is None else str(x) for x in vals)}")

    r = base_result('ok')
    r['zero_volume_rows'] = zero_vol
    r['total_reported'] = tot if tot > len(all_rows) or tot > 0 else None
    r['page_size_reported'] = psize
    r['extra']['blocks'] = meta_summaries
    r['extra']['cols_headers'] = headers_all[:20]
    if embedded_dates:
        r['extra']['embedded_dates'] = sorted(embedded_dates)
    return finalize(r, expect, days, series, lines)


class _TableParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tables = []
        self._cur_table = None
        self._cur_row = None
        self._cur_cell = None
        self._in_th = False

    def handle_starttag(self, tag, attrs):
        if tag == 'table':
            self._cur_table = []
        elif tag == 'tr' and self._cur_table is not None:
            self._cur_row = []
        elif tag in ('td', 'th') and self._cur_row is not None:
            self._cur_cell = []
            self._in_th = tag == 'th'

    def handle_data(self, data):
        if self._cur_cell is not None:
            self._cur_cell.append(data)

    def handle_endtag(self, tag):
        if tag in ('td', 'th') and self._cur_cell is not None and self._cur_row is not None:
            txt = re.sub(r'\s+', ' ', ''.join(self._cur_cell)).strip()
            self._cur_row.append(txt)
            self._cur_cell = None
        elif tag == 'tr' and self._cur_row is not None and self._cur_table is not None:
            self._cur_table.append(self._cur_row)
            self._cur_row = None
        elif tag == 'table' and self._cur_table is not None:
            self.tables.append(self._cur_table)
            self._cur_table = None


def parse_html_tables(raw: bytes, args: dict, expect: dict) -> dict:
    text = raw.decode(args.get('encoding', 'utf-8'), errors='replace')
    plain = re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', text))
    for req in expect.get('must_contain', []):
        if req not in text and req not in plain:
            raise ParseFail(f'页面缺少关键标记: {req}')
    for kw in args.get('anti_bot_markers', []):
        if kw in text:
            raise ParseFail('页面含反爬标记: ' + kw)

    parser = _TableParser()
    parser.feed(text)
    tables = parser.tables
    ti = args.get('table_index', 0)
    chosen = None
    if args.get('table_contains'):
        for t in tables:
            if args['table_contains'] in ' '.join(' '.join(r) for r in t):
                chosen = t
                break
    elif 0 <= ti < len(tables):
        chosen = tables[ti]

    r = base_result('ok')
    extra = r['extra']
    extra['tables_count'] = len(tables)
    kws = args.get('keywords') or []
    if kws:
        extra['keyword_presence'] = {k: (k in text or k in plain) for k in kws}
    for name, pat in (args.get('extra_regex') or {}).items():
        m = re.search(pat, plain, re.S) or re.search(pat, text, re.S)
        extra[name] = (m.group(1) if m.lastindex else m.group(0)) if m else None

    if chosen:
        headers = []
        data_rows = []
        for row in chosen:
            non_empty = [c for c in row if c]
            if len(non_empty) < 2:
                continue
            # 表头判定：首行或含多个典型表头词
            if not headers and (row[0] in ('序号', '日期', '代码') or '合约' in row or '股票代码' in row or '权益登记日' in row):
                headers = row
                continue
            data_rows.append(row)
        extra['headers'] = headers
        dates = sorted(set(DATE_RE.findall(' '.join(' '.join(r) for r in chosen))))
        extra['distinct_dates_count'] = len(dates)
        r['min_day'] = min(dates) if dates else None
        r['max_day'] = max(dates) if dates else None
        r['row_count'] = len(data_rows)
        r['samples'] = [row[:8] for row in data_rows[:2]]
        lines = ['|'.join(row) for row in data_rows]
        if lines:
            r['series_sha256'] = hashlib.sha256('\n'.join(lines).encode('utf-8')).hexdigest()
    else:
        r['status'] = 'envelope_error'
        r['message'] = f'未找到目标 HTML 表格 (tables={len(tables)})'
        return r

    r['min_day'] = min(dates) if dates else None
    r['max_day'] = max(dates) if dates else None
    apply_expect_flags(r, expect)
    r['min_day'] = min(dates) if dates else None
    r['max_day'] = max(dates) if dates else None
    return r


def parse_text_notes(raw: bytes, args: dict, expect: dict) -> dict:
    text = raw.decode('utf-8', errors='replace')
    clean = text
    if '<html' in text[:500].lower() or '<!doctype' in text[:500].lower():
        clean = re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', text))
    labels = args.get('extract_labels') or []
    matched_lines = []
    for line in clean.splitlines():
        s = line.strip()
        if s and any(s.startswith(lb) or lb in s[:80] for lb in labels):
            matched_lines.append(s[:180])
    dates = DATE_RE.findall(clean)
    r = base_result('ok')
    r['row_count'] = len(matched_lines) if matched_lines else (1 if len(clean.strip()) > 20 else 0)
    if dates:
        r['min_day'], r['max_day'] = min(dates), max(dates)
    r['extra']['excerpt'] = ('\n'.join(matched_lines[:14]) if matched_lines else clean[:900])[:1400]
    r['extra']['dates_count'] = len(dates)
    r['extra']['byte_size'] = len(raw)
    if r['row_count'] == 0:
        r['status'] = 'no_data'
    r['series_sha256'] = hashlib.sha256(raw).hexdigest()
    return r


DISPATCH = {
    'json_rows': parse_json_rows,
    'tushare_json': parse_tushare_json,
    'csv_series': parse_csv_series,
    'yahoo_chart': parse_yahoo_chart,
    'szse_showreport': parse_szse_showreport,
    'html_tables': parse_html_tables,
    'text_notes': parse_text_notes,
}


def parse_bytes(extractor: str, raw: bytes, args: dict, expect: dict) -> dict:
    if extractor not in DISPATCH:
        raise ValueError(f'未知 extractor: {extractor}')
    return DISPATCH[extractor](raw, args or {}, expect or {})
