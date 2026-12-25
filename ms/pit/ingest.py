"""纯标准库、确定性的原始 blob 解析器与 PIT 字段规则。

所有解析器同时服务于在线首次建库与离线 rebuild：只读取 (raw_bytes, manifest 规格) 输入，
不访问网络、不读取系统当前时间（captured_at 一律来自 manifest 中保存的采集时间）。
"""
from __future__ import annotations

import json
import math
import re

from .blobs import sha256_bytes
from .timeutil import assert_day, cn_announcement_times, cn_bar_times, local_wall_time, norm_yyyymmdd

_PAT_YMD = re.compile(r'(\d{4})年(\d{1,2})月(\d{1,2})日|(\d{4})-(\d{1,2})-(\d{1,2})')


def _ymd_from_match(m: re.Match) -> str | None:
    if m.group(1):
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    else:
        y, mo, d = int(m.group(4)), int(m.group(5)), int(m.group(6))
    try:
        return assert_day(f'{y:04d}-{mo:02d}-{d:02d}')
    except ValueError:
        return None


def compact_pdf_text(text: str) -> str:
    return re.sub(r'\s+', '', text or '')


_OTHER_LABELS = ('权益登记日', '股权登记日', '除息日', '除权日', '份额折算日', '份额拆分日',
                 '红利发放日', '派息日', '发放日', '比例')


def _first_date_after(text: str, labels: list[str], window: int = 45) -> str | None:
    for label in labels:
        start = 0
        while True:
            i = text.find(label, start)
            if i < 0:
                break
            j = i + len(label)
            seg = text[j:j + window]
            m = _PAT_YMD.search(seg)
            if m:
                between = seg[:m.start()]
                # 先剥掉标签自身的括号注释（如 （除权日、T+1日）：），再判断是否夹了别的字段标签
                bare = re.sub(r'（[^）]*）|\([^)]*\)', '', between)
                if not any(k in bare for k in _OTHER_LABELS):
                    d = _ymd_from_match(m)
                    if d:
                        return d
            start = j
    return None


def _first_date_before(text: str, labels, back_window: int = 30) -> str | None:
    if isinstance(labels, str):
        labels = [labels]
    for label in labels:
        m = re.search(r'(\d{4})年(\d{1,2})月(\d{1,2})日[^。]{0,15}?' + re.escape(label), text)
        if m:
            d = _ymd_from_match(m)
            if d:
                return d
    return None


def _quarantine_item(ticker: str, day: str | None, category: str, reason: str, raw_row,
                     source_id: str, captured_at: str, blob_sha256: str) -> dict:
    raw_json = json.dumps(raw_row, ensure_ascii=False, sort_keys=True)
    return {'ticker': ticker, 'day': day, 'category': category, 'reason': reason,
            'row_sha256': sha256_bytes(raw_json.encode('utf-8')), 'raw_json': raw_json,
            'source_id': source_id, 'captured_at': captured_at, 'blob_sha256': blob_sha256}


def _bar_row(ticker: str, day: str, o: float, h: float, l: float, c: float,
             vol: float, amount: float | None, *, trade_status: str, backfilled: int,
             quality_flag: str, captured_at: str, source_id: str, agency: str, blob_sha256: str) -> dict:
    t = cn_bar_times(day)
    return {'ticker': ticker, 'day': day, 'open': o, 'high': h, 'low': l, 'close': c,
            'volume': vol, 'amount': amount, 'trade_status': trade_status, 'adjustment': 'raw',
            'backfilled': backfilled, 'quality_flag': quality_flag, 'revision_seq': 1,
            **t, 'captured_at': captured_at, 'source_id': source_id, 'agency': agency,
            'blob_sha256': blob_sha256}


