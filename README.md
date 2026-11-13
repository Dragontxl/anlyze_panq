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
4. 从 R2 `boardstidui/` 列举近 20 个交易日 `{YYYYMMDD}_boards_tidui.xlsx` 合并 → `boardstidui/boards_tidui_20.xlsx` + `boards_tidui_20.json`
5. Agnes AI 依据 `templates/example_panq.txt` 模板生成 `pqian/<YYYYMMDD>_analyz_panq.txt`
6. 全部产物上传 R2（`ashare` 桶）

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
- SMTP 发送带 `timeout`（默认 15 s，`ALERT_SMTP_TIMEOUT`），告警不会拖住进程退出。
- workflow 设置 `PYTHONUNBUFFERED=1` 且用 `python -u` 运行：日志实时刷出，任务被强杀时不会丢缓冲区（2026-11-13 故障即因此无法定位）。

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
src/{config,date_utils,r2_client,alert,agnes,fetch,dedup,boards,generate,main}.py
templates/example_panq.txt
requirements.txt
```
