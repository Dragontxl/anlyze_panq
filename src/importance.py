"""新闻重要性打分：用可复核信号替代「模型输出顺序即重要性」。

去重（dedup）只负责把同一事件合并，它输出的顺序并不可靠。本模块对每条事件
独立打分并降序排列，分数与命中信号写回事件字段，供生成提示词、头条覆盖校验
与补录共用：

  importance          总分（整数）
  importance_rank     当日程序排名（1 = 最重要）
  importance_level    核心 / 重要 / 一般（绝对分数 + 相对排名）
  importance_reasons  命中信号（可解释，如「跨源3家」「全球龙头」「美股反应」）
  sources_seen        报道该事件的不同信源

打分信号（全部来自当日素材，按可复核规则计算）：
  A 跨源印证  多家信源独立报道同一事件 → 权重最高
  B 信源层级  首个信源在早报体系中的位置
  C 版面位置  在权威早报中越靠前越重要
  D 主体层级  宏观/监管、全球龙头、产业政策 > 泛行业 > 单一个股
  E 市场反应  含指数/商品涨跌或具体幅度
  F 产业链宽度 命中 A 股受益环节数量（chain.py）
  负向信号    网传/传闻、历史回顾、ST、单一个股公告

注意：这里只判断「重要性」，不判断「利好/利空」。方向仍由生成阶段结合
事件原文判断，二者不要混为一谈。
"""
import re

import chain

# 信源层级：与 dedup.SOURCE_ORDER 保持一致（首个信源的权威度）
SOURCE_SCORE = {
    "东方财富财经早餐": 6,
    "财联社早报": 5,
    "第一财经盘前必读": 4,
    "同花顺早盘": 3,
    "同花顺7×24": 1,
}

# 重要性的两档阈值（同时供 generate 的覆盖校验使用）
# 校准依据：跨源印证最高 +24，全球龙头 +8，市场反应 +8，产业链 +8，
# 因此 40 分以上基本是「多源印证 + 强主体」的当日头条；30 分以上为值得单独成条。
CORE_SCORE = 40
IMPORTANT_SCORE = 30

# 宏观/监管主体：影响大盘或全市场
MACRO_TERMS = (
    "美联储", "央行", "人民银行", "国常会", "国务院", "政治局", "财政部",
    "证监会", "发改委", "工信部", "商务部", "关税", "降准", "降息", "加息",
    "非农", "CPI", "PPI", "GDP", "PMI", "社融", "汇率", "国债", "财政政策",
    "货币政策", "中央经济工作会议",
)

# 全球系统性龙头：其变化会传导到整条产业链
GLOBAL_LEADER_TERMS = (
    "英伟达", "NVIDIA", "黄仁勋", "苹果", "微软", "谷歌", "亚马逊", "Meta",
    "特斯拉", "台积电", "三星", "OpenAI", "AMD", "英特尔", "博通", "美光",
    "ASML", "甲骨文", "高通", "软银",
)

# 产业政策/行业级事件
POLICY_TERMS = (
    "政策", "规划", "试点", "补贴", "标准", "立法", "监管", "反垄断", "出口管制",
    "国产替代", "招标", "订单", "扩产", "量产", "开工", "投产",
)

INDUSTRY_TERMS = ("行业", "产业链", "板块", "全行业", "产业", "赛道", "上下游")

# 单一个股/单一公司事件：重要级别通常低于行业级
SINGLE_TERMS = (
    "公司", "股份", "拟", "中标", "签订", "签署", "股东", "董事", "监事",
    "高管", "回购", "增持", "减持", "质押", "解禁", "子公司", "业绩预告",
)

RUMOR_TERMS = ("网传", "传闻", "据悉", "知情人士", "消息人士", "坊间")
HISTORY_TERMS = ("去年", "上月", "此前", "回顾", "盘点", "历史新高", "自上市以来")

MARKET_KEYS = (
    "纳指", "纳斯达克", "标普", "道指", "道琼斯", "费城半导体", "费半",
    "恒指", "恒生", "原油", "黄金", "铜价", "美元指数", "十年期美债",
)

_AMOUNT_RE = re.compile(r"\d+(?:\.\d+)?\s*(?:亿|万亿)\s*(?:美元|元|港元)")
_PCT_RE = re.compile(r"\d+(?:\.\d+)?\s*%")

