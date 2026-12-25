"""确定性 Markdown 表格渲染：只从 registry 与 summary.json 生成，离线可校验。"""
from __future__ import annotations

import re

MARKERS = ('SUMMARY_MATRIX', 'PRIMARY_BACKUP', 'PAID_SOURCES', 'PROBE_RESULTS')


def _esc(v, limit=80) -> str:
    s = '' if v is None else str(v)
    s = s.replace('|', '\\|').replace('\r', ' ').replace('\n', ' ')
    if len(s) > limit and '](' not in s:
        s = s[: limit - 1] + '…'
    return s


def _table(headers, rows) -> str:
    out = ['| ' + ' | '.join(_esc(h, 30) for h in headers) + ' |',
           '|' + '|'.join(['---'] * len(headers)) + '|']
    for r in rows:
        out.append('| ' + ' | '.join(_esc(c) for c in r) + ' |')
    return '\n'.join(out)


def _money_tier(s: dict) -> str:
    c = s['cost']
    tiers = c.get('tiers') or []
    if c.get('quote_only'):
        base = '官方询价（未公开统一标价）'
    elif s['access_mode'].startswith('free_'):
        base = '0 元' + (f"（积分门槛 {c.get('credits_required')}）" if c.get('credits_required') else '')
    else:
        lo, hi = c.get('annual_fee_min'), c.get('annual_fee_max')
        cur = c.get('currency', 'CNY')
        base = f"{cur} {lo:g}–{hi:g}/年" if lo != hi else f"{cur} {lo:g}/年"
    return base + (f"；{tiers[0]}" if tiers else '')


def _link_for(s: dict) -> str:
    u = (s.get('official_docs') or [''])[0]
    return f"[{s['name']}]({u})" if u else s['name']


def render_markers(registry: dict, summary: dict) -> dict[str, str]:
    sources = {s['id']: s for s in registry['sources']}
    blocks = {}

    # 1. 总矩阵
    rows = []
    for s in registry['sources']:
        ms = summary['by_source'][s['id']]
        dates = f"{ms.get('min_day') or '—'} ~ {ms.get('max_day') or '—'}"
        lic = s['license']
        red = {True: '允许（原始文件仍不入 Git）', False: '禁止', 'unknown': '未明确（保守不入 Git）'}[lic['redistribution_allowed']]
        rows.append([
            f"{s['name']}（{s['id']}）", s['agency'], s['access_mode'], _money_tier(s),
            f"{ms['status_counts_text']}", dates, f"{s['vintage'].get('supported')}",
            red, s['recommended_role']['tier'],
        ])
    blocks['SUMMARY_MATRIX'] = _table(
        ['来源', '机构分组', '访问方式', '费用/门槛', '实测/调研状态', '实测日期范围', 'vintage', '原始数据再分发', '推荐定位'], rows)

    # 2. 机构独立性主备搭配（同 agency 绝不作为独立第二票）
    groups = {}
    for s in registry['sources']:
        pg = (s.get('recommended_role') or {}).get('pairing_group')
        if pg:
            groups.setdefault(pg, []).append(s)
    rows = []
    for pg, items in groups.items():
        prim = [x for x in items if x['recommended_role']['tier'] == 'primary_candidate']
        if not prim:
            continue
        p = prim[0]
        prim_ag = p['agency']
        backups = [x for x in items if x is not p and x['agency'] != prim_ag and x['recommended_role']['tier'] == 'backup_candidate']
        cross = [x for x in items if x['agency'] != prim_ag and x not in backups and x['recommended_role']['tier'] == 'cross_check_only']
        same_grp = [x for x in items if x['agency'] == prim_ag and x is not p]
        note_parts = []
        if same_grp:
            note_parts.append('同机构不算第二票：' + '、'.join(x['id'] for x in same_grp))
        note_parts.append(f"主源机构 {prim_ag} 与备选/交叉源机构不同")
        rows.append([
            pg, f"{p['id']}（{prim_ag}）",
            '、'.join(f"{x['id']}（{x['agency']}）" for x in backups) or '—',
            '、'.join(f"{x['id']}（{x['agency']}）" for x in cross) or '—',
            '；'.join(note_parts),
        ])
    blocks['PRIMARY_BACKUP'] = _table(['数据/搭配组', '主源候选（机构）', '独立备选（不同机构）', '仅交叉核对（不同机构）', '独立性说明'], rows)

    # 3. 付费/试用/券商 doc-only
    rows = []
    for s in registry['sources']:
        if not s.get('survey_only'):
            continue
        cost = _money_tier(s)
        if s['access_mode'] == 'free_trial':
            cost = s['cost'].get('pricing_note', '') or '免费试用规则见官方链接'
        rows.append([
            _link_for(s), s['access_mode'], cost, s['limits'].get('page_size') or s['limits'].get('rpm') or '见证据',
            '、'.join(s.get('pit_caveats', [])[:2]) or s['license'].get('notes', ''),
        ])
    blocks['PAID_SOURCES'] = _table(['来源（官方文档入口）', '模式', '费用/试用规则', '接口/频次要点', '许可与主要边界'], rows)

    # 4. 逐 probe 实测
    rows = []
    for p in summary['probes_flat']:
        r = p['metrics']
        http_s = p.get('http_status')
        if r.get('distinct_dates_count') is not None:
            days = f"表内日期数 {r['distinct_dates_count']}"
            if r.get('report_period_end'):
                days += f"；截止期 {r['report_period_end']}"
        else:
            days = f"{r.get('min_day') or '—'}~{r.get('max_day') or '—'}"
        tot = r.get('total_reported')
        tot_s = f"{r.get('row_count')}/{tot}" if tot is not None else str(r.get('row_count', 0))
        flags = []
        if r.get('possible_truncation'):
            flags.append('截断/分页上限')
        if r.get('history_depth_verified'):
            flags.append('全量深度达标')
        if r.get('pre_publish_rows'):
            flags.append(f"发布前回溯 {r['pre_publish_rows']} 行")
        if r.get('zero_volume_rows'):
            flags.append(f"零量 {r['zero_volume_rows']}")
        if p.get('state') == 'archive':
            flags.append('archive 复用')
        sha = (p.get('blob_sha256') or r.get('series_sha256') or '')[:12]
        rows.append([
            f"{p['source_id']}.{p['probe_id']}", p['status'], http_s if http_s is not None else '—',
            tot_s, days, '；'.join(flags) or '—', sha or '—', p.get('note') or r.get('message') or '',
        ])
    blocks['PROBE_RESULTS'] = _table(
        ['probe（来源.编号）', '状态', 'HTTP', '返回行/总条数', '日期范围', '校验标记', '哈希(前12位)', '说明'], rows)
    return blocks


def apply_markers(doc_text: str, registry: dict, summary: dict) -> str:
    blocks = render_markers(registry, summary)
    out = doc_text
    for name in MARKERS:
        pat = re.compile(r'<!--\s*AUTO-PROBE:' + re.escape(name) + r':BEGIN\s*-->[\s\S]*?<!--\s*AUTO-PROBE:' + re.escape(name) + r':END\s*-->')
        m = pat.search(out)
        if not m:
            raise ValueError(f'报告缺少标记块: {name}')
        repl = f'<!-- AUTO-PROBE:{name}:BEGIN -->\n\n{blocks[name]}\n\n<!-- AUTO-PROBE:{name}:END -->'
        out = out[:m.start()] + repl + out[m.end():]
    return out
