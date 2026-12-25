# M1 数据源全面调研报告（免费 + 付费，国内 + 海外）

> 对应设计方针：[charter.md](charter.md) 第七、九节（数据 P0/P1/P2、数据四问、M1 里程碑与"下一步全面调研量化数据源"）。路线图映射见 [roadmap.md](roadmap.md)。两套正式行情库口径见 [sources.md](sources.md)。

## 1. 元信息、边界声明与实测环境

| 项目 | 内容 |
|---|---|
| 最终合并报告批次 | `20261225-223339-5f460aeb`（完成于 `2026-12-25T22:33:46+08:00`，离线自检通过；含 FRED 免费 API key 补测） |
| 合并链批次（本机 gitignored `data/source-probes/` 保留完整原件） | 免 key 主链：首批 `20261225-215445-a6afbd38` → 中间批 `20261225-220435-6e2c2c8d` → `20261225-220917-10546ca3`；FRED key 补测链：`20261225-222948-0bc156c1`（鉴权排错旁支，复用自 `220917`）与 `20261225-223118-2c419a51`（复用自 `220917`）→ 最终批 `20261225-223339-5f460aeb`（复用自 `223118`） |
| 注册表文件与摘要 | [configs/data-sources.json](../configs/data-sources.json)，`registry_sha256 = a640dc8452a7b1814175ac0c35918f6e636491d150423eaa5e6ba61d3efc64e9` |
| 运行代码基线 commit | `b5f0a61566dd3f25d89730b7a46207aab68da8f3`（M1 首轮交付提交；FRED key 补测的 `key_in_query` 支持与注册表修正随后续提交推送） |
| Python 解释器分工 | 联网 `run` 与 worker 子进程：`py -3.14`（`3.14.6`，含 `akshare==1.18.91`、`py_mini_racer`）；离线 `validate/verify/render` 在 Python 3.14.6 与 3.13.14 均验证通过（仅标准库） |
| 探测规模 | **38 个来源**（11 个 `survey_only` 纯文档调研源、27 个免费实测/可达性源），**67 个 probe 规格** |
| HTTP 请求预算与实耗 | 每个批次预算上限均为 **150**（硬顶 220），从未触顶：免 key 主链累计 **62 次 HTTP**（45+10+7）；最终报告批次的直接祖先链累计 **69 次 HTTP**（再 +3+4），若计入旁支鉴权排错批 `222948` 的 2 次与 `223118` 的 3 次，全部 6 个批次合计 **71 次 HTTP**。最终批次 67 项中 **63 项为 archive 复用**（保留原 `captured_at`，不重新联网）与 **4 项为 fresh**（4 次 fresh 全部为 FRED API 请求）。 |
| 最终批次 probe 状态分布 | `{"anti_bot_blocked": 1, "circuit_open_skipped": 11, "expected_rejection": 2, "network_error": 3, "ok": 45, "pending_key": 2, "ssl_error": 1, "worker_failed": 2}`（**45 个 `ok` 包含 FRED API 全部 4 项补测成功**；仅剩的 2 个 `pending_key` 为可选未提供的 `TUSHARE_TOKEN`；2 个 `expected_rejection` 为 Tushare 空 token 拒绝码与两融横杠日期格式陷阱拦截） |
| 网络环境说明 | 本机设有 `HTTP_PROXY`/`HTTPS_PROXY`（本地代理 `127.0.0.1:54128`）。部分域名失败发生在代理隧道建立阶段（下文明确区分"代理出口断连"与"源站限流/拒绝"），全程未关闭 SSL 验证、未绕过代理策略或验证码。 |

- **边界声明**：本轮只做 M1 调研与免费源受控小样本实测，**零付费、未购买任何积分/订阅**。未修改 `ms/quotes/`、`ms/warehouse.py` 等正式库代码与 schema，未写入 `data/quotes/`、`data/raw/`、`data/warehouse/`、`runs/`，未改动 VOL20-v1 登记三文件（`ms/experiment.py`、`docs/protocol.md`、`configs/vol20-v1.json`），封存段未开封。
- **公开 GitHub 合规**：MS 仓库 `SL-1225-TNW/MS` 为 public。所有原始响应 blob（含 HTML 页面、CSV、JSON、子进程输出）均保存在本机 `.gitignore` 忽略的 `data/source-probes/<批次>/blobs/`，**不进入 Git**。本报告只引用统计量、起止日期、行数、HTTP 状态码、SHA-256 哈希和极短许可/规则文字，不粘贴 ICE/Moody's/CBOE/交易所版权序列。
- **密钥处理**：未配 key 的项不发请求（状态记 `pending_key`）。FRED v1 接口实测**只认 `api_key` URL 查询参数**（`Authorization: Bearer` 在 v1 返回 HTTP 400 `Variable api_key is not set`；Bearer 是 v2 批量接口文档写法），`api_key` 注入在内存 `params` 中进行，落盘 URL 经 `redact_url` 一律把 `api_key` 替换为 `REDACTED`，同时所有响应字节与报错文本落盘前做 secret 字节替换并重算哈希，离线 `verify` 再次全目录扫描密钥值确认零泄漏；Tushare 用内存 POST body 注入。单测通过显式 `dotenv_path` 隔离，**绝不读取真实 `.env`**。

## 2. 执行摘要与市场边界结论

**一句话结论**：A 股宽基/ETF 的 P0 行情、日历、分红折算与 ETF 份额/两融（P1 资金）完全可以用**免费官方源为主、多机构免费源交叉**继续扩展；但**信用利差长历史支线（受 ICE 免费 3 年截断与 Moody's 滞后/版权约束）和 PIT 历史修订/披露时点底座**是当前真正卡脖子的地方，应该在 M2 优先补底座、不急于买数据。

具体七条核心判断（每条都有下表实测或官方证据支撑）：

1. **现有 A 股宽基/ETF 免费数据底座扎实，能支撑小规模宽基实验 A/B/C 预研**：
   - 上交所官方 `dayk`：510050 实测 **5,310 行（2005-02-23~2026-12-25）**、纳指 QDII ETF 513100 **3,311 行（2013-05-15~2026-12-25）**，均 100% 双源口径基线可用。
   - 国证指数 `hq.cnindex.com.cn`：创业板指 `399006` 自发布日 2010-06-01 起实测 **4,024 行完整到 2026-12-24**，与行情中心该指数行数（到 12-25 为 4,025 行，恰差末日 1 天）严丝合缝，**未发生分页截断**；且字段名在 `data.item` 中显式给出，防止列序错位。
   - 新浪 KLC（隔离子进程固定版解码）：黄金 ETF `518880` **3,262 行（2013-07-29~2026-12-25）** 全历史一次返回。
   - 腾讯两年分片：区间行数完整（510050 区间 503 行），但单分片上限 640 根、无成交额字段、历史上存在开收盘越界坏行（沿用行情中心的多源剔除机制即可）。
   - 深交所 `getHistoryData` 实测确实**只返回近 201 个交易日**（`2026-03-05~2026-12-25`，201 行），早期历史须靠新浪/腾讯或深交所 `ShowReport` 指定日期日表（行情中心现行方案）补足。
   - **意外发现（红利）**：上交所 `dayk` 的沪深300（000300）返回 **6,060 行、起点为 2002-01-04**，比正式发布日 2005-04-08 多出 **782 行回溯数据**；其中 **2002–2004 年共 721 行（2002 年 237、2003 年 241、2004 年 243 行）四价完全相等且成交量/成交额全为 0**（如 `20020104` 四价均为 `1316.46`、量额均为 0），属于纯收盘点位回溯序列！现有行情中心把起点锁在发布日 2005-04-08 恰好避开了全部这 782 行——M2 若直接吃全量指数接口，必须用 `publish_day` 过滤并警惕"四价同值零成交"回溯段污染波动率与量价因子。
2. **行业指数免费数据可得，但要过"回溯口径 + 稳定性 + 分类版本"三道关**：
   - 中证 `index-perf` 全量单包无分页截断（全指消费 `000990` 返回 5,340 行约 2.07 MB、科创50 `000688` 返回 1,693 行；接口响应超 2 MB，需 ≥4.5 MB 字节上限），且 `index-basic-info` 明确返回 `basicDate`（基日）与 `publishDate`（发布日）。
   - 但中证有两个坑已实测坐实：① **传非交易日起始日 `startDate=20050101`（元旦）时，返回首行 `tradeDate` 为 `2005-01-01`（休市日），OHLC 完全复制次交易日 `2005-01-04`**（`984.82,996.55,996.55,984.41` 两行一模一样，首行 `tradingVol` 还出现 0）——非交易日伪 K 线！② 科创50 从基日 `2019-12-31` 到发布日 `2020-07-23` 之间有 **134 个交易日回溯行**（占比约 7.9%），不能当作当时已实时发布可交易。
   - 申万宏源研究官网（`swsresearch.com`）**存在间歇性 SSL 握手失败**：首页 HTML 两次 `SSLCertVerificationError`（本机代理下证书验证失败，我们未关 SSL 验证），但申万指数 API `/institute-sw/api/index_publish/current/` 在后续重试中**成功返回 HTTP 200 JSON**（`code: "200"`，`data.results` 含 `801001` 申万50 等代码与数值）——证明不是永久封禁，而是免费官网稳定性/链路抖动，必须配重试、缓存与备用源。申万行业代码（如食品饮料 `801120`）与中证行业代码体系不同，且对应可交易 ETF 多跟踪中证/国证指数，不能直接混池。
   - 东方财富 `push2his` 日 K 在本机网络下**两轮一致发生 `ProxyError`（本地代理断连）**，导致 `strict_breaker` 按设计 1 次失败即熔断跳过同组其余 3 个 `em_push` probe（避免 40 分钟级封禁风险）；AKShare `fund_etf_hist_em` 封装子进程同样报 `ProxyError`（同一 `push2his` 主机），直接 HTTP 与封装库交叉印证是出口链路问题而非单一封装 bug。东财非 `push2` 域名（`fundf10` 天天基金档案与 `fund.eastmoney.com` 净值 JS）则**全部正常返回**——说明限流/断连是按域名接口粒度的。