_TITLE_SPLIT = re.compile(
    r"[，。、；：！？《》【】（）()\[\]\s|·—\-/“”\"'’]+|"
    r"(?:恢复|宣布|表示|公告|称|拟|将|已|被|重新|担任|出任|复职|回归|"
    r"计划|考虑|有望|据悉|宣布|发布|披露|召开|举行|签署|签订|收购|增资)"
)
_SCRIPT_BOUNDARY = re.compile(r"(?<=[\u4e00-\u9fff])(?=[A-Za-z0-9])|(?<=[A-Za-z0-9])(?=[\u4e00-\u9fff])")
_ASCII_ONLY = re.compile(r"^[A-Za-z0-9.%+\-]+$")

# 泛化词：拆出的片段若只是这些词（或包含它们），不作为跨源匹配的实体
_GENERIC = {
    "公司", "股份", "集团", "宣布", "表示", "公告", "消息", "记者", "报道",
    "今日", "昨日", "亿元", "万美元", "美元", "人民币", "同比", "环比",
    "增长", "下降", "上涨", "下跌", "发布", "相关", "关于", "进行", "目前",
    "已经", "预计", "有望", "市场", "行业", "板块", "概念", "计划", "签署",
    "签订", "合作", "收购", "投资", "项目", "产品", "业务", "持股", "股东",
    "董事", "监事", "高管", "股票", "证券", "基金", "指数", "数据", "季度",
    "月份", "时间", "职务", "进展", "情况", "影响", "分析", "认为", "指出",
}


def _sources(fetch_result: dict) -> dict:
    """把原始抓取拼成「信源名 → 文本」，用于跨源印证与版面位置。"""
    out = {}
    mapping = [
        ("东方财富财经早餐", "eastmoney"),
        ("财联社早报", "cls"),
        ("第一财经盘前必读", "yicai"),
        ("同花顺早盘", "ths_zaopan"),
    ]
    for name, key in mapping:
        text = (fetch_result or {}).get(key) or ""
        if text.strip():
            out[name] = text
    items = (fetch_result or {}).get("ths_7x24") or []
    if items:
        out["同花顺7×24"] = "\n".join(
            f"{it.get('title', '')}；{it.get('digest', '')}" for it in items
        )
    return out


def _entity_keys(title: str) -> tuple:
    """从标题拆出实体片段，返回 (强片段, 弱片段)。

    强片段：长度 ≥3 的完整片段（如「英伟达」「黄仁勋」「Decart」）；
    弱片段：长度 2 的完整片段，以及长片段的 3-4 字子串（用于标题被改写的场景）。
    """
    strong, weak = [], []
    for part in _TITLE_SPLIT.split(title or ""):
        part = part.strip()
        if not part:
            continue
        for seg in _SCRIPT_BOUNDARY.split(part):
            seg = seg.strip()
            if len(seg) < 2 or seg in _GENERIC:
                continue
            if _ASCII_ONLY.match(seg):
                (strong if len(seg) >= 2 else weak).append(seg)
                continue
            if len(seg) >= 3:
                strong.append(seg)
            else:
                weak.append(seg)
            if len(seg) >= 6:
                for n in (4, 3):
                    for i in range(len(seg) - n + 1):
                        g = seg[i:i + n]
                        if g in _GENERIC or any(w in g for w in _GENERIC if len(w) == 2):
                            continue
                        weak.append(g)
    return list(dict.fromkeys(strong)), list(dict.fromkeys(weak))


def _covered(strong: list, weak: list, text: str) -> bool:
    """该信源是否报道了此事件：命中一个强片段，或两个弱片段。"""
    if any(k in text for k in strong):
        return True
    return sum(1 for k in weak if k in text) >= 2


def _first_pos(strong, weak, text: str) -> int:
    """事件在信源正文中的最早出现位置（用于版面位置打分；未出现返回 -1）。"""
    hits = [text.find(k) for k in strong + weak if k in text]
    return min(hits) if hits else -1


