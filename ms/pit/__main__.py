"""python -m ms.pit CLI（离线 verify/rebuild/query/acceptance 不触网；fetch 需显式运行）。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .audit import acceptance_suite, rebuild_to_db, verify_release
from .store import PitStore


def _home(arg: str | None) -> Path:
    from .online import DEFAULT_HOME
    return Path(arg) if arg else DEFAULT_HOME


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog='ms.pit', description='MS M2 PIT 本地数据库（schema v1）')
    sub = ap.add_subparsers(dest='cmd', required=True)

    p_fetch = sub.add_parser('fetch', help='联网采集 M2 初始数据并离线验收后原子发布')
    p_fetch.add_argument('--home', default=None)
    p_fetch.add_argument('--max-http', type=int, default=350)
    p_fetch.add_argument('--skip-fred', action='store_true')
    p_fetch.add_argument('--resume-dir', default=None, help='断点续传：复用指定 data/pit/_staging/<batch> 下经哈希校验的 journal 单元')

    for name in ('verify', 'acceptance'):
        p = sub.add_parser(name)
        p.add_argument('--home', default=None)
        p.add_argument('--batch', default=None)
        if name == 'verify':
            p.add_argument('--no-rebuild', action='store_true', help='跳过离线临时目录重建比对（更快，默认包含）')

    p_ps = sub.add_parser('publish-staging', help='离线对已下载 staging 目录重建+verify+原子发布（不重复联网）')
    p_ps.add_argument('--dir', required=True, help='staging 目录路径（须在 data/pit/_staging 下或 home 内）')
    p_ps.add_argument('--home', default=None)

    p_rb = sub.add_parser('rebuild', help='离线从指定批次 manifest+blobs 重建 SQLite')
    p_rb.add_argument('--home', default=None)
    p_rb.add_argument('--batch', required=True)
    p_rb.add_argument('--out', required=True, help='输出 sqlite 路径（不会写入正式库）')

    p_q = sub.add_parser('query', help='只读 as-of 查询（必须显式给 --known-at）')
    p_q.add_argument('--home', default=None)
    p_q.add_argument('--batch', default=None)
    p_q.add_argument('--dataset', required=True, choices=['bars', 'tradable_bars', 'actions', 'macro', 'holdings'])
    p_q.add_argument('--known-at', required=True)
    p_q.add_argument('--tickers', default=None, help='逗号分隔')
    p_q.add_argument('--series-ids', default=None, help='逗号分隔')
    p_q.add_argument('--start-day', default=None)
    p_q.add_argument('--end-day', default=None)
    p_q.add_argument('--include-backfilled', action='store_true')
    p_q.add_argument('--include-unverified', action='store_true')

    p_adj = sub.add_parser('adjusted', help='只读动态复权查询（必须显式给 --known-at）')
    p_adj.add_argument('--home', default=None)
    p_adj.add_argument('--batch', default=None)
    p_adj.add_argument('--ticker', required=True)
    p_adj.add_argument('--start-day', required=True)
    p_adj.add_argument('--end-day', required=True)
    p_adj.add_argument('--known-at', required=True)

    args = ap.parse_args(argv)
    home = _home(getattr(args, 'home', None))

    if args.cmd == 'fetch':
        from .online import fetch_batch
        res = fetch_batch(home=home, max_http=args.max_http, skip_fred=args.skip_fred,
                          resume_dir=Path(args.resume_dir) if args.resume_dir else None)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == 'publish-staging':
        from .online import publish_staging
        staging = Path(args.dir).resolve()
        allowed_root = home.resolve() / '_staging'
        if not str(staging).startswith(str(allowed_root)):
            raise SystemExit(f'安全限制：publish-staging 仅接受 {allowed_root} 下的目录')
        res = publish_staging(staging, home=home)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == 'rebuild':
        out = Path(args.out).resolve()
        rel_root = (home / 'releases').resolve()
        if str(out).startswith(str(rel_root)):
            raise SystemExit('拒绝把 rebuild 输出写进正式 releases 目录')
        rq = rebuild_to_db(_home(args.home) / 'releases' / args.batch, out)
        print(json.dumps({'ok': True, 'out': str(out), 'batch': args.batch,
                          'tables': {k: v['rows'] for k, v in rq['db_quality']['table_hashes'].items()}},
                         ensure_ascii=False, indent=2))
        return 0

    from .online import current_release_dir  # 纯本地路径函数，不发请求
    rel = current_release_dir(home, getattr(args, 'batch', None))

    if args.cmd == 'verify':
        res = verify_release(rel, rebuild=not args.no_rebuild)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == 'acceptance':
        manifest = json.loads((rel / 'manifest.json').read_text(encoding='utf-8'))
        res = acceptance_suite(rel / 'pit.sqlite', manifest, rel / 'blobs')
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res['ok'] else 1
    if args.cmd == 'query':
        with PitStore(rel / 'pit.sqlite', readonly=True) as st:
            rows = st.query_as_of(
                args.dataset, known_at=args.known_at,
                tickers=args.tickers.split(',') if args.tickers else None,
                series_ids=args.series_ids.split(',') if args.series_ids else None,
                start_day=args.start_day, end_day=args.end_day,
                include_backfilled=args.include_backfilled,
                include_unverified=args.include_unverified)
        print(json.dumps({'count': len(rows), 'rows': rows[:50]}, ensure_ascii=False, indent=2, default=str))
        return 0
    if args.cmd == 'adjusted':
        with PitStore(rel / 'pit.sqlite', readonly=True) as st:
            rows = st.query_adjusted_bars(args.ticker, args.start_day, args.end_day, known_at=args.known_at)
        print(json.dumps({'count': len(rows), 'rows': rows}, ensure_ascii=False, indent=2))
        return 0
    return 2


if __name__ == '__main__':
    sys.exit(main())
