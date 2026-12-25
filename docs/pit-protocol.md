# M2 PIT 本地数据库协议（schema v1）

> 上位依据：[charter.md](charter.md) 第一、二层架构、第七节"数据四问"与 M2 里程碑（本地数据库：完整性可检查、可追溯）；实施基线为 [m1-data-sources.md](m1-data-sources.md) 第 8 节十组验收清单与第 9 节候选池事前规则。进度映射见 [roadmap.md](roadmap.md)。

## 1. 定位、目录与硬边界

M2 在 `ms/pit/` 新建一套**完全独立的时点正确（Point-in-Time, PIT）本地研究数据库**，不修改 `ms/quotes/` 现有表结构、不写入 `data/quotes/`、不触碰锁定实验 VOL20-v1 的登记三文件与封存测试段。

- **数据库位置**：`data/pit/releases/<batch>/pit.sqlite`（`data/` 与 `*.sqlite` 均已被 `.gitignore` 排除），当前已发布指针为 `data/pit/current.json`。
- **原始与证据归档**：每个 release 目录自带 `manifest.json`（采集时间、脱敏 URL、SHA-256 规格、参考核对值）与 `blobs/<sha256>`（原始 JSON/HTML、官方 PDF 字节与提取文本 blob），因此**离线重建只需要单个 release 目录本身**，不依赖网络或外部数据库。
- **公开 GitHub 合规**：仓库 `SL-1225-TNW/MS` 为公开仓库。M2 原始行情、交易所 PDF、天天基金/中证/上交所响应以及带 Moody's 版权的 `BAA10Y` 序列**只保存在本机 `data/pit/`**，绝不提交 Git；Git 中只出现代码、文档、统计指标与哈希。
- **里程碑边界**：M2 只做数据底座、数据质量与 PIT 读取契约。不包含回测撮合引擎（M3）、交易账本、佣金/滑点/涨跌停成交模拟、组合优化或机器学习模型训练（M4–M6）。

## 2. 表结构、append-only 与数据四问

库共 11 张表、`tradable_bars` 视图和 10 个强制触发器（`PRAGMA user_version = 1`）：

| 表 | 作用与关键字段 | 回答的数据四问 |
|---|---|---|
| `meta` | `schema_version, batch, asof, built_at, git_commit` | 版本与批次来源 |
| `blobs` | `sha256 (PK), size_bytes, media_type, role, created_at` | Q1 原始文件哈希与字节数 |
| `sources` | `source_id, name, operator, agency, access_mode, redistribution_allowed, copyright_holder` | Q1 来源机构；跨源计票按 `agency` 去重 |
| `instruments` | `ticker, code, kind(etf/index/stock), exchange, listing_day, base_day, publish_day, classification_scheme, price_source_id, unit_scale_hint` | 标的元数据；指数 `publish_day` 强制非空（CHECK） |
| `calendar` | `(market, day) PK, is_open(0/1), source_id` | 交易日历（本批次从上交所 `000001` 官方 `dayk` 提取开市日） |
| `raw_bars` | `(ticker, day, source_id, ...)` 原始不复权 OHLC + `volume/amount` + `trade_status` + `backfilled` + `quality_flag` + 三时间 + `revision_seq` | Q1–Q4 全字段（见下） |
| `tradable_bars`（视图） | `raw_bars` 中 `trade_status='normal' AND volume>0 AND quality_flag='ok' AND backfilled=0` | 可交易基础子集（**不能脱离 `known_at` 单独当研究数据查**，见第 3 节） |
| `quarantine` | `category, reason, row_sha256, raw_json, blob_sha256` | 拦截隔离的可疑行（不删除、不进 `raw_bars`，透明可审计） |
| `corporate_actions` | `action_group, revision_seq, record_day, official_ex_day, ex_day, cash_per_share, ratio, terms_complete, announcement_url, announcement_sha256, text_sha256, verification_status, include_in_pit_default` | 分红/折算的一手公告 PDF 证据链与版本链 |
| `series_meta` | `series_id, timezone, frequency, units, release_time_local, default_availability_basis, vintage_coverage_start, copyright_holder` | 宏观序列发布规则、时区、ALFRED 版本覆盖起点 |
| `macro_vintages` | `(series_id, effective_day, vintage_day) UNIQUE, value, missing_raw, output_type, available_at, ...` | 宏观与信用利差行级 vintage |
| `fund_holdings` | `(fund_code, period_end, stock_code, revision_seq, available_ts, ...) UNIQUE` | 持仓报告期与披露/可用时间分离 |

**硬约束细节**：
- **append-only 触发器**：`raw_bars`、`macro_vintages`、`corporate_actions`、`fund_holdings`、`quarantine` 五张表各有 `BEFORE UPDATE` 与 `BEFORE DELETE` 触发器执行 `RAISE(ABORT, ...)`（Python `sqlite3` 抛 `IntegrityError`）。写入只用纯 `INSERT`（代码与测试禁止 `INSERT OR REPLACE` / `ON CONFLICT`），历史版本永不被覆盖或删除。`audit` 每次 `verify` 都在**临时副本**上真实执行 UPDATE/DELETE 验证拦截有效，并检查触发器是否被 DROP。
- **外键与 CHECK**：开启 `PRAGMA foreign_keys=ON`。`raw_bars` 强制 `open/high/low/close > 0`、`high >= max(open,close)`、`low <= min(open,close)`、`volume >= 0`、`adjustment='raw'`（**禁止静态前复权价入库**）；`trade_status='normal'` 必须 `volume>0`，`trade_status='halt'` 必须 `volume=0 AND amount=0`。`corporate_actions` 强制默认链行必须 `terms_complete=1` 且 PDF 哈希外键指向 `blobs` 表真实存在的行。
- **三时间分离 + 依据字段**：所有记录区分 `announced_at`（首次披露时间标签）、`available_at`（最早可用于决策时刻）、`captured_at`（本机实际采集时间），并另存 `availability_basis`（`official_release | exchange_rule | conservative_rule | first_seen_only`）。同时持久化整数 Unix 秒 `announced_ts` 与 `available_ts`，SQL 直接比较整数，**彻底避免 `'2026-12-24T16:03:00-06:00'` 与 `'2026-12-25T06:03:00+08:00'` 字符串字典序比较的陷阱**。所有 `available_at` 均带显式时区偏移，且强制 `available_ts >= announced_ts`。
- **`captured_at` 不冒充 `available_at`**：只有真实拿到历史披露规则或来源时间时才标 `exchange_rule` / `official_release`；只有日期级公告标签时显式标 `conservative_rule`；只有本机首次见到时间时只能标 `first_seen_only` 并用于前瞻归档。禁止拿"今天抓下来的时间"回填成历史披露时间。

