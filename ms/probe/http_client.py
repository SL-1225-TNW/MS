"""在线 HTTP 单跳客户端。仅在联网 run 时由 runner 懒加载；SSL 验证常开。"""
from __future__ import annotations

import time
from datetime import datetime, timezone, timedelta
from urllib.parse import urljoin, urlsplit

BJ_TZ = timezone(timedelta(hours=8))


class FetchError(Exception):
    def __init__(self, kind: str, message: str, http_status: int | None = None, elapsed_ms: int = 0, partial_bytes: int = 0):
        super().__init__(message)
        self.kind = kind
        self.http_status = http_status
        self.elapsed_ms = elapsed_ms
        self.partial_bytes = partial_bytes


def request_once(method: str, url: str, params=None, json_body=None, form_data=None, headers=None,
                 timeout=(5, 15), byte_cap=2_000_000, max_redirects=2) -> dict:
    import requests

    method = method.upper()
    cur_url = url
    cur_params = params
    cur_json = json_body
    cur_form = form_data
    hdrs = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 MS-Research-Survey/0.1'}
    hdrs.update(headers or {})
    session = requests.Session()
    started = time.monotonic()
    try:
        for hop in range(max_redirects + 1):
            body_kwargs = {'json': cur_json} if method == 'POST' and cur_json is not None else ({'data': cur_form} if method == 'POST' and cur_form is not None else {})
            try:
                resp = session.request(method, cur_url, params=cur_params, headers=hdrs, timeout=timeout,
                                       stream=True, verify=True, allow_redirects=False, **body_kwargs)
            except requests.exceptions.SSLError as e:
                raise FetchError('ssl_error', f'{type(e).__name__}: {e}', elapsed_ms=int((time.monotonic() - started) * 1000))
            except requests.exceptions.Timeout as e:
                raise FetchError('timeout', f'{type(e).__name__}: {e}', elapsed_ms=int((time.monotonic() - started) * 1000))
            except requests.RequestException as e:
                raise FetchError('network_error', f'{type(e).__name__}: {e}', elapsed_ms=int((time.monotonic() - started) * 1000))

            if resp.status_code in (301, 302, 303, 307, 308) and 'Location' in resp.headers:
                loc = urljoin(resp.url, resp.headers['Location'])
                if hop >= max_redirects:
                    resp.close()
                    raise FetchError('redirect_exceeded', '重定向超过上限', http_status=resp.status_code)
                u0, u1 = urlsplit(cur_url), urlsplit(loc)
                if u1.scheme != 'https' or u1.hostname != u0.hostname:
                    resp.close()
                    raise FetchError('redirect_external', f'跨域或非 https 重定向已拦截: {loc}', http_status=resp.status_code)
                resp.close()
                cur_url = loc
                cur_params = None
                if resp.status_code == 303:
                    method = 'GET'
                    cur_json = cur_form = None
                continue

            buf = bytearray()
            try:
                for chunk in resp.iter_content(65536):
                    if chunk:
                        buf.extend(chunk)
                        if len(buf) > byte_cap:
                            raise FetchError('byte_cap_exceeded', f'响应体积超过上限 {byte_cap} 字节',
                                             http_status=resp.status_code, partial_bytes=len(buf))
            finally:
                resp.close()
            elapsed = int((time.monotonic() - started) * 1000)
            return {
                'status_code': resp.status_code,
                'url': cur_url,
                'content_type': resp.headers.get('Content-Type', ''),
                'body': bytes(buf),
                'elapsed_ms': elapsed,
                'captured_at': datetime.now(BJ_TZ).isoformat(timespec='seconds'),
            }
        raise FetchError('redirect_exceeded', '重定向循环')
    finally:
        session.close()
