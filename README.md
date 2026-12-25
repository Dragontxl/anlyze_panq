# 盘前纪要自动生成

北京时间周一至周五 08:10 自动抓取多家财经信源 → Agnes AI 跨源去重 → 结合近 20 交易日活跃板块/个股 → 生成 `{YYYYMMDD}_analyz_panq.txt`，全程产物落盘 Cloudflare R2。

## 流程概览

1. 计算日期（Asia/Shanghai）。访问东方财富财经早餐列表，若无「东方财富财经早餐 m月dd日」则判定非交易日，`exit 0` 正常退出。
2. 多源抓取（落盘 `pqian/raw/<YYYYMMDD>/`）：
   - 东方财富财经早餐正文
   - 财联社【早报】正文
   - 第一财经「盘前必读」正文
   - 同花顺早盘正文
   - 同花顺 7×24 快讯（当日 00:00 ~ now）
3. Agnes AI 跨源去重（事件级，仅保留首个信源）→ `pqian/dedup/<YYYYMMDD>/news_dedup.json`
4. **新闻重要性打分**（`src/importance.py`）：按跨源印证、信源层级、版面位置、主体层级、影响范围、市场反应、产业链宽度给每条事件打分并降序排列，分数与命中信号写回 `news_dedup.json`
5. 从 R2 `boardstidui/` 列举近 20 个交易日 `{YYYYMMDD}_boards_tidui.xlsx` 合并 → `boardstidui/boards_tidui_20.xlsx` + `boards_tidui_20.json`
6. Agnes AI 依据 `templates/example_panq.txt` 模板生成 `pqian/<YYYYMMDD>_analyz_panq.txt`
7. 全部产物上传 R2（`ashare` 桶）

## 预警机制

- 同花顺 7×24 接口失效（非 200 / JSON 解析失败 / 连续空页 / `code != "200"`）→ 发邮件告警至 `ALERT_TO`，**不在纪要标注**，不阻塞其它源。
- 任意单源抓取失败 → 同样发邮件告警，**不在纪要标注**。
- 流程致命失败 → 发邮件告警并 `exit 1`。

## 超时与容错

模型调用是整条流水线最容易挂死的一环，目前有三层防护：

| 层级 | 机制 | 默认值 | 可调环境变量 |
|---|---|---|---|
| 单次请求 | `google-genai` 显式 `HttpOptions.timeout`（不设时 httpx 为 `None`，读操作永不超时） | 180000 ms | `GEMINI_TIMEOUT_MS` |
| 一次生成 | 墙钟硬超时（Unix 主线程 `SIGALRM`），超时抛 `ModelTimeout` 并直接降级 | 480 s | `MODEL_CALL_BUDGET_SEC` |
| 结构化 JSON（去重） | 同上，覆盖自我修复/跨模型重试全过程 | 600 s | `MODEL_JSON_BUDGET_SEC` |

- 超时/连接挂死**不再重试**，立即回退 Agnes hub；Agnes 也失败则去重走启发式降级（按信源保留），保证产物必定落盘。
- 去重结果事件数低于 `DEDUP_MIN_EVENTS`（默认 10，可调）判定为模型降级输出，自动改用启发式降级，避免 8 万字符素材只回吐 1 条新闻。
- SMTP 发送带 `timeout`（默认 15 s，`ALERT_SMTP_TIMEOUT`），告警不会拖住进程退出。
- workflow 设置 `PYTHONUNBUFFERED=1` 且用 `python -u` 运行：日志实时刷出，任务被强杀时不会丢缓冲区（2026-11-13 故障即因此无法定位）。

## 负面事件的结论口径

盘前消息对某个主体是负面时，结论不能顺着「利好 → 关注概念股」的模板走，`generate.py` 用提示词硬规则 + 生成后校验（`_check_direction_consistency`）双保险：

| 事件性质 | 判定样例 | 个股表 | 是否推对手 |
|---|---|---|---|
| 主体特有负面 | 被查、停产、召回、退单、制裁、CEO 辞职、造假 | 「风险敞口」+「替代逻辑」两张表 | 推：对手/替代方是反向机会，缺失时补一行「替代方向：…（未匹配到可验证标的）」 |
| 行业共性负面 | 需求下滑、价格战、产能过剩、库存高企、监管收紧、关税 | 仅「风险敞口」一张表，依据里的「受益/关注」措辞自动改为承压措辞 | 不推：同业一起承压 |
| 利好 / 中性 | 订单增长、中标、政策支持 | 「关注逻辑」 | 不涉及 |

- 方向由事件性质决定：正文出现辞职/立案/减持等风险词却标「利好」→ 纠正为「一般利空」；立案/处罚/造假等强负面标「中性」→ 纠正为「中性偏空」。
- 承压方取「个股关联池」的 strong-entity/strong-loc；受益方优先取「同板块对手候选」（板块梯队中与主体无强关联关系的个股），并须写明替代依据。
- 与本条主题无关的个股行、风险提示行会被删除（例如英伟达段混入「AI医疗」「机器狗」）。
- 提示词同时提供「同板块对手候选」数据块，避免模型凭空回忆竞争对手。

