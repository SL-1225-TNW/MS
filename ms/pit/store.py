"""M2 PIT 存储读写接口：写入仅用于构建阶段，研究读取连接强制 SQLite query_only 且必须传 known_at。"""
from __future__ import annotations

import sqlite3
from pathlib import Path

from .schema import ALL_TABLES, DDL, SCHEMA_VERSION, TRIGGERS
from .timeutil import epoch, local_date_in_tz, parse_instant

_DATASETS = ('bars', 'tradable_bars', 'actions', 'macro', 'holdings')


class PitStore:
    """统一封装 SQLite 连接与 PIT 查询。readonly=True 时启用 PRAGMA query_only=ON，任何写 SQL 由 SQLite 拒绝。"""

    def __init__(self, db_path: str | Path, *, readonly: bool = True):
        self.db_path = str(db_path)
        self.readonly = bool(readonly)
        if self.readonly:
            self._con = sqlite3.connect(f'file:{Path(self.db_path).resolve()}?mode=ro', uri=True)
            self._con.execute('PRAGMA query_only = ON')
        else:
            self._con = sqlite3.connect(self.db_path)
            self._con.execute('PRAGMA foreign_keys = ON')
        self._con.row_factory = sqlite3.Row

    @classmethod
    def create(cls, db_path: str | Path) -> 'PitStore':
        p = Path(db_path)
        if p.exists():
            p.unlink()
        st = cls(p, readonly=False)
        st._con.executescript(DDL)
        st._con.executescript(TRIGGERS)
        st._con.execute(f'PRAGMA user_version = {SCHEMA_VERSION}')
        st._con.commit()
        return st

    def close(self):
        self._con.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def insert_rows(self, table: str, rows: list[dict]):
        if self.readonly:
            raise RuntimeError('只读 PIT 连接禁止写入')
        if table not in ALL_TABLES:
            raise ValueError(f'未知表: {table}')
        if not rows:
            return
        cols = sorted(rows[0].keys())
        for r in rows:
            if set(r.keys()) != set(cols):
                raise ValueError(f'批量插入行字段不一致（表 {table}）')
        # 严禁 INSERT OR REPLACE / UPSERT：只用纯 INSERT，冲突显式失败
        sql = f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join(':' + c for c in cols)})"
        self._con.executemany(sql, rows)
        self._con.commit()

    def set_meta(self, kv: dict[str, str]):
        if self.readonly:
            raise RuntimeError('只读 PIT 连接禁止写入')
        for k, v in kv.items():
            self._con.execute('INSERT INTO meta(key, value) VALUES (?, ?)', (k, str(v)))
        self._con.commit()

    # ---------------- 强制 PIT 的研究读取接口 ----------------

    @staticmethod
    def _known_ts(known_at) -> tuple[int, str]:
        if known_at is None or not isinstance(known_at, str):
            raise ValueError('known_at 必须为带时区偏移的 ISO-8601 字符串')
        ts = epoch(known_at)  # 无时区偏移在此抛 ValueError
        return ts, known_at

    def query_as_of(self, dataset: str, *, known_at, tickers=None, series_ids=None,
                    start_day=None, end_day=None, include_backfilled: bool = False,
                    include_unverified: bool = False) -> list[dict]:
        """所有历史读取的唯一入口。known_at 为 keyword-only 且无默认值：不传直接 TypeError，无时区直接 ValueError。

        对每个逻辑键（如 ticker+day / series_id+effective_day）先在 available_ts <= known_at 的版本里
        选出 available_at 最新（同刻 revision_seq 最大）的版本，再按参数过滤条款/隔离标记。
        """
        kts, _ = self._known_ts(known_at)
        if dataset not in _DATASETS:
            raise ValueError(f'未知 dataset: {dataset}（可选 {_DATASETS}）')
        params: dict = {'kts': kts}
        filters: list[str] = ['available_ts <= :kts']

        if dataset in ('bars', 'tradable_bars'):
            tcol = 'r.ticker'
            if tickers is not None:
                if not tickers:
                    return []
                params['t_list'] = tuple(tickers)
                t_ph = ', '.join(f':tk{i}' for i in range(len(tickers)))
                for i, t in enumerate(tickers):
                    params[f'tk{i}'] = t
                filters.append(f'{tcol} IN ({t_ph})')
            if start_day is not None:
                params['sd'] = start_day
                filters.append('r.day >= :sd')
            if end_day is not None:
                params['ed'] = end_day
                filters.append('r.day <= :ed')
            base_from = 'FROM raw_bars r JOIN instruments i ON i.ticker = r.ticker' if dataset == 'bars' else 'FROM tradable_bars r JOIN instruments i ON i.ticker = r.ticker'
            outer = ['_rn = 1']
            if dataset == 'bars' and not include_backfilled:
                outer.append('r.backfilled = 0')
                outer.append('(r.publish_day IS NULL OR r.day >= r.publish_day)')
            elif dataset == 'tradable_bars':
                outer.append('(r.publish_day IS NULL OR r.day >= r.publish_day)')
            sql = f"""
                WITH ranked AS (
                  SELECT r.*, i.name AS instrument_name, i.kind AS instrument_kind, i.publish_day,
                         ROW_NUMBER() OVER (PARTITION BY r.ticker, r.day ORDER BY r.available_ts DESC, r.revision_seq DESC, r.id DESC) AS _rn
                  {base_from}
                  WHERE {' AND '.join(filters)}
                )
                SELECT * FROM ranked r WHERE {' AND '.join(outer)}
                ORDER BY r.ticker, r.day, r.source_id
            """
        elif dataset == 'actions':
            if tickers is not None:
                if not tickers:
                    return []
                t_ph = ', '.join(f':tk{i}' for i in range(len(tickers)))
                for i, t in enumerate(tickers):
                    params[f'tk{i}'] = t
                filters.append(f'ticker IN ({t_ph})')
            if start_day is not None:
                params['sd'] = start_day
                filters.append('ex_day >= :sd')
            if end_day is not None:
                params['ed'] = end_day
                filters.append('ex_day <= :ed')
            outer = ['_rn = 1']
            if not include_unverified:
                outer.append("terms_complete = 1 AND include_in_pit_default = 1 AND verification_status IN ('pdf_only','cross_checked')")
            sql = f"""
                WITH ranked AS (
                  SELECT *, ROW_NUMBER() OVER (PARTITION BY ticker, action_group ORDER BY available_ts DESC, revision_seq DESC, id DESC) AS _rn
                  FROM corporate_actions
                  WHERE {' AND '.join(filters)}
                )
                SELECT * FROM ranked WHERE {' AND '.join(outer)}
                ORDER BY ticker, ex_day, kind
            """
        elif dataset == 'macro':
            if series_ids is not None:
                if not series_ids:
                    return []
                s_ph = ', '.join(f':sr{i}' for i in range(len(series_ids)))
                for i, s in enumerate(series_ids):
                    params[f'sr{i}'] = s
                filters.append(f'm.series_id IN ({s_ph})')
            if start_day is not None:
                params['sd'] = start_day
                filters.append('m.effective_day >= :sd')
            if end_day is not None:
                params['ed'] = end_day
                filters.append('m.effective_day <= :ed')
            sql = f"""
                WITH ranked AS (
                  SELECT m.*, s.vintage_coverage_start, s.timezone AS series_timezone, s.name AS series_name,
                         ROW_NUMBER() OVER (PARTITION BY m.series_id, m.effective_day ORDER BY m.available_ts DESC, m.revision_seq DESC, m.id DESC) AS _rn
                  FROM macro_vintages m JOIN series_meta s ON s.series_id = m.series_id
                  WHERE {' AND '.join(filters)}
                )
                SELECT * FROM ranked WHERE _rn = 1
                ORDER BY series_id, effective_day
            """
        else:  # holdings
            if tickers is not None:
                if not tickers:
                    return []
                t_ph = ', '.join(f':tk{i}' for i in range(len(tickers)))
                for i, t in enumerate(tickers):
                    params[f'tk{i}'] = t
                filters.append(f'fund_code IN ({t_ph})')
            if start_day is not None:
                params['sd'] = start_day
                filters.append('period_end >= :sd')
            if end_day is not None:
                params['ed'] = end_day
                filters.append('period_end <= :ed')
            sql = f"""
                WITH ranked AS (
                  SELECT *, ROW_NUMBER() OVER (PARTITION BY fund_code, period_end, stock_code ORDER BY available_ts DESC, revision_seq DESC, id DESC) AS _rn
                  FROM fund_holdings
                  WHERE {' AND '.join(filters)}
                )
                SELECT * FROM ranked WHERE _rn = 1
                ORDER BY fund_code, period_end, stock_code
            """

        cur = self._con.execute(sql, params)
        cols = [d[0] for d in cur.description]
        out = []
        for row in cur.fetchall():
            d = dict(zip(cols, row))
            d.pop('_rn', None)
            if dataset == 'macro':
                vcs = d.get('vintage_coverage_start')
                d['vintage_unverified'] = int(bool(vcs and local_date_in_tz(known_at, d['series_timezone']) < vcs))
            out.append(d)
        return out

    def query_latest_macro(self, series_id: str, *, known_at, non_null: bool = True) -> dict | None:
        """按当前 known_at 可见的最新观测日返回宏观序列观测（附 effective_day 与 available_at）。"""
        rows = self.query_as_of('macro', known_at=known_at, series_ids=[series_id])
        if non_null:
            rows = [r for r in rows if r['value'] is not None]
        if not rows:
            return None
        rows.sort(key=lambda r: (r['effective_day'], r['available_ts']))
        last = rows[-1]
        last['lag_days_vs_known_bj_date'] = (date_from_iso(_bj_day(known_at)) - date_from_iso(last['effective_day'])).days
        return last

    def query_adjusted_bars(self, ticker: str, start_day: str, end_day: str, *, known_at) -> list[dict]:
        """只使用 known_at 时已知且条款完整的默认 PIT 公司行动，对不复权价动态计算复权因子与总回报链。

        不改写 raw_bars；在 known_at 早于某次分红公告时刻时，该分红对输出零影响。
        """
        self._known_ts(known_at)
        all_bars = self.query_as_of('tradable_bars', known_at=known_at, tickers=[ticker], end_day=end_day)
        all_bars.sort(key=lambda r: r['day'])
        actions = self.query_as_of('actions', known_at=known_at, tickers=[ticker],
                                   start_day=None, end_day=None)
        by_ex: dict[str, list[dict]] = {}
        for a in actions:
            by_ex.setdefault(a['ex_day'], []).append(a)

        out = []
        factor = 1.0
        tr_index = 1.0
        for i, b in enumerate(all_bars):
            day = b['day']
            if day < start_day:
                # 窗口之前的交易日只推进状态？不推进 factor：窗口起点基准为 1.0，但需要前收盘价供窗口首根 K 线比对
                continue
            cp = all_bars[i - 1]['close'] if i > 0 else None
            acts = by_ex.get(day, [])
            cash = sum(float(a['cash_per_share'] or 0.0) for a in acts)
            ratio = 1.0
            for a in acts:
                ratio *= float(a['ratio'])
            close = float(b['close'])
            if acts and cp is not None:
                if cp - cash <= 0:
                    raise ValueError(f'{ticker} {day} 前收盘 {cp} 减分红 {cash} <= 0，无法计算复权因子')
                adj_step = (cp * ratio) / (cp - cash)
                tr_gross = (close * ratio + cash) / cp
                factor *= adj_step
                tr_index *= tr_gross
            else:
                tr_gross = (close / cp) if cp else None
                if tr_gross is not None:
                    tr_index *= tr_gross
            out.append({
                'ticker': ticker, 'day': day,
                'close_raw': close, 'open_raw': float(b['open']), 'high_raw': float(b['high']), 'low_raw': float(b['low']),
                'adj_factor': factor, 'close_adj': close * factor,
                'tr_gross': tr_gross, 'tr_index': tr_index,
                'has_action_on_day': 1 if acts else 0,
                'action_ids_on_day': [a['id'] for a in acts],
                'queried_known_at': known_at,
            })
        return out

    def cross_market_snapshot(self, series_id: str, *, known_at) -> dict | None:
        """跨市场对齐快照：返回 known_at 已知的最新非空观测及滞后天数，绝不向前插值或引用未来发布值。"""
        return self.query_latest_macro(series_id, known_at=known_at, non_null=True)


def _bj_day(known_at: str) -> str:
    from datetime import timezone, timedelta
    return parse_instant(known_at).astimezone(timezone(timedelta(hours=8))).date().isoformat()


def date_from_iso(day: str):
    from datetime import date
    return date.fromisoformat(day)