def _validate_ohlcvol(o, h, l, c) -> str | None:
    try:
        vals = [float(x) for x in (o, h, l, c)]
    except (TypeError, ValueError):
        return 'incomplete_ohlc'
    if not all(math.isfinite(v) for v in vals):
        return 'negative_or_invalid_value'
    o_f, h_f, l_f, c_f = vals
    if min(o_f, h_f, l_f, c_f) <= 0:
        return 'negative_or_invalid_value'
    if h_f < max(o_f, c_f) or l_f > min(o_f, c_f):
        return 'ohlc_bounds_violation'
    return None


def parse_sse_dayk(raw: bytes, *, ticker: str, code: str, publish_day: str | None,
                   captured_at: str, source_id: str, agency: str, blob_sha256: str,
                   open_days: set[str]) -> tuple[list[dict], list[dict]]:
    obj = json.loads(raw.decode('utf-8'))
    if str(obj.get('code')) != code:
        raise ValueError(f'SSE dayk code 不符: {obj.get("code")} != {code}')
    klines = obj.get('kline')
    if not isinstance(klines, list) or not klines:
        raise ValueError(f'SSE dayk 未返回 kline 列表: {ticker}')
    total = int(obj['total'])
    # 全量分片参数为 begin=0&end=-1：返回 begin 必须为 0 且行数等于 total，否则判截断
    if int(obj.get('begin', 0)) != 0 or len(klines) != total:
        raise ValueError(f'SSE dayk 全量截断: begin={obj.get("begin")} rows={len(klines)} total={total}')
    bars, quar = [], []
    for r in klines:
        if not isinstance(r, list) or len(r) < 7:
            quar.append(_quarantine_item(ticker, None, 'incomplete_ohlc', 'dayk 行长度不足 7 列', r,
                                         source_id, captured_at, blob_sha256))
            continue
        try:
            day = norm_yyyymmdd(r[0])
        except ValueError:
            quar.append(_quarantine_item(ticker, None, 'non_trading_day', f'非法日期字段 {r[0]!r}', r,
                                         source_id, captured_at, blob_sha256))
            continue
        o, h, l, c, vol, amt = r[1:7]
        if any(v is None for v in (o, h, l, c)):
            quar.append(_quarantine_item(ticker, day, 'incomplete_ohlc', 'dayk OHL/C 存在 null', r,
                                         source_id, captured_at, blob_sha256))
            continue
        if day not in open_days:
            quar.append(_quarantine_item(ticker, day, 'non_trading_day', '日期不在上交所官方交易日历开市日内', r,
                                         source_id, captured_at, blob_sha256))
            continue
        err = _validate_ohlcvol(o, h, l, c)
        if err:
            quar.append(_quarantine_item(ticker, day, err, 'OHLC 越界或非正有限数', r, source_id, captured_at, blob_sha256))
            continue
        vol_f = float(vol or 0)
        amt_f = float(amt) if amt is not None else None
        if vol_f < 0 or (amt_f is not None and amt_f < 0):
            quar.append(_quarantine_item(ticker, day, 'negative_or_invalid_value', '量或额为负', r, source_id, captured_at, blob_sha256))
            continue
        o_f, h_f, l_f, c_f = float(o), float(h), float(l), float(c)
        backfilled = 1 if (publish_day and day < publish_day) else 0
        flat_zero = vol_f == 0 and o_f == h_f == l_f == c_f
        qflag = 'suspicious_flat_zero' if flat_zero else 'ok'
        tstat = 'normal' if vol_f > 0 else 'unknown'
        bars.append(_bar_row(ticker, day, o_f, h_f, l_f, c_f, vol_f, amt_f, trade_status=tstat,
                             backfilled=backfilled, quality_flag=qflag, captured_at=captured_at,
                             source_id=source_id, agency=agency, blob_sha256=blob_sha256))
    return bars, quar