## 3. 唯一研究读取契约：`PitStore.query_as_of`

研究代码读取数据的唯一入口是 `PitStore.query_as_of(dataset, *, known_at, ...)` 以及同样强制 `known_at` 的派生方法（`query_latest_macro`、`query_adjusted_bars`、`cross_market_snapshot`）：

1. **强制 `known_at`**：`known_at` 是 keyword-only 参数且**无默认值**——漏传直接抛 `TypeError`；无时区偏移的 naive 时间字符串（如 `'2026-12-25T18:00:00'`）或非法日期直接抛 `ValueError`（`timeutil.parse_instant` 检查 `tzinfo` 与 `utcoffset()` 非空）。没有"默认查最新"的后门。
2. **先定时点选版本，再做业务过滤**：对每个逻辑键（分区键见下表），只在 `available_ts <= known_ts` 的行里按 `ORDER BY available_ts DESC, revision_seq DESC, id DESC` 选出 `ROW_NUMBER() = 1` 的**当前可见版本**，然后才在结果上过滤 `backfilled` 或 `include_unverified` 条件。
   - 这一顺序很重要：例如某次折算在除权前只有"比例待公式计算"的计划版（`terms_complete=0`），结果版尚未公告时，默认查询返回 0 行（不可用），不会错误地回退去拿已被废止或尚未生效的旧条款，也不会提前偷看结果版的精确比例。
3. **各 dataset 分区键与过滤规则**：

| `dataset` | 版本分区键（每个逻辑键取一条最新可见版本） | 默认过滤与参数 |
|---|---|---|
| `bars` | `(ticker, day)` | 默认排除 `backfilled=1` 与 `day < publish_day`（`include_backfilled=True` 可显式查看回溯行，返回行带 `backfilled` 标记） |
| `tradable_bars` | `(ticker, day)` | 在 `tradable_bars` 视图之上加 `available_ts <= known_ts` 和 `publish_day` 过滤；**始终**要求 `trade_status='normal'`、`volume>0`、`backfilled=0`（停牌/零成交/回溯行永不进入） |
| `actions` | `(ticker, action_group)` | 默认只返回 `terms_complete=1 AND include_in_pit_default=1 AND verification_status IN ('pdf_only','cross_checked')`；`include_unverified=True` 可审计计划版/未核验版 |
| `macro` | `(series_id, effective_day)` | 按 `available_ts <= known_ts` 过滤；`missing_raw` 非空行保留但 `value=None`（永不把 `"."` 当 0）；附带 `vintage_unverified` 标记 |
| `holdings` | `(fund_code, period_end, stock_code)` | `tickers` 参数在此过滤 `fund_code`；`period_end` 与 `announced_at` 严格区分 |

4. **`tradable_bars` SQL 视图的使用边界**：SQLite 视图本身无法强制调用者传入 `known_at`，因此文档与 API 明确约定它是审计与 `query_as_of` 的内部基础视图，研究/回测代码**必须走 `PitStore.query_as_of`**。`PitStore(path, readonly=True)` 打开连接时设置 `PRAGMA query_only = ON`，任何直接写入 SQL 由 SQLite 抛 `OperationalError`。
5. **同日多来源优先级**：若同一 `(ticker, day)` 在 `available_ts` 相同的情况下存在多个来源或状态行（如 SSE 的 `unknown` 与 BaoStock 的 `halt`），`revision_seq` 按 `normal > halt > unknown` 赋序，确保正常 K 线优先、停牌事实优先于来源不明行。

## 4. 各类数据口径与 M1 实测陷阱的入库规则

### 4.1 A 股日线与单位标准化（P0）
- 主行情源：上交所官方 `yunhq dayk`（`select=date,open,high,low,close,volume,amount&begin=0&end=-1`，ETF 的 `volume` 单位为份/股、`amount` 单位为元）；指数量额补充源为中证 `index-perf`（沿用 `ms/quotes` 已验证换算：`tradingValue × 1e8` 亿元转元）。
- 行级可用时刻：`announced_at = day 15:00+08:00`（收盘时刻），`available_at = day 18:00+08:00`（A 股收盘后行情可用的保守上界，`availability_basis='exchange_rule'`），**与 `captured_at` 分开存储**——这正是对锁定实验"硬编码 18:00 但查询不读它"和行情中心"缺行级 `available_at`"两个缺口的根治。
- 全量防截断：SSE `dayk` 解析器强制核对 `begin == 0` 且 `len(kline) == total`，否则整步报错拒绝入库（不把单页样本当全量）。
- 单位自检：`audit` 对每个 ETF 检查近期日均 `amount/volume` 与 `close` 比值落在 `[0.2, 5.0]` 内（均额/均量应约等于成交均价量级），防止把"手"当"股"或把"万元/亿元"当"元"入库。注意指数点位不能用成交额/成交量直接除以指数点位校验（成分股均价 ≠ 指数点位），只对 `kind='etf'` 做该比值断言。

