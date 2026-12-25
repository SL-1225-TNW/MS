"""python -m ms [replay|verify|rebuild|collect|build|recover]"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import tempfile
from pathlib import Path

from .audit import audit
from .report import render
from .run import run
from .sensitivity import check_feeds
from .sources import ROOT, PLAN, fetch, recover_em, stamp, now, write_json
from .warehouse import build, directory, verify


def valid_name(value):
    if not re.fullmatch(r'[0-9]{8}-[0-9]{6}-[a-f0-9]{8}', value):
        raise ValueError('快照名应与采集生成的批次号一致')
    return value


def registered(base):
    record = base/'runs'/PLAN['id']/'registration.json'
    if not record.exists():
        return None
    return valid_name(json.loads(record.read_bytes())['spec']['snapshot'])


def rebuild(base, name):
    meta, quality, _ = verify(base, name)
    with tempfile.TemporaryDirectory(prefix='ms-rebuild-') as tmp:
        separate = Path(tmp)
        shutil.copytree(base/'data'/'raw'/name, separate/'data'/'raw'/name)
        build(separate, name)
        other, other_quality, _ = verify(separate, name)
        if meta['input_sha256'] != other['input_sha256'] or quality != other_quality:
            raise ValueError('从原始快照重建的数据不一致')
    print('原始快照独立重建通过，输入摘要和质量统计一致。')


def execute(base, command, snapshot=None):
    if command == 'collect':
        if snapshot:
            raise ValueError('采集命令自动创建新批次')
        name = fetch(base).name
    elif command == 'recover':
        reference = registered(base)
        if not reference or not snapshot:
            raise ValueError('恢复需要已登记快照以及 --snapshot 指定的失败批次')
        verify(base, reference)
        name = recover_em(base, valid_name(snapshot), reference)
    else:
        name = valid_name(snapshot) if snapshot else registered(base)
    if not name:
        raise ValueError('尚无已登记实验。请先执行 python -m ms collect，再按提示指定批次。')
    print('批次', name)
    if command in ('collect', 'build', 'recover'):
        try:
            build(base, name)
        except Exception as err:
            err.snapshot = name
            raise
    meta, quality, dates = verify(base, name)
    print(f"有效交易日 {len(dates)}，分红 {quality['dividends']} 次，未解决冲突 0")
    print('输入 SHA-256', meta['input_sha256'])
    if 'recovery' in quality:
        info = quality['recovery']
        print(f"仅用于核对。新双源一致 {info['fresh_consensus']} 天，"
              f"另 {len(info['requires_cached_source'])} 天依赖 {info['em_captured']} 的东方财富快照。")
    if command == 'verify':
        return
    if command == 'rebuild':
        rebuild(base, name)
        return
    if command in ('collect', 'build', 'recover'):
        old = registered(base)
        if old:
            previous, _, _ = verify(base, old)
            print('与已登记输入一致' if previous['input_sha256'] == meta['input_sha256'] else '与已登记输入不同，需复核修订')
            print('新仓库已隔离保存，原登记没有变动。')
        else:
            print('首次登记并评分请执行 python -m ms replay --snapshot '+name)
        return
    folder, quality, result, forecasts = run(base, name)
    checked = audit(directory(base, name), PLAN, result, forecasts)
    sensitivity = check_feeds(directory(base,name), dates, result, forecasts)
    write_json(folder/'sensitivity.json', sensitivity)
    path = render(folder, quality, result, forecasts, checked, sensitivity)
    v = result['validation']
    print(f"独立复核 {checked} 个窗口。验证段 {v['n']} 期，事件 {v['events']} 次，"
          f"识别 {v['tp']} 次，误报 {v['fp']} 次，漏报 {v['fn']} 次。")
    print(f"Brier 基线 {v['base_brier']:.6f}  候选 {v['model_brier']:.6f}")
    print('通过验证' if v['passed'] else '未通过验证。'+'，'.join(v['reasons']))
    print('封存段未评分。报告', path)
    return path


def main():
    parser = argparse.ArgumentParser(description="MS 上证 50 ETF 风险实验，默认离线复算")
    parser.add_argument('command', nargs='?', default='replay',
                        choices=['replay','verify','rebuild','collect','build','recover'],
                        help='离线复算、校验、临时重建、联网采集入库、从已采集批次入库、标记式恢复')
    parser.add_argument('--snapshot', help='指定本地批次，默认使用已登记批次')
    args = parser.parse_args()
    try:
        execute(ROOT, args.command, args.snapshot)
    except Exception as e:
        reason = f'{type(e).__name__}: {e}'
        print('未完成。'+reason, file=sys.stderr)
        dest = ROOT/'data'/'failures'
        dest.mkdir(parents=True, exist_ok=True)
        write_json(dest/(stamp()+'.json'), {'time': now(), 'command': args.command,
                                            'snapshot': getattr(e, 'snapshot', args.snapshot), 'error': reason})
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