def parse_csi_index_perf(raw: bytes, *, ticker: str, code: str, publish_day: str | None,
                         captured_at: str, source_id: str, agency: str, blob_sha256: str,
                         open_days: set[str]) -> tuple[list[dict], list[dict]]:
    obj = json.loads(raw.decode('utf-8'))
    if str(obj.get('code')) != '200' or not isinstance(obj.get('data'), list) or not obj['data']:
        raise ValueError(f'中证 index-perf 信封异常 code={obj.get("code")} msg={obj.get("msg")}')
    bars, quar = [], []
    for r in obj['data']:
        if str(r.get('indexCode')) != code:
            raise ValueError(f'中证返回代码不符: {r.get("indexCode")} != {code}')
        try:
            day = norm_yyyymmdd(r['tradeDate'])
        except (KeyError, ValueError):
            quar.append(_quarantine_item(ticker, None, 'non_trading_day', '非法 tradeDate', r, source_id, captured_at, blob_sha256))
            continue
        if r.get('open') is None or r.get('high') is None or r.get('low') is None or r.get('close') is None:
            quar.append(_quarantine_item(ticker, day, 'incomplete_ohlc',
                                         '中证 index-perf 行缺少完整 OHLC（如基日仅有点位收盘）', r,
                                         source_id, captured_at, blob_sha256))
            continue
        if day not in open_days:
            quar.append(_quarantine_item(ticker, day, 'non_trading_day',
                                         '非交易日日期伪行（未进入 raw_bars）', r, source_id, captured_at, blob_sha256))
            continue
        o_f, h_f, l_f, c_f = float(r['open']), float(r['high']), float(r['low']), float(r['close'])
        err = _validate_ohlcvol(o_f, h_f, l_f, c_f)
        if err:
            quar.append(_quarantine_item(ticker, day, err, '中证 OHLC 越界或非正数', r, source_id, captured_at, blob_sha256))
            continue
        vol_f = float(r['tradingVol']) if r.get('tradingVol') is not None else 0.0
        amt_f = float(r['tradingValue']) * 1e8 if r.get('tradingValue') is not None else None
        if vol_f < 0 or (amt_f is not None and amt_f < 0):
            quar.append(_quarantine_item(ticker, day, 'negative_or_invalid_value', '中证量额为负', r, source_id, captured_at, blob_sha256))
            continue
        backfilled = 1 if (publish_day and day < publish_day) else 0
        flat_zero = vol_f == 0 and o_f == h_f == l_f == c_f
        qflag = 'suspicious_flat_zero' if flat_zero else 'ok'
        tstat = 'normal' if vol_f > 0 else 'unknown'
        bars.append(_bar_row(ticker, day, o_f, h_f, l_f, c_f, vol_f, amt_f, trade_status=tstat,
                             backfilled=backfilled, quality_flag=qflag, captured_at=captured_at,
                             source_id=source_id, agency=agency, blob_sha256=blob_sha256))
    return bars, quar


def parse_csi_basic_info(raw: bytes, *, code: str) -> dict:
    obj = json.loads(raw.decode('utf-8'))
    if str(obj.get('code')) != '200' or not isinstance(obj.get('data'), dict):
        raise ValueError('中证 index-basic-info 信封异常')
    d = obj['data']
    if str(d.get('indexCode')) != code:
        raise ValueError('中证基本信息代码不符')
    return {'name': d.get('indexShortNameCn') or d.get('indexFullNameCn') or code,
            'base_day': assert_day(d['basicDate']) if d.get('basicDate') else None,
            'publish_day': assert_day(d['publishDate']) if d.get('publishDate') else None}