### 4.2 停牌 `volume=0` 分层（五类情况分开计数）
M2 把以下五种情况严格区分，互不混淆：
1. **非交易日（休市/周末/节假日）**：`calendar.is_open=0`；若上游硬塞了该日期的行（如中证 `2005-01-01`），隔离进 `quarantine`（`category='non_trading_day'`），**不进 `raw_bars`**。
2. **正常交易行**：`trade_status='normal' AND volume>0`（`quality_flag='ok'`）。
3. **停牌行（`volume=0, amount=0`）**：`trade_status='halt'`——允许进 `raw_bars` 原始层，但视图 `tradable_bars` 与 `query_as_of('tradable_bars')` 排除它，估值时可用上一已知收盘价但**禁止当日按停牌价成交**（成交限制由 M3 引擎执行）。
4. **来源不明零量行 / 指数平值回溯点**：`volume=0` 且非明确 `halt` 的行标 `trade_status='unknown'`；若四价全等且量为 0 再标 `quality_flag='suspicious_flat_zero'`（例如沪深300 在 2002–2004 年回溯段有 721 行这种纯收盘点位插值，四价全等、量额为 0）。这类行同样不进 `tradable_bars`。
5. **来源漏数（既无正常 bar 也无 halt 记录的开市日）**：`quality.json` 的 `per_instrument` 按 `floor_day = max(首个 bar 日, publish_day)` 到 `asof` 的交易日历开市日计算：
   `missing_source_days = 日历应有开市日 - 有 normal 或 halt 记录的不同日期数`，并给出 `missing_days_sample` 样本。日历应有开市日数、正常覆盖数、停牌日数、来源漏数、`backfilled` 行数和隔离行数同时报告。

### 4.3 指数基日/发布日与回溯数据（PIT 关键）
- `instruments.base_day` 与 `instruments.publish_day` 在每次构建/rebuild 时**直接从 `csi_info_blobs` 里的中证官方 `index-basic-info` 原始 JSON 重新解析**（`basicDate` / `publishDate`），不信任手填或硬编码文本。
- `day < publish_day` 的行一律 `backfilled=1`。默认 `query_as_of('bars')` 和 `query_as_of('tradable_bars')` 都拒绝返回这些回溯点位（例如科创50 `publish_day=2020-07-23`，在 `2020-01-15` 查默认接口返回 **0 行**；显式传 `include_backfilled=True` 到 `bars` 可查到但全部带 `backfilled=1`）。
- 中证 `index-perf` 两类静默脏数据的处理（已在 M1 实测确认）：
  - 非交易日起始日（如 `startDate=20050101` 元旦）返回的 `tradeDate=20050101` 复制次交易日 OHLC 伪首行 → 日历非开市检查拦截进 `quarantine`（`non_trading_day`）。
  - 基日行只有收盘基点而 `open/high/low` 为 `null`（如科创50 `20191231` 基日 `close=1000.0`）→ **绝不拿 `close` 去填 `open/high/low`**，隔离进 `quarantine`（`incomplete_ohlc`）。

### 4.4 公司行动公告 PDF 证据链、版本与动态复权
- **主源**：上交所官方基金公告查询 `commonQuery.do`（`sqlId=COMMON_PL_JJXX_JJGG_NEW_L`，`type=inParams`），按 `SECURITY_CODE` + 逐年窗口拉取**全部标题**（不靠"收益分配"一个词猜，因为 2016、2025 年标题叫"利润分配公告"而 2006、2026 年叫"收益分配公告"——关键词枚举漏词是已实测陷阱）。每个窗口翻页拉齐后用 `collect_announcement_pages` 核对 `sum(页行数) == pageHelp.total` 且每一行 `SECURITY_CODE` 必须严格等于请求基金代码（若上游代码参数失效返回别的基金会直接报错拒绝发布，杜绝混入）。
- **PDF 正文提取字段**：下载官方 `URL`（原样使用，不手改 `/new/` 路径），验证 `%PDF-` 头，存 PDF 原始字节 blob（`announcement_sha256`）；用 `pypdf` 提取文本并保存**文本 blob**（`text_sha256`）与提取工具版本（`text_extract_tool`）。
  - 离线 `rebuild` 直接从文本 blob 重新做 `compact_pdf_text`（去除所有空白字符）与正则提取，因此**重建结果不依赖运行机器是否安装 pypdf**，且 PDF 原始字节哈希仍被完整校验。
  - 提取正则防章节标题干扰：若标签与日期之间剥去括号注释后夹了别的字段标签（如"份额折算日（除权日）"后紧跟"权益登记日：..."），视为标题并跳过。支持中文日期与 `YYYY-MM-DD`。
  - 现金按 PDF 的"元/10份基金份额"除以 10 转为 `cash_per_share`（每股/份），保留精确小数（如 `0.520 → 0.052`）；折算/拆分 `ratio` 定义为**新份额/旧份额**（如 `0.28032483` 为份额合并缩减，`1.14539` 为份额拆分增加），优先用 PDF 的精确 5–8 位小数比例，绝不采用天天基金页四舍五入后的 `0.2803` 当精确值。
- **计划版 vs 结果版的 vintage（真实案例实证）**：以 510500 的 2015 年折算为例——
  - `2015-04-03` 实施公告只公布**权益登记日 `2015-04-13`**、**份额折算日/除权日 `2015-04-14`** 和比例公式 `(X/Y)÷(I/1000)`（比例依赖 4-13 收盘后净值与指数点位，公告当天**还不知道精确比例**）→ 入库为 `revision_seq=1, ratio=NULL, terms_complete=0`。
  - 结果公告（`SSEDATE=2015-04-15`）才首次给出精确比例 `0.28032483` → 入库为 `revision_seq=2, ratio=0.28032483, terms_complete=1`。
  - 因此 `known_at` 在 `2015-04-04` 查默认复权链**不会**使用这笔比例未知的折算；只有 `known_at` 到达结果版 `available_at` 之后才会按精确比例调整。
- **日期口径区分（纠正聚合平台与旧表混用）**：
  - `record_day`：官方 PDF 权益登记日；`official_ex_day`：PDF 原文的除息日/份额折算日/拆分日字段。
  - `ex_day`：用于价格链复权的**价格生效交易日**——取该标的 `raw_bars` 中严格大于 `record_day` 的首个 `trade_status='normal'` 交易日（若 `record_day` 缺失再按 `official_ex_day` 回退）。这正确处理了 2015 年 510500 在 `04-13`、`04-14` 连续停牌、`04-15` 复牌的情况：`ex_day` 为 `2015-04-15`（与 `ms/quotes` `actions.effective` 对齐），而 `official_ex_day` 保留 PDF 写的 `2015-04-14` 供审计对照。天天基金 `fhsp` 把该笔登记日写成 `2015-04-14` 的聚合偏差已被官方 PDF 纠正。