## 公告四分类、异动证伪与关联标的

- **公告四分类**（`src/announcements.py`）：公告抓取后按 `公告类型` + `公告标题` 程序化分为「日常公告 / 停复牌 / 地雷阵 / 异动公告」，滤除法律意见书/会议通知/制度文件等噪音；同公司同分类择优去重，按分类配额送入提示词。第三段固定输出四分类（`公司：一句话事件`），生成后再做公司名溯源校验与缺类确定性补全。
- **异动公告要点与证伪**：`poster.py` 对异动公告额外抓取公告正文，抽取「不涉及 / 无收入 / 占比极低」等澄清句写入 `公告摘要`。生成前先把被证伪个股从强关联池/板块梯队候选中剔除；生成后再校验第二段个股表与「关联标的」，命中则移除并降级到该条目的 `⚠️ 风险提示`。
- **关联标的**：二段每条事件下由程序自动追加「关联标的：…」一行（最多 8 只），候选只取自异动原因库（reason/labels）与板块梯队（最近 5 个交易日，按 sector/limit_up_reason 匹配），不交给模型自由发挥。大概念（如「人工智能」）只确定候选池；程序再从候选原因中抽取子概念方向（如 AIGC / AI4S / AI智能体 / AI安全），与事件标题/正文比对后加权，方向命中优先且多个方向轮流覆盖，不足名额才用大概念候选兜底。
- **方向优先提示词与表格兜底**：生成前把最近 5 个交易日中子概念方向命中当日新闻的板块梯队记录标注 `direction_match=true` / `direction` 并排在同板块最前，配合提示词的「板块子概念方向规则」，要求事件个股表优先列同方向股、`关注逻辑` 写对应子方向，禁止只按连板高度罗列同大概念下方向不符的股票。生成后 `_align_tables_with_directions` 再做兜底：利好/中性事件若存在方向匹配候选，保留方向一致行、删除方向不符行，并用有近期涨停记录或强关联池的方向候选补位（表格最多 8 只，无合适候选则删除空表），保证表格与关联标的同方向口径。

## 新闻重要性判别（`src/importance.py`）

去重只负责合并同一事件，**模型输出顺序不能当作重要性**。`importance.rank()` 对每条去重事件独立打分并降序排列，生成提示词、头条覆盖校验、补录兜底都以该排序为准：

| 信号 | 说明 | 分值 |
|---|---|---|
| 跨源印证 | 多家信源独立报道同一事件（标题实体片段匹配） | 每多 1 家 +8，上限 +24 |
| 信源层级 | 首个信源在早报体系中的位置（东财早餐 > 财联社 > 一财 > 同花顺早盘 > 7×24） | +1 ~ +6 |
| 版面位置 | 在权威早报中越靠前越重要 | 0 ~ +4 |
| 主体层级 | 宏观/监管 +10、全球龙头 +8、产业政策 +4、行业级 +3 | 见左 |
| 市场反应 | 含指数/商品涨跌 +6、具体涨跌幅 +2、金额 +2 | 0 ~ +10 |
| 产业链宽度 | 命中 A 股受益环节数量（`chain.py`） | 每环节 +2，上限 +8 |
| 负向信号 | 网传/传闻 -4、旧闻 -4、ST -6、单一个股 -3 | 见左 |

- `>=40` 为「核心」、`>=30` 为「重要」，其余「一般」；同时叠加相对排序：当日第 1 名至少「重要」，前 3 名至少「重要」。这样在信源缺失或标题被改写的交易日，仍能识别出当天最重要的几条。分数、排名与命中信号写入事件字段 `importance` / `importance_rank` / `importance_level` / `importance_reasons` / `sources_seen`。
- 打分只判断重要性，不判断利好/利空；方向仍由生成阶段按事件原文判定。
- 阈值集中在 `importance.CORE_SCORE` / `IMPORTANT_SCORE`，调参无需改 `generate.py`。

## 头条覆盖校验与兜底

去重只做事件级合并，不再丢弃事实：同一事件的后续硬数据（指数/期货/个股涨跌幅、金额、时间）会并入该事件的 `detail`，因此「公告 + 市场反应」会一起进入成稿素材。

生成阶段按**程序打分排序**做三层保障：

1. 提示词硬规则：重要性前 3 条必须各自单独成条，分数最高者为【事件1】；「核心」事件一条都不能漏；不得因 A 股无直接标的而降级。
2. 首版成稿若遗漏「核心」/「重要」事件（`_top_event_gaps` 返回 critical），带缺口清单让模型整篇重写一次（`temperature=0.1`），仅在缺口减少时采用。
3. 两版仍遗漏时，`_inject_missing_events` 按分数顺序把缺失事件补到「二、」顶部，正文只取该事件 `detail` 首句和程序判定的影响指数，并重新连续编号；命中产业链映射时附候选个股表。

