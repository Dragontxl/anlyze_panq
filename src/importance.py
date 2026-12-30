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
              （单一个股事件：不给宏观加分、风险类不给龙头加分、扣 8 分、封顶 38 不得为核心）
  E 市场反应  含指数/商品涨跌或具体幅度；金额按性质计分（理财/闲置资金扣分，≥50 亿投建/中标/收购加分）
  F 产业链宽度 命中 A 股受益环节数量（chain.py）
  F2 板块映射 事件命中板块梯队（近期有涨停记录的板块）才说明落到可交易方向
  负向信号    网传/传闻、历史回顾、ST、非催化金额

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
    # 中国科技/制造龙头：单条消息即可牵动产业链
    "华为", "阿里", "腾讯", "字节跳动", "字节", "百度", "小米", "宁德时代",
    "比亚迪", "中芯国际", "长鑫存储", "长江存储", "寒武纪", "中际旭创",
    "工业富联", "立讯精密", "美的", "格力", "海康威视", "隆基", "京东方",
)

# 产业政策/行业级事件
POLICY_TERMS = (
    "政策", "规划", "试点", "补贴", "标准", "立法", "监管", "反垄断", "出口管制",
    "国产替代", "招标", "订单", "扩产", "量产", "开工", "投产",
)

INDUSTRY_TERMS = (
    "行业", "产业链", "板块", "全行业", "产业", "赛道", "上下游",
    # 具体产业关键词：事件讲的是某个产业，而不是一只股票
    "芯片", "半导体", "存储", "晶圆", "硅片", "算力", "PCB", "覆铜板", "光模块",
    "机器人", "具身智能", "人工智能", "大模型", "数据要素", "网络安全",
    "创新药", "单抗", "集采", "医疗器械", "新能源", "光伏", "锂电", "储能",
    "电网", "电力", "航天", "卫星", "商业航天", "可控核聚变", "聚变",
    "5G", "6G", "光通信", "智能驾驶", "自动驾驶", "汽车",
    "种业", "稀土", "有色", "化工", "钢铁", "煤炭", "地产", "房地产", "家电",
)

# 单一个股事件（公司/个人层面的公告、风险、事故、资本运作）：标题命中这些词且不是
# 宏观/政策主体主导时，事件主体是单一公司，不享受宏观/政策加分。
SINGLE_EVENT_TERMS = (
    "实控人", "控股股东", "董事长", "总经理", "高管", "董监高", "董事", "监事",
    "被立案", "立案", "留置", "被查", "火灾", "事故", "爆炸", "召回",
    "闲置资金", "理财", "限售股", "解禁", "定增", "非公开发行", "员工持股",
    "股权激励", "质押", "减持", "增持", "回购", "业绩预告", "业绩快报",
    "预亏", "预减", "子公司", "停牌", "复牌", "退市风险", "风险警示",
    "面值", "首次低于", "拟收购", "拟出售", "拟转让", "拟投建", "拟投资",
    "拟增资", "拟设立", "投建", "投产", "扩产", "中标", "收购", "增资",
    "控制权",
)

# 板块梯队里不代表可交易方向的泛化板块名
_MAPPING_NOISE = {"公告", "其他", "其它", "风险", "超跌", "次新", "新股", "其他概念", "ST", "退市"}

# 宏观/政策主体：标题由它们主导时（如「国资委：加大回购增持力度」）不是单一个股事件
POLICY_ACTORS = (
    "国务院", "国常会", "政治局", "央行", "人民银行", "财政部", "证监会", "发改委",
    "工信部", "商务部", "市场监管总局", "国家标准委", "国家标准", "国资委",
    "交易所", "上交所", "深交所", "北交所", "公安部", "国家航天局", "能源局",
    "医保局", "卫健委", "多部门", "六部门", "五部门", "四部门", "三部门",
    "中办", "国办", "中央", "全国", "国家",
)

