"""跨源新闻去重：将多源资讯交由 Agnes 做事件级聚类，仅保留首个信源。"""
import json
import os
import re

import agnes
import alert
import config
import date_utils

# 信源优先级（越小越优先，作为「首个信源」判定依据）
SOURCE_ORDER = [
    "东方财富财经早餐",
    "财联社早报",
    "第一财经盘前必读",
    "同花顺早盘",
    "同花顺7×24",
]


# 7×24 仅保留最近若干条（Gemini 1M 上下文，放宽上限以保留更完整素材）
MAX_7X24_FOR_DEDUP = config.DEDUP_MAX_7X24
MAX_LINE_LEN = 300
MAX_BLOCK_CHARS = 20000  # 单源文本最大字符，超出截断


def _truncate(text: str, limit: int) -> str:
    text = text or ""
    return text if len(text) <= limit else text[:limit] + "…(截断)"


def _build_source_blocks(fetch_result: dict) -> str:
    blocks = []
    if fetch_result.get("eastmoney"):
        blocks.append("【信源: 东方财富财经早餐】\n" + _truncate(fetch_result["eastmoney"], MAX_BLOCK_CHARS))
    if fetch_result.get("cls"):
        blocks.append("【信源: 财联社早报】\n" + _truncate(fetch_result["cls"], MAX_BLOCK_CHARS))
    if fetch_result.get("yicai"):
        blocks.append("【信源: 第一财经盘前必读】\n" + _truncate(fetch_result["yicai"], MAX_BLOCK_CHARS))
    if fetch_result.get("ths_zaopan"):
        blocks.append("【信源: 同花顺早盘】\n" + _truncate(fetch_result["ths_zaopan"], MAX_BLOCK_CHARS))
    items_7x24 = fetch_result.get("ths_7x24") or []
    if items_7x24:
        # 取最近 N 条（列表通常按时间倒序）
        items_7x24 = items_7x24[:MAX_7X24_FOR_DEDUP]
        lines = []
        for it in items_7x24:
            stock = ",".join(s.get("name", "") for s in it.get("stock", []) if s.get("name"))
            line = f"- {it.get('title','')}；{it.get('digest','')}"
            if stock:
                line += f"（相关个股：{stock}）"
            lines.append(_truncate(line, MAX_LINE_LEN))
        blocks.append("【信源: 同花顺7×24】\n" + "\n".join(lines))
    return "\n\n".join(blocks)


# 整页早报/要闻汇总类标题：不是单一事件，不能作为事件标题进入纪要
_ROUNDUP_TITLE_RE = re.compile(
    r"《新闻联播》|新闻联播.{0,8}要闻|要闻\d+条|^早报$|早盘$|早报$|盘前必读|财经早餐|^(?:东方财富|财联社|同花顺|第一财经)"
)
_SOURCE_TITLE_NAMES = {"东方财富财经早餐", "财联社早报", "第一财经盘前必读", "同花顺早盘", "同花顺7×24"}


def _is_roundup_title(title: str) -> bool:
    """判断标题是否为整页早报、新闻联播要闻汇总等「非单一事件」标题。"""
    t = re.sub(r"\s+", "", title or "")
    if not t:
        return False
    if t in _SOURCE_TITLE_NAMES:
        return True
    return bool(_ROUNDUP_TITLE_RE.search(t))


_NUM_ITEM_RE = re.compile(r"^\d{1,2}[、.．]\s*")
_CIRCLED_RE = re.compile(r"[①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳]")


def _derive_title(text: str) -> str:
    """从一条正文里提炼事件标题：优先取开头的「标题：」短语，否则取首句（截断）。"""
    s = re.sub(r"\s+", " ", text or "").strip()
    m = re.match(r"^(.{2,24}?)[：:]", s)
    if m:
        return m.group(1).strip()
    head = re.split(r"[。；！？]", s)[0].strip()
    if len(head) > 30:
        head = head[:30].rstrip("，、,;； ") + "…"
    return head