- **`announced_at` 与 `available_at` 保守规则**：上交所 `SSEDATE` 是日期级公告日期（API URL 文件夹日期常比 `SSEDATE` 早一天，PDF 编号时间戳也佐证前一晚挂网）。M2 记录 `announced_at = SSEDATE T00:00:00+08:00`（`announcement_time_precision='date'`），`available_at = SSEDATE T09:30:00+08:00`（`availability_basis='conservative_rule'`）。这样既不把当日午夜标签误当精确秒级挂网时刻，又保证当日收盘决策可用、不早于前夜实际上传。
- **交叉核对与默认链准入（防误解析污染）**：
  - 同一公司行动的"计划/实施/结果"多份 PDF 通过共享非空日期（并查集）聚合成同一个 `action_group` 的多个 `revision_seq`（字段未在新 PDF 重述时继承此前已知的非空值）。
  - 对已有 `ms/quotes` 多源核验 `actions` 基准的标的（`sh510050`、`sh510500`，参考值及 `ms/quotes` 批次号记录在 manifest 中），只有与参考 `(effective, cash, ratio)` 匹配成功的簇标 `cross_checked` 并允许 `include_in_pit_default=1`；数值不符标 `mismatch_quarantined` 且强制 `include_in_pit_default=0`；未匹配到任何参考的簇在这些标的上一律 `include_in_pit_default=0`（保留审计痕迹但不污染 PIT 收益链）。
  - 任何参考记录若在 `corporate_actions` 默认链里找不到对应行，`audit` 判定 `unmatched_reference_actions` 非空并**阻断发布**（宁可不发布也不悄悄漏分红）。
  - 无 `ms/quotes` 参考的新标的（如黄金 ETF `518880`）按 `pdf_only` 准入（前提是 PDF 条款完整、PDF 哈希与文本哈希齐全、`announced_at` 不晚于 `ex_day` 开盘窗口）。
- **动态复权与总回报（`query_adjusted_bars`，不落静态复权表）**：
  - 每次查询都用 `known_at` 重新取 `tradable_bars` 与默认 `actions`，在内存中逐交易日计算，**从不修改 `raw_bars`**。
  - `ratio` 为新份额/旧份额、`cash` 为每份税前现金时，除权日 `d` 的后复权因子步长 `k(d) = prev_close × ratio / (prev_close − cash)`（保证不复权价乘因子后跨除权连续），日总回报倍数严格按 **`tr_gross = (close × ratio + cash) / prev_close`** 计算并给出累计 `tr_index`。
  - 只有 `available_ts <= known_at` 且 `terms_complete=1` 的默认公司行动参与计算：新增一笔晚公告的未来分红后，用旧的 `known_at` 查询得到的历史复权因子与总回报**逐行完全不变**（已有专门验收断言）。

### 4.5 FRED / ALFRED 版本数据与跨市场时区（P1 信用利差/海外宏观支线）
- **密钥安全**：FRED v1 接口只认 URL 查询参数 `api_key`（实测 `Authorization: Bearer` 在 v1 返回 400）。`online.py` 从本地 gitignored `.env` 读入内存 `params` 发起请求；写入 manifest 的 URL 全部经 `redact_url` 变为 `api_key=REDACTED`，原始字节落盘前经 `scrub_bytes` 清洗；`audit` 在发布前和每次 `verify` 时用本机 `.env` 与环境中全部 `*_API_KEY`/`*_TOKEN` 值对 `manifest.json`、`quality.json`、`pit.sqlite` 和全部 blob 做**字节级泄漏扫描**，发现明文立即中止发布。单元测试清空 `os.environ` 并隔离 `dotenv_path`，绝不读取真实 `.env`。
- **为什么只入库 `output_type=3`**：
  - `output_type=1`（默认）把每个观测日压缩成一个值，且返回行里的 `realtime_start` 回显的是**查询窗口起点**（如查询当天 `2026-12-24` 则所有行都标 `2026-12-24`，连 1986 年的行也不例外）——不能拿它当版本日。builder 代码层面直接拒绝非 `output_type='3'` 的 `macro_steps`。
  - `output_type=3`（仅新增与修订）的 JSON 是**稀疏宽表**：每行有 `date`（观测日 `effective_day`），以及若干 `<SERIES_ID>_<yyyymmdd>` 列（注意**列名后缀是 `yyyymmdd` 无连字符**，如 `INDPRO_20250318`）。该列在该行出现即代表"在这个版本日 `vintage_day` 该观测值被新发布或修订成这个值"；该 vintage 列缺失代表未修订（沿用上一版本值，我们已用 `vintage_dates` 单点查询验证了这一语义与 `realtime_start/realtime_end` 生效区间完全吻合）。
  - 因此 `macro_vintages` 只持久化这些**变更点**，查询时按 `effective_day` 选 `available_ts <= known_at` 的最后一条版本即无损还原当时全量状态。`value='.'` 存为 `value=NULL, missing_raw='.'`（绝不转 0）。
- **`vintage_coverage_start` 版本盲区**：每个序列若有 `vintagedates` blob，则从原始 JSON 计算 `min(vintage_dates)` 写入 `series_meta.vintage_coverage_start`（`BAA10Y` 实测为 `2014-01-27`）。当 `known_at` 换算到序列当地日期早于该起点时，`query_as_of('macro')` 返回的 `vintage_unverified` 标记为 `1`——提醒研究者 1986–2014 的观测值虽然能拿到今天的数值，但 ALFRED 无法证明当时的版本。
- **宏观 `available_at` 规则**：
  - `BAA10Y`：官方注记更新时刻约 `16:03 America/Chicago`，`available_at = local_wall_time(vintage_day, '16:03', 'America/Chicago')`（`availability_basis='official_release'`）。用 `zoneinfo`（带美国法定 DST 纯标准库兜底）自动处理冬令时 UTC−6（对应北京时间 `vintage_day+1 06:03`）与夏令时 UTC−5（对应北京时间 `vintage_day+1 05:03`），不用拍脑袋固定加 14 小时。实证：在北京时间 `2026-12-25 05:00` 查询只能看到美国 `12-22` 的观测，到 `07:00`（跨过 `06:03` 可用时刻）才能看到 `12-23` 的观测。
  - `DGS10`、`INDPRO` 等其他序列：统一采用保守规则 `vintage_day 23:59 America/Chicago`（`conservative_rule`，对应北京时间次日 `12:59` 或 `13:59`），确保不提前使用当天尚未发布的版本。`units` 固定存 FRED 原始水平变换代码 `'lin'`（不存 `pch`/`pc1` 变换值冒充原值）。
