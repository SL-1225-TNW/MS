"""命令行入口：
  python -m ms.probe validate
  python -m ms.probe verify --batch <批次> [--doc docs/m1-data-sources.md]
  python -m ms.probe render --batch <批次> --doc docs/m1-data-sources.md [--check]
  python -m ms.probe run [--max-requests 150] [--with-keys] [--sources a,b] [--reuse-from 批次]
默认命令为 validate（纯离线检查注册表，不联网）。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .registry import load_registry, validate_registry
from .redact import collect_probe_secrets
from .runner import DEFAULT_REG, HOME, render_doc, run_batch, verify_batch


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description='MS M1 数据源注册表校验与受控探测（默认离线）')
    p.add_argument('command', nargs='?', default='validate',
                   choices=['validate', 'verify', 'render', 'run'])
    p.add_argument('--registry', default=str(DEFAULT_REG))
    p.add_argument('--home', default=str(HOME))
    p.add_argument('--batch', action='append', help='批次号（可多次指定；render 只取最后一个）')
    p.add_argument('--doc', help='M1 报告 Markdown 路径')
    p.add_argument('--check', action='store_true', help='render 时仅检查是否最新，不写文件')
    p.add_argument('--max-requests', type=int, default=150, help='联网 run 全局 HTTP 请求预算上限（默认 150，硬顶 220）')
    p.add_argument('--with-keys', action='store_true', help='允许使用 .env/环境变量中的免费 key 发请求')
    p.add_argument('--sources', help='仅运行指定 source id（逗号分隔）')
    p.add_argument('--reuse-from', help='复用指定旧批次中规格一致且哈希校验通过的 probe 结果（保留原采集时间）')
    p.add_argument('--baostock-vendor', help='BaoStock 隔离安装目录')
    args = p.parse_args(argv)
    reg_path = Path(args.registry)
    home = Path(args.home)

    try:
        if args.command == 'validate':
            reg = load_registry(reg_path)
            secrets = collect_probe_secrets(reg)
            validate_registry(reg, reg_path.read_text(encoding='utf-8'), secrets=secrets)
            n_src = len(reg['sources'])
            n_probe = sum(len(s.get('probes', [])) for s in reg['sources'])
            n_paid = sum(1 for s in reg['sources'] if s['survey_only'])
            print(f'注册表校验通过：{n_src} 个来源（其中 {n_paid} 个仅文档调研），{n_probe} 个 probe 规格。')
            return 0

        if args.command == 'verify':
            batches = args.batch or []
            if not batches:
                raise ValueError('verify 必须指定 --batch 批次号')
            for b in batches:
                out = verify_batch(reg_path, home, b, args.doc)
                print('离线校验通过：', out)
            return 0

        if args.command == 'render':
            if not args.batch or not args.doc:
                raise ValueError('render 必须指定 --batch 与 --doc')
            b = args.batch[-1]
            render_doc(reg_path, home, b, args.doc, check=args.check)
            print(('render --check 通过：' if args.check else 'render 完成：') + str(args.doc))
            return 0

        if args.command == 'run':
            out = run_batch(reg_path, home, max_requests=args.max_requests, with_keys=args.with_keys,
                            sources=args.sources, reuse_from=args.reuse_from,
                            baostock_vendor=Path(args.baostock_vendor) if args.baostock_vendor else None)
            s = out['summary']
            print('批次', out['batch'])
            print('HTTP 请求实耗/预算', f"{s['requests_made']}/{s['max_requests']}")
            print('probe 状态分布', json.dumps(s['status_counts'], ensure_ascii=False, sort_keys=True))
            print('离线自检', verify_batch(reg_path, home, out['batch']))
            return 0
    except Exception as e:
        print(f'未完成。{type(e).__name__}: {e}', file=sys.stderr)
        return 1
    return 1


if __name__ == '__main__':
    sys.exit(main())
