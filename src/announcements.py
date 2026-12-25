"""公告程序化分类与异动公告要点抽取。

分类结果供生成阶段第三段「公司与个股」使用：
- 日常公告：经营/资本运作等正向或中性公告
- 停复牌：停牌/复牌
- 地雷阵：减持/立案/处罚/退市/亏损/诉讼/质押等风险公告
- 异动公告：股票交易异常波动（含题材概念澄清/否认）

另从异动公告正文中抽取「不涉及 / 无收入 / 占比低」等否认句，
供生成后的题材关联联动校验（降级到风险提示或移除）使用。
"""
import re

CAT_DAILY = "日常公告"
CAT_HALT = "停复牌"
CAT_LANDMINE = "地雷阵"
CAT_ABNORMAL = "异动公告"
CATEGORY_ORDER = (CAT_DAILY, CAT_HALT, CAT_LANDMINE, CAT_ABNORMAL)

# 提示词与确定性兜底共用的分类展示上限
CATEGORY_LIMITS = {
    CAT_DAILY: 18,
    CAT_HALT: 8,
    CAT_LANDMINE: 15,
    CAT_ABNORMAL: 10,
}

# 噪音公告：法律意见书/会议通知/制度文件等，不进入第三段
NOISE_KEYWORDS = (
    "法律意见书", "律师事务所", "核查意见", "保荐", "持续督导",
    "独立董事", "专项说明", "独立意见", "股东大会通知", "股东会通知",
    "召开股东大会", "召开股东会", "股东大会决议", "股东会决议",
    "监事会决议", "董事会决议", "会议资料", "议事规则", "管理制度",
    "管理办法", "内部控制", "公司章程", "章程修正案", "候选人声明",
    "提名人声明", "审计报告", "财务报表", "募集资金存放", "募集资金使用情况",
    "业绩说明会", "投资者关系活动记录", "调研活动",
)

HALT_KEYWORDS = ("停牌", "复牌", "停复牌")

# 地雷阵关键词（按严重程度给分，便于同公司多公告时择要展示）
LANDMINE_WEIGHTS = (
    ("立案", 6), ("被调查", 6), ("调查通知书", 6), ("被查", 6), ("留置", 6),
    ("退市", 6), ("终止上市", 6), ("面值退市", 6), ("风险警示", 6),
    ("重大违法", 6), ("破产", 6), ("清算", 5), ("解散", 5),
    ("行政处罚", 5), ("处罚", 4), ("罚款", 4), ("警示函", 4), ("监管函", 4),
    ("问询函", 3), ("监管措施", 4), ("纪律处分", 4),
    ("预亏", 5), ("首亏", 5), ("续亏", 4), ("亏损", 3), ("业绩预减", 4),
    ("业绩预降", 4), ("业绩下修", 5), ("下修", 3), ("商誉减值", 5),
    ("计提减值", 4), ("资产减值", 4), ("坏账", 3),
    ("清仓式减持", 5), ("违规减持", 4), ("减持", 3),
    ("冻结", 4), ("质押", 3), ("诉讼", 3), ("仲裁", 3), ("被执行", 4),
    ("失信", 4), ("资金占用", 4), ("违规", 3), ("担保逾期", 5),
    ("债务逾期", 5), ("逾期", 3), ("违约", 4),
    ("停产", 5), ("事故", 5), ("召回", 5), ("终止", 3), ("失败", 3),
    ("辞职", 2), ("辞去", 2), ("辞任", 2), ("免职", 3), ("失联", 5),
    ("解禁", 3), ("限售股上市流通", 3), ("虚假记载", 5), ("误导性陈述", 4),
    ("重大遗漏", 4), ("保留意见", 4), ("无法表示意见", 5), ("否定意见", 5),
    ("审计机构变更", 3),
)

# 日常公告重要性关键词
DAILY_WEIGHTS = (
    ("收购", 5), ("出售", 4), ("转让", 4), ("控制权", 5), ("重组", 5),
    ("并购", 5), ("合并", 4), ("分立", 4), ("中标", 5), ("合同", 4),
    ("签订", 4), ("回购", 4), ("增持", 4), ("业绩", 3), ("预增", 4),
    ("扭亏", 4), ("分红", 4), ("派息", 4), ("股权激励", 4), ("员工持股", 3),
    ("定增", 4), ("可转债", 3), ("增资", 4), ("投资", 3), ("扩产", 4),
    ("项目", 2), ("合作", 3), ("战略", 2), ("专利", 3), ("获批", 4),
    ("注册", 3), ("投产", 4), ("量产", 4), ("提价", 3), ("涨价", 3),
)


