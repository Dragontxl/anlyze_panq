"""配置与常量：全部凭据经环境变量（GitHub Secrets）注入，禁止硬编码。"""
import os


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


# ---------- Agnes AI ----------
AGNES_API_KEY = _env("AGNES_API_KEY")
AGNES_BASE_URL = _env("AGNES_BASE_URL", "https://apihub.agnes-ai.com/v1")
AGNES_MODEL = _env("AGNES_MODEL", "agnes-2.5-flash")
AGNES_TIMEOUT = int(_env("AGNES_TIMEOUT", "180"))

# ---------- Google Gemini（优先模型） ----------
GEMINI_API_KEY = _env("GEMINI_API_KEY")
GEMINI_MODEL = _env("GEMINI_MODEL", "gemini-3.6-flash")  # 请按实际可用模型名设置 Secret
GEMINI_BASE_URL = _env("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta")
# 单次 Gemini 请求超时（毫秒）。google-genai 默认 timeout=None，即永不超时，
# 上游连接挂死时会永久阻塞并拖到 GitHub Actions 的 job 超时。
GEMINI_TIMEOUT_MS = int(_env("GEMINI_TIMEOUT_MS", "180000") or 180000)

# ---------- 模型调用总时限（秒，墙钟硬超时） ----------
# 单次普通生成（如纪要正文）的总预算
MODEL_CALL_BUDGET_SEC = float(_env("MODEL_CALL_BUDGET_SEC", "480") or 480)
# 结构化 JSON 生成（去重）的总预算，含自我修复/跨模型重试
MODEL_JSON_BUDGET_SEC = float(_env("MODEL_JSON_BUDGET_SEC", "600") or 600)

# ---------- Cloudflare R2 ----------
R2_ACCOUNT_ID = _env("R2_ACCOUNT_ID")
R2_ACCESS_KEY_ID = _env("R2_ACCESS_KEY_ID")
R2_SECRET_ACCESS_KEY = _env("R2_SECRET_ACCESS_KEY")
R2_BUCKET_NAME = _env("R2_BUCKET_NAME", "ashare")
R2_ENDPOINT_URL = f"https://{R2_ACCOUNT_ID}.r2.cloudflarestorage.com"

# R2 路径前缀
BOARDSTIDUI_PREFIX = "boardstidui/"
PQIAN_PREFIX = "pqian/"
# 交易日标记：每个交易日写一个 {TRADING_DAY_PREFIX}{YYYYMMDD}.json，
# 客户端据此在 9:15 判定「今天是交易日」，无需直连行情 K 线。
# 非交易日不写（客户端按「无标记 = 非交易日」处理），由阿里云备份脚本兜底补写。
TRADING_DAY_PREFIX = "meta/trading-day/"
TRADING_DAY_CDN_BASE = "https://ashare.ldragon.xyz"
BOARDS_MERGE_COUNT = int(_env("BOARDS_MERGE_COUNT", "20"))
# 每个板块取跨交易日出现频次最高的活跃股上限（不足则取实际数量）
BOARDS_TOP_N = int(_env("BOARDS_TOP_N", "8"))
# 异动原因库（强关联个股池）
YD_REASON_KEY = "yd_reason/yd_reason.csv"
YD_POOL_MAX = int(_env("YD_POOL_MAX", "300"))
# 板块梯队「近期表现」仅保留最近 N 个交易日
BOARDS_RECENT_DAYS = int(_env("BOARDS_RECENT_DAYS", "5"))

# 去重阶段最多取多少条同花顺 7×24 快讯（越多单次模型调用越慢，超时风险越高）
DEDUP_MAX_7X24 = int(_env("DEDUP_MAX_7X24", "400"))

# 去重结果的事件数下限：低于该值视为模型降级/异常输出（如 8 万字符素材只回吐 1 条），
# 直接用启发式降级保住素材，避免整篇纪要只建立在 1 条新闻上
DEDUP_MIN_EVENTS = int(_env("DEDUP_MIN_EVENTS", "10"))

# ---------- 邮件告警 ----------
ALERT_SMTP_HOST = _env("ALERT_SMTP_HOST", "smtp.163.com")
ALERT_SMTP_PORT = int(_env("ALERT_SMTP_PORT", "465"))
ALERT_SMTP_USER = _env("ALERT_SMTP_USER", "REDACTED")
ALERT_SMTP_PASS = _env("ALERT_SMTP_PASS")
ALERT_TO = _env("ALERT_TO", "REDACTED")
# SMTP 连接/读写超时（秒），避免告警发送挂死拖住进程退出
ALERT_SMTP_TIMEOUT = int(_env("ALERT_SMTP_TIMEOUT", "15"))

# 同花顺 single_kline（公告日期判定）
THS_FUYAO_AUTH = _env("THS_FUYAO_AUTH", "")

# 同花顺 7×24 快讯接口
THS_7X24_URL = "https://news.10jqka.com.cn/tapp/news/push/stock/"
THS_7X24_PAGE_SIZE = 400
THS_7X24_MAX_PAGES = int(_env("THS_7X24_MAX_PAGES", "5"))