# 单一个股事件中的风险/利空类（龙头也不能靠「全球龙头」加分脱身）
SINGLE_RISK_TERMS = (
    "立案", "留置", "被查", "调查", "处罚", "火灾", "事故", "爆炸", "召回",
    "退市", "面值", "首次低于", "风险警示", "亏损", "预亏", "预减", "下滑",
    "减持", "质押", "诉讼", "冻结", "终止", "被执行", "ST",
)

# 有产业意义的资本开支/订单类动词：单一个股事件只有命中这些才保留「产业政策」加分
CAPEX_TERMS = (
    "投建", "投资建设", "投产", "扩产", "中标", "订单", "合同", "收购", "增资",
    "开工", "签署", "签订", "募集", "募资", "采购", "项目", "定增",
)

# 金额不产生催化的语境（理财/授信/担保/质押）：金额信号反向扣分
# （仅在单一个股事件里判定：政策文本里的「融资担保」等属于政策工具，不能当非催化金额扣分）
NON_CATALYST_AMOUNT_TERMS = ("理财", "闲置资金", "委托贷款", "自有资金")

# 单一个股/单一公司事件：重要级别通常低于行业级
SINGLE_TERMS = (
    "公司", "股份", "拟", "中标", "签订", "签署", "股东", "董事", "监事",
    "高管", "回购", "增持", "减持", "质押", "解禁", "子公司", "业绩预告",
)

RUMOR_TERMS = ("网传", "传闻", "据悉", "知情人士", "消息人士", "坊间")
# 注：「历史新高」是景气/突破的正面信号，不属于旧闻，不能扣分
HISTORY_TERMS = ("去年", "上月", "此前", "回顾", "盘点", "自上市以来")

MARKET_KEYS = (
    "纳指", "纳斯达克", "标普", "道指", "道琼斯", "费城半导体", "费半",
    "恒指", "恒生", "原油", "黄金", "铜价", "美元指数", "十年期美债",
)

# 海外整体行情回顾（美股/欧股/日韩/港股等指数收涨收跌、涨跌幅汇总）：
# 这类内容统一在「四、国际市场与商品」体现，不应在「二、重大产业与政策」单独成条，
# 也不应作为重要事件/文心预研对象。标题同时命中「指数名 + 涨跌词」且不含具体事件词才算行情回顾。
RECAP_INDEX_TERMS = (
    "美股", "三大指数", "道指", "道琼斯", "纳指", "纳斯达克", "标普", "费城半导体", "费半",
    "欧股", "欧洲股市", "日经", "韩国KOSPI", "KOSPI", "港股", "恒指", "恒生指数",
    "亚太股市", "全球股市", "隔夜外盘", "外盘",
)
RECAP_MOVE_TERMS = (
    "收跌", "收涨", "收高", "收低", "收报", "报收", "集体涨", "集体跌", "集体收", "全线",
    "下挫", "走高", "走低", "微跌", "微涨", "平收", "反弹", "回落", "大跌", "大涨", "上涨", "下跌",
)
RECAP_EVENT_TERMS = (
    "政策", "听证", "发布", "推出", "移出", "列入", "制裁", "关税", "财报", "业绩", "融资",
    "收购", "并购", "投资", "支出", "资本开支", "裁员", "罢工", "CPI", "非农", "降息", "加息",
    "纪要", "会议", "讲话", "表态", "法案", "禁令", "管制", "评级", "IPO", "上市", "回购",
    "分红", "集采", "中标", "订单", "合作", "协议", "起诉", "调查", "处罚", "开盘", "盘前",
)


# 每日盘面/行情综述类标题（非单一事件）：如「12月29日全球金融市场行情及盘面表现」「A股收评：沪指…」
# 命中任一综述词 + 任一市场范围词、且不含具体事件词才算，避免误伤「…行情回暖」这类行业新闻。
RECAP_SUMMARY_TERMS = (
    "盘面表现", "盘面回顾", "盘面综述", "盘面点评",
    "行情回顾", "行情综述", "行情及盘面", "行情点评",
    "市场回顾", "市场综述", "走势回顾", "收盘综述", "收盘点评",
    "收评", "午评",
)
RECAP_SCOPE_TERMS = (
    "金融市场", "全球市场", "全球股市", "股市", "A股", "港股", "两市", "大盘",
    "期市", "期货", "ETF", "市场", "盘面",
)