- **跨市场节假日与滞后**：美股休市而 A 股开市（如 `2026-12-25` 圣诞节）时，按 `available_ts <= known_ts` 过滤自然只会拿到最后已知观测（例如 `12-23` 或 `12-24`），绝不插值补齐；`query_latest_macro` 返回 `lag_days_vs_known_bj_date` 供上层显式记录滞后天数。国债收益率 `DGS10` 是利率不是信用利差，报告中不与信用利差混称。Moody's `BAA10Y` 带版权且属投资级利差，与旧项目 ICE 高收益 OAS 口径不同、参数不可直接照搬，原始序列严禁入 Git。

## 5. 可追溯、不可变发布与离线重建

1. **写入锁**：联网或发布流程在 `data/pit/writer.lock` 以 `O_CREAT|O_EXCL` 原子加锁，结束时释放，防止两个采集进程同时写库。
2. **staging 隔离构建**：下载的原始字节全部写入 `data/pit/_staging/<batch>/blobs/<sha256>`（内容寻址、写前密钥字节清洗），然后写入 `manifest.json`（含 `finished_at` 作为唯一构建时间来源，**不在建库时读取系统当前时钟**，保证离线重建字节级行内容一致）。`build_from_manifest` 从 manifest 与 blob 文件构建 `pit.sqlite` 并计算 `quality.json`。
3. **发布前独立验收**：`publish_staging` 调用 `verify_release(rebuild=True)` 执行：
   - `PRAGMA integrity_check`、`foreign_key_check`、`user_version`；
   - 全部 append-only 触发器存在性检查 + 在临时副本上真实触发 UPDATE/DELETE 验证抛 `IntegrityError` + 只读连接写入拒绝验证；
   - `verify_db_invariants`（非开市日零入 `raw_bars`、停牌零量约束、`backfilled` 与 `publish_day` 一致、默认公司行动 PDF 文件存在且 `%PDF-` 头与 `available_at >= announced_at` 和公告开盘窗口合规等）；
   - 密钥与未脱敏 `api_key=` 字节扫描；
   - `quality.json` 的 `db_quality` 与 SQL 实时重算逐字节一致；`max_missing_source_days` 门槛检查；
   - **十组 M1 验收套件**（真实库断言 + 临时副本注入标准向量）；
   - **离线临时目录 `rebuild`**：在系统临时目录只凭 `manifest.json` 与 `blobs/` 重建一个全新 SQLite，要求其**全部 11 张表按主键排序后的逐行规范化 JSON 哈希与发布库 100% 一致**、自身也跑通 `verify_db_invariants` 与十组验收套件、重算出的完整 `quality.json` 也逐字节一致。
4. **原子发布**：全部通过后，staging 目录用 `os.rename` 整体移入 `data/pit/releases/<batch>/`，再用临时文件 + `os.replace` 原子替换 `data/pit/current.json`。**已发布的 release 目录永不覆盖**（`publish_staging` 遇到目标目录已存在直接报错），中途任何失败都保留原 `current.json` 指向上一可用版本。
5. **两类离线重建的区分**：
   - `rebuild`（或 `verify` 内建临时目录重建）：重建到指定的新路径，不碰 `releases/` 正式库；CLI 明确拒绝把 `--out` 写进 `releases/`。
   - `publish-staging --dir data/pit/_staging/<batch>`：若联网下载已全部完成但解析规则或文档微调需要重算，可完全离线地复用已下载 blob 重跑构建、验证与原子发布，无需重复请求上游网站。

## 6. 命令手册（Windows）

在线构建需要 Python 3.14（含 `requests` 与 `pypdf`）：

```powershell
# 联网采集 + 离线构建 + 全套独立验证与离线 rebuild 比对 + 原子发布
py -3.14 -X utf8 -m ms.pit fetch --max-http 350

# 离线对 staging 目录重算并发布（不联网；解析规则微调后使用）
py -3.14 -X utf8 -m ms.pit publish-staging --dir data/pit/_staging/<批次号>

# 离线完整验证（含临时目录 rebuild 逐行比对；--no-rebuild 可只做快速结构校验）
py -3.14 -X utf8 -m ms.pit verify
py -3.14 -X utf8 -m ms.pit verify --batch <批次号> --no-rebuild

# 离线导出重建库到任意非正式库路径
py -3.14 -X utf8 -m ms.pit rebuild --batch <批次号> --out C:/temp/ms-pit-rebuilt.sqlite

# 单独运行十组验收套件（只读正式库，注入测试在临时副本上进行）
py -3.14 -X utf8 -m ms.pit acceptance
```

研究查询（`verify / rebuild / acceptance / query / adjusted` 均只读正式库，且离线命令可运行在只有标准库的 Python 3.13 上——注意用对应解释器执行时不要触发联网子命令）：