3. **付费与免费试用成本差异巨大，免费试用有明显"时间窗陷阱"**（详见第 5 节商业汇总表）：
   - Tushare：120 积分免费档（0 元）按官方权限表只能调基础非复权日线等；ETF 日线 `fund_daily` 需 **5000 积分（约 500 元/年）**、普通指数 `index_daily` 需 **2000 积分（200 元/年）且不含申万行业**，分钟/实时/港美股全部独立收费（历史分钟 2000 元/年、ETF 盘中 IOPV 300 元/月等），个人价机构 10 倍且充值不退款。Tushare 空 token 实测返回 **`code=40101`（提示未上传 Token）**，证明服务端鉴权严格。
   - **JQData 免费试用窗口陷阱**：官方试用页明确写免费试用 3 个月、每日 100 万条，但可调历史范围仅为**"距今 15 个月前 ~ 距今最近 3 个月"**（1 年窗口且砍掉最近 3 个月）——既不能用于近期行情核对，也不能做全历史回测！
   - **RQData**：官网明码期货/期权版 10,500 元/年（1GB/日流量、最多 3 线程同机），股票/基金/指数需商务报价；试用页当前写 15 天（限期货/期权数据）。
   - **EasyTick**：定价透明（0 / 99 / 199 / 399 元月），含退市股篮子（官方事实页 313 只退市股），但服务协议**仅限个人非商业使用、机构禁用、禁止对外提供或分享数据**；且不提供财务、基金净值/IOPV、行业分类和指数权重，分钟线仅从 2025-11-20 起（约 1 年）。免费版不能批量也不能取复权因子。
   - **Wind / Choice / iFinD**：官方均不公开统一标价（询价为主）；第三方财经媒体与高校采购公告给出的预算量级为 Wind 基础终端约 3.98 万元/年（全配可超 10 万）、Choice 标准账户约 1.8 万元/年、iFinD 约 1.4 万元/年（均标为第三方参考非官方报价），数据均严禁未经许可再分发。券商 QMT/PTrade 需开户与资产门槛，留待 M7 再评估。
   - 在方针"零付费优先、免费 key/试用可接受"的约束下，**本轮没有必要购买任何数据**：A 股 ETF 主线数据用免费官方源组合即可覆盖；P1 宏观利率汇率有免费官方渠道。
4. **信用利差支线（旧项目唯一有苗头的发现）受到免费长历史许可的硬约束**：
   - **ICE BofA 信用利差在 FRED 只剩近 3 年**：FRED 官方系列页 `BAMLH0A0HYM2` 与 `BAMLC0A4CBBB` 注记原文明确写 *"Starting in April 2026, this series will only include 3 years of observations. For more data, go to the source."* 且 ICE 条款规定 *"Top Level Data"* 仅限内部使用、未经事先书面许可不得 publish/distribute/furnish 给第三方。**这意味着旧项目 253 窗口的信用利差研究若原用 ICE 高收益 OAS，今天已经无法从 FRED 免费渠道获取长历史来复现或延长样本**——M1 的价值正在于提前发现了这一点，而不是等回测脚本写出错才发现。
     - *证据等级诚实声明*：ICE 的 3 年截断与版权限制来自 FRED 官方注记核实（附官方 URL）；本轮本机实时下载 `fred.stlouisfed.org` CSV/文本页时，本机 HTTP 代理对 `fred.stlouisfed.org:443` 的 CONNECT 隧道多次在 15s 超时处主动断开（`ProxyError: RemoteDisconnected`，未到达 FRED 服务器、未收到 FRED 的 HTTP 状态码），独立对 `alfred.stlouisfed.org` 单独测试也同样代理断连。因此下方 `fred_rates` 与 `fred_moodys` 的网页/CSV 免 key probe 仍受该代理隧道问题影响（2 次首请求拿到 `network_error`、其余因同组熔断记 `circuit_open_skipped`），**ICE 3 年窗口未能在本机 CSV 上复核行数，不能宣称 CSV 实测成功**。但注意区分：**官方 API 主机 `api.stlouisfed.org` 不受此故障影响，带免费 key 实测 4 个请求全部 HTTP 200 成功**（见下条）——说明本机代理是按域名/SNI 路由断开了网页域名隧道，而非封锁全部 FRED 服务。
   - **替代序列 `BAA10Y`（Moody's Baa−10Y 美债利差）**有 40 年日频历史（官方 `1986-01-02` 起，月频 `1953` 起）且 ALFRED 支持 vintage，但两个硬约束：① 序列注记带 **Moody's © 版权**（不可直接公开再分发原始序列）；② **发布滞后**：观测日 D 的数据于 **D+1 16:03 America/Chicago（美中时间）** 更新——冬令时对应**北京时间 D+2 06:00**、夏令时对应 **D+2 05:00**。若在北京时间交易日 D 18:00 做预测决策，只能使用美国 **D−2** 及更早的 `BAA10Y` 观测！此外 `BAA` 是投资级公司债利差，与旧项目的 ICE 高收益 OAS **风险等级口径不同，参数不可直接照搬**。
     - **带 key 实测落地（`api.stlouisfed.org`）**：`BAA10Y` 通过 `/fred/series/observations` 实测返回 **10,690 行（1986-01-02 ~ 2026-12-23，`count` 一致无截断，446 个 `"."` 缺失值）**，响应 `realtime_start=2026-12-24` 而最新观测日停在 **12-23**——在 12-25 晚间（北京）查询时，12-24 的观测值尚未发布（要到美中部 12-25 16:03 更新），**D+1 发布滞后得到接口级实证**。
   - **美债利率与 VIX**：纯美国国债收益率（财政部日度收益率曲线 / H.15 `DGS10`）属美国政府公共领域数据，版权最干净；本轮美国财政部官方 CSV **实测成功（2026 年 246 行，`2026-01-02`~`2026-12-24`）**，注意最新一行是 12-24 而非 12-25（**12-25 美国圣诞节休市，而 A 股正常交易**）——跨市场节假日错位的现成实例。但国债收益率是利率不是信用利差，国债期限利差也不等于公司债信用利差；`VIXCLS` 为 CBOE 版权序列（历史自 1990-01-02，本轮因同一代理隧道问题未拉到 CSV，仅官方元数据核实）。
   - **境内纳指 QDII ETF 映射绝不能混用净值与场内价**：513100 实测无分红/折算，但近 20 个共同交易日"场内收盘价 / 天天基金单位净值 − 1"的比值 **min / 中位 / max 高达 15.15% / 18.87% / 21.60%**（该比值含场内溢折率及 QDII 交易时段归属差）；对最近 60 个标签日算相关系数，`ret_price[D]` 与官方净值增长率 `equityReturn[D−1]` 的相关系数为 **0.6241**，而与 `equityReturn[D]` 同标签相关系数仅 **0.2080**。结论：用 QDII 做信用利差/海外信号落地时，**信号源与交易标的必须分开**（信号用海外宏观/指数，交易回测用境内 ETF 场内可成交价并计交易成本），且严格对齐海外数据实际发布时刻，不可直接拿净值日期标签对齐。
5. **数据四问中 Q3（何时可知）与 Q4（是否被修订）证据全部落地到具体数字**：
   - **Q3 发布时间实证**：上交所两融在 2026-12-25 **21:55 前后采集**时，`2026-12-24` 汇总返回 `1` 行有效值，而当天 `2026-12-25` 返回 `total=0`（`result=null`，行数 0）——证明**当日两融在 22 点前后仍未在汇总接口可查**，回测若假设 D 日两融在 D 日 18:00 可用就是未来函数！同时实测 `beginDate=2026-12-24`（带横杠）会静默返回 `total=0`（被我们 `not_null_path` 规则按预期拦截），与"当日尚未发布"的 `total=0` 区分开来。
   - **Q3 公告披露日缺失实证**：天天基金分红页 `fhsp_510050` 真实表头只有 `['年份', '权益登记日', '除息日', '每10份分红', '分红发放日']`（19 行分红记录，表中日期范围 2006-05-18 起）——**表头没有"公告日期"**（页面其他位置出现该词不等于表里有该列）。持仓明细接口 `FundArchivesDatas`（联接基金 005693）真实表头为 `['序号', '股票代码', '股票名称', '相关资讯', '占净值比例', '持股数（万股）', '持仓市值（万元）']`，**既无公告日期也无披露日期列**，只给出报告期截止日 `report_period_end = 2025-03-31`——完美印证方针"9 月 30 日期末持仓不能在 10 月 1 日使用"的警告，也说明 M2 补公告日期必须接**巨潮/交易所/管理人公告**。
   - **Q3 巨潮时间精度与分页上限实证**：巨潮 `announcementTime` 返回值的北京时间当日秒偏移集合为 **`[0]`**（全部为 `00:00:00.000` 午夜日期级时间戳，不是精确到分钟的披露时刻）；`pageSize=50` 请求实测只返回 **30 行**（总条数 1,571），存在静默分页上限；查询基金 `stock` 参数必须写 `代码,管理人orgId`（如 `159991,jjjl0000060`），只写代码返回 0 条。
   - **Q4 前复权历史漂移的正反双对照实证**：腾讯接口上，510050（区间内多次现金分红）在 2024-12-02~2026-12-25 共 503 个交易日中，前复权价与原始不复权价**有 485 天不同（96.42%）**，首日 `2024-12-02` 原始收盘价 **2.688 元**被前复权改写为 **2.556 元**（差 −0.132 元）；而无分红的黄金 ETF 518880 同区间 **0/503 天不同**（首日 5.872 两边一致）。结论一锤定音：**前复权序列是随每次分红/拆分全历史重算的函数，历史拉取时点不同结果就不同，绝不能作为历史 `available_at` 不变的价格序列直接存库或回测**（正解：只存不复权价与分红/折算事件，按 `known_at` 动态算复权因子）。
   - **Q4 ALFRED 历史版本渠道实测（本轮免费 key 4 项全部 `ok`，揭示三个决定性事实）**：
     1. **版本历史远短于观测历史（`vintage_coverage_start` 盲区）**：`/fred/series/vintagedates`（注意官方路径是 `vintagedates` 无下划线，初写 `/vintage_dates` 实测 404）对 `BAA10Y` 实测返回 **3,027 个版本日期，但最早只到 `2014-01-27`**（最近至 `2026-12-24`）——观测值从 1986 年起有 40 年，而可查的历史版本只覆盖 **2014 年以后约 12 年**！**1986–2014 这约 28 年无法通过 ALFRED 证明当时看到的数值是多少**，长历史回测若直接拿当前修订版当 PIT 数据必须披露这一盲区。
     2. **真实修订幅度可达 3% 量级，且 `output_type` 决定返回形态**：对 `INDPRO`（美国工业增加值，月度）在 `observation_start=2025-01-01..2025-06-01`、`realtime_start=2025-03-01..2025-12-01` 下传 **`output_type=3`（仅新增与修订）**，实测返回 **6 个观测月、8 个版本日列**：`2025-01-01` 的值从版本日 `2025-03-18` 的 **`103.435`** 经多次修订降至版本日 `2025-11-24` 的 **`100.0647`**（累计下修约 **3.26%**）；`2025-02-01` 从 `104.2062` 降至 `101.0993`。若用今天拉到的最新宏观序列回测 2025 年，就混入了未来数月才修订出来的数值。另外实测确认 **`output_type=2/3` 的 JSON 是稀疏宽表**：每行含 `date` 和若干 `<SERIES_ID>_<vintage_date>` 列（未修订的 vintage 在该行直接缺该键），不能按单一 `value` 字段解析（默认 `output_type=1` 才是 `{"date","value","realtime_start","realtime_end"}` 窄表，且每个观测日只给一个值，宽实时窗口下会压平版本差异）。
     3. **国内宏观无公开 vintage 接口**：国内宏观（统计局/央行）数据库接口通常只给修订后最新序列（统计局 `/sj/fbrc/` 本轮返回指向 `./bnxxfb/` 的 JS 跳转壳，央行列表页 HTML 可达），M2 必须自己按每次披露落盘不可变快照来积累国内宏观 vintage，并给 ALFRED 数据登记 `vintage_coverage_start` 字段。