def parse_baostock_payload(raw: bytes, *, ticker: str, captured_at: str, source_id: str, agency: str,
                           blob_sha256: str, open_days: set[str]) -> tuple[list[dict], list[dict]]:
    obj = json.loads(raw.decode('utf-8'))
    if obj.get('kind') != 'baostock_raw' or not obj.get('queries'):
        raise ValueError('BaoStock payload 格式不符')
    bars, quar = [], []
    for q in obj['queries']:
        if str(q.get('error_code')) != '0':
            continue
        fields = q['fields']
        for r in q['rows']:
            dmap = dict(zip(fields, r))
            try:
                day = assert_day(dmap['date'])
            except (KeyError, ValueError):
                quar.append(_quarantine_item(ticker, None, 'non_trading_day', 'BaoStock 非法日期', r, source_id, captured_at, blob_sha256))
                continue
            if day not in open_days:
                quar.append(_quarantine_item(ticker, day, 'non_trading_day', 'BaoStock 行日期非开市日', r, source_id, captured_at, blob_sha256))
                continue
            ts_str = str(dmap.get('tradestatus', ''))
            vol_s = dmap.get('volume')
            vol_f = float(vol_s) if vol_s not in (None, '') else 0.0
            amt_raw = dmap.get('amount')
            amt_f = float(amt_raw) if amt_raw not in (None, '') else None
            if ts_str == '0':
                if vol_f != 0 or (amt_f is not None and amt_f != 0):
                    quar.append(_quarantine_item(ticker, day, 'negative_or_invalid_value',
                                                 'BaoStock tradestatus=0 但量额非零', r, source_id, captured_at, blob_sha256))
                    continue
                tstat = 'halt'
            else:
                tstat = 'normal' if vol_f > 0 else 'unknown'
            err = _validate_ohlcvol(dmap.get('open'), dmap.get('high'), dmap.get('low'), dmap.get('close'))
            if err:
                quar.append(_quarantine_item(ticker, day, err, 'BaoStock OHLC 异常', r, source_id, captured_at, blob_sha256))
                continue
            bars.append(_bar_row(ticker, day, float(dmap['open']), float(dmap['high']), float(dmap['low']),
                                 float(dmap['close']), vol_f, amt_f, trade_status=tstat, backfilled=0,
                                 quality_flag='ok', captured_at=captured_at, source_id=source_id,
                                 agency=agency, blob_sha256=blob_sha256))
    return bars, quar


# ---------------- SSE 基金公告分页信封与 PDF 文本提取 ----------------

def collect_announcement_pages(page_blobs: list[tuple[str, bytes]], *, expected_code: str) -> list[dict]:
    """合并某年窗口的全部分页 blob，严格核对 pageHelp.total 与实际收集条数，过滤并验证证券代码。"""
    if not page_blobs:
        raise ValueError(f'公告分页列表为空: {expected_code}')
    seen_urls = set()
    out = []
    expected_total = None
    raw_total_rows = 0
    for _sha, raw in page_blobs:
        obj = json.loads(raw.decode('utf-8'))
        ph = obj.get('pageHelp') or {}
        if 'total' not in ph:
            raise ValueError('SSE 公告响应缺少 pageHelp.total')
        tot = int(ph['total'])
        if expected_total is None:
            expected_total = tot
        elif tot != expected_total:
            raise ValueError(f'SSE 公告分页期间 total 变化（可能分页不一致）: {expected_total} -> {tot}')
        rows = ph.get('data') if ph.get('data') is not None else ph.get('result')
        rows = rows or []
        raw_total_rows += len(rows)
        for r in rows:
            if str(r.get('SECURITY_CODE')) != expected_code:
                raise ValueError(f'SSE 公告过滤失效：请求 {expected_code} 却返回 {r.get("SECURITY_CODE")}（拒绝静默混入）')
            u = r.get('URL') or ''
            if not u:
                continue
            full_url = u if u.startswith('http') else ('https://www.sse.com.cn' + u)
            if full_url in seen_urls:
                continue
            seen_urls.add(full_url)
            out.append({'sec_code': expected_code, 'title': r.get('TITLE') or '',
                        'sse_date': assert_day(r['SSEDATE']), 'url': full_url,
                        'sse_url_raw': u})
    if expected_total != raw_total_rows:
        raise ValueError(f'SSE 公告分页不完整: total={expected_total} 实收={raw_total_rows}（拒绝静默截断）')
    out.sort(key=lambda x: (x['sse_date'], x['url']))
    return out