```powershell
py -3.14 -X utf8 -m ms.pit query --dataset bars --tickers sh510050 --start-day 2026-12-20 --end-day 2026-12-25 --known-at 2026-12-25T18:00:00+08:00
py -3.14 -X utf8 -m ms.pit query --dataset macro --series-ids BAA10Y --known-at 2026-12-25T05:00:00+08:00
py -3.14 -X utf8 -m ms.pit query --dataset macro --series-ids BAA10Y --known-at 2026-12-25T07:00:00+08:00
# 公司行动在 available_at（SSEDATE 09:30）前后可见数量从 18 变为 19
py -3.14 -X utf8 -m ms.pit query --dataset actions --tickers sh510050 --known-at 2026-11-25T09:00:00+08:00
py -3.14 -X utf8 -m ms.pit query --dataset actions --tickers sh510050 --known-at 2026-11-25T10:00:00+08:00
# 动态复权：2026-12-02 除息日前后（注意查询区间必须 <= known_at 日期，否则 PIT 过滤会正确地返回 0 行或未来未发生部分为空）
py -3.14 -X utf8 -m ms.pit adjusted --ticker sh510050 --start-day 2026-11-30 --end-day 2026-12-03 --known-at 2026-12-05T18:00:00+08:00
# 反例演示（防未来函数生效）：站在 2026-11-20 请求 12-01..12-03 的未来价格，返回 count = 0
py -3.14 -X utf8 -m ms.pit query --dataset bars --tickers sh510050 --start-day 2026-12-01 --end-day 2026-12-03 --known-at 2026-11-20T18:00:00+08:00
```

> **`known_at` 的时间观提醒**：`query_as_of` 过滤的是 `available_ts <= known_at`，因此查询区间如果晚于 `known_at` 对应的日期，返回 0 行或少于区间的行是**预期的防未来函数行为**，不是数据缺失。要验证"新增分红不改变旧 `known_at` 的复权因子"请用本库自动验收（`injected_vectors_items_1_3_4_5_7_and_triggers`：两条已知历史 bar 在旧 `known_at` 查询结果在插入晚公告分红前后逐字段完全一致）。

### 断点续传（journal 机制）

`fetch` 在 staging 目录维护 `journal.jsonl`：每完成一个下载单元（日历、单标的日线、单个年度公告全分页窗口、单份 PDF+文本、单个 FRED 版本切片）立即追加记录并 `fsync`，且单元内先做分页/信封核对才写入日志。若联网阶段中途超时失败，可运行：

```powershell
py -3.14 -X utf8 -m ms.pit fetch --resume-dir data/pit/_staging/<批次号> --max-http 400
```

恢复时会对 journal 声明的每一个 blob 文件重新计算 SHA-256 确认未损坏后才复用（保留原 `captured_at`），只请求尚未完成或规则变更后新增的单元；已成功发布的批次目录永不复用或覆盖。journal 也纳入 `verify` 的密钥泄漏扫描范围。

## 7. M1 第 8 节十组验收清单对照表

| M1 验收项 | 代码落点（表 / 方法 / 规则） | 验证与测试（`tests/test_pit.py` + `ms.pit` 验收套件） |
|---|---|---|
| 1. 三时间 + `availability_basis` | 全部事实表含 `announced_at/ts`、`available_at/ts`、`captured_at`、`availability_basis`；`timeutil.explicit_times` 强制因果序 | `item1_3_query_contract_enforced`、`injected_vectors`（持仓 `2025-09-30`/`2025-10-25 10:00` 在 `10-01` 返回 0 行、`10-25 10:01` 返回且带 `available_at`） |
| 2. 公司行动公告 PDF 证据链 | `corporate_actions`（PDF 字节哈希 + 文本哈希 + URL + `terms_complete` + `verification_status`）；SSE 逐年全公告 + PDF 正文提取 | `item2_corporate_action_pdf_chain_and_vintage`（510050/510500 参考全覆盖、默认行 PDF 与窗口断言、2015 计划/结果 vintage 切换、518880 比例 `0.37761358`） |
| 3. append-only vintage 与唯一入口 | 5 张表 10 个 `RAISE(ABORT)` 触发器；纯 `INSERT`；`query_as_of` 强制 `known_at` 先选版本后过滤 | `item1_3_query_contract_enforced`、`injected_vectors`（10.0→10.5 两版都保留，`known_at` 间切换正确；触发器实测拦截） |
| 4. 跨市场时区与节假日对齐 | `timeutil.local_wall_time`（`zoneinfo` + DST 兜底）、`series_meta.timezone/release_time_local`、整数 `available_ts` 比较 | `item4_10_alfred_vintages_timezone_holiday`、`injected_vectors`（`BAA10Y` 北京 `05:00` vs `07:00` 边界、2026-12-25 圣诞休市不引用 12-26 才发布的数据） |
| 5. 停牌 `volume=0` 分层 | `raw_bars` CHECK `volume>=0` 与 `trade_status`；`tradable_bars` 视图；`quarantine`；`quality.db_quality.per_instrument` 五类计数 | `item5_halt_volume0_layering`（真实 510500 `2015-04-13/14` BaoStock 停牌行进 `raw_bars` 且不进 `tradable_bars`）、单测与 mini 构建测试 |
| 6. 指数基日/发布日与分类版本 | `instruments.base_day/publish_day` 来自 CSI 原始 blob、`backfilled` 标志、`classification_scheme`；默认查询屏蔽回溯段 | `item6_index_publish_day_vs_backfill`（科创50 `2020-01-15` 默认 0 行、显式 `include_backfilled` 有标记、`2020-07-23` 正常返回） |
| 7. 原始价 + 事件驱动动态复权、单位标准化 | `raw_bars.adjustment CHECK='raw'`；`PitStore.query_adjusted_bars`（`adj_factor` 与 `tr_gross` 双口径）；ETF 额/量/价单位自检 | `injected_vectors`（未来分红不改旧 `known_at` 结果、新 `known_at` 按 `(close*ratio+cash)/prev_close` 更新而原价不变）、真实 510050 分红前后对照单测、`item7_8` 单位自检 |
| 8. 静默失败防御 | 业务信封与 `total` 分页核对（SSE `dayk`、SSE 公告、CSI）、代码参数一致性核对、反爬页拦截、中证伪首行/基日缺 OHLC 隔离进 `quarantine` | `item7_8_units_and_quarantine_silent_failures`（真实 `sh000990` `2005-01-01` 与 `sh000688` `2019-12-31` 隔离断言）、`test_sse_dayk_parser_and_truncation_guard`、`test_announcement_pagination_and_code_mismatch` |
| 9. 可追溯与离线重建 | SHA-256 内容寻址 `blobs/`、manifest 记 commit/脱敏 URL/`captured_at`、机构 `agency` 字段、不可覆盖 release、原子 `current.json` | `verify_release(rebuild=True)` 每次发布与手动 `verify` 均在临时目录全量重建并比对全部 11 表行哈希；篡改 blob/DB/`quality.json` 单测全部拦截 |
| 10. ALFRED 专用规范 | v1 `api_key` 内存注入 + 落盘 `REDACTED` 与字节清洗；`vintagedates`（无下划线）定 `vintage_coverage_start`；仅 `output_type=3` 稀疏宽表（列后缀 `yyyymmdd`）入版本行；`units='lin'`、`"."` 存 NULL、`vintage_unverified` | `item4_10_alfred_vintages_timezone_holiday`（真实 `BAA10Y` 版本起点 `2014-01-27`、`INDPRO` `103.435→100.0647` 多版本保留）、`test_fred_wide_changes_sparse_delta_and_missing`、密钥泄漏扫描单测 |