def clean_text(text: str) -> str:
    """清理 PDF 抽取产生的多余空格（保留句内可读性）。"""
    t = (text or "").replace("\u3000", " ").replace("\xa0", " ")
    t = t.replace("\r", "\n")
    t = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", t)
    t = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=\d)", "", t)
    t = re.sub(r"(?<=\d)\s+(?=[\u4e00-\u9fff])", "", t)
    t = re.sub(r"[ \t]+", " ", t)
    return t.strip()


def is_abnormal(ann: dict) -> bool:
    """是否股票交易异常波动/股价异动类公告（含概念澄清风险提示）。"""
    ann = ann or {}
    title = ann.get("公告标题") or ""
    ann_type = ann.get("公告类型") or ""
    blob = f"{ann_type} {title}"
    if "异常波动" in blob or "股价异动" in blob or "交易异动" in blob:
        return True
    if ("股票交易风险提示" in title or "交易风险提示" in title) and "退市" not in title and "终止上市" not in title:
        return True
    return False


def is_noise(ann: dict) -> bool:
    """法律意见书/会议通知/制度文件等噪音公告。"""
    if is_abnormal(ann):
        return False
    blob = f"{ann.get('公告类型', '')} {ann.get('公告标题', '')}"
    return any(k in blob for k in NOISE_KEYWORDS)


def is_halt(ann: dict) -> bool:
    blob = f"{ann.get('公告类型', '')} {ann.get('公告标题', '')}"
    return any(k in blob for k in HALT_KEYWORDS)


def is_landmine(ann: dict) -> bool:
    title = ann.get("公告标题", "") or ""
    ann_type = ann.get("公告类型", "") or ""
    blob = f"{ann_type} {title}"
    # 终止减持/不减持承诺属于偏正面或消除压制，不算地雷
    if any(k in title for k in ("终止减持", "不减持", "提前终止减持", "终止实施减持")):
        clean = title
        for k in ("提前终止减持计划", "终止减持计划", "提前终止减持", "终止实施减持", "终止减持", "不减持"):
            clean = clean.replace(k, "")
        clean = f"{ann_type.replace('减持', '')} {clean}"
        return any(k in clean for k, _w in LANDMINE_WEIGHTS)
    clean = blob.replace("终止减持计划", "").replace("提前终止减持", "")
    clean = clean.replace("不减持", "").replace("终止减持", "")
    return any(k in clean for k, _w in LANDMINE_WEIGHTS)


def classify(ann: dict):
    """返回分类名；噪音公告返回 None。"""
    if not ann:
        return None
    if is_abnormal(ann):
        return CAT_ABNORMAL
    if is_noise(ann):
        return None
    if is_halt(ann):
        return CAT_HALT
    if is_landmine(ann):
        return CAT_LANDMINE
    return CAT_DAILY


def classify_all(poster_data: list) -> dict:
    """把公告列表预分为四类（同一公告只进一类）。"""
    out = {cat: [] for cat in CATEGORY_ORDER}
    for ann in poster_data or []:
        cat = classify(ann)
        if cat:
            out[cat].append(ann)
    return out


# ---------- 异动公告否认句抽取 ----------

# 否认/澄清/占比低/影响有限等句式
DENIAL_PAT = re.compile(
    r"(不涉及|未涉及|无收入|没有收入|暂无收入|尚未产生收入|尚未形成收入|"
    r"未产生收入|未形成收入|未实现收入|收入占比[^，。；]{0,10}(?:极小|极低|较低|较小|很小|很低|不足|低)|"
    r"占比(?:极小|极低|较低|较小|很小|很低|不足)|占比不超|占比低于|占比不足|"
    r"尚未开展|未开展|暂未开展|尚未经营|尚未量产|未量产|未形成销售|尚未形成销售|"
    r"无直接|没有直接|不直接|贡献[^，。；]{0,10}(?:有限|极小|较小)|"
    r"影响甚微|影响较小|影响有限|"
    r"不存在[^，。；]{0,10}(?:业务|收入|合作|关系|订单|供货))"
)

# 业务/题材上下文词：避免把「不涉及发行股份」这类治理表述误判为概念否认
BIZ_CONTEXT = (
    "收入", "营收", "营业收入", "业务", "产品", "供货", "订单", "客户", "销售",
    "利润", "业绩", "量产", "生产", "经营", "技术", "研发", "应用", "领域",
    "项目", "产能", "机器人", "算力", "芯片", "半导体", "光刻", "存储", "量子",
    "密码", "航天", "卫星", "电池", "材料", "设备", "软件", "数据", "服务",
    "代理", "合作", "题材", "概念", "热点",
)

# 仅涉及治理/交易事项的否认，不属于题材概念证伪
NON_CONCEPT_KEYS = (
    "发行股份", "重大资产重组", "要约收购", "控股股东", "实际控制人",
    "应披露而未披露", "内幕信息", "内幕消息", "表决权", "可转债转股",
    "回购股份", "股权激励", "董事", "监事", "高级管理人员",
    "股票交易异常波动情形", "收盘价格涨幅偏离值", "收盘价格跌幅偏离值",
)

