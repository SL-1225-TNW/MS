"""数据源注册表加载与强校验（纯标准库）。"""
from __future__ import annotations

import json
import re
from pathlib import Path

CATEGORIES = {
    'ohlcv', 'calendar', 'adjustment', 'index', 'etf_nav', 'etf_share', 'market_breadth',
    'margin', 'macro_rates', 'fx', 'credit_spread', 'gold_spot', 'financials', 'valuation',
    'news_events', 'fund_holdings',
}
PRIORITIES = {'P0', 'P1', 'P2'}
ACCESS_MODES = {'free_no_key', 'free_key', 'free_trial', 'paid_credits', 'paid_subscription', 'broker'}
TRANSPORTS = {'http_get', 'http_post_json', 'http_post_form', 'baostock_worker', 'akshare_worker'}
EXTRACTORS = {'json_rows', 'tushare_json', 'csv_series', 'yahoo_chart', 'szse_showreport', 'html_tables', 'text_notes'}
EVIDENCE_KINDS = {'official_doc', 'pricing', 'license', 'rate_limit', 'release_schedule', 'third_party_observation'}
ROLES = {'primary_candidate', 'backup_candidate', 'cross_check_only', 'research_reference', 'not_recommended'}

ID_RE = re.compile(r'^[a-z0-9][a-z0-9_]{1,48}$')
ENV_RE = re.compile(r'^[A-Z][A-Z0-9_]{2,63}$')
HEX_TOKEN_RE = re.compile(r'\b[0-9a-fA-F]{32,}\b')


def load_registry(path: Path | str) -> dict:
    path = Path(path)
    raw_text = path.read_text(encoding='utf-8')
    reg = json.loads(raw_text)
    validate_registry(reg, raw_text=raw_text)
    return reg