6. **BaoStock 小窗口可用、长历史易卡死，停牌日返回"伪四价零量行"（已实测到行级字段）**：
   - 批次内长历史任务（510050 全历史 + 510500 折算窗口 + 12 月日历）：首轮不加 socket 超时时 180s 子进程超时无返回；第二轮给 worker 加 `socket.setdefaulttimeout(10.0)` 后，`login()` 成功，但 510050 全历史查询在 **31.2s 后返回 BaoStock 自身错误"网络接收错误"**，后两个查询各在 **10.0s** 触发 socket 读超时——长历史连续分页在本机当前网络下不稳定，不能裸奔跑无人值守批量任务。
   - 补充隔离诊断（同一隔离包 `baostock==0.9.4`、8s socket 超时，输出存档于本机 `data/source-probes/_discovery/baostock_small_window.json`，属诊断脚本输出非批次 blob）：login + 两个小窗口 + logout **总计仅 1.992s 全部成功**——近期窗口 `sh.510050`（12-01~12-24）返回 18 行耗时 422ms；份额折算停牌窗口 `sh.510500`（2015-04-10~04-16）返回 5 行耗时 930ms，其中 **`2015-04-13` 与 `2015-04-14` 两行为 OHLC 全部等于 `2.2430`、成交量 `'0'`、成交额 `'0.0000'`、`adjustflag='3'`、`tradestatus='0'`**！
   - 含义：① BaoStock 停牌日给的是**停牌参考价重复填充的 `volume=0` 行**，绝不能当可成交 K 线，也不能与不含停牌日的源拼四价；② 这正面验证了 M2 必须设置 `trade_status` 并允许 `volume>=0` 原始层 CHECK；③ 若使用 BaoStock 只做**带 8–10s socket 超时和子进程隔离的小窗口核对**是可行的，且 `rs.get_data()` 因 pandas 3.x 不兼容已在 worker 中规避（用 `rs.next()` 逐行读取）。
7. **免费海外直连与封装库现状**：
   - Stooq 免 key CSV 返回 **HTTP 200 但正文是 JS PoW 浏览器验证挑战页**（`__verify` / `verify your browser`），被探测规则判为 `anti_bot_blocked`——不执行反爬脚本绕过，因此 Stooq 本轮不可用也不建议用作主源。
   - Yahoo Finance `chart/v8` 免 crumb 实测成功（QQQ 区间 247 行，`2026-01-02`~`2026-12-24`，其中 **243/247 天 `adjclose` 与 `close` 不同**，体现分红调整；`gmtoffset=-18000` 即美东 UTC−5，`firstTradeDate` 对应 1999-03-10）——可作海外参照核对，但服务条款与稳定性受限，仍优先用境内 QDII ETF 落地。
   - AKShare 实测本机固定版 `1.18.91`，而 PyPI 当前最新版已达 **`1.20.94`**（PyPI JSON 实测返回）——两年多版本跨度内接口改名/签名漂移风险很大（子进程 `inspect.signature` 已记录 1.18.91 下 `fund_etf_hist_em` 等签名存档），**继续坚持锁定 1.18.91 只用于 `hk_js_decode`** 的决定完全正确。
   - 中国货币网 CFETS 两个官方 POST 接口**实测干净成功**：中间价 `CcprHisNew` 5 行（`2025-12-01`~`12-05` 与 `data.total=5` 完全一致，顶层 `records` 中 `values` 顺序对应 `data.head` 币种列表）与 SHIBOR `ShiborHis` 5 行（含 `ON`/`3M` 字段，`data.totalCount=5`）——免费、权威、发布时刻明确（上午早盘），是 M2 补 P1 汇率/利率的理想主源。
   - 中债收益率页 HTTP 200 可达但返回 JS 动态渲染壳（含 `isJSReady`/`_isFlashReady` 脚本判断，静态 HTML 无现成数据表），首页 HTML 正常——说明国内信用利差估值走中债静态抓取不现实，需另评估免费估值替代或国际宏观替代口径。

## 3. 数据源总对比矩阵（免费 + 付费、国内 + 海外）

<!-- AUTO-PROBE:SUMMARY_MATRIX:BEGIN -->