BOILERPLATE_PAT = re.compile(
    r"(保证公告内容|不存在任何虚假记载|误导性陈述或者重大遗漏|"
    r"真实、准确、完整|承担法律责任|敬请广大投资者|理性投资)"
)

KEY_SENTENCE_PAT = re.compile(
    r"(概念|热点|题材|关注度|收入|营业收入|营收|业务|产品|订单|供货|客户|"
    r"产能|量产|涨幅|跌幅|市盈率|市净率|风险|澄清|说明|经营|业绩|利润|"
    r"合作|投资|收购|重组|控制权)"
)


def _split_sentences(text: str) -> list:
    raw = (text or "").replace("\u3000", " ").replace("\xa0", " ")
    raw = raw.replace("\r", "\n")
    # 先去掉中文字符之间的换行/空格，再按句末标点或换行切分
    raw = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", raw)
    parts = re.split(r"[。；;！!\n]+", raw)
    out = []
    for part in parts:
        s = re.sub(r"\s+", " ", part).strip(" ：:，,")
        if s:
            out.append(s)
    return out


def is_denial_sentence(sentence: str) -> bool:
    """判断一句话是否构成「不涉及/无收入/占比低」等题材否认。"""
    s = clean_text(sentence)
    if not s or not DENIAL_PAT.search(s):
        return False
    if any(b in s for b in ("保证公告内容", "不存在任何虚假记载", "真实、准确、完整")):
        return False
    has_biz = any(k in s for k in BIZ_CONTEXT)
    if not has_biz:
        return False
    if any(k in s for k in NON_CONCEPT_KEYS) and not any(
        k in s for k in ("收入", "营收", "营业收入", "业务", "产品", "供货", "订单", "客户", "销售", "利润", "业绩", "量产", "生产")
    ):
        return False
    return True


def extract_denials(text: str) -> list:
    """返回文本中命中的否认句列表（已去重）。"""
    out = []
    for s in _split_sentences(text):
        if s in out:
            continue
        if is_denial_sentence(s):
            out.append(s)
    return out


def denial_excerpt(sentence: str, limit: int = 140) -> str:
    """截取否认句中最关键的一段（保留否定词及其前后的业务/收入表述）。"""
    s = clean_text(sentence)
    m = DENIAL_PAT.search(s)
    if not m:
        return s[:limit]
    start = 0 if m.start() <= 90 else m.start() - 55
    excerpt = s[start:start + limit].strip("，, ：:")
    return excerpt


def extract_abnormal_summary(text: str, max_len: int = 360) -> str:
    """从异动公告正文抽取要点：否认句优先，其次题材/业务/风险句。"""
    sents = [
        s for s in _split_sentences(text)
        if len(s) >= 8 and not BOILERPLATE_PAT.search(s)
    ]
    denials = [s for s in sents if is_denial_sentence(s)]
    keys = [
        s for s in sents
        if s not in denials and KEY_SENTENCE_PAT.search(s)
    ]
    ordered = denials[:3] + keys[:2]
    if not ordered:
        ordered = sents[:2]

    out, seen = [], set()
    total = 0
    for s in ordered:
        if s in seen:
            continue
        seen.add(s)
        piece = denial_excerpt(s, 200) if is_denial_sentence(s) else s[:180]
        if out and total + len(piece) > max_len:
            break
        out.append(piece)
        total += len(piece)
        if total >= max_len:
            break
    return "；".join(out)


def denied_stocks(poster_data: list) -> list:
    """提取异动公告中出现「不涉及/无收入/占比低」否认的个股。

    返回 [{"stock_name", "snippet"}]；snippet 用于生成后的风险提示。
    """
    out, seen = [], set()
    for ann in poster_data or []:
        if classify(ann) != CAT_ABNORMAL:
            continue
        name = (ann.get("股票名称") or "").strip()
        if not name:
            continue
        key = name.replace("Ａ", "A").replace(" ", "")
        if key in seen:
            continue
        src = (
            ann.get("公告摘要")
            or ann.get("公告正文")
            or ann.get("公告标题")
            or ""
        )
        hits = extract_denials(src)
        if not hits:
            hits = extract_denials(ann.get("公告标题") or "")
        if not hits:
            continue
        snippet = "；".join(denial_excerpt(h, 120) for h in hits[:2])
        seen.add(key)
        out.append({"stock_name": name, "snippet": snippet[:180]})
    return out