_DIV_TITLE_EXCLUDE = ('招募', '基金合同', '托管协议', '季度报告', '年度报告', '中期报告', '年报', '半年报',
                      '产品资料概要', '净值', '暂停', '恢复', '风险提示', '提示', '更正', '补充公告',
                      '实施情况', '反馈', '法律意见', '审计报告')


def is_dividend_candidate_title(title: str) -> bool:
    if not any(k in title for k in ('收益分配', '利润分配', '分红派息', '红利分配', '分红')):
        return False
    return not any(ex in title for ex in _DIV_TITLE_EXCLUDE)


def is_split_candidate_title(title: str) -> bool:
    if not any(k in title for k in ('份额折算', '基金份额折算', '份额拆分', '基金份额拆分')):
        return False
    if not any(k in title for k in ('实施', '结果', '折算日', '拆分日')):
        return False
    return not any(ex in title for ex in ('招募', '基金合同', '托管协议', '季度报告', '年度报告', '中期报告',
                                        '产品资料概要', '暂停申购', '暂停赎回', '法律意见'))


def parse_dividend_pdf(compact: str) -> dict:
    record_day = (_first_date_before(compact, '为权益登记日') or
                  _first_date_after(compact, ['权益登记日（T日）', '权益登记日(T日)', '权益登记日']))
    official_ex = _first_date_after(compact, ['除息日', '除权除息日'], window=24)
    pay_day = _first_date_after(compact, ['现金红利发放日', '红利发放日', '派息日', '分红发放日'], window=24)
    cash10 = None
    for pat in (r'元/10份基金份额[^0-9]{0,4}(\d+\.\d+)',
                r'每10份基金份额派发现金[^0-9]{0,4}(\d+\.\d+)元?',
                r'每10份(?:派|派发)现金[^0-9]{0,4}(\d+\.\d+)元?',
                r'每10份基金份额分红[^0-9]{0,4}(\d+\.\d+)元?'):
        m = re.search(pat, compact)
        if m:
            cash10 = float(m.group(1))
            break
    cash_ps = round(cash10 / 10.0, 8) if cash10 is not None else None
    # 条款完整性要求：现金金额与除息日可解析，且现金非负、登记日（若有）早于除息日
    ok = cash_ps is not None and official_ex is not None and (record_day is None or record_day < official_ex)
    return {'kind': 'cash_dividend', 'record_day': record_day, 'official_ex_day': official_ex,
            'pay_day': pay_day, 'cash_per_share': cash_ps if ok else cash_ps, 'ratio': 1.0 if cash_ps is not None else None,
            'cash_complete': ok}


def parse_split_pdf(compact: str) -> dict:
    ratio = None
    for pat in (r'(?:基金份额)?(?:折算|拆分)比例为[:：]?(\d+\.\d+)',
                r'折算比例[:：](\d+\.\d+)', r'拆分比例[:：](\d+\.\d+)'):
        m = re.search(pat, compact)
        if m:
            cand = float(m.group(1))
            if 0 < cand < 100:
                ratio = cand
                break
    record_day = (_first_date_before(compact, '为权益登记日') or
                  _first_date_after(compact, ['权益登记日（T日）', '权益登记日(T日)', '权益登记日', '股权登记日']))
    official_ex = _first_date_after(compact, ['份额折算日（除权日、T+1日）', '份额折算日', '份额拆分日', '除权日'],
                                    window=26)
    if official_ex is None:
        # 如“确定2013年7月24日为……本基金的基金份额折算日”（日期在标签之前）
        m_pre = re.search(r'(?:决定|确定|以)?(\d{4})年(\d{1,2})月(\d{1,2})日(?:为|作为)[^。]{0,50}?份额(?:折算|拆分)日', compact)
        if m_pre:
            class _M:  # 复用 _ymd_from_match 的组位
                def group(self, n):
                    return m_pre.group(n) if n <= 3 else None
            official_ex = _ymd_from_match(_M())
    # 若 份额折算日 标签后紧跟括号说明中带有其它日期以外内容，已由窗口搜索首个日期覆盖
    has_formula = ('折算比例=' in compact or '拆分比例=' in compact or '折算比例的计算公式' in compact or '拆分比例=' in compact)
    return {'kind': 'split', 'record_day': record_day, 'official_ex_day': official_ex,
            'pay_day': None, 'cash_per_share': 0.0 if ratio is not None else None, 'ratio': ratio,
            'cash_complete': ratio is not None and (record_day is not None or official_ex is not None),
            'has_formula': has_formula}