## 8. 当前已发布 M2 批次实测摘要

当前 `data/pit/current.json` 指向批次 **`20261225-230802-87eab314`**（`asof = 2026-12-25`），在 `py -3.14`（3.14.6）与内置 `python`（3.13.14）下均通过 `python -m ms.pit verify`（含临时目录离线 rebuild 全部 11 表行哈希比对，**两解释器哈希完全一致**）与十组验收（`acceptance_checks_passed = 7` 个分组检查项全部 `ok`）。`fund_holdings` 表在本批次保持 0 行：持仓穿透属于 P2 且天天基金持仓页无公告披露日期（M1 已证实），在其公告 PDF 证据链接入前不硬塞无 `announced_at` 的持仓数据进默认库；持仓的 PIT 行为已由 schema 和注入标准向量充分验证。

### 8.1 各表行数与文件体积

| 表 / 指标 | 实测值 |
|---|---:|
| `blobs`（内容寻址原始与证据文件） | 147 个（10.11 MB；PDF 字节与提取文本分别成 blob） |
| `sources` / `instruments` / `series_meta` | 4 / 7 / 3 |
| `calendar`（`1990-12-19` ~ `2026-12-25` 逐日，含 `is_open` 0/1） | 13,156 行 |
| `raw_bars`（全部原始不复权行，含打标回溯行与 2 行 BaoStock 停牌行） | 28,550 行（`pit.sqlite` 共 13.81 MB） |
| `quarantine`（拦截未入 `raw_bars`） | **16 行**：`incomplete_ohlc` 15（基日/缺 OHL 等）、`non_trading_day` 1（全指消费 `2005-01-01` 元旦伪首行） |
| `corporate_actions`（版本行） | **34 行**；按 `action_group` 去重后默认 PIT 链含 **26 个事件** |
| `macro_vintages`（ALFRED `output_type=3` 版本变更点） | **3,454 行**（其中 `BAA10Y` 3,382 行、`DGS10` 37 行、`INDPRO` 35 行；含 147 个显式 `"."` 缺失版本行） |
| `fund_holdings` | 0 行（P2 公告披露日证据链未接前不强行填充，schema 与验收已验证） |

### 8.2 行情覆盖、隔离与指数发布日过滤实测

| 标的 | `publish_day`（CSI 原始 blob） | 日历应有开市日（`floor_day` 起） | 正常 K 线日 | 停牌日（`halt`） | `missing_source_days` | 打标回溯行 `backfilled` | 隔离行数 |
|---|---|---:|---:|---:|---:|---:|---:|
| `sh510050` 上证50ETF华夏 | —（ETF 无指数发布日概念） | 5,310 | 5,310 | 0 | **0** | 0 | 0 |
| `sh510300` 沪深300ETF华泰柏瑞 | — | 3,545 | 3,545 | 0 | **0** | 0 | 0 |
| `sh510500` 中证500ETF南方 | — | 3,350 | 3,348 | **2（2015-04-13/14）** | **0** | 0 | 0 |
| `sh518880` 黄金ETF华安（M2 新增黄金标的） | — | 3,262 | 3,262 | 0 | **0** | 0 | 0 |
| `sh000300` 沪深300（SSE dayk） | `2005-04-08` | 5,278 | 5,278 | 0 | **0** | **782**（全部默认屏蔽） | 0 |
| `sh000688` 科创50（CSI `index-perf`） | **`2020-07-23`**（基日 `2019-12-31`） | 1,560 | 1,560 | 0 | **0** | **121**（默认屏蔽） | 14（`incomplete_ohlc` 等） |
| `sh000990` 全指消费（CSI `index-perf`） | **`2011-08-02`** | 3,741 | 3,741 | 0 | **0** | **1,598**（2005–2011 回溯段全部默认屏蔽） | 2（含 `2005-01-01` 非交易日伪行） |

关键事实：
- 全指消费 `000990` 官方 `publishDate` 为 **`2011-08-02`**，2005–2011 年有 **1,598** 个完整 OHLC 的回溯交易日行——如果不加 `publish_day` 过滤，拿这些点位回测消费指数等于在指数发布前 6 年就交易一个尚不存在的指数。M2 默认查询已全部屏蔽。
- `510500` 在 `2015-04-13`、`2015-04-14` 两天：SSE 日线无正常 K 线，BaoStock 小窗口给出 `volume=0/amount=0/tradestatus=0` 的停牌行，入库为 `trade_status='halt'`；`query_as_of('bars')` 可见、`query_as_of('tradable_bars')` 返回 0 行，质量报告把"2 个停牌日"与"0 个来源漏数日"分开列出。

### 8.3 公司行动公告 PDF 证据与 vintage 实测

