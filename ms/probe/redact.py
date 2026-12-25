"""密钥读取与脱敏。只读指定 key 的环境变量或本地 .env，绝不回显或覆盖已有环境变量。"""
from __future__ import annotations

import os
import re
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

SENSITIVE_PARAMS = {'api_key', 'token', 'access_token', 'key'}
KV_PATTERN = re.compile(r'(?i)((?:api_key|access_token|token)\s*[=:]\s*["\']?)([A-Za-z0-9_\-]{8,})')
BYTE_KV_PATTERN = re.compile(rb'((?:api_key|access_token|token)=)([A-Za-z0-9]{12,})')
PLACEHOLDER_PREFIXES = ('在此填入', 'your_', 'YOUR_', 'abcdefg', 'example', 'PLACEHOLDER', '<', '${')
ENV_NAME_RE = re.compile(r'^[A-Z][A-Z0-9_]{2,63}$')


def is_placeholder(value: str) -> bool:
    v = value.strip()
    return not v or len(v) < 8 or any(v.startswith(p) for p in PLACEHOLDER_PREFIXES)


def parse_env_file(path: Path) -> dict[str, str]:
    """极简 KEY=VALUE 解析；不执行、不展开变量。"""
    out: dict[str, str] = {}
    if not path or not Path(path).exists():
        return out
    for line in Path(path).read_text(encoding='utf-8-sig').splitlines():
        s = line.strip()
        if not s or s.startswith('#') or '=' not in s:
            continue
        k, v = s.split('=', 1)
        k, v = k.strip(), v.strip()
        if not ENV_NAME_RE.match(k):
            continue
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ('"', "'"):
            v = v[1:-1]
        out[k] = v
    return out


def resolve_secrets(env_names, env=None, dotenv_path=None) -> dict[str, str]:
    """环境变量优先，.env 兜底。只收集声明过的环境变量名。"""
    env = os.environ if env is None else env
    file_vals = parse_env_file(dotenv_path) if dotenv_path else {}
    out = {}
    for name in env_names:
        if not name or not ENV_NAME_RE.match(name):
            continue
        val = env.get(name) if env.get(name) is not None else file_vals.get(name)
        if val and not is_placeholder(val):
            out[name] = val
    return out


def collect_probe_secrets(registry, env=None, dotenv_path=None) -> dict[str, str]:
    env = os.environ if env is None else env
    names = set()
    for s in registry.get('sources', []):
        auth = s.get('auth') or {}
        if auth.get('env'):
            names.add(auth['env'])
        for p in s.get('probes', []):
            if p.get('key_env'):
                names.add(p['key_env'])
    names.update(k for k in env if k.endswith('_API_KEY') or k.endswith('_TOKEN'))
    if dotenv_path:
        names.update(k for k in parse_env_file(dotenv_path) if k.endswith('_API_KEY') or k.endswith('_TOKEN'))
    return resolve_secrets(sorted(names), env=env, dotenv_path=dotenv_path)


def redact_url(url: str) -> str:
    try:
        parts = urlsplit(str(url))
        if not parts.query:
            return str(url)
        q = [(k, 'REDACTED' if k.lower() in SENSITIVE_PARAMS else v)
             for k, v in parse_qsl(parts.query, keep_blank_values=True)]
        return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), parts.fragment))
    except Exception:
        return '<unparseable-url>'


def redact_text(text, secrets=None) -> str:
    s = str(text)
    s = KV_PATTERN.sub(lambda m: m.group(1) + 'REDACTED', s)
    for v in (secrets or {}).values():
        if v and len(v) >= 6:
            s = s.replace(v, '<REDACTED>')
    return s[:1200]


def scrub_bytes(raw: bytes, secrets=None) -> tuple[bytes, int, bool]:
    data, count = BYTE_KV_PATTERN.subn(rb'\1<REDACTED>', raw)
    for v in (secrets or {}).values():
        if not v or len(v) < 6:
            continue
        needle = v.encode('utf-8')
        n = data.count(needle)
        if n:
            data = data.replace(needle, b'<REDACTED>')
            count += n
    return data, count, count > 0


def sanitize_public_params(d: dict | None) -> dict:
    out = {}
    for k, v in (d or {}).items():
        if k.lower() in ('token', 'api_key', 'access_token'):
            out[k] = '<REDACTED>'
        else:
            out[k] = v
    return out


def write_json_atomic(path: Path, obj, secrets=None) -> None:
    import json
    raw = json.dumps(obj, ensure_ascii=False, allow_nan=False).encode('utf-8')
    clean, _, _ = scrub_bytes(raw, secrets)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_bytes(clean)
    os.replace(tmp, path)