# 上一交易日 events 文档（公开 URL，补充"昨日调整/跌停"数据；从运行日前一天依次往前找）
EVENTS_URL_TEMPLATE = _env("EVENTS_URL_TEMPLATE", "https://ashare.ldragon.xyz/events/{date8}_events.docx")
EVENTS_LOOKBACK_DAYS = int(_env("EVENTS_LOOKBACK_DAYS", "7"))

# 上一交易日收盘分析（公开 URL，提供真实指数/情绪数据）
SHPAN_URL_TEMPLATE = _env("SHPAN_URL_TEMPLATE", "https://ashare.ldragon.xyz/shpan/{date8}_analyz_shpan.txt")
SHPAN_CHARS = int(_env("SHPAN_CHARS", "3000"))

# ---------- 企业微信 webhook ----------
WECOM_WEBHOOK_URL = _env("WECOM_WEBHOOK_URL")

# ---------- 百度文心预研（默认先问文心；不可用时自动回退 panq 原有方法） ----------
# 文心网页版由 chatbaidu 项目（Playwright + 本机持久化登录态）驱动，src/wenxin.py 通过 node src/bridge.js 以 JSON 交互。
# 总开关：0/false/no/off 关闭（直接使用 panq 原有方法）
WENXIN_ENABLED = _env("WENXIN_ENABLED", "1").lower() not in ("0", "false", "no", "off")
# chatbaidu 项目目录：留空时自动查找 仓库同级/上级目录 下的 chatbaidu（含 src/bridge.js）
CHATBAIDU_DIR = _env("CHATBAIDU_DIR")
# 单日最多让文心判断/预研几条新闻（按重要性从高到低取，取「重大产业与政策」候选；
# 每条让文心先判断「影响大盘」还是「刺激个股」，刺激个股的再列出个股清单；每条约 10-60 秒）
WENXIN_MAX_EVENTS = int(_env("WENXIN_MAX_EVENTS", "10"))
# 发给文心的格式约束：最多 N 条、全文（含标点）不超过 M 字
WENXIN_MAX_ITEMS = int(_env("WENXIN_MAX_ITEMS", "10"))
WENXIN_MAX_CHARS = int(_env("WENXIN_MAX_CHARS", "300"))
# 单条问题等待回答的超时（毫秒）与整个文心阶段的墙钟超时（秒）。
# 总超时须大于「最坏情况」：10 条 × 单条超时 + 启动余量；否则 bridge 子进程被总超时杀掉时
# 已取得的有效回答也会一起丢失并整阶段回退 panq 原有方法。工作流任务超时 30 分钟，
# 900s 加上其余阶段（约 6~7 分钟）仍在 30 分钟内。
WENXIN_ANSWER_TIMEOUT_MS = int(_env("WENXIN_ANSWER_TIMEOUT_MS", "120000"))
WENXIN_TOTAL_TIMEOUT_SEC = float(_env("WENXIN_TOTAL_TIMEOUT_SEC", "900"))
# 浏览器是否无窗口运行（默认 1 无头；设 0 显示窗口，便于人工处理验证码）
WENXIN_HEADLESS = _env("WENXIN_HEADLESS", "1").lower() not in ("0", "false", "no", "off")
# 百度登录态目录（留空使用 chatbaidu 默认的 data/baidu-profile；含登录 Cookie，禁止提交到仓库）
WENXIN_PROFILE_DIR = _env("WENXIN_PROFILE_DIR")
# 百度登录态 Cookie JSON 文件（流水线用：工作流把 Secret WENXIN_COOKIES_JSON 写到临时文件后指向它；
# 设置后不使用本机登录态目录，而是全新浏览器上下文 + 注入 Cookie。留空则用本机登录态目录）
WENXIN_COOKIES_FILE = _env("WENXIN_COOKIES_FILE")

# 调试开关：跳过「东方财富早餐存在性」校验，强制跑全流程（仅用于手动验证）
FORCE_RUN = _env("FORCE_RUN", "false").lower() in ("1", "true", "yes")

# 本地试跑开关：1 时不上传任何产物到 R2、不发告警/通知（读取 R2 数据仍正常），产物只落本地
PANQ_NO_UPLOAD = _env("PANQ_NO_UPLOAD", "0").lower() in ("1", "true", "yes", "on")

# 本地模板路径（相对于仓库根）
TEMPLATE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "templates")
EXAMPLE_TEMPLATE = os.path.join(TEMPLATE_DIR, "example_panq.txt")

# 盘前纪要文末 AI 免责声明（程序化追加，不交给模型生成；空则跳过）
PANQ_DISCLAIMER = _env(
    "PANQ_DISCLAIMER",
    "本纪要由人工智能自动生成，内容基于公开新闻与行情数据整理，可能存在滞后或误差，仅供信息参考，不构成任何投资依据。市场有风险，投资需谨慎。",
)

# 项目根（用于本地落盘调试）
WORKSPACE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