| 来源 | 机构分组 | 访问方式 | 费用/门槛 | 实测/调研状态 | 实测日期范围 | vintage | 原始数据再分发 | 推荐定位 |
|---|---|---|---|---|---|---|---|---|
| Wind 万得金融终端与 API（wind） | wind | paid_subscription | 官方询价（未公开统一标价）；基础终端参考标准价约 3.98 万元/年（媒体报道），EDB/AMS 另计，全配可超 10 万元/年 | 文档调研（未在线探测） | — ~ — | partial | 禁止 | research_reference |
| 同花顺 iFinD 金融数据终端（ths_ifind） | ths_ifind | paid_subscription | 官方询价（未公开统一标价）；媒体报道标准账号约 1.4 万元/年（非官方公开标价，促销另计） | 文档调研（未在线探测） | — ~ — | False | 禁止 | research_reference |
| 东方财富 Choice 金融终端 / EMQuantAPI（em_choice） | eastmoney | paid_subscription | 官方询价（未公开统一标价）；官网历史活动页标注 Choice 价值 5800 元/年（打包促销口径）；媒体报道标准账户约 1.8 万元/年、妙想 AI 版约 … | 文档调研（未在线探测） | — ~ — | False | 禁止 | research_reference |
| Tushare Pro 付费积分与独立权限接口（tushare_paid） | tushare | paid_credits | CNY 200–2000/年；120 积分免费档：0 元/年，50 次/分、8000 次/天，仅限非复权日线等基础接口 | 文档调研（未在线探测） | — ~ — | partial | 禁止 | research_reference |
| 聚宽 JQData（本地数据）试用与购买（jqdata_trial） | joinquant | free_trial | 官方询价（未公开统一标价）；正式账号 12 个月、3 连接、每日 2 亿条，价格需联系销售报价 | 文档调研（未在线探测） | — ~ — | False | 禁止 | not_recommended |
| 米筐 RQData 金融数据（rqdata） | ricequant | paid_subscription | 官方询价（未公开统一标价）；期货版/期权版官网明码 10500 元/年（1GB/日流量，最多同时 3 线程且只能一台电脑登录） | 文档调研（未在线探测） | — ~ — | False | 禁止 | research_reference |
| EasyTick 行情 API（easytick） | easytick | paid_subscription | CNY 1188–4788/年；免费版 0 元：行情快照（单次 10 只）、单只日/周/月 K 线（10000 条自上市起），低频限制 | 文档调研（未在线探测） | — ~ — | False | 禁止 | research_reference |
| 掘金量化数据商城（myquant_gm） | myquant | paid_subscription | CNY 1000–12000/年；基础版免费体验基础投研数据/回测/仿真；股票版为合作券商实盘客户专用（满足资金门槛免费开通） | 文档调研（未在线探测） | — ~ — | False | 禁止 | research_reference |
| 券商量化终端 QMT（迅投）/ PTrade（恒生）（qmt_ptrade） | broker_qmt_ptrade | broker | 官方询价（未公开统一标价）；软件/数据随券商开户与客户资产门槛提供（各券商不同）；Level-2 行情另需付费或资产达标 | 文档调研（未在线探测） | — ~ — | False | 禁止 | not_recommended |
| ICE BofA 债券指数数据商业许可（FRED 利差上游）（ice_bofa） | ice | paid_subscription | 官方询价（未公开统一标价）；ICE 指数数据授权需联系 ICE 销售询价 | 文档调研（未在线探测） | — ~ — | False | 禁止 | not_recommended |
| pytdx / mootdx 直连通达信公共服务器（pytdx） | pytdx | free_no_key | 0 元 | 文档调研（未在线探测） | — ~ — | False | 禁止 | not_recommended |
| 上交所 yunhq 官方日 K 接口（sse_dayk） | sse | free_no_key | 0 元 | 3 项：ok 3 | 2002-01-04 ~ 2026-12-25 | False | 禁止 | primary_candidate |
| 上交所 ETF 份额与融资融券官方查询（sse_official_stats） | sse | free_no_key | 0 元 | 4 项：ok 3，expected_rejection 1 | 2026-12-24 ~ 2026-12-24 | False | 禁止 | primary_candidate |
| 深交所行情/历史报表/ETF规模/两融官方接口（szse_official） | szse | free_no_key | 0 元 | 3 项：ok 3 | 2026-03-05 ~ 2026-12-25 | False | 禁止 | primary_candidate |
| 中证指数有限公司官网指数接口（csindex_official） | csindex | free_no_key | 0 元 | 4 项：ok 4 | 2005-01-01 ~ 2026-12-24 | False | 禁止 | primary_candidate |
| 国证指数网历史行情接口（cnindex_official） | cnindex | free_no_key | 0 元 | 2 项：ok 2 | 2010-06-01 ~ 2026-12-24 | False | 禁止 | backup_candidate |
| 申万宏源研究（申万行业指数）官网（sw_index） | swsresearch | free_no_key | 0 元 | 2 项：ok 1，ssl_error 1 | — ~ — | False | 禁止 | cross_check_only |
| 东方财富公开行情/基金档案接口（免费网页源）（em_market） | eastmoney | free_no_key | 0 元 | 8 项：ok 4，network_error 1，circuit_open_skipped 3 | 2006-05-18 ~ 2026-12-25 | False | 禁止 | cross_check_only |
| 新浪历史 K 线（KLC 编码 JS）（sina_klc） | sina | free_no_key | 0 元 | 1 项：ok 1 | 2013-07-29 ~ 2026-12-25 | False | 禁止 | cross_check_only |
| 腾讯 ifzq 不复权与前复权日 K 分片（tencent_fqkline） | tencent | free_no_key | 0 元 | 5 项：ok 5 | 2013-07-29 ~ 2026-12-25 | False | 禁止 | backup_candidate |
| 搜狐历史行情 hisHq（sohu_hq） | sohu | free_no_key | 0 元 | 1 项：ok 1 | 2024-01-02 ~ 2026-12-24 | False | 禁止 | cross_check_only |
| BaoStock 免费历史数据接口（baostock_free） | baostock | free_no_key | 0 元 | 1 项：worker_failed 1 | — ~ — | False | 未明确（保守不入 Git） | cross_check_only |
| AKShare 聚合封装库（固定 1.18.91 与最新版漂移）（akshare_wrapper） | akshare | free_no_key | 0 元 | 3 项：ok 2，worker_failed 1 | — ~ — | False | 禁止 | not_recommended |
| 上海黄金交易所历史行情页面（sge_gold） | sge | free_no_key | 0 元 | 2 项：ok 2 | 2026-12-23 ~ 2026-12-24 | False | 禁止 | cross_check_only |
| 中国货币网（外汇交易中心）中间价与 SHIBOR（cfets_official） | cfets | free_no_key | 0 元 | 2 项：ok 2 | 2025-12-01 ~ 2025-12-05 | False | 禁止 | primary_candidate |
| 中国债券信息网 / 中债估值（ChinaBond）（chinabond_official） | chinabond | free_no_key | 0 元 | 2 项：ok 2 | — ~ — | False | 禁止 | research_reference |
| 国家统计局统计信息发布日程（stats_gov） | stats_gov | free_no_key | 0 元 | 1 项：ok 1 | — ~ — | partial | 允许（原始文件仍不入 Git） | research_reference |
| 中国人民银行金融统计数据报告列表（pbc_gov） | pbc_gov | free_no_key | 0 元 | 1 项：ok 1 | 2025-10-31 ~ 2026-12-14 | False | 允许（原始文件仍不入 Git） | research_reference |
| FRED 公共下载：美债收益率与美元人民币（美联储 H.15/H.10）（fred_rates） | board_gov | free_no_key | 0 元 | 3 项：network_error 1，circuit_open_skipped 2 | — ~ — | True | 允许（原始文件仍不入 Git） | cross_check_only |
| FRED/ALFRED：穆迪 Baa 信用利差（BAA10Y）（fred_moodys） | moodys | free_no_key | 0 元 | 3 项：network_error 1，circuit_open_skipped 2 | — ~ — | True | 禁止 | research_reference |
| FRED：ICE BofA 高收益债 OAS（BAMLH0A0HYM2）（fred_ice） | ice | free_no_key | 0 元 | 2 项：circuit_open_skipped 2 | — ~ — | partial | 禁止 | not_recommended |
| FRED：VIX 波动率指数（VIXCLS）（fred_cboe） | cboe | free_no_key | 0 元 | 2 项：circuit_open_skipped 2 | — ~ — | partial | 禁止 | research_reference |
| FRED API 与 ALFRED 历史版本接口（免费注册 key）（fred_api） | board_gov | free_key | 0 元 | 4 项：ok 4 | 1986-01-02 ~ 2026-12-24 | True | 禁止 | research_reference |
| 美国财政部官方每日收益率曲线 CSV（us_treasury） | us_treasury | free_no_key | 0 元 | 1 项：ok 1 | 2026-01-02 ~ 2026-12-24 | False | 允许（原始文件仍不入 Git） | primary_candidate |
| Tushare Pro 免费注册 token（免费积分档）（tushare_free） | tushare | free_key | 0 元 | 3 项：expected_rejection 1，pending_key 2 | — ~ — | False | 禁止 | cross_check_only |
| Stooq 海外免费日线 CSV（stooq） | stooq | free_no_key | 0 元 | 1 项：anti_bot_blocked 1 | — ~ — | False | 未明确（保守不入 Git） | not_recommended |
| Yahoo Finance chart v8 非官方接口（yahoo_finance） | yahoo | free_no_key | 0 元 | 1 项：ok 1 | 2026-01-02 ~ 2026-12-24 | False | 禁止 | research_reference |
| 巨潮资讯网公告查询（法定指定披露平台）（cninfo_official） | cninfo | free_no_key | 0 元 | 2 项：ok 2 | 2025-12-31 ~ 2026-12-25 | False | 禁止 | primary_candidate |

<!-- AUTO-PROBE:SUMMARY_MATRIX:END -->

## 4. 机构独立性与主备搭配表（自动按 `agency` 去重）

> 注意"接口不同 ≠ 机构独立"：东方财富 `push2his` / `fundf10` / `pingzhongdata` / Choice 同属 `eastmoney`；新浪 `klc` 与 `hq.sinajs` 同属 `sina`；Tushare/BaoStock/AKShare 是聚合/分发渠道，上游仍是交易所，因此也不与交易所同时计作两个完全独立的原始生产机构。

<!-- AUTO-PROBE:PRIMARY_BACKUP:BEGIN -->

| 数据/搭配组 | 主源候选（机构） | 独立备选（不同机构） | 仅交叉核对（不同机构） | 独立性说明 |
|---|---|---|---|---|
| A股宽基ETF日线 | sse_dayk（sse） | tencent_fqkline（tencent） | em_market（eastmoney）、sina_klc（sina）、baostock_free（baostock） | 主源机构 sse 与备选/交叉源机构不同 |
| A股ETF份额与两融资金 | sse_official_stats（sse） | — | — | 主源机构 sse 与备选/交叉源机构不同 |
| 深市ETF行情与资金 | szse_official（szse） | — | sohu_hq（sohu） | 主源机构 szse 与备选/交叉源机构不同 |
| 行业指数行情与资料 | csindex_official（csindex） | cnindex_official（cnindex） | sw_index（swsresearch） | 主源机构 csindex 与备选/交叉源机构不同 |
| 美国无风险利率 | us_treasury（us_treasury） | — | fred_rates（board_gov） | 主源机构 us_treasury 与备选/交叉源机构不同 |
| 公告披露时间 | cninfo_official（cninfo） | — | — | 主源机构 cninfo 与备选/交叉源机构不同 |

<!-- AUTO-PROBE:PRIMARY_BACKUP:END -->

## 5. 商业付费、试用与券商终端汇总（本轮 `survey_only`，不发付费请求）

<!-- AUTO-PROBE:PAID_SOURCES:BEGIN -->

