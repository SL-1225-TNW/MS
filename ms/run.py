"""实验登记在评分之前落盘。重放只核对同一输入，不覆盖旧成绩。"""
from __future__ import annotations

import csv
import io
import json
import os
from contextlib import closing
from pathlib import Path

from .experiment import boundaries, research
from .sources import CONFIG, PLAN, ROOT, digest, encoded, now, stamp, write_json
from .warehouse import directory, inputs, readonly, verify


def fingerprint():
    files = [CONFIG, ROOT/'docs'/'protocol.md', ROOT/'ms'/'experiment.py']
    return {f.name: digest(f.read_bytes().replace(b'\r\n', b'\n')) for f in files}


def csv_bytes(rows):
    stream = io.StringIO(newline='')
    writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
    writer.writeheader()
    writer.writerows(rows)
    return stream.getvalue().encode('utf-8-sig')


def register(base, snapshot):
    meta, quality, dates = verify(base, snapshot)
    if 'recovery' in quality:
        raise ValueError('恢复批次只用于核对，不能登记为新的独立实验')
    folder = base/'runs'/PLAN['id']
    folder.mkdir(parents=True, exist_ok=True)
    record = folder/'registration.json'
    spec = {'snapshot': snapshot, 'input_sha256': meta['input_sha256'],
            'manifest_sha256': meta['manifest_sha256'], 'plan': PLAN,
            'code': fingerprint(), 'partitions': boundaries(dates, PLAN)}
    if record.exists():
        original = json.loads(record.read_bytes())
        if spec != original['spec']:
            raise ValueError('已登记实验输入或代码发生变化，请保留原登记，另建新实验')
    else:
        with record.open('xb') as f:
            f.write(encoded({'registered_at': now(), 'spec': spec}))
    return folder, quality, dates, spec


def run(base, snapshot):
    folder, quality, dates, spec = register(base, snapshot)
    with closing(readonly(directory(base, snapshot))) as con:
        bars = inputs(con, spec['partitions']['validation']['last'])
    results, forecasts = research(bars, dates, PLAN)
    out = folder/'evidence'
    artifacts = {'results.json': encoded(results), 'windows.csv': csv_bytes(forecasts)}
    if out.exists():
        recorded = json.loads((out/'created.json').read_bytes())['files']
        for file, content in artifacts.items():
            if (out/file).read_bytes() != content or digest(content) != recorded[file]:
                raise ValueError(file+' 离线重放与归档不一致')
    else:
        tmp = folder/('.run-'+stamp())
        tmp.mkdir()
        for file, content in artifacts.items():
            (tmp/file).write_bytes(content)
        write_json(tmp/'created.json', {'created': now(), 'files': {n: digest(b) for n,b in artifacts.items()}})
        os.rename(tmp, out)
    return folder, quality, results, forecasts