def _split_digest(src: str, txt: str, max_items: int = 60, block_chars: int = 1200) -> list:
    """把整页早报拆成单条事件：按编号条目/短标题+正文/段落切分，避免整页早报被当成一个事件照抄标题。"""
    lines = (txt or "").splitlines()
    items = []
    state = {"title": "", "detail": []}

    def flush():
        detail = "\n".join(x for x in state["detail"] if x).strip()
        title = (state["title"] or _derive_title(detail)).strip()
        if title and detail and not _is_roundup_title(title):
            items.append((title, detail))
        state["title"], state["detail"] = "", []

    pending = ""
    for raw in lines:
        line = raw.replace("\u3000", " ").strip()
        if not line:
            continue
        if line.startswith("#"):
            flush(); pending = ""; continue
        # 多①式标题行是目录，跳过（正文里会有对应条目）
        if len(_CIRCLED_RE.findall(line)) >= 2:
            flush(); pending = ""; continue
        m = _NUM_ITEM_RE.match(line)
        if m:
            flush(); pending = ""
            body = line[m.end():].strip()
            state["title"], state["detail"] = _derive_title(body), [body]
            continue
        if re.match(r"^[-*•·]\s*", line):
            flush(); pending = ""
            body = re.sub(r"^[-*•·]\s*", "", line).strip()
            state["title"], state["detail"] = _derive_title(body), [body]
            flush()
            continue
        if re.search(r"[：:]$", line) and len(line) <= 32:
            flush()
            pending = line.rstrip("：: ").strip()
            continue
        if pending:
            state["title"], state["detail"] = pending, [line]
            pending = ""
            flush()
            continue
        # 无标点的短行视为栏目标题（如 宏观新闻 / 热点题材 / 环球市场）
        if len(line) <= 12 and not re.search(r"[，。；：:！？、,.%0-9A-Za-z]", line):
            flush(); continue
        flush()
        state["title"], state["detail"] = _derive_title(line), [line]
        flush()
    flush()
    events, seen = [], set()
    for title, detail in items[:max_items]:
        key = re.sub(r"\s+", "", title)
        if not key or key in seen:
            continue
        seen.add(key)
        events.append({
            "source": src,
            "title": title,
            "summary": _truncate(detail, MAX_LINE_LEN),
            "detail": _truncate(detail, block_chars),
        })
    return events


def _fallback(fetch_result: dict) -> list:
    """Agnes 不可用时的启发式降级：整页早报拆成单条事件，跳过新闻联播/早报汇总类条目。"""
    events = []
    mapping = [
        ("东方财富财经早餐", fetch_result.get("eastmoney")),
        ("财联社早报", fetch_result.get("cls")),
        ("第一财经盘前必读", fetch_result.get("yicai")),
        ("同花顺早盘", fetch_result.get("ths_zaopan")),
    ]
    for src, txt in mapping:
        if txt:
            events.extend(_split_digest(src, txt))
    for it in (fetch_result.get("ths_7x24") or [])[:MAX_7X24_FOR_DEDUP]:
        title = (it.get("title") or "").strip()
        digest = it.get("digest", "")
        if not title or _is_roundup_title(title):
            continue
        events.append({
            "source": "同花顺7×24",
            "title": title,
            "summary": _truncate(digest, MAX_LINE_LEN),
            "detail": _truncate(digest, MAX_BLOCK_CHARS),
        })
    return events


