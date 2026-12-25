import argparse
import json
import sys
import shutil
import tempfile
import os
from contextlib import contextmanager,nullcontext
from pathlib import Path
from ms.sources import stamp,now,write_json,digest
from .download import HOME,collect
from .warehouse import prepare,verify,manifest,same_relations
from .publish import PAGE,current,publish


@contextmanager
def writer(root):
    """写入锁随进程结束释放。"""
    root.mkdir(parents=True,exist_ok=True)
    with (root/'writer.lock').open('a+b') as f:
        if not f.tell():
            f.write(b'0')
            f.flush()
        f.seek(0)
        try:
            if os.name=='nt':
                import msvcrt
                msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl
                fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError('已有行情更新在运行') from exc
        yield


def run(args,root=HOME,page=PAGE):
    lock=writer(root) if args.command in ('refresh','retry','build','render') else nullcontext()
    with lock:
        return execute(args,root,page)


def execute(args,root,page):
    old=current(root)
    cmd=args.command
    if cmd in ('refresh','retry'):
        if cmd=='refresh' and args.batch:
            raise ValueError('刷新总是新建批次，续取请用 retry --batch')
        previous=manifest(root,args.batch,partial=True) if cmd=='retry' and args.batch else (
            manifest(root,old) if old else None)
        if cmd=='retry' and not args.batch:
            raise ValueError('请指定需要续取的 --batch')
        m=collect(root,previous,args.full,resume=cmd=='retry')
        args.batch=m['batch']
        prepare(root,m)
        s=publish(root,args.batch,page)
    else:
        batch=args.batch or old
        if not batch:
            raise ValueError('未发现已发布行情，请先执行 refresh')
        if cmd=='build':
            m=manifest(root,batch)
            if not (root/'releases'/batch).exists():
                prepare(root,m)
            s=publish(root,batch,page)
        elif cmd=='render':
            s=publish(root,batch,page)
        else:
            dest,s=verify(root,batch)
            if old==batch:
                if digest(page.read_bytes())!=json.loads((root/'current.json').read_bytes())['html']:
                    raise ValueError('行情页面与已发布摘要不同，请执行 render')
            if cmd=='rebuild':
                with tempfile.TemporaryDirectory(prefix='ms-quotes-') as tmp:
                    m=manifest(root,batch)
                    for entry in m['sources'].values():
                        if 'sha256' in entry:
                            rel=Path('blobs')/entry['sha256']
                            (Path(tmp)/'blobs').mkdir(exist_ok=True)
                            shutil.copy2(root/rel,Path(tmp)/rel)
                    rebuilt,check=prepare(Path(tmp),m)
                    if (dict(check,db_hash=s['db_hash'])!=s or
                            not same_relations(dest/'market.sqlite',rebuilt/'market.sqlite')):
                        raise ValueError('原始分片重建校验不一致')
                    print('8 张表及结构逐行一致。文件字节一致',check['db_hash']==s['db_hash'])
                print('离线重建通过')
    print('批次',s['batch'],'行情日',s['asof'])
    for t,x in s['assets'].items():
        print(t,x['start'],x['n'],'双源四价',x['ohlc_ok'],'分红',x['dividends'],'折算',x['splits'])
    print('行情行数',sum(x['n'] for x in s['assets'].values()),
          '故障回退分片',sum(x['fallback'] for x in s['hosts'].values()))
    print('未获得分片',sum(x['failed'] for x in s['hosts'].values()),'解析异常',len(s['errors']))
    print(page)
    return s


def main():
    p=argparse.ArgumentParser(description='MS 多标的行情中心')
    p.add_argument('command',nargs='?',default='verify',
                   choices=['refresh','retry','build','render','verify','rebuild'])
    p.add_argument('--batch',help='指定快照批次')
    p.add_argument('--full',action='store_true',help='也重新下载存档的历史分片')
    args=p.parse_args()
    try:
        run(args)
    except Exception as e:
        path=HOME/'failures'/(stamp()+'.json')
        path.parent.mkdir(exist_ok=True,parents=True)
        write_json(path,dict(command=args.command,batch=args.batch,time=now(),error=str(e)[:500]))
        print('操作失败。',e,'错误记录',path,file=sys.stderr)
        return 1
    return 0


if __name__=='__main__':
    sys.exit(main())