def validate_registry(reg: dict, raw_text: str = '', secrets: dict | None = None) -> bool:
    if not isinstance(reg, dict) or reg.get('schema_version') != 1:
        raise ValueError('schema_version 必须为 1')
    policy = reg.get('policy') or {}
    if policy.get('allow_purchase') is not False or policy.get('public_github') is not False and policy.get('public_github') is not True:
        raise ValueError('policy.allow_purchase 必须为 false，且 policy.public_github 必须为布尔值')
    if policy.get('public_github') is True and policy.get('allow_purchase') is not False:
        raise ValueError('公开仓库模式禁止购买行为')

    sources = reg.get('sources')
    if not isinstance(sources, list) or not sources:
        raise ValueError('sources 必须为非空数组')

    ids = set()
    for s in sources:
        if not isinstance(s, dict):
            raise ValueError('source 必须为对象')
        sid = s.get('id')
        if not sid or not ID_RE.match(sid) or sid in ids:
            raise ValueError(f'source id 非法或重复: {sid}')
        ids.add(sid)
        if not s.get('agency') or not s.get('name'):
            raise ValueError(f'{sid} 缺少 agency 或 name')

        cats = s.get('categories') or {}
        if not cats or not isinstance(cats, dict):
            raise ValueError(f'{sid} categories 不能为空')
        for k, v in cats.items():
            if k not in CATEGORIES or v not in PRIORITIES:
                raise ValueError(f'{sid} 非法类别或优先级: {k}={v}')

        mode = s.get('access_mode')
        if mode not in ACCESS_MODES:
            raise ValueError(f'{sid} 非法 access_mode: {mode}')
        cost = s.get('cost') or {}
        fee_min, fee_max = cost.get('annual_fee_min'), cost.get('annual_fee_max')
        if not isinstance(fee_min, (int, float)) or not isinstance(fee_max, (int, float)) or fee_min < 0 or fee_max < fee_min:
            raise ValueError(f'{sid} 年费区间非法')
        quote_only = bool(cost.get('quote_only'))
        if mode.startswith('free_'):
            if fee_min != 0 or fee_max != 0:
                raise ValueError(f'{sid} 免费模式年费必须为 0')
        elif mode in ('paid_credits', 'paid_subscription'):
            if fee_min <= 0 and not quote_only:
                raise ValueError(f'{sid} 付费模式必须给出正年费或 quote_only')
            if not s.get('survey_only'):
                raise ValueError(f'{sid} 付费模式必须 survey_only=true，禁止在线探测付费接口')

        survey_only = s.get('survey_only')
        if not isinstance(survey_only, bool):
            raise ValueError(f'{sid} survey_only 必须为布尔值')
        if survey_only and s.get('probes'):
            raise ValueError(f'{sid} survey_only=true 时 probes 必须为空')

        auth = s.get('auth')
        if auth is not None:
            if not isinstance(auth, dict) or not ENV_RE.match(str(auth.get('env', ''))):
                raise ValueError(f'{sid} auth.env 环境变量名非法')

        lic = s.get('license') or {}
        if lic.get('raw_commit_allowed') is not False:
            raise ValueError(f'{sid} 强制要求 license.raw_commit_allowed=false')
        if not (isinstance(lic.get('redistribution_allowed'), bool) or lic.get('redistribution_allowed') == 'unknown'):
            raise ValueError(f'{sid} redistribution_allowed 只能为布尔或 unknown')

        docs = s.get('official_docs') or []
        if not docs or not isinstance(docs, list):
            raise ValueError(f'{sid} official_docs 不能为空')
        evs = s.get('evidence') or []
        if not evs or not isinstance(evs, list):
            raise ValueError(f'{sid} evidence 不能为空')
        urls = list(docs) + [e.get('url') for e in evs] + [lic.get('terms_url')]
        if not survey_only:
            urls += [p.get('url') for p in s.get('probes', []) if p.get('url')]
        for u in urls:
            if u is not None and not str(u).startswith('https://'):
                raise ValueError(f'{sid} URL 必须 https: {u}')
        for e in evs:
            if e.get('kind') not in EVIDENCE_KINDS or not e.get('checked_at') or not e.get('title'):
                raise ValueError(f'{sid} evidence 字段不完整或 kind 非法: {e}')

        role = (s.get('recommended_role') or {}).get('tier')
        if role not in ROLES:
            raise ValueError(f'{sid} recommended_role.tier 非法: {role}')

        for p in s.get('probes', []):
            pid = p.get('id')
            if not pid or not re.match(r'^[a-z0-9][a-z0-9_]{0,63}$', pid):
                raise ValueError(f'{sid} 非法 probe id: {pid}')
            t = p.get('transport')
            if t not in TRANSPORTS:
                raise ValueError(f'{sid}.{pid} 非法 transport: {t}')
            if t.startswith('http_'):
                u = p.get('url', '')
                if not u.startswith('https://') or '{' in u or 'token=' in u.lower() or 'api_key=' in u.lower():
                    raise ValueError(f'{sid}.{pid} URL 必须固定 https 且不得含占位符或明文 token')
                ex = p.get('extractor')
                if ex not in EXTRACTORS:
                    raise ValueError(f'{sid}.{pid} 非法 extractor: {ex}')
                mr = p.get('max_requests', 1)
                if not isinstance(mr, int) or mr < 1 or mr > 4:
                    raise ValueError(f'{sid}.{pid} max_requests 必须在 1..4')
                bc = p.get('byte_cap', 2_000_000)
                if not isinstance(bc, int) or bc < 1024 or bc > 8_000_000:
                    raise ValueError(f'{sid}.{pid} byte_cap 超界')
            else:
                if not p.get('worker_kind'):
                    raise ValueError(f'{sid}.{pid} worker probe 缺少 worker_kind')
                if p['worker_kind'] == 'baostock':
                    qs = p.get('worker_queries') or []
                    if not qs or len(qs) > 3:
                        raise ValueError(f'{sid}.{pid} baostock worker_queries 数量须在 1..3')
            ke = p.get('key_env')
            if ke is not None and not ENV_RE.match(str(ke)):
                raise ValueError(f'{sid}.{pid} key_env 非法')
            kq = p.get('key_in_query')
            if kq is not None and (not isinstance(kq, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,31}', kq)):
                raise ValueError(f'{sid}.{pid} key_in_query 非法')
            if kq and p.get('auth_header'):
                raise ValueError(f'{sid}.{pid} 不可同时指定 key_in_query 与 auth_header')

    if raw_text:
        for m in HEX_TOKEN_RE.findall(raw_text):
            raise ValueError(f'注册表文本含疑似十六进制密钥/token: {m[:8]}...')
        from .redact import collect_probe_secrets
        sec = secrets if secrets is not None else collect_probe_secrets(reg)
        for v in sec.values():
            if v and len(v) >= 8 and v in raw_text:
                raise ValueError('注册表文本包含当前环境中的真实密钥值')
    return True