# ---------------- FRED / ALFRED 版本数据解析 ----------------

def parse_fred_vintagedates(raw: bytes, *, series_id: str) -> list[str]:
    obj = json.loads(raw.decode('utf-8'))
    vd = obj.get('vintage_dates')
    if not isinstance(vd, list) or not vd:
        raise ValueError(f'FRED vintagedates 返回空列表或非列表: {series_id}')
    days = sorted({assert_day(str(x)) for x in vd})
    return days


def parse_fred_wide_changes(raw: bytes, *, series_id: str, series_meta: dict,
                            captured_at: str, source_id: str, agency: str, blob_sha256: str) -> list[dict]:
    """解析 output_type=3（稀疏宽表）：行含 date 与 <SERIES>_<vintage_day> 列；仅存在的列代表该版本日的新增/修订事件。

    缺列（'—'）不生成行——PIT 查询对同一 effective_day 选 available_ts <= known_at 的最后一条版本即可无损还原当时全状态。
    注意：output_type=1 默认响应里每行 realtime_start 回显的是查询窗口起点而非真实版本日，因此本函数只接受宽表列名里的版本日。
    """
    obj = json.loads(raw.decode('utf-8'))
    obs = obj.get('observations')
    if not isinstance(obs, list):
        raise ValueError('FRED output_type=3 响应缺少 observations 列表')
    # 真实 FRED output_type=3 JSON 列名后缀为 yyyymmdd（如 INDPRO_20250318），兼容带连字符写法
    pat = re.compile(r'^' + re.escape(series_id) + r'_(\d{8}|\d{4}-\d{2}-\d{2})$')
    tz = series_meta['timezone']
    rel_hhmm = series_meta.get('release_time_local') or '23:59'
    basis = series_meta.get('default_availability_basis') or 'conservative_rule'
    out: dict[tuple[str, str], dict] = {}
    for row in obs:
        eff = assert_day(row['date'])
        for k, v in row.items():
            m = pat.match(k)
            if not m:
                continue
            raw_vd = m.group(1)
            vd = norm_yyyymmdd(raw_vd) if '-' not in raw_vd else assert_day(raw_vd)
            ann_ts, ann_iso, _ = local_wall_time(vd, '00:00', tz)
            av_ts, av_iso, av_off = local_wall_time(vd, rel_hhmm, tz)
            if v is None or str(v).strip() in ('', '.'):
                val, miss = None, '.'
            else:
                val, miss = float(v), None
                if not math.isfinite(val):
                    raise ValueError(f'FRED 非有限数值: {series_id} {eff} {v!r}')
            key = (eff, vd)
            rec = {
                'series_id': series_id, 'effective_day': eff, 'value': val, 'missing_raw': miss,
                'vintage_day': vd, 'realtime_start': vd, 'realtime_end': None,
                'announced_at': ann_iso, 'announced_ts': ann_ts,
                'available_at': av_iso, 'available_ts': av_ts,
                'utc_offset_minutes': av_off, 'captured_at': captured_at,
                'availability_basis': basis, 'output_type': '3',
                'units': series_meta.get('units') or 'lin',
                'value_kind': series_meta.get('value_kind') or 'level',
                'source_id': source_id, 'agency': agency, 'blob_sha256': blob_sha256,
            }
            if key in out and (out[key]['value'] != rec['value'] or out[key]['missing_raw'] != rec['missing_raw']):
                raise ValueError(f'同一 vintage 列值冲突: {series_id} {eff} {vd}')
            out[key] = rec
    return list(out.values())