| 来源（官方文档入口） | 模式 | 费用/试用规则 | 接口/频次要点 | 许可与主要边界 |
|---|---|---|---|---|
| [Wind 万得金融终端与 API](https://www.wind.com.cn/) | paid_subscription | 官方询价（未公开统一标价）；基础终端参考标准价约 3.98 万元/年（媒体报道），EDB/AMS 另计，全配可超 10 万元/年 | 按接口 | EDB/AMS/API 等模块常需额外付费、公开仓库严禁提交 Wind 数据 |
| [同花顺 iFinD 金融数据终端](https://www.51ifind.com/) | paid_subscription | 官方询价（未公开统一标价）；媒体报道标准账号约 1.4 万元/年（非官方公开标价，促销另计） | 见证据 | 需机构/付费账号与量化接口授权、价格需询价 |
| [东方财富 Choice 金融终端 / EMQuantAPI](https://choice.eastmoney.com/) | paid_subscription | 官方询价（未公开统一标价）；官网历史活动页标注 Choice 价值 5800 元/年（打包促销口径）；媒体报道标准账户约 1.8 万元/年、妙想 AI 版约 … | 见证据 | 同属 eastmoney 集团上游、机构 API 与终端权限分开授权 |
| [Tushare Pro 付费积分与独立权限接口](https://tushare.pro/document/2?doc_id=290) | paid_credits | CNY 200–2000/年；120 积分免费档：0 元/年，50 次/分、8000 次/天，仅限非复权日线等基础接口 | fund_daily 5000 行 / index_daily 最高 8000 行 | 免费 120 积分档调不了 fund_daily（5000 积分）、399006 创业板指只含 100 只成分股，行情软件全创业板成交额对应 399102 创… |
| [聚宽 JQData（本地数据）试用与购买](https://www.joinquant.com/help/api/doc?name=logon&id=9830) | free_trial | 免费试用 3 个月、每日 100 万条，但历史范围严格限制在“距今 15 个月前 ~ 距今最近 3 个月” | 按 SDK | 试用历史窗口不含最近 3 个月，也不含 15 个月以前：既不能做最新行情更新，也不能做超 1 年长历史回测！、需手机号注册试用，本轮不代用户注册 |
| [米筐 RQData 金融数据](https://www.ricequant.com/welcome/purchase) | paid_subscription | 官方询价（未公开统一标价）；期货版/期权版官网明码 10500 元/年（1GB/日流量，最多同时 3 线程且只能一台电脑登录） | 按 SDK | 官网明码仅期货/期权版；股票基金需询价、单机单 IP/设备绑定条款 |
| [EasyTick 行情 API](https://easytick.cn/pricing) | paid_subscription | CNY 1188–4788/年；免费版 0 元：行情快照（单次 10 只）、单只日/周/月 K 线（10000 条自上市起），低频限制 | 单只日 K 10000 条，批量 5000 条 | 个人非商业、机构禁用且禁止再分发——开源公开仓库只能引用统计结论、无财务报表/基本面、无 ETF 净值与 IOPV、无行业分类与指数权重、无港美股 |
| [掘金量化数据商城](https://www.myquant.cn/terminal?intro=stock) | paid_subscription | CNY 1000–12000/年；基础版免费体验基础投研数据/回测/仿真；股票版为合作券商实盘客户专用（满足资金门槛免费开通） | 按 SDK | 近 1 年/近 2 年历史行情的滚动权益窗口限制，长期回测成本高 |
| [券商量化终端 QMT（迅投）/ PTrade（恒生）](https://www.thinktrader.net/) | broker | 官方询价（未公开统一标价）；软件/数据随券商开户与客户资产门槛提供（各券商不同）；Level-2 行情另需付费或资产达标 | 依本地缓存 | 需券商开户和资产门槛，不是纯数据订阅、适合 M7 模拟/远期交易衔接，不适合作为当前零成本离线主库 |
| [ICE BofA 债券指数数据商业许可（FRED 利差上游）](https://www.ice.com/privacy-security-center/terms-of-use) | paid_subscription | 官方询价（未公开统一标价）；ICE 指数数据授权需联系 ICE 销售询价 | 见证据 | 免费 FRED 端已无法获取 3 年以上 ICE HY OAS 长历史、旧项目信用利差研究若用 ICE 序列，长历史无法靠 FRED 免费复现 |
| [pytdx / mootdx 直连通达信公共服务器](https://pypi.org/pypi/pytdx/json) | free_no_key | 0 元 | 按协议包 | pytdx 2019-08 后停止发布更新；第三方实测大量公共服务器连接失败或返回空、不做公共服务器扫描，标 not_recommended |

<!-- AUTO-PROBE:PAID_SOURCES:END -->

## 6. 免费源逐 probe 实测结果

<!-- AUTO-PROBE:PROBE_RESULTS:BEGIN -->

| probe（来源.编号） | 状态 | HTTP | 返回行/总条数 | 日期范围 | 校验标记 | 哈希(前12位) | 说明 |
|---|---|---|---|---|---|---|---|
| sse_dayk.dayk_510050_full | ok | 200 | 5310 | 2005-02-23~2026-12-25 | 全量深度达标；archive 复用 | 0ee4d88e90fb | archive 复用自 20261225-215445-a6afbd38（保留原采集时间 2026-12-25T21:54:46+08:00）；archive… |
| sse_dayk.dayk_000300_full | ok | 200 | 6060 | 2002-01-04~2026-12-25 | 全量深度达标；零量 721；archive 复用 | 37e76560d0b4 | archive 复用自 20261225-215445-a6afbd38（保留原采集时间 2026-12-25T21:54:48+08:00）；archive… |
| sse_dayk.dayk_513100_full | ok | 200 | 3311 | 2013-05-15~2026-12-25 | 全量深度达标；archive 复用 | cbd73f48ee6b | archive 复用自 20261225-215445-a6afbd38（保留原采集时间 2026-12-25T21:54:50+08:00）；archive… |
| sse_official_stats.etf_scale_20261224 | ok | 200 | 25/951 | 2026-12-24~2026-12-24 | 截断/分页上限；archive 复用 | aabc136bde63 | archive 复用自 20261225-215445-a6afbd38（保留原采集时间 2026-12-25T21:54:51+08:00）；archive… |
| sse_official_stats.margin_sum_20261224 | ok | 200 | 1/1 | 2026-12-24~2026-12-24 | archive 复用 | 440d465b892d | archive 复用自 20261225-215445-a6afbd38（保留原采集时间 2026-12-25T21:54:54+08:00）；archive… |
| sse_official_stats.margin_sum_20261225 | ok | 200 | 0/0 | —~— | archive 复用 | 0277ee2b0d06 | archive 复用自 20261225-215445-a6afbd38（保留原采集时间 2026-12-25T21:54:56+08:00）；archive… |
| sse_official_stats.margin_hyphen_trap | expected_rejection | 200 | 0 | —~— | archive 复用 | 5152abb4083f | 按预期检出并拦截的格式陷阱响应（原状态 envelope/no_data） |
| szse_official.history_159915 | ok | 200 | 201 | 2026-03-05~2026-12-25 | archive 复用 | 68c334c751bc | archive 复用自 20261225-215445-a6afbd38（保留原采集时间 2026-12-25T21:55:00+08:00）；archive… |
| szse_official.etf_list_1945 | ok | 200 | 10/786 | 2026-12-24~2026-12-24 | 截断/分页上限；archive 复用 | f8cf5219057d | archive 复用自 20261225-215445-a6afbd38（保留原采集时间 2026-12-25T21:55:02+08:00）；archive… |
| szse_official.margin_1837_1224 | ok | 200 | 1/1 | 2026-12-24~2026-12-24 | archive 复用 | 3ccbbe56d34e | archive 复用自 20261225-215445-a6afbd38（保留原采集时间 2026-12-25T21:55:04+08:00）；archive… |
| csindex_official.perf_000990_full | ok | 200 | 5340 | 2005-01-01~2026-12-24 | 全量深度达标；零量 1；archive 复用 | 86c15ffcfd15 | archive 复用自 20261225-215445-a6afbd38（保留原采集时间 2026-12-25T21:55:07+08:00）；archive… |
| csindex_official.perf_000688_from_base | ok | 200 | 1693 | 2019-12-31~2026-12-24 | 全量深度达标；发布前回溯 134 行；archive 复用 | f9d1004baac6 | archive 复用自 20261225-215445-a6afbd38（保留原采集时间 2026-12-25T21:55:08+08:00）；archive… |
| csindex_official.info_000688 | ok | 200 | 1 | —~— | archive 复用 | c4497ec36580 | archive 复用自 20261225-215445-a6afbd38（保留原采集时间 2026-12-25T21:55:09+08:00）；archive… |
| csindex_official.info_000990 | ok | 200 | 1 | —~— | archive 复用 | 0782d25d81e2 | archive 复用自 20261225-215445-a6afbd38（保留原采集时间 2026-12-25T21:55:11+08:00）；archive… |
| cnindex_official.cnindex_399006_2y | ok | 200 | 722 | 2024-01-02~2026-12-24 | 全量深度达标；archive 复用 | b174e68e1818 | archive 复用自 20261225-215445-a6afbd38（保留原采集时间 2026-12-25T21:55:12+08:00）；archive… |
| cnindex_official.cnindex_399006_full | ok | 200 | 4024 | 2010-06-01~2026-12-24 | 全量深度达标；archive 复用 | 5cff8a0a16d7 | archive 复用自 20261225-215445-a6afbd38（保留原采集时间 2026-12-25T21:55:15+08:00）；archive… |
| sw_index.sw_released_page | ssl_error | — | 0 | —~— | archive 复用 | — | SSLError: HTTPSConnectionPool(host='www.swsresearch.com', port=443): Max retrie… |
| sw_index.sw_api_current | ok | 200 | 1 | —~— | archive 复用 | 57b2b713253b |  |
| em_market.em_unadj_510050 | network_error | — | 0 | —~— | archive 复用 | — | ProxyError: HTTPSConnectionPool(host='push2his.eastmoney.com', port=443): Max r… |
| em_market.em_qfq_510050 | circuit_open_skipped | — | 0 | —~— | archive 复用 | — | 同源熔断已触发，未发出请求 |
| em_market.em_512010_unadj | circuit_open_skipped | — | 0 | —~— | archive 复用 | — | 同源熔断已触发，未发出请求 |
| em_market.em_breadth_000001 | circuit_open_skipped | — | 0 | —~— | archive 复用 | — | 同源熔断已触发，未发出请求 |
| em_market.em_fhsp_510050 | ok | 200 | 19 | 表内日期数 57 | archive 复用 | c873787bf6c9 | archive 复用自 20261225-220435-6e2c2c8d（保留原采集时间 2026-12-25T22:04:41+08:00） |
| em_market.em_nav_518880 | ok | 200 | 3275 | 2013-07-18~2026-12-25 | 全量深度达标；archive 复用 | f48802c28741 | archive 复用自 20261225-215445-a6afbd38（保留原采集时间 2026-12-25T21:55:20+08:00）；archive… |
| em_market.em_nav_513100 | ok | 200 | 3282 | 2013-04-25~2026-12-24 | archive 复用 | e04c226d7d61 | 场内价/净值近20共同日溢折率 min/中位/max = 15.15%/18.87%/21.60%；archive 复用自 20261225-215445-a… |
| em_market.em_jjcc_005693 | ok | 200 | 2 | 表内日期数 0；截止期 2025-03-31 | archive 复用 | 5f2e916a32a4 | archive 复用自 20261225-220435-6e2c2c8d（保留原采集时间 2026-12-25T22:04:43+08:00） |
| sina_klc.sina_518880_klc | ok | 200 | 3262 | 2013-07-29~2026-12-25 | 全量深度达标；archive 复用 | e121334b589c | archive 复用自 20261225-215445-a6afbd38（保留原采集时间 2026-12-25T21:55:24+08:00）；archive… |
| tencent_fqkline.qq_518880_early_raw | ok | 200 | 489 | 2013-07-29~2015-07-28 | archive 复用 | 958f99f4e65f | archive 复用自 20261225-215445-a6afbd38（保留原采集时间 2026-12-25T21:55:26+08:00）；archive… |
| tencent_fqkline.qq_518880_recent_raw | ok | 200 | 503 | 2024-12-02~2026-12-25 | 全量深度达标；archive 复用 | 00d313f4cc6d | archive 复用自 20261225-215445-a6afbd38（保留原采集时间 2026-12-25T21:55:28+08:00）；archive… |
| tencent_fqkline.qq_518880_recent_qfq | ok | 200 | 503 | 2024-12-02~2026-12-25 | 全量深度达标；archive 复用 | d2d2eb34aa6d | 复权对比：0/503 天收盘价不同（首日 参考 5.872 vs 本序列 5.872）；archive 复用自 20261225-215445-a6afbd3… |
| tencent_fqkline.qq_510050_raw | ok | 200 | 503 | 2024-12-02~2026-12-25 | 全量深度达标；archive 复用 | 8fedd7cacb40 | archive 复用自 20261225-220435-6e2c2c8d（保留原采集时间 2026-12-25T22:04:44+08:00） |
| tencent_fqkline.qq_510050_qfq | ok | 200 | 503 | 2024-12-02~2026-12-25 | 全量深度达标；archive 复用 | 0a02dff5c3c9 | 复权对比：485/503 天收盘价不同（首日 参考 2.688 vs 本序列 2.556）；archive 复用自 20261225-220435-6e2c2… |
| sohu_hq.sohu_399006_3y | ok | 200 | 722 | 2024-01-02~2026-12-24 | 全量深度达标；archive 复用 | 49e4f1539b99 | archive 复用自 20261225-215445-a6afbd38（保留原采集时间 2026-12-25T21:55:32+08:00）；archive… |
| baostock_free.baostock_kdata_3q | worker_failed | — | 0 | —~— | 截断/分页上限；archive 复用 | 79c6d4841790 | 网络接收错误。 |
| akshare_wrapper.akshare_meta_sig | ok | — | 5 | —~— | archive 复用 | 0a505e0f01c9 | archive 复用自 20261225-215445-a6afbd38（保留原采集时间 2026-12-25T21:58:32+08:00）；archive… |
| akshare_wrapper.akshare_pypi_latest | ok | 200 | 1 | —~— | archive 复用 | df786ef055ee | archive 复用自 20261225-215445-a6afbd38（保留原采集时间 2026-12-25T21:58:36+08:00）；archive… |
| akshare_wrapper.akshare_etf_call | worker_failed | — | 0 | —~— | archive 复用 | b74fc56ed405 | HTTPSConnectionPool(host='push2his.eastmoney.com', port=443): Max retries excee… |
| sge_gold.sge_daily_1224 | ok | 200 | 17 | 表内日期数 1 | archive 复用 | 507eb49b8573 | archive 复用自 20261225-215445-a6afbd38（保留原采集时间 2026-12-25T21:58:46+08:00）；archive… |
| sge_gold.sge_range_202612 | ok | 200 | 20 | 表内日期数 2 | archive 复用 | ed6b7fdc3eb0 | archive 复用自 20261225-215445-a6afbd38（保留原采集时间 2026-12-25T21:58:49+08:00）；archive… |
| cfets_official.cfets_ccpr | ok | 200 | 5/5 | 2025-12-01~2025-12-05 | archive 复用 | ec4cfc0f27dc | archive 复用自 20261225-215445-a6afbd38（保留原采集时间 2026-12-25T21:58:49+08:00）；archive… |
| cfets_official.cfets_shibor | ok | 200 | 5/5 | 2025-12-01~2025-12-05 | archive 复用 | d8d5070d8f07 | archive 复用自 20261225-215445-a6afbd38（保留原采集时间 2026-12-25T21:58:51+08:00）；archive… |
| chinabond_official.chinabond_yield_main | ok | 200 | 1 | —~— | archive 复用 | 743f3aebbf42 | archive 复用自 20261225-215445-a6afbd38（保留原采集时间 2026-12-25T21:58:52+08:00）；archive… |
| chinabond_official.chinabond_home | ok | 200 | 1 | —~— | archive 复用 | 705f1441699b | archive 复用自 20261225-215445-a6afbd38（保留原采集时间 2026-12-25T21:58:55+08:00）；archive… |
| stats_gov.stats_release_schedule | ok | 200 | 1 | —~— | archive 复用 | 7afa4dca4288 | archive 复用自 20261225-215445-a6afbd38（保留原采集时间 2026-12-25T21:58:56+08:00）；archive… |
| pbc_gov.pbc_credit_list | ok | 200 | 1 | 2025-10-31~2026-12-14 | archive 复用 | 0a7d7b915251 | archive 复用自 20261225-215445-a6afbd38（保留原采集时间 2026-12-25T21:58:57+08:00）；archive… |
| fred_rates.dgs10_csv | network_error | — | 0 | —~— | archive 复用 | — | ProxyError: HTTPSConnectionPool(host='fred.stlouisfed.org', port=443): Max retr… |
| fred_rates.dgs10_notes | circuit_open_skipped | — | 0 | —~— | archive 复用 | — | 同源熔断已触发，未发出请求 |
| fred_rates.dexchus_csv | circuit_open_skipped | — | 0 | —~— | archive 复用 | — | 同源熔断已触发，未发出请求 |
| fred_moodys.baa10y_csv | circuit_open_skipped | — | 0 | —~— | archive 复用 | — | 同源熔断已触发，未发出请求 |
| fred_moodys.baa10y_notes | circuit_open_skipped | — | 0 | —~— | archive 复用 | — | 同源熔断已触发，未发出请求 |
| fred_moodys.alfred_baa10y_page | network_error | — | 0 | —~— | archive 复用 | — | ProxyError: HTTPSConnectionPool(host='alfred.stlouisfed.org', port=443): Max re… |
| fred_ice.ice_hy_csv | circuit_open_skipped | — | 0 | —~— | archive 复用 | — | 同源熔断已触发，未发出请求 |
| fred_ice.ice_hy_notes | circuit_open_skipped | — | 0 | —~— | archive 复用 | — | 同源熔断已触发，未发出请求 |
| fred_cboe.vix_csv | circuit_open_skipped | — | 0 | —~— | archive 复用 | — | 同源熔断已触发，未发出请求 |
| fred_cboe.vix_notes | circuit_open_skipped | — | 0 | —~— | archive 复用 | — | 同源熔断已触发，未发出请求 |
| fred_api.fred_obs_baa10y | ok | 200 | 10690/10690 | 1986-01-02~2026-12-23 | 全量深度达标 | 0652f7406d32 |  |
| fred_api.fred_vintages_baa10y | ok | 200 | 3027 | 2014-01-27~2026-12-24 | — | c337ab15cea1 |  |
| fred_api.fred_dgs10_vintage_window | ok | 200 | 5 | 2026-01-05~2026-01-09 | — | b0a39b8e5af0 |  |
| fred_api.fred_indpro_revisions | ok | 200 | 6/6 | 2025-01-01~2025-06-01 | — | 86952402448c |  |
| us_treasury.treasury_2026_csv | ok | 200 | 246 | 2026-01-02~2026-12-24 | archive 复用 | 55fe5052bd68 | archive 复用自 20261225-215445-a6afbd38（保留原采集时间 2026-12-25T21:59:32+08:00）；archive… |
| tushare_free.tushare_anon_reject | expected_rejection | 200 | 0 | —~— | archive 复用 | fb791f8d8be3 | archive 复用自 20261225-215445-a6afbd38（保留原采集时间 2026-12-25T21:59:33+08:00）；archive… |
| tushare_free.tushare_token_index_daily | pending_key | — | 0 | —~— | archive 复用 | — | 未联网（pending_key）：需在 .env 配置 TUSHARE_TOKEN 后加 --with-keys --sources <source_id> … |
| tushare_free.tushare_token_fund_daily | pending_key | — | 0 | —~— | archive 复用 | — | 未联网（pending_key）：需在 .env 配置 TUSHARE_TOKEN 后加 --with-keys --sources <source_id> … |
| stooq.stooq_qqq_csv | anti_bot_blocked | 200 | 0 | —~— | archive 复用 | 9a0648837536 | archive 复用自 20261225-215445-a6afbd38（保留原采集时间 2026-12-25T21:59:35+08:00）；archive… |
| yahoo_finance.yahoo_qqq_chart | ok | 200 | 247 | 2026-01-02~2026-12-24 | archive 复用 | b594497c9ad4 | archive 复用自 20261225-215445-a6afbd38（保留原采集时间 2026-12-25T21:59:37+08:00）；archive… |
| cninfo_official.cninfo_etf_ann_5 | ok | 200 | 5/35 | 2026-12-22~2026-12-25 | 截断/分页上限；archive 复用 | 0b94eed6d628 | archive 复用自 20261225-215445-a6afbd38（保留原采集时间 2026-12-25T21:59:37+08:00）；archive… |
| cninfo_official.cninfo_pagesize_cap | ok | 200 | 30/1571 | 2025-12-31~2025-12-31 | 截断/分页上限；archive 复用 | f3e66695fa2a | archive 复用自 20261225-215445-a6afbd38（保留原采集时间 2026-12-25T21:59:39+08:00）；archive… |

<!-- AUTO-PROBE:PROBE_RESULTS:END -->

## 7. 专题实证：围绕"数据四问"核对来源、对应时间、可知时刻与修订

以下按实测证据归纳每类数据在四个问题上的具体表现与已踩到的静默失败模式（详细行数与哈希见上方 `PROBE_RESULTS` 表）。

### 数据四问能力对照小结（基于上文实测与官方规则）

1. **Q1 数据来自哪里**：行情中心已有 `sources(url,captured,state,sha256,attempts)` 与 `bars.price_source/volume_source/amount_source`；本次注册表进一步引入 `agency`（生产/集团机构）与 `upstream_note`（上游来源），避免把同集团多接口或"聚合渠道 vs 上游"误算成多票。
2. **Q2 数据对应什么时间**：日线有 `day`、公司行动有 `record_day/effective/pay_day`；但行情中心 `actions` 未存公告披露日，P1/P2 宏观与持仓还缺 `period_end`（如报告期 2025-03-31）字段。深交所 ETF 规模页已实测"元数据日期 vs 表头内嵌规模日期"不一致（见上方实测表），说明 Q2 不能只看网页标题日期。
3. **Q3 当时什么时候才能知道（`available_at` / `announced_at`）**：这是当前 MS 最薄弱的一问——实验库只有硬编码 `assumed_available_at = day 18:00`（且 `inputs()` 查询不读它），行情中心只有采集时间 `captured` 没有行级 `available_at`。本次实测进一步发现：
   - 上交所两融日期参数必须 `yyyyMMdd`，错误格式返回 HTTP 200 假空表；
   - 巨潮 `announcementTime` 实测为北京时间 `00:00:00` 的日期级毫秒戳，并非精确盘中发布时间；
   - FRED 序列观测日 D 常在美中/美东时间 D+1 下午才更新（对应北京 D+2 清晨），北京 D 日 18:00 的决策时点绝不能直接用 D 日海外宏观观测。
4. **Q4 后来有没有被修改过（vintage）**：两库文件/批次层不可变做得很好（原始 blob 哈希、不可覆盖 release、`content_hash`），但单库内主键是 `(ticker, day)`，只存最终一版值，无 `revision_seq`/`superseded_at` 或 as-of 查询。免费渠道中：
   - **ALFRED**（FRED 配套）原生提供 `realtime_start/realtime_end` 与 `vintagedates`（端点无下划线）+ `output_type` 版本查询：本轮免费 key 已实测可用（API 主机 `api.stlouisfed.org` 正常连通），但实测发现 **`BAA10Y` 版本覆盖起点仅 `2014-01-27`**（远晚于 1986 观测起点），且 `output_type=3` 返回稀疏宽表、`INDPRO` 同月值被下修约 3.26%，M2 必须登记 `vintage_coverage_start` 并按版本列逐行入库；
   - **前复权价**（东财 `fqt=1`、腾讯 `qfq`）会随未来分红重写历史价格（上方复权对比实测已给出具体差异比例），属于典型的非 PIT 数据；
   - 中证 `index-perf` 对非交易日起始日返回"休市日日期 + 次交易日复制值"的伪首行（上方样本可见），虽非"修订"但同属静默数据污染。

## 8. M2 本地数据库需求与独立验收清单（M1 制定的 M2 实施基线）

> 原则：不改 `ms/quotes/` 现有 8 表和 VOL20-v1 库结构；M2 另起新库（新 schema 版本），复用不可变原始 blob 归档思想。
>
> **状态更新（2026-12-25）**：本节十组要求已在独立新包 `ms/pit/` 与新库 schema v1 上实施并通过离线验收与跨解释器重建比对，详见 [pit-protocol.md](pit-protocol.md)（当前发布批次与实测边界见其第 8 节）。

1. **三时间 + 依据字段分离**
   - 字段：`effective_day`（或 `period_end` 数据对应日/报告期末）、`announced_at`（官方首次披露时间，带时区偏移或显式 `utc_offset_minutes`）、`available_at`（最早可用于决策的时刻，带时区）、`captured_at`（本机采集时间），另存 `availability_basis`（`official_release | exchange_rule | conservative_rule | first_seen_only`）。
   - 规则：只有 `captured_at` 而查不到历史披露时刻的数据，禁止用 `captured_at` 回填冒充历史 `available_at`；只能标 `first_seen_only` 用于前瞻归档或显式标 `conservative_rule` 后按保守上界使用。
   - **验收**：`period_end=2025-09-30`、`announced_at=2025-10-25T10:00:00+08:00` 的持仓，在 `query_as_of(known_at='2025-10-01T18:00:00+08:00')` 返回 **0 行**，在 10-25 公告时刻之后返回且携带 `available_at`。
2. **公司行动公告日证据链**
   - 新表 `corporate_actions`：`ticker, kind, announced_at, announcement_url, announcement_sha256, record_day, ex_day, pay_day, cash_per_share, ratio, source_id, agency`，唯一约束含 `revision_seq`。
   - 主源：巨潮公告 `adjunctUrl`（PDF 存本机并记 SHA-256）+ 基金管理人官网公告 PDF + 交易所公告；天天基金 `fundf10` 现金推算仅作金额交叉核对，不作 `announced_at` 主源。
   - **验收**：510050、510500、518880 抽样全部分红/折算记录有 PDF URL 和哈希，`announced_at <= ex_day` 开盘前合理窗口（晚于则阻断并人工复核）；无公告日证据的记录不进入默认 PIT 收益链。
3. **行级 append-only vintage 与强制 as-of 查询**
   - 禁止 `INSERT OR REPLACE` 覆盖历史值；用 `revision_seq`（或 `realtime_start/realtime_end`）+ `available_at` + 本机发现时间 `superseded_at` 记录每次修订。
   - 研究/回测代码**唯一读取入口** `query_as_of(..., known_at)` 强制传 `known_at`（不传 `known_at` 直接报错，禁止默认取当前时间），过滤条件同时含 `available_at <= known_at` 与版本生效区间。
   - **验收**：同一有效日先存 `10.0` 后存修订 `10.5`，在两版本 `available_at` 之间查询得 `10.0`、之后查询得 `10.5`，且两条记录都保留；ALFRED `realtime_start` 可映射入库。
4. **跨市场时区与节假日对齐**
   - 存原始当地日期 + `utc_offset_minutes`（或经测试可用的 `zoneinfo`，Windows 无 `tzdata` 包时需先验证）。实测换算规则：北京时间 = 美中时间 `+14h`（冬令时 CST, UTC−6）或 `+13h`（夏令时 CDT, UTC−5）；美东时间 `+13h`（冬）或 `+12h`（夏）。
   - 规则：北京交易日 D 18:00 生成信号时，逐行按 `available_at <= known_at` 过滤（对 FRED `BAA10Y` 等 D+1 午后更新序列，北京 D 18:00 只能用美国 **D−2** 日观测值，具体以逐行 `available_at` 计算为准）。美股休市而 A 股开市（如 2026-12-25 圣诞）只允许用最后已知值并记录滞后天数，绝不插值或用未来值填补。
   - **验收**：用实测 `BAA10Y` 更新时间构造北京时间 `05:00`（冬令时不可用 D 日值）与 `07:00`（可用 D 日值）边界断言；用 2026-12-25 美股休市日断言不引用 12-26 才发布的数据。
5. **停牌 `volume=0` 行分层（兼容 BaoStock 与日历缺口区分）**
   - 新库原始层 `raw_bars` 允许 `volume=0 AND amount=0` 配 `trade_status`（`normal | halt | unknown`），CHECK 约束为 `volume>=0 AND amount>=0`；研究视图 `tradable_bars` 只含可交易行。收益链估值对停牌日沿用上一已知收盘价但**禁止当日成交**。
   - **验收**：BaoStock `volume='0'` 且 `tradestatus='0'` 的样本完整入库且标 `halt`，与"日历非交易日"和"来源漏数"三类情况分开计数；质量报告同时给出日历覆盖率与可交易覆盖率。
6. **指数基日/发布日、行业分类版本与成分 vintage**
   - 元表字段：`base_day`（基日）、`publish_day`（发布日）、`classification_scheme`（`CSI` / `SW2021` / `SW2014` / `CNI`）、`scheme_effective_day`；默认 PIT 查询屏蔽或显式拒绝 `day < publish_day` 的回溯点位（除非登记时显式声明研究仅检验指数历史回溯性质）。
   - 成分/行业归属表带 `announced_at` 和分类版本号，禁止用今天的成分和行业分类回填历史。
   - **验收**：科创50（`basicDate=2019-12-31`, `publishDate=2020-07-23`）在 `2020-01-15` 默认 PIT 可交易指数查询返回不可用（或 `backfilled=True` 且回测默认拒绝），`2020-07-23` 起正常返回；申万分类切换日有显式版本边界。
7. **原始价 + 事件驱动复权与单位标准化**
   - 只持久化原始不复权价 + 公司行动事件，复权因子按查询 `known_at` 动态计算（不使用落库的 `fqt=1` 静态前复权价）。`volume` 统一股/份、`amount` 统一元：东财 `volume` 为手（×100）、上交所 ETF 份额 `TOT_VOL` 为万份（×10,000）、深交所 `cols`/`data` 数值字符串先去千分位逗号再转换；ETF 指数成交量注意区分"成分股成交量 vs 全板块成交量"。
   - **验收**：新增一次未来分红后，旧 `known_at` 的历史复权因子不变，新 `known_at` 按 `(close*ratio+cash)/prev_close` 更新而原始价不变；手/股/万份换算经过双源重叠日单位比例校验（`unit_scale_hint`）。
8. **静默失败防御（M1 实测陷阱汇总入库规则）**
   - HTTP 200 不等于成功：检查业务信封（东财 `rc`/`data` 非空、Tushare `code==0`、CFETS `head.rep_code=='200'`、反爬挑战 HTML 关键词）。
   - 日期格式校验：非交易日日期伪行（如中证 `20050101`）必须落入隔离/拦截，不进正式收益链；空结果与"参数写错导致的假空"分开（如两融 `yyyy-MM-dd` 返回 `total=0` 要判参数异常而非"当日无两融"）。
   - 分页核对：任何标称"全市场/全量"的拉取必须比较返回总条数与 `total/recordcount`，或达到 `page_size` 时显式声明"单页样本"而非"全量"。
   - **验收**：注入上述 4 类模拟响应（已在 `tests/test_probe.py` 覆盖），全部按预期拦截且不污染正式表。
9. **可追溯与离线重建**
   - 原始响应按 SHA-256 存 `blobs/`，manifest 记 `registry_sha256`、代码 commit、脱敏 URL、字节数、`captured_at`；独立审计票数按 `agency` 去重；离线临时目录 rebuild 逐行一致，`PRAGMA integrity_check` 与 `foreign_key_check` 通过。

10. **ALFRED / FRED 专用接入规范（免费 key 实测固化）**
   - 鉴权与端点：v1 接口 `https://api.stlouisfed.org/fred/...` 必须传 `api_key` 查询参数（严禁明文写入日志/数据库/报告，落盘 URL 一律 `api_key=REDACTED`）；版本日期端点为 `/fred/series/vintagedates`（无下划线）。
   - 维度区分：`observation_start/end` 过滤数据对应日期，`realtime_start/end` 过滤版本适用期间；**默认 `realtime_start=今天` 只返回当前版本**，回测读取必须走本库 `query_as_of(known_at)`，不得直接拿 API 默认响应当 PIT 数据。
   - `output_type` 与解析：入库采集用 `output_type=2`（全量版本）或 `3`（增量修订，稀疏宽表列 `<SERIES>_<vintage_date>`，行内某 vintage 列缺失表示该版本未修订该值而非值为空），解析后统一转为 `(series_id, effective_day, revision_seq, value, vintage_day, available_at, captured_at)` 行式存储；禁止用 `output_type=1` 宽 `realtime` 窗口拉取结果充当修订历史，也禁止把 `output_type=4`（仅首发）当最新版。`units` 固定 `lin`（原始水平值），不把 `pch`/`pc1` 等变换结果当原始利率/利差。`value == "."` 存为 NULL 并保留原始标记，严禁填 0。
   - `vintage_coverage_start` 与精确可用时刻：`sources`/`series_meta` 表按序列记录 `vintagedates` 最小日期（如 `BAA10Y` = `2014-01-27`）；`known_at` 早于 `vintage_coverage_start` 的历史查询必须标注 `vintage_unverified=True`（或拒绝作为严格 PIT 样本）。ALFRED `vintage_date` 是美中部时区的**日期粒度**标签，不等于午夜 00:00 已知：对 `BAA10Y` 这类有官方 `16:03 America/Chicago` 更新规律的序列，用 `zoneinfo`（Windows 若缺 tzdata 则用固定经测试的 UTC−5/UTC−6 偏移表）换算 `available_at = vintage_date 当日 16:03 America/Chicago`（与官方 `Last Updated` 对齐），`availability_basis` 记 `official_release` 或 `conservative_rule`（保守上界取该时刻而非提前）。DGS10 实测窄窗口返回的 `realtime_start=2026-02-02` 对应窗口起始日，不可把窗口起始日误当每条观测的精确发布时间，需用 `vintagedates` 精确到单版本日。
   - **验收**：`known_at='2026-12-25T05:00:00+08:00'` 查 `BAA10Y` 最新可见观测为 `2026-12-22`（`1.58`），`known_at='2026-12-25T07:00:00+08:00'`（此时美中部 12-24 16:03 已过，对应北京 06:03）可查见 `2026-12-23`（`1.58`）；`INDPRO` `2025-01-01` 在 `known_at` 对应美中部 `2025-03-20` 12:00 返回 `103.435`、在 `2025-12-01` 返回 `100.0647`，两条 vintage 均保留；`"."` 行转为缺失计数且不进入均值计算。

## 9. 首批候选标的池事前筛选规则（先锁规则，再看收益）

> 防止重演旧项目"496 个行业挑 16 个合格历史"的选择偏差。以下规则为**事前约束**，具体截面日期 T 在 M2 研究登记时写死（例如开发段起点前一个交易日），筛选只用 `available_at <= T` 已知的信息。

- **类别边界（不扩张）**：主池只包含方针实验 B 指定的 5 类资产——宽基、科技/成长、消费、医药、黄金；信用利差支线若单独登记，另加境内可交易的纳指 QDII ETF 作为观察对象，不混入同一横截面动量排序或明确单列分组。
- **量化门槛（在截面 T 判定）**：在 T 日前已上市满 ≥ 3 年（≥750 个交易日）；T 前 60 个交易日日均成交额 ≥ 5,000 万元；T 前最近一期**已披露**规模（`available_at <= T`）≥ 2 亿元。
- **去重与指数发布日约束**：跟踪同一指数的多只 ETF 只保留 T 日满足条件中成交额最高者 1 只，避免同一指数重复计票；对应指数的官方 `publish_day` 必须早于回测信号起点（或标的仅从上市且满足流动性门槛后的日期入池，不回溯指数基日段）。
- **报告中的代码身份**：本报告和注册表里出现的消费/医药/科技/黄金 ETF 代码（如 `512010`、候选观察中的消费/科技 ETF 与 `518880`、`513100` 等）只叫**"候选观察名单"**，尚未在正式库完成 T 日门槛核验，不等于无偏入选池。
- **幸存者偏差披露**：若用"今天仍存续的 ETF 名单"回溯筛选，未包含已清盘基金，结论不可外推全部历史基金；M2 应使用含后续清盘基金的历史名录做稳健性核对。
- **推进铁律**：先证明实验 A / B / C 中**至少一个**在统一成本与样本外切分下存在可重复优势，再扩大标的与模型规模；模型竞争按方针 P0（简单规则、逻辑回归、EWMA）→ P1（LightGBM 等）→ P2（时序深度模型/LLM 非结构化）推进。

## 10. M1 里程碑独立验收自评

按批准的 M1 计划，6 项独立验收门全部通过（命令均在 MS 根目录实测执行）：

| 验收项 | 验收标准 | 实测结果与命令 | 结论 |
|---|---|---|---|
| 1. 注册表与代码测试 | `ms.probe validate` 通过；全套单测通过（原 66 + 新增 ≥24）；WorkBuddy Python 3.13 下 `tests.test_probe` 也通过 | `py -3.14 -X utf8 -m ms.probe validate` 通过（38 来源 / 67 probe）；`py -3.14 -X utf8 -m unittest discover -s tests` 运行 **98** 个测试全部 OK（原 66 + 新增 `tests/test_probe.py` **32** 个，含 `key_in_query` 防泄漏与 `.env` 隔离）；内置 Python 3.13.14 下 `python -X utf8 -m unittest tests.test_probe` **32 个 OK** | **通过** |
| 2. 调研覆盖完整与诚实证据 | 商业 doc-only 覆盖 Wind、iFinD、Choice、Tushare 各档/独立权限、JQData、RQData、商业 API（EasyTick/掘金）、QMT/PTrade、商业新闻公告与 ICE 许可共 9 类且有官方 URL+核查日；免费实测覆盖 P0、P1、P2 穿透/公告样本；非 key 源已发出或留诚实失败证据；`pending_key` 单列 | 11 个 `survey_only` 来源全部带官方 URL、证据与 `checked_at=2026-12-25`（另含 pytdx 低优先级不推荐项）；P0（行情/日历/复权/指数/ETF 净值）、P1（宽度/份额/两融/国内利率汇率信用利差/海外利率信用利差 VIX 汇率/黄金/QDII）与 P2（持仓穿透/巨潮公告）均有实测或明确拦截/失败记录。代理断连（EM `push2his`、FRED/ALFRED）、SSL 间歇抖动（申万）、反爬 PoW（Stooq）、BaoStock 长历史超时与短窗口成功诊断均如实写明证据等级，未隐瞒或把未测说成测过。FRED API 4 项 `pending_key` 已在用户提供免费 key 后补测全部转为 `ok`（`api.stlouisfed.org` 可达），仅剩 Tushare 2 项可选 `pending_key` 单列 | **通过** |
| 3. 离线可复现与原文一致 | 双解释器 `verify` 与 `render --check` 退出码 0；`docs/charter.md` 为用户方针逐字原文 | `py -3.14` 与内置 `python`（3.13）下 `verify --batch 20261225-223339-5f460aeb --doc docs/m1-data-sources.md` 与 `render --check` 全部通过；`charter.md` 从对话原文逐字复制（十章齐全、代码块成对），文首元信息明确原文不修改规则 | **通过** |
| 4. 既有资产零改动 | `ms verify`、`ms replay`、`ms.quotes verify` 全过；锁定与正式库代码零修改 | `py -3.14 -X utf8 -m ms verify`、`ms replay`（验证段仍为 52 期 5 事件、Brier 0.099661 vs 0.102066、未通过验证、封存段未评分）与 `ms.quotes verify`（38,634 行）全部通过；`git diff --name-only` 不含任何禁改文件（`ms/experiment.py`、`docs/protocol.md`、`configs/vol20-v1.json`、`ms/run.py`、`ms/warehouse.py`、`ms/sources.py`、`ms/market.py`、`ms/quotes/**`、`docs/sources.md`、`requirements.txt`、`.gitignore`、原测试文件） | **通过** |
| 5. 公开 GitHub 卫生与密钥安全 | `git ls-files` 无 `data/`、`runs/`、`.env`、`*.sqlite*`、探测 `blobs/`；待提交文件无密钥值与 token 串；新文档相对链接有效 | 提交前脚本扫描全部 `git ls-files` 与显式暂存文件：0 个数据/缓存/原始 blob 路径；对当前环境变量（长度 ≥8 的 `*_API_KEY`/`*_TOKEN` 等）及 `token=`/`api_key=` 模式扫描 0 命中；新文档内指向仓库文件的相对链接全部存在（本机 `data/` 路径均以行内代码形式说明而非链接） | **通过** |
| 6. 里程碑验收结论与下一步 | 明确给出能研究什么、不能研究什么及 M2 前置清单 | 第 2 节给出四项市场边界与候选池事前规则，第 8 节给出 9 组可测试的 M2 验收清单；**M1 通过验收，可以进入 M2（PIT 元数据底座 + 行业/黄金 ETF 补数包）登记实施** | **通过** |

## 11. 免费 Key 补测状态与可选后续补测

- **FRED API key（已配置并完成补测）**：用户提供的免费 FRED API key 已保存在本机 gitignored 的 `.env`（`FRED_API_KEY=...`），从未写入 Git、报告或 manifest。补测合并批次 **`20261225-223339-5f460aeb`** 中 `fred_api` 的 4 个 probe 全部 `ok`（详见第 2、5、8 节的 ALFRED 实测结论）。安全提醒：API key 属于凭证，今后请勿在公开聊天、Issue 或截图中明文发送；如怀疑泄露，可在 `https://fredaccount.stlouisfed.org` 后台免费重置。
- **Tushare token（可选，不影响 M1 验收）**：仍有 `tushare_free` 的 2 个带 token 探测项为 `pending_key`（免费 120 积分档本身调不动 `fund_daily` 等付费接口，预期结果为权限拒绝而非数据可用）。如后续要补测：在 `.env` 追加 `TUSHARE_TOKEN=...` 后运行：

```powershell
py -3.14 -X utf8 -m ms.probe run --with-keys --sources tushare_free --reuse-from 20261225-223339-5f460aeb --max-requests 150
py -3.14 -X utf8 -m ms.probe render --batch <新批次号> --doc docs/m1-data-sources.md
py -3.14 -X utf8 -m ms.probe verify --batch <新批次号> --doc docs/m1-data-sources.md
python -X utf8 -m ms.probe verify --batch <新批次号> --doc docs/m1-data-sources.md
```

> 注意：`--reuse-from` 按当前注册表逐条比对 `spec_sha256` 并离线核对旧批次原始 blob 的 SHA-256；规格未变的非选中项（或已 `ok` 的免 key 项）以 `archive` 带入新批次并保留原 `captured_at`。带 `--with-keys` 时，选中源中声明 `key_env` 的 probe 会重新实发请求以取得该 key 的真实权限证据。FRED 网页/CSV 主机（`fred.stlouisfed.org` / `alfred.stlouisfed.org`）在本机代理下仍断连，免 key CSV 项需在可直连该域名的网络下另跑；API 主机 `api.stlouisfed.org` 在本机已正常连通。
