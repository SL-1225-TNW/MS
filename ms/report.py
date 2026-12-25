"""生成单文件离线报告及审计明细。"""
from __future__ import annotations

import json
import os
from pathlib import Path

from .run import csv_bytes
from .sources import ROOT, stamp


def render(folder, quality, results, forecasts, checked, sensitivity):
    reg = json.loads((folder/'registration.json').read_bytes())
    data = {'r': results, 'q': {k:v for k,v in quality.items() if k not in ('details','rejected')},
            'excluded': len(quality['rejected']),
            'sensitivity': sensitivity,
            'rows': [r for r in forecasts if r['scored']], 'verified': checked,
            'spec': reg['spec'], 'timestamp': reg['registered_at']}
    html = (ROOT/'ms'/'report.html').read_text(encoding='utf-8')
    payload = json.dumps(data, ensure_ascii=False, allow_nan=False).replace('<', r'\u003c')
    dest = folder/'report.html'
    temp = folder/('.report-'+stamp())
    temp.write_text(html.replace('/*PAYLOAD*/', payload), encoding='utf-8')
    os.replace(temp, dest)
    anomalies = []
    excluded = {r['date']: r['reason'] for r in quality['rejected']}
    for row in quality['details']:
        prices = row['prices']
        anomalies.append({'交易日': row['date'], '采用': row['chosen'], '同意': row['votes'],
                          '价差': row['disagree'], '成交额差异超万一': row['amount_flag'],
                          '腾讯剔除原因': excluded.get(row['date'], ''),
                          **{k: ' / '.join(f'{x/1000:.3f}' for x in prices.get(k, [])) or '缺失或已排除'
                             for k in ('em', 'sina', 'qq')}})
    if anomalies:
        (folder/'differences.csv').write_bytes(csv_bytes(anomalies))
    return dest