def run(fetch_result: dict, date8: str, out_dir: str, prev_trade_date: str = None) -> list:
    os.makedirs(out_dir, exist_ok=True)
    source_blocks = _build_source_blocks(fetch_result)
    if prev_trade_date:
        window = f"{prev_trade_date[4:6]}月{prev_trade_date[6:8]}日 15:00（上一交易日收盘）至现在"
    else:
        window = f"{date8[4:6]}月{date8[6:8]}日 00:00 至现在"

    prompt = (
        "你是财经新闻编辑。下面是一组来自多个信源的盘前资讯，每个信源用【信源: xxx】标注，"
        "信源优先级为：东方财富财经早餐 > 财联社早报 > 第一财经盘前必读 > 同花顺早盘 > 同花顺7×24。\n\n"
        f"本次资讯的有效时间窗为：{window}。只保留该时间窗内的资讯；明显早于该时间窗的历史回顾、"
        "旧数据（如「截至上月」「去年」等）不要作为独立事件输出。\n\n"
        "请进行事件级去重：若多条内容描述的是同一件事（信源不同、表述不同但指向同一事件），"
        "只保留「首个信源」（即在报道了该事件的信源中优先级最高的那个信源）的版本，其余丢弃。\n"
        "但「同一事件」的合并绝不等于丢掉事实：其它信源针对该事件补充的硬信息"
        "（涨跌幅、指数点位、期货、价格、金额、时间、监管表态、后续进展）必须并入保留条目的 detail，"
        "不得只保留首条公告而丢弃行情反应。例如「某公司复职」的公告与该消息引发的"
        "「纳指涨6.5%、费城半导体涨14%、个股涨31%」属于同一事件，detail 必须同时包含公告要点与这些行情数据。\n"
        "若同一主体存在时间更晚的新事实与更早的旧表态冲突（例如先有「不会回归」的表态、后有「正式复职」的公告），"
        "以时间更晚的事实为准；旧表态不得单独作为事件输出，也不得写进 detail 当作结论。\n"
        "输出去重后的有序事件列表，使用如下 JSON 数组格式（可用 ```json 代码块包裹，也可以直接输出数组）：\n"
        '[{"source":"首个信源名","title":"事件标题","summary":"一句话摘要","detail":"保留该信源原文或精简正文"}]\n'
        "严格遵守：JSON 字符串值中禁止出现英文双引号(\")与换行符，如确需引用请使用中文引号「」；"
        "确保输出是合法可解析的 JSON，且务必完整闭合——数组首尾中括号必须成对、字符串引号必须成对、"
        "内容不得被截断，输出以 ] 结束。若素材中没有任何有效资讯，请直接输出空数组 []。\n"
        "输出务必紧凑：不要多余缩进/换行，summary 控制在 20 字内，detail 精简到必要信息即可，"
        "以尽量缩短输出长度、避免被截断。\n\n"
        "素材如下：\n" + source_blocks
    )

    messages = [
        {"role": "system", "content": "你擅长财经新闻的事件级去重与摘要，请输出符合要求的 JSON 数组。"},
        {"role": "user", "content": prompt},
    ]

    try:
        print(
            f"[DEDUP] 送入模型素材: {len(source_blocks)} 字符（7×24 {min(len(fetch_result.get('ths_7x24') or []), MAX_7X24_FOR_DEDUP)} 条），"
            f"硬超时 {config.MODEL_JSON_BUDGET_SEC:.0f}s",
            flush=True,
        )
        events = agnes.agnes_chat_json(messages, max_tokens=16000, retries=3)
        if not isinstance(events, list):
            raise ValueError("模型返回非列表（JSON 顶层非数组）")
        # 规范化
        norm = []
        for e in events:
            norm.append({
                "source": e.get("source", ""),
                "title": e.get("title", ""),
                "summary": e.get("summary", ""),
                "detail": e.get("detail", ""),
            })
        print(f"[DEDUP] 跨源去重完成，事件数: {len(norm)}", flush=True)
        if len(norm) < config.DEDUP_MIN_EVENTS:
            print(
                f"[DEDUP][WARN] 事件数 {len(norm)} 低于下限 {config.DEDUP_MIN_EVENTS}，"
                f"判定为模型降级输出，改用启发式降级保住素材",
                flush=True,
            )
            norm = _fallback(fetch_result)
            print(f"[DEDUP] 启发式降级后事件数: {len(norm)}", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"[DEDUP][WARN] 跨源去重失败（{type(e).__name__}），启用启发式降级: {e}", flush=True)
        norm = _fallback(fetch_result)

    # 兜底过滤：整页早报、新闻联播要闻汇总等不是单一事件，不能进入纪要
    kept = [e for e in norm if not _is_roundup_title(e.get("title", ""))]
    if len(kept) != len(norm):
        print(f"[DEDUP] 过滤整页早报/要闻汇总类事件 {len(norm) - len(kept)} 条", flush=True)
    norm = kept

    with open(os.path.join(out_dir, "news_dedup.json"), "w", encoding="utf-8") as f:
        json.dump(norm, f, ensure_ascii=False, indent=2)

    return norm