def is_market_recap_event(title: str) -> bool:
    """整体行情回顾（① 美股/欧股/日韩/港股指数涨跌汇总；② 每日盘面/行情综述类标题）：
    只在「四、国际市场与商品」体现，不进「二、」、也不作为重要事件/文心预研对象。"""
    t = re.sub(r"\s+", "", title or "")
    if not t:
        return False
    if any(k in t for k in RECAP_EVENT_TERMS):
        return False
    if any(k in t for k in RECAP_INDEX_TERMS) and (
        any(k in t for k in RECAP_MOVE_TERMS) or re.search(r"[涨跌]\s*\d", t)
    ):
        return True
    return any(k in t for k in RECAP_SUMMARY_TERMS) and any(k in t for k in RECAP_SCOPE_TERMS)

_AMOUNT_RE = re.compile(r"\d+(?:\.\d+)?\s*(?:亿|万亿)\s*(?:美元|元|港元)")
_AMOUNT_YI_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(万亿|亿|千万)\s*(?:美元|港元|元|人民币)?")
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


def _max_amount_yi(text: str) -> float:
    """文本中出现的最大金额（折合亿元）；无金额返回 0。"""
    best = 0.0
    for m in _AMOUNT_YI_RE.finditer(text or ""):
        try:
            v = float(m.group(1))
        except ValueError:
            continue
        unit = m.group(2)
        yi = v * 10000 if unit == "万亿" else (v if unit == "亿" else v / 10)
        if yi > best:
            best = yi
    return best


def is_single_stock_event(title: str) -> bool:
    """标题是否在讲「单一个股/单一公司」的公告、风险、事故或资本运作（非宏观/政策主体主导）。"""
    title = (title or "").strip()
    if not any(k in title for k in SINGLE_EVENT_TERMS):
        return False
    for actor in POLICY_ACTORS:
        pos = title.find(actor)
        if 0 <= pos <= 6:
            return False
    return True


def _mapping_hits(blob: str, board_records: list) -> list:
    """事件文本命中的板块梯队板块名（近期有涨停记录的可交易方向）。"""
    if not board_records:
        return []
    names = set()
    for r in board_records or []:
        s = (r.get("sector") or "").strip()
        if len(s) >= 2 and s not in _MAPPING_NOISE:
            names.add(s)
        for part in re.split(r"[+、,，/|]", s):
            part = part.strip()
            if len(part) >= 2 and part not in _MAPPING_NOISE:
                names.add(part)
    hits = [n for n in names if n in blob]
    # 去掉被更长命中包含的短名（如「机器人」与「机器人概念」）
    hits = [h for h in hits if not any(h != o and h in o for o in hits)]
    return sorted(hits, key=lambda s: (-len(s), s))[:3]