生成后另有两道**只告警、不阻断**的自检（日志前缀 `[GEN][WARN]`）：

| 检查 | 触发条件 |
|---|---|
| 头条独立成条 | 重要性排序前 N 条（至少 5 条，并覆盖所有「核心」事件）未出现在「二、重大产业与政策」的条目标题里 |
| 美股写入 | 原始信源含 ≥2 个美股关键词（纳指/标普/道指/费半等），但「四、国际市场与商品」没有美股条目（`_ensure_us_section` 已先兜底，仍告警说明行情与信源都缺） |

## 第四段行情数据（`src/market.py`）

`market.py` 抓取「上一交易日市场数据」，作为「大势与宏观 / 国际市场与商品」的唯一真实行情来源：

| 数据 | 函数 | 来源 |
|---|---|---|
| A 股三大指数收盘 | `fetch_prev_indices` | 东财日 K |
| **隔夜美股三大指数收盘** | `fetch_prev_us_indices` | 东财日 K（`100.DJIA` 道指 / `100.NDX` 纳指 / `100.SPX` 标普500） |
| 亚太实时（日经225 / KOSPI） | `fetch_asia_open` | 东财实时接口 |
| 上一交易日收盘分析全文 | `fetch_prev_shpan` | `shpan/{YYYYMMDD}_analyz_shpan.txt` |

去重阶段常把「美股三大指数集体收涨」这类纯行情当噪音丢弃（它已不在 `news_dedup.json`），因此第四段不能依赖去重新闻。生成后有两道确定性兜底：

- `_ensure_asia_section`：第四段缺日韩 → 用实时行情补一条；
- `_ensure_us_section`：第四段缺美股 → 优先用「隔夜美股」结构化行情补，接口失败则回退到原始信源里的「美股三大指数」整句。

## 产业链映射（全球龙头事件）

`src/chain.py` 维护「新闻主体 → A 股受益环节」规则。当前内置：英伟达 / NVIDIA / 黄仁勋 / GB300 / B100 / B200 / Blackwell → 光模块、CPO、光通信、光芯片、光器件、铜缆、PCB、液冷（前两项为核心环节）。

- 候选股只从「异动原因库」里筛（必须命中环节关键词），带 `stock_code` / `reason` / `recent` / `high_end`，模型不得自行补充个股。
- 同一环节内按「代表股 → 环节优先级 → 高端产品（800G/1.6T/3.2T/CPO）→ 近期涨停」排序，最多 14 只核心 + 8 只跟随环节候选。
- 生成后 `_check_chain_coverage` 校验：正文完全没提核心环节，或提了环节却没用任何候选股 → `[GEN][WARN]`。
- 新增主题只需在 `CHAIN_RULES` 追加一条（`triggers` 用具体主体，避免「算力」这类泛词天天触发）。

## 部署

1. 将本仓库推送到 GitHub。
2. 在仓库 **Settings → Secrets and variables → Actions** 中配置以下 Secrets：

| Secret | 说明 |
|---|---|
| `AGNES_API_KEY` | Agnes AI Bearer Token |
| `AGNES_BASE_URL` | 可选，默认 `https://apihub.agnes-ai.com/v1` |
| `AGNES_MODEL` | 可选，默认 `agnes-2.5-flash` |
| `R2_ACCOUNT_ID` | R2 账户 ID |
| `R2_ACCESS_KEY_ID` | R2 访问密钥 ID |
| `R2_SECRET_ACCESS_KEY` | R2 私密密钥 |
| `R2_BUCKET_NAME` | 存储桶名（默认 `ashare`） |
| `ALERT_SMTP_HOST` | 告警 SMTP 主机（默认 `smtp.163.com`） |
| `ALERT_SMTP_PORT` | 告警 SMTP 端口（默认 `465`） |
| `ALERT_SMTP_USER` | 发件邮箱（如 `REDACTED`） |
| `ALERT_SMTP_PASS` | 发件邮箱 SMTP 授权码（非登录密码） |
| `ALERT_TO` | 告警收件人（如 `REDACTED`） |

3. GitHub Actions 已配置定时任务（UTC `10 0 * * 1-5`，即北京周一至周五 08:10）。也可在 Actions 页面手动 `Run workflow` 测试。

## 本地运行

```bash
pip install -r requirements.txt
export AGNES_API_KEY=... R2_ACCOUNT_ID=... R2_ACCESS_KEY_ID=... R2_SECRET_ACCESS_KEY=...
export ALERT_SMTP_USER=... ALERT_SMTP_PASS=... ALERT_TO=...
python src/main.py
```

## 目录结构

```
.github/workflows/daily_panq.yml
src/{config,date_utils,r2_client,alert,agnes,fetch,dedup,importance,boards,chain,announcements,generate,main}.py
templates/example_panq.txt
requirements.txt
```