def clean_title_sentence(ann: dict, max_len: int = 140) -> str:
    """把公告标题压成以公司名开头时可直接接在「公司：」后的一句动作描述。"""
    name = (ann.get("股票名称") or "").strip()
    title = clean_text(ann.get("公告标题") or "")
    t = title
    # 去掉「公司简称:」前缀（东财标题常见重复前缀）
    for _ in range(3):
        m = re.match(r"^\s*([^:：]{1,14})[:：]\s*(.+)$", t)
        if m and (m.group(1) == name or name in m.group(1) or m.group(1) in name):
            t = m.group(2).strip()
        else:
            break
    if name and t.startswith(name):
        rest = t[len(name):]
        m = re.match(r"^[^\s，。:：]{0,14}?(?:股份有限公司|有限责任公司|有限公司)", rest)
        if m:
            t = rest[m.end():]
        else:
            t = rest.lstrip("：: -")
    t = re.sub(r"^关于", "", t)
    t = re.sub(r"的公告$", "", t)
    t = re.sub(r"公告$", "", t)
    t = re.sub(r"\s+", "", t).strip("：:，,。")
    t = re.split(r"[。；;！!]", t)[0].strip()
    if len(t) > max_len:
        t = t[:max_len]
    return t or title[:max_len]


def one_liner(ann: dict, category: str) -> str:
    """确定性兜底：为单条公告生成「公司：事件」一行（保留标题中的金额/比例）。"""
    name = (ann.get("股票名称") or "").strip()
    if category == CAT_ABNORMAL:
        summary = ann.get("公告摘要") or ""
        hits = extract_denials(summary)
        if hits:
            event = "异动公告澄清：" + denial_excerpt(hits[0], 120)
        elif summary:
            first = summary.split("；")[0].strip()
            event = first[:140] if first else clean_title_sentence(ann)
        else:
            event = clean_title_sentence(ann)
    else:
        event = clean_title_sentence(ann)
    return f"{name}：{event}" if name else event


def score_announcement(ann: dict, category: str) -> int:
    """按分类给公告排序打分（同公司只展示得分最高的一条）。"""
    ann = ann or {}
    title = ann.get("公告标题") or ""
    ann_type = ann.get("公告类型") or ""
    blob = f"{ann_type} {title}"

    if category == CAT_ABNORMAL:
        summary = ann.get("公告摘要") or ""
        score = 2 + min(len(summary) // 120, 4)
        if extract_denials(summary or title):
            score += 12
        return score

    if category == CAT_HALT:
        score = 4
        if "停牌" in blob:
            score += 2
        if "复牌" in blob:
            score += 3
        return score

    if category == CAT_LANDMINE:
        score = 0
        for kw, weight in LANDMINE_WEIGHTS:
            if kw in blob:
                score += weight
        if re.search(r"\d+(?:\.\d+)?\s*(?:亿元|万元|亿|万|%|元/股|倍)", blob):
            score += 2
        return score

    score = 0
    for kw, weight in DAILY_WEIGHTS:
        if kw in blob:
            score += weight
    score += 3 * len(re.findall(r"\d+(?:\.\d+)?\s*(?:亿元|万元|亿|万|%|元/股|倍)", blob))
    if re.search(r"\d", title):
        score += 1
    return score


def select_announcements(poster_data: list) -> dict:
    """四分类 + 噪声过滤 + 同公司择优去重 + 分类配额。"""
    grouped = classify_all(poster_data)
    selected = {}
    for cat in CATEGORY_ORDER:
        items = grouped.get(cat) or []
        scored = [
            (score_announcement(ann, cat), -idx, ann)
            for idx, ann in enumerate(items)
        ]
        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
        chosen, seen = [], set()
        limit = CATEGORY_LIMITS.get(cat, 15)
        for _score, _neg_idx, ann in scored:
            key = (ann.get("股票名称") or "").replace("Ａ", "A").replace(" ", "")
            if key and key in seen:
                continue
            if key:
                seen.add(key)
            chosen.append(ann)
            if len(chosen) >= limit:
                break
        selected[cat] = chosen
    return selected


def format_for_prompt(selected: dict) -> str:
    """把预分类、筛过的公告格式化为提示词素材（不含噪音公告）。"""
    lines = []
    for cat in CATEGORY_ORDER:
        lines.append(f"【{cat}】")
        items = (selected or {}).get(cat) or []
        if not items:
            lines.append("（无）")
            continue
        for ann in items:
            name = (ann.get("股票名称") or "").strip()
            title = (ann.get("公告标题") or "").strip()
            ann_type = (ann.get("公告类型") or "").strip()
            row = f"{name}\t{title}\t{ann_type}"
            if cat == CAT_ABNORMAL:
                summary = (ann.get("公告摘要") or "").strip()
                if summary:
                    row += f"\t公告要点：{summary}"
            lines.append(row)
    return "\n".join(lines)