def _score(event: dict, sources: dict, board_records: list = None) -> tuple:
    title = (event.get("title") or "").strip()
    detail = (event.get("detail") or "")
    blob = f"{title} {detail}"
    strong, weak = _entity_keys(title)
    is_single = is_single_stock_event(title)
    leader = any(k in blob for k in GLOBAL_LEADER_TERMS)
    is_risk = is_single and any(k in title for k in SINGLE_RISK_TERMS)
    is_capex = is_single and any(k in title for k in CAPEX_TERMS)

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
    # 单一个股事件（被立案、被留置、火灾、理财、解禁…）里的「证监会/监管」只是涉事机构，
    # 不代表宏观政策，不能给宏观加分
    if (not is_single) and any(k in blob for k in MACRO_TERMS):
        score += 10
        reasons.append("宏观/监管(+10)")
    # 全球龙头：风险类单股事件（火灾/立案/减持…）不享受龙头加分
    if leader and not is_risk:
        score += 8
        reasons.append("全球龙头(+8)")
    # 产业政策：单一个股事件只有重大资本开支/订单类才保留
    if any(k in blob for k in POLICY_TERMS) and (not is_single or is_capex):
        score += 4
        reasons.append("产业政策(+4)")
    if is_single:
        if leader and not is_risk:
            reasons.append("龙头个股(不扣分)")
        else:
            score -= 8
            reasons.append("单一个股(-8)")
    elif any(k in blob for k in INDUSTRY_TERMS):
        score += 3
        reasons.append("行业级(+3)")

    # E. 市场反应：指数/商品涨跌与具体幅度
    if any(k in blob for k in MARKET_KEYS) and re.search(r"[涨跌]", blob):
        score += 6
        reasons.append("市场反应(+6)")
    if _PCT_RE.search(blob):
        score += 2
        reasons.append("含涨跌幅(+2)")
    # 金额按性质与量级计分：理财/授信/担保等非催化金额不加分反扣分；
    # 投建/中标/收购类金额才加分，≥50 亿再加一档
    amt = _max_amount_yi(blob)
    if _AMOUNT_RE.search(blob) or amt:
        if is_single and any(k in blob for k in NON_CATALYST_AMOUNT_TERMS):
            score -= 2
            reasons.append("非催化金额(-2)")
        elif any(k in blob for k in CAPEX_TERMS):
            score += 2
            reasons.append("含金额(+2)")
            if amt >= 50:
                score += 2
                reasons.append("大额≥50亿(+2)")

    # F. 产业链宽度：命中的 A 股受益环节越多，影响面越广
    rules = chain.match(blob)
    if rules:
        links = chain.terms(rules)
        add = min(8, 2 * len(links))
        score += add
        reasons.append(f"产业链{len(links)}环节(+{add})")

    # F2. 市场映射：事件命中板块梯队（近期有涨停记录的可交易板块）才说明落到可交易方向
    hits = _mapping_hits(blob, board_records)
    if hits:
        score += 5
        reasons.append("板块映射(" + "/".join(hits[:2]) + ")(+5)")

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

    # 单一个股封顶：不得判为「核心」（40 分以上必须成条的头条只留给政策/宏观/行业级）
    if is_single and not (leader and not is_risk) and score > 38:
        score = 38
        reasons.append("单一个股封顶38")

    # 海外整体行情回顾封顶：不进「二、」（四、国际市场与商品已覆盖），也不作为重要事件
    if is_market_recap_event(title):
        if score > 15:
            reasons.append(f"整体行情回顾封顶15(原{score})")
            score = 15
        else:
            reasons.append("整体行情回顾")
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


def rank(events: list, fetch_result: dict, board_records: list = None) -> list:
    """对去重事件打分并降序排列，返回带 importance 字段的新列表。"""
    events = events or []
    sources = _sources(fetch_result or {})
    scored = []
    for i, e in enumerate(events):
        s, seen, reasons = _score(e, sources, board_records)
        item = dict(e)
        item["importance"] = s
        item["importance_reasons"] = reasons
        item["sources_seen"] = seen
        item["_orig"] = i
        scored.append(item)
    scored.sort(key=lambda x: (-x["importance"], x["_orig"]))
    for i, x in enumerate(scored, 1):
        x["importance_rank"] = i
        # 海外整体行情回顾一律标「一般」（即使排名靠前也不按前 3 条强制成条）
        x["importance_level"] = "一般" if is_market_recap_event(x.get("title") or "") else level(x["importance"], i)
        x.pop("_orig", None)

    print(f"[IMPORTANCE] 重要性打分完成：{len(scored)} 条事件，信源 {len(sources)} 个", flush=True)
    for i, e in enumerate(scored[:5], 1):
        print(
            f"[IMPORTANCE] {i}. {e['importance']}分 {e['importance_level']} | "
            f"{e.get('title', '')} | {'、'.join(e.get('importance_reasons') or [])}",
            flush=True,
        )
    return scored