def _score(event: dict, sources: dict) -> tuple:
    title = (event.get("title") or "").strip()
    detail = (event.get("detail") or "")
    blob = f"{title} {detail}"
    strong, weak = _entity_keys(title)

    score = 0
    reasons = []
    seen = [name for name, text in sources.items() if _covered(strong, weak, text)]

    # A. 跨源印证：独立报道的信源越多越重要（2 家起计分，单源不扣分）
    extra = max(0, len(seen) - 1)
    if extra:
        add = min(24, 8 * extra)
        score += add
        reasons.append(f"跨源{len(seen)}家(+{add})")

    # B. 信源层级：以第一个报道该事件的信源权威度计
    src = event.get("source") or ""
    if src not in SOURCE_SCORE:
        for name in SOURCE_SCORE:
            if name and name in src:
                src = name
                break
    if src in SOURCE_SCORE:
        score += SOURCE_SCORE[src]
        reasons.append(f"信源{src}(+{SOURCE_SCORE[src]})")

    # C. 版面位置：在权威早报中越靠前越重要
    pos_best = -1
    for name in ("东方财富财经早餐", "财联社早报", "第一财经盘前必读"):
        text = sources.get(name)
        if not text:
            continue
        pos = _first_pos(strong, weak, text)
        if pos >= 0 and (pos_best < 0 or pos < pos_best):
            pos_best = pos
    if pos_best >= 0:
        total = len(sources.get("东方财富财经早餐") or sources.get("财联社早报") or "")
        if total > 0:
            add = round(4 * max(0.0, 1 - pos_best / total))
            if add:
                score += add
                reasons.append(f"版面靠前(+{add})")

    # D. 主体层级：宏观/监管 > 全球龙头 > 产业政策 > 泛行业 > 单一个股
    if any(k in blob for k in MACRO_TERMS):
        score += 10
        reasons.append("宏观/监管(+10)")
    if any(k in blob for k in GLOBAL_LEADER_TERMS):
        score += 8
        reasons.append("全球龙头(+8)")
    if any(k in blob for k in POLICY_TERMS):
        score += 4
        reasons.append("产业政策(+4)")
    has_industry = any(k in blob for k in INDUSTRY_TERMS)
    if has_industry:
        score += 3
        reasons.append("行业级(+3)")
    elif any(k in blob for k in SINGLE_TERMS):
        score -= 3
        reasons.append("单一个股(-3)")

    # E. 市场反应：指数/商品涨跌与具体幅度
    if any(k in blob for k in MARKET_KEYS) and re.search(r"[涨跌]", blob):
        score += 6
        reasons.append("市场反应(+6)")
    if _PCT_RE.search(blob):
        score += 2
        reasons.append("含涨跌幅(+2)")
    if _AMOUNT_RE.search(blob):
        score += 2
        reasons.append("含金额(+2)")

    # F. 产业链宽度：命中的 A 股受益环节越多，影响面越广
    rules = chain.match(blob)
    if rules:
        links = chain.terms(rules)
        add = min(8, 2 * len(links))
        score += add
        reasons.append(f"产业链{len(links)}环节(+{add})")

    # 负向信号
    if any(k in title for k in RUMOR_TERMS):
        score -= 4
        reasons.append("传闻(-4)")
    if any(k in title for k in HISTORY_TERMS):
        score -= 4
        reasons.append("旧闻(-4)")
    if "ST" in title.upper():
        score -= 6
        reasons.append("ST(-6)")

    return score, seen, reasons


def level(score: int, rank: int = None) -> str:
    """重要性等级：绝对分数 + 当日相对排序共同判定。

    绝对分数衡量事件本身的量级；相对排序保证信源缺失、标题被改写导致整体分偏低的
    交易日仍能识别出「当天最重要的几条」。二者的阈值都不绑定任何具体新闻。
    """
    if score >= CORE_SCORE:
        return "核心"
    if rank is not None and rank <= 1 and score >= IMPORTANT_SCORE:
        return "核心"
    if score >= IMPORTANT_SCORE:
        return "重要"
    if rank is not None and rank <= 3:
        return "重要"
    return "一般"


def rank(events: list, fetch_result: dict) -> list:
    """对去重事件打分并降序排列，返回带 importance 字段的新列表。"""
    events = events or []
    sources = _sources(fetch_result or {})
    scored = []
    for i, e in enumerate(events):
        s, seen, reasons = _score(e, sources)
        item = dict(e)
        item["importance"] = s
        item["importance_reasons"] = reasons
        item["sources_seen"] = seen
        item["_orig"] = i
        scored.append(item)
    scored.sort(key=lambda x: (-x["importance"], x["_orig"]))
    for i, x in enumerate(scored, 1):
        x["importance_rank"] = i
        x["importance_level"] = level(x["importance"], i)
        x.pop("_orig", None)

    print(f"[IMPORTANCE] 重要性打分完成：{len(scored)} 条事件，信源 {len(sources)} 个", flush=True)
    for i, e in enumerate(scored[:5], 1):
        print(
            f"[IMPORTANCE] {i}. {e['importance']}分 {e['importance_level']} | "
            f"{e.get('title', '')} | {'、'.join(e.get('importance_reasons') or [])}",
            flush=True,
        )
    return scored
