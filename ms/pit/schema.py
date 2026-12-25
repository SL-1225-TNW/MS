"""M2 PIT 数据库 DDL（schema v1）：行级 vintage、append-only 触发器、严格 CHECK 与外键。"""

SCHEMA_VERSION = 1

APPEND_ONLY_TABLES = ('raw_bars', 'macro_vintages', 'corporate_actions', 'fund_holdings', 'quarantine')

DDL = """
CREATE TABLE meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE blobs (
  sha256 TEXT PRIMARY KEY CHECK(length(sha256)=64),
  size_bytes INTEGER NOT NULL CHECK(size_bytes >= 0),
  media_type TEXT NOT NULL,
  role TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE sources (
  source_id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  operator TEXT,
  agency TEXT NOT NULL,
  access_mode TEXT NOT NULL,
  redistribution_allowed INTEGER NOT NULL CHECK(redistribution_allowed IN (0,1)),
  copyright_holder TEXT,
  terms_url TEXT,
  notes TEXT NOT NULL DEFAULT ''
);

CREATE TABLE instruments (
  ticker TEXT PRIMARY KEY,
  code TEXT NOT NULL,
  name TEXT NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN ('etf','index','stock')),
  exchange TEXT NOT NULL,
  currency TEXT NOT NULL DEFAULT 'CNY',
  listing_day TEXT,
  base_day TEXT,
  publish_day TEXT,
  classification_scheme TEXT,
  scheme_effective_day TEXT,
  price_source_id TEXT NOT NULL REFERENCES sources(source_id),
  agency TEXT NOT NULL,
  unit_scale_hint REAL NOT NULL DEFAULT 1.0 CHECK(unit_scale_hint > 0),
  CHECK(kind <> 'index' OR publish_day IS NOT NULL)
);
CREATE INDEX idx_instruments_code ON instruments(code);

CREATE TABLE calendar (
  market TEXT NOT NULL,
  day TEXT NOT NULL,
  is_open INTEGER NOT NULL CHECK(is_open IN (0,1)),
  note TEXT NOT NULL DEFAULT '',
  source_id TEXT NOT NULL REFERENCES sources(source_id),
  PRIMARY KEY(market, day)
);

-- 只存不复权原始价；volume 统一股/份，amount 统一元；允许停牌 volume=0/amount=0（trade_status='halt'）。
CREATE TABLE raw_bars (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ticker TEXT NOT NULL REFERENCES instruments(ticker),
  day TEXT NOT NULL,
  open REAL NOT NULL CHECK(open > 0),
  high REAL NOT NULL CHECK(high > 0),
  low REAL NOT NULL CHECK(low > 0),
  close REAL NOT NULL CHECK(close > 0),
  volume REAL NOT NULL CHECK(volume >= 0),
  amount REAL CHECK(amount IS NULL OR amount >= 0),
  trade_status TEXT NOT NULL CHECK(trade_status IN ('normal','halt','unknown')),
  adjustment TEXT NOT NULL DEFAULT 'raw' CHECK(adjustment = 'raw'),
  backfilled INTEGER NOT NULL DEFAULT 0 CHECK(backfilled IN (0,1)),
  quality_flag TEXT NOT NULL DEFAULT 'ok' CHECK(quality_flag IN ('ok','suspicious_flat_zero')),
  revision_seq INTEGER NOT NULL CHECK(revision_seq >= 1),
  announced_at TEXT NOT NULL,
  available_at TEXT NOT NULL,
  announced_ts INTEGER NOT NULL,
  available_ts INTEGER NOT NULL CHECK(available_ts >= announced_ts),
  utc_offset_minutes INTEGER NOT NULL DEFAULT 480,
  captured_at TEXT NOT NULL,
  availability_basis TEXT NOT NULL CHECK(availability_basis IN ('official_release','exchange_rule','conservative_rule','first_seen_only')),
  source_id TEXT NOT NULL REFERENCES sources(source_id),
  agency TEXT NOT NULL,
  blob_sha256 TEXT NOT NULL REFERENCES blobs(sha256),
  UNIQUE(ticker, day, available_ts, source_id, revision_seq),
  CHECK(high >= open AND high >= close AND low <= open AND low <= close),
  CHECK(trade_status <> 'normal' OR volume > 0),
  CHECK(trade_status <> 'halt' OR (volume = 0 AND COALESCE(amount, 0) = 0))
);
CREATE INDEX idx_raw_bars_ticker_day ON raw_bars(ticker, day);
CREATE INDEX idx_raw_bars_avail ON raw_bars(ticker, available_ts, day);

-- 研究内部可交易基础视图（审计与 query_as_of 的基础，单独查询它不具备 PIT 时点安全性）
CREATE VIEW tradable_bars AS
SELECT * FROM raw_bars
WHERE trade_status = 'normal' AND volume > 0 AND quality_flag = 'ok' AND backfilled = 0;

CREATE TABLE quarantine (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ticker TEXT,
  day TEXT,
  category TEXT NOT NULL CHECK(category IN (
    'non_trading_day', 'incomplete_ohlc', 'ohlc_bounds_violation',
    'negative_or_invalid_value', 'duplicate_conflict', 'pagination_shortfall',
    'param_format_trap', 'announcement_unmatched')),
  reason TEXT NOT NULL,
  row_sha256 TEXT NOT NULL CHECK(length(row_sha256)=64),
  raw_json TEXT NOT NULL,
  source_id TEXT NOT NULL REFERENCES sources(source_id),
  captured_at TEXT NOT NULL,
  blob_sha256 TEXT REFERENCES blobs(sha256),
  UNIQUE(ticker, day, category, source_id, row_sha256)
);
CREATE INDEX idx_quarantine_category ON quarantine(category);

CREATE TABLE corporate_actions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  action_group TEXT NOT NULL,
  ticker TEXT NOT NULL REFERENCES instruments(ticker),
  kind TEXT NOT NULL CHECK(kind IN ('cash_dividend','split')),
  revision_seq INTEGER NOT NULL CHECK(revision_seq >= 1),
  record_day TEXT,
  official_ex_day TEXT,
  ex_day TEXT NOT NULL,
  pay_day TEXT,
  cash_per_share REAL CHECK(cash_per_share IS NULL OR cash_per_share >= 0),
  ratio REAL CHECK(ratio IS NULL OR ratio > 0),
  terms_complete INTEGER NOT NULL CHECK(terms_complete IN (0,1)),
  announced_at TEXT NOT NULL,
  announced_ts INTEGER NOT NULL,
  available_at TEXT NOT NULL,
  available_ts INTEGER NOT NULL CHECK(available_ts >= announced_ts),
  announcement_time_precision TEXT NOT NULL DEFAULT 'date' CHECK(announcement_time_precision IN ('date','second','minute')),
  availability_basis TEXT NOT NULL CHECK(availability_basis IN ('official_release','exchange_rule','conservative_rule','first_seen_only')),
  announcement_url TEXT NOT NULL,
  announcement_sha256 TEXT NOT NULL REFERENCES blobs(sha256),
  text_sha256 TEXT NOT NULL REFERENCES blobs(sha256),
  text_extract_tool TEXT NOT NULL,
  verification_status TEXT NOT NULL CHECK(verification_status IN ('pdf_only','cross_checked','mismatch_quarantined')),
  include_in_pit_default INTEGER NOT NULL CHECK(include_in_pit_default IN (0,1)),
  captured_at TEXT NOT NULL,
  source_id TEXT NOT NULL REFERENCES sources(source_id),
  agency TEXT NOT NULL,
  UNIQUE(action_group, revision_seq),
  CHECK(terms_complete = 0 OR (cash_per_share IS NOT NULL AND ratio IS NOT NULL)),
  CHECK(include_in_pit_default = 0 OR (terms_complete = 1 AND verification_status IN ('pdf_only','cross_checked')))
);
CREATE INDEX idx_actions_ticker_avail ON corporate_actions(ticker, available_ts, ex_day);

CREATE TABLE series_meta (
  series_id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  source_id TEXT NOT NULL REFERENCES sources(source_id),
  agency TEXT NOT NULL,
  timezone TEXT NOT NULL,
  frequency TEXT NOT NULL,
  units TEXT NOT NULL,
  release_time_local TEXT,
  release_rule_note TEXT NOT NULL DEFAULT '',
  vintage_coverage_start TEXT,
  value_kind TEXT NOT NULL DEFAULT 'level',
  default_availability_basis TEXT NOT NULL DEFAULT 'conservative_rule' CHECK(default_availability_basis IN ('official_release','exchange_rule','conservative_rule','first_seen_only')),
  copyright_holder TEXT,
  redistribution_allowed INTEGER NOT NULL DEFAULT 0 CHECK(redistribution_allowed IN (0,1))
);

CREATE TABLE macro_vintages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  series_id TEXT NOT NULL REFERENCES series_meta(series_id),
  effective_day TEXT NOT NULL,
  value REAL,
  missing_raw TEXT,
  vintage_day TEXT NOT NULL,
  realtime_start TEXT,
  realtime_end TEXT,
  revision_seq INTEGER NOT NULL CHECK(revision_seq >= 1),
  announced_at TEXT NOT NULL,
  announced_ts INTEGER NOT NULL,
  available_at TEXT NOT NULL,
  available_ts INTEGER NOT NULL CHECK(available_ts >= announced_ts),
  utc_offset_minutes INTEGER NOT NULL,
  captured_at TEXT NOT NULL,
  availability_basis TEXT NOT NULL CHECK(availability_basis IN ('official_release','exchange_rule','conservative_rule','first_seen_only')),
  output_type TEXT NOT NULL,
  units TEXT NOT NULL DEFAULT 'lin',
  value_kind TEXT NOT NULL DEFAULT 'level',
  source_id TEXT NOT NULL REFERENCES sources(source_id),
  agency TEXT NOT NULL,
  blob_sha256 TEXT NOT NULL REFERENCES blobs(sha256),
  UNIQUE(series_id, effective_day, vintage_day),
  CHECK(value IS NOT NULL OR missing_raw IS NOT NULL)
);
CREATE INDEX idx_macro_series_avail ON macro_vintages(series_id, available_ts, effective_day);

CREATE TABLE fund_holdings (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  fund_code TEXT NOT NULL,
  period_end TEXT NOT NULL,
  effective_day TEXT NOT NULL,
  stock_code TEXT NOT NULL,
  weight_pct REAL,
  shares_wan REAL,
  market_value_wan REAL,
  revision_seq INTEGER NOT NULL CHECK(revision_seq >= 1),
  announced_at TEXT NOT NULL,
  announced_ts INTEGER NOT NULL,
  available_at TEXT NOT NULL,
  available_ts INTEGER NOT NULL CHECK(available_ts >= announced_ts),
  availability_basis TEXT NOT NULL CHECK(availability_basis IN ('official_release','exchange_rule','conservative_rule','first_seen_only')),
  captured_at TEXT NOT NULL,
  source_id TEXT NOT NULL REFERENCES sources(source_id),
  agency TEXT NOT NULL,
  blob_sha256 TEXT NOT NULL REFERENCES blobs(sha256),
  UNIQUE(fund_code, period_end, stock_code, revision_seq, available_ts)
);
CREATE INDEX idx_holdings_avail ON fund_holdings(fund_code, available_ts, period_end);
"""

# 数据四问第 4 问与 append-only 承诺的数据库级硬约束：任何人（包括误写的 SQL）都不能覆盖或删除历史版本
TRIGGERS = '\n'.join(
    f"""
CREATE TRIGGER {t}_no_update BEFORE UPDATE ON {t}
BEGIN SELECT RAISE(ABORT, 'append-only table {t}: UPDATE forbidden'); END;
CREATE TRIGGER {t}_no_delete BEFORE DELETE ON {t}
BEGIN SELECT RAISE(ABORT, 'append-only table {t}: DELETE forbidden'); END;
"""
    for t in APPEND_ONLY_TABLES
)

ALL_TABLES = ('meta', 'blobs', 'sources', 'instruments', 'calendar', 'raw_bars', 'quarantine',
              'corporate_actions', 'series_meta', 'macro_vintages', 'fund_holdings')
