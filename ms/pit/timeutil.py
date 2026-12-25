"""严格时区时间工具：所有 available_at / announced_at 必须带时区偏移，禁止 naive datetime。"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

BJ_OFFSET_MIN = 480
BJ_TZ = timezone(timedelta(minutes=BJ_OFFSET_MIN))

AVAILABILITY_BASES = ('official_release', 'exchange_rule', 'conservative_rule', 'first_seen_only')


def assert_day(day: str) -> str:
    if not isinstance(day, str) or len(day) != 10 or day[4] != '-' or day[7] != '-':
        raise ValueError(f'日期必须为 YYYY-MM-DD: {day!r}')
    try:
        date.fromisoformat(day)
    except ValueError as e:
        raise ValueError(f'非法日历日期: {day!r}') from e
    return day


def norm_yyyymmdd(v) -> str:
    s = str(v).strip()
    if len(s) != 8 or not s.isdigit():
        raise ValueError(f'非法 yyyymmdd 日期: {v!r}')
    return assert_day(f'{s[:4]}-{s[4:6]}-{s[6:8]}')


def parse_instant(value: str) -> datetime:
    """解析带时区偏移的 ISO-8601 时刻；naive（无时区）直接拒绝。"""
    if not isinstance(value, str) or not value.strip():
        raise ValueError('时间必须为带时区偏移的 ISO-8601 字符串')
    s = value.strip()
    if s.endswith('Z'):
        s = s[:-1] + '+00:00'
    try:
        dt = datetime.fromisoformat(s)
    except ValueError as e:
        raise ValueError(f'非法 ISO-8601 时间: {value!r}') from e
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f'时间缺少显式时区偏移（禁止 naive）: {value!r}')
    return dt


def epoch(value: str) -> int:
    return int(parse_instant(value).timestamp())


def offset_minutes(value: str) -> int:
    dt = parse_instant(value)
    return int(dt.utcoffset().total_seconds() // 60)


def format_instant(dt: datetime) -> str:
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError('format_instant 拒绝 naive datetime')
    s = dt.isoformat(timespec='seconds')
    return s.replace('+00:00', 'Z') if False else s  # 保留显式 +HH:MM 偏移可读性


def local_date_in_tz(value: str, tz_name: str) -> str:
    return parse_instant(value).astimezone(_tz(tz_name)).date().isoformat()


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    d = date(year, month, 1)
    shift = (weekday - d.weekday()) % 7
    return d + timedelta(days=shift + 7 * (n - 1))


def _us_dst_fallback_offset_min(tz_name: str, naive_local: datetime) -> int:
    """zoneinfo/tzdata 缺失时的美国法定夏令时兜底（2007 起：3 月第二个周日 02:00 ~ 11 月第一个周日 02:00）。"""
    if tz_name == 'America/New_York':
        std_off, dst_off = -300, -240
    elif tz_name == 'America/Chicago':
        std_off, dst_off = -360, -300
    else:
        raise ValueError(f'无兜底时区规则: {tz_name}')
    y = naive_local.year
    if y < 2007:
        raise RuntimeError('tzdata 缺失且年份早于 2007，无法使用内置美国夏令时兜底')
    dst_start = datetime.combine(_nth_weekday(y, 3, 6, 2), time(2, 0))
    dst_end = datetime.combine(_nth_weekday(y, 11, 6, 1), time(2, 0))
    return dst_off if dst_start <= naive_local.replace(tzinfo=None) < dst_end else std_off


def _tz(tz_name: str):
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        return None


def local_wall_time(day: str, hhmm: str, tz_name: str, fold: int = 0) -> tuple[int, str, int]:
    """把当地日期 day + 当地墙上时间 hhmm 转为 (unix_ts, 带偏移 ISO, utc_offset_minutes)。

    使用 zoneinfo（含 fold=0 处理重复时刻）；若 tzdata 不可用则走美国 DST 规则兜底。
    """
    assert_day(day)
    hh, mm = (int(x) for x in hhmm.split(':'))
    naive = datetime.combine(date.fromisoformat(day), time(hh, mm))
    tz = _tz(tz_name)
    if tz is not None:
        dt = naive.replace(tzinfo=tz, fold=fold)
        return int(dt.timestamp()), format_instant(dt), int(dt.utcoffset().total_seconds() // 60)
    off = _us_dst_fallback_offset_min(tz_name, naive)
    fixed = timezone(timedelta(minutes=off))
    dt = naive.replace(tzinfo=fixed)
    return int(dt.timestamp()), format_instant(dt), off


def cn_bar_times(day: str) -> dict:
    """A 股日线：收盘披露时刻 15:00+08:00，保守可用上界 18:00+08:00（exchange_rule），均非抓取时间。"""
    assert_day(day)
    ann = f'{day}T15:00:00+08:00'
    av = f'{day}T18:00:00+08:00'
    return {'announced_at': ann, 'available_at': av, 'announced_ts': epoch(ann),
            'available_ts': epoch(av), 'utc_offset_minutes': BJ_OFFSET_MIN, 'availability_basis': 'exchange_rule'}


def cn_announcement_times(sse_date: str) -> dict:
    """日期级公告日期戳（如 SSE SSEDATE / 巨潮午夜戳）：announced_at 记当日 00:00 标签，
    available_at 保守取当日 09:30+08:00（conservative_rule；晚于前夜实际上传，早于当日收盘）。"""
    assert_day(sse_date)
    ann = f'{sse_date}T00:00:00+08:00'
    av = f'{sse_date}T09:30:00+08:00'
    return {'announced_at': ann, 'available_at': av, 'announced_ts': epoch(ann),
            'available_ts': epoch(av), 'utc_offset_minutes': BJ_OFFSET_MIN, 'availability_basis': 'conservative_rule'}


def explicit_times(announced_at: str, available_at: str, availability_basis: str) -> dict:
    if availability_basis not in AVAILABILITY_BASES:
        raise ValueError(f'非法 availability_basis: {availability_basis}')
    ann_ts = epoch(announced_at)
    av_ts = epoch(available_at)
    if av_ts < ann_ts:
        raise ValueError(f'available_at({available_at}) 早于 announced_at({announced_at})，违反 PIT 因果顺序')
    return {'announced_at': format_instant(parse_instant(announced_at)),
            'available_at': format_instant(parse_instant(available_at)),
            'announced_ts': ann_ts, 'available_ts': av_ts,
            'utc_offset_minutes': offset_minutes(available_at), 'availability_basis': availability_basis}