- **默认 PIT 链 26 个事件全部通过条款完整与 PDF 证据检查**：`sh510050` 19 笔现金分红（19/19 `cross_checked`）、`sh510500` 4 笔现金分红（4/4 `cross_checked`）与 2 次份额折算（2/2 `cross_checked`，精确比例 `0.28032483` 与 `1.14539` 来自官方 PDF），外加 `sh518880` 1 次份额折算（比例精确到 8 位小数 **`0.37761358`**，`pdf_only`——修正了天天基金页四舍五入后的 `0.3776`）。`ms/quotes` 已核验参考 25 条（19+4+2）**100% 匹配，0 漏配、0 数值不符**。
- 真实 `available_at` 边界：510050 最新分红（`ex_day=2026-12-02`，公告日期 `SSEDATE=2026-11-25`，`available_at=09:30+08:00`）在 `known_at=2026-11-25T09:00` 查询时可见分红为 **18 笔**（最新除息日 `2025-12-17`），到 `10:00` 变为 **19 笔**。
- 真实计划/结果版本链：`sh510500` 2015 年折算簇包含 **6 条早期 `terms_complete=0` 版本行**（`2015-04-03` 实施公告及后续 5 次提示性公告，均只给公式与日期、精确比例尚未产生，`ratio=NULL`）与后续精确比例版本行。在 `known_at=2015-04-04T18:00` 用 `include_unverified=True` 查到 `ratio=NULL` 的计划版，默认链（`include_unverified=False`）在该时点**不返回**这笔比例未定的折算；到 `2015-04-16` 默认链返回 `ratio=0.28032483`。
- 真实动态复权计算（`sh510050` `2026-11-30..2026-12-03`，`known_at='2026-12-05T18:00+08:00'`）：
  - `2026-12-01`（除息前一日）：`close_raw=2.965`，`adj_factor=1.0`；
  - `2026-12-02`（除息日，`cash=0.052`）：`close_raw=2.909`（原价不变），`adj_factor = 2.965/(2.965−0.052) = 1.01785101`，`tr_gross = (2.909+0.052)/2.965 = 0.99865093`；
  - `2026-12-03`：`close_raw=2.895`，`adj_factor=1.01785101`。
  - 若用 `known_at='2026-11-20T18:00+08:00'` 查询 `2026-12-01..12-03` 价格，返回 `0` 行（站在 11 月 20 日看不到 12 月未来价格）；注入式未来分红测试另行验证了在两条 bar 都已知后、插入晚公告分红时旧 `known_at` 查询输出逐字段不变。

### 8.4 ALFRED 版本库实测

| 序列 | 行数 | `effective_day` 范围 | 显式 `"."` 缺失版本行 | 可用时刻规则 |
|---|---:|---|---:|---|
| `BAA10Y` | 3,382 | `2014-01-27` ~ `2026-12-23` | 145 | `vintage_day` `16:03 America/Chicago`（`official_release`），`vintage_coverage_start='2014-01-27'` |
| `DGS10` | 37 | `2026-11-02` ~ `2026-12-22` | 2 | 保守 `vintage_day` `23:59 America/Chicago`（`conservative_rule`） |
| `INDPRO` | 35 | `2025-01-01` ~ `2025-06-01` | 0 | 保守 `vintage_day` `23:59 America/Chicago`（`conservative_rule`） |

- 时点查询实证（`BAA10Y`）：`known_at='2026-12-25T05:00:00+08:00'` 最新可见 `effective_day='2026-12-22'`、`value=1.58`（其 `vintage_day='2026-12-23'`，`available_at='2026-12-23T16:03:00-06:00'` 即北京 `12-24 06:03`）；`known_at='2026-12-25T07:00:00+08:00'` 最新可见变为 `effective_day='2026-12-23'`、`value=1.58`（`vintage_day='2026-12-24'`，北京 `12-25 06:03` 发布）。
- 跨市场圣诞休市实证（`DGS10`）：在北京时间 `2026-12-25T18:00+08:00`（圣诞美股休市、A 股开市）调用 `cross_market_snapshot('DGS10')`，最新可见 `effective_day='2026-12-22'`（`lag_days_vs_known_bj_date=3`），未引用任何在 `known_at` 之后才可见的版本。
- 真实修订保留实证（`INDPRO`）：同一观测月 `2025-01-01` 在 `known_at='2025-03-21T18:00:00+08:00'` 可见版本值为 **`103.435`**，在 `2025-12-01T23:59:00+08:00` 可见修订后版本值为 **`100.0647`**，数据库共保留该观测月 **≥5 个**历史版本行，全部 append-only 可查。

### 8.5 本阶段 M2 已覆盖与尚未覆盖（诚实边界）

- **已完成并验收**：M1 §8 十组 PIT/质量/vintage/离线重建要求在新 schema v1 库上全部落地并实测通过；覆盖 4 只 ETF（含新增黄金 `518880`）、3 只指数（沪深300、科创50、全指消费——后者含消费行业指数视角）、全历史分红/折算官方 PDF 证据链、3 个 FRED/ALFRED 宏观/利差序列的真实版本链。
- **尚未在本批次填充/尚未验收为全市场库**：
  - 行业 ETF 本身的场内价格池（消费/医药/科技 ETF 标的）尚未成批纳入 M2 正式库——目前纳入了全指消费指数 `sh000990` 和黄金 ETF `sh518880`，行业 ETF 正式标的池仍需按 `m1-data-sources.md` 第 9 节在截面 T 用规模/流动性/上市年限/指数发布日事前规则筛选后再扩容。
  - `fund_holdings`（基金季报穿透）与 P1 资金项（ETF 份额、两融日序列）虽然 schema/时间字段已就位，但本批次未拉取落库（持仓缺披露日证据的问题须先接官方定期报告 PDF，资金项须按 M1 两融滞后与单位规则另做专项接入）。
  - M2 验收的是**单源原始入库 + 关键分红/折算/单位/日历交叉核对**，尚未对所有 28,550 行日线在库内实现每天 ≥2 家机构四价一致（那是 `ms/quotes` 行情中心已有的机制；后续扩容行业 ETF 池时应把多机构核对引入 M2 日线采集层）。
  - **下一步里程碑衔接**：M2 数据底座验收完成后，M3 回测引擎（收盘信号最早次日成交、停牌/涨跌停不可成交、费用滑点、逐笔独立审计）与 M4 基准策略仍需**先登记协议再实现**，不能直接拿本库跑策略收益。
