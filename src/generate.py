"""生成盘前纪要：依据去重新闻 + 板块梯队 + 模板，调用 Agnes 生成 analyz_panq.txt。"""
import os
import re

import agnes
import boards
import config
import date_utils
import yd_reason


def _read_template() -> str:
    with open(config.EXAMPLE_TEMPLATE, "r", encoding="utf-8") as f:
        return f.read()


def _tokenize_reason(reason: str) -> list:
    """把异动原因切分为语义 token：按 + 、/、空格、括号等分隔，保留 ≥3 字片段。"""
    import re as _re
    parts = _re.split(r"[+、,/，；;\s（）()【】\[\]]+", reason or "")
    return [p for p in (s.strip() for s in parts) if len(p) >= 3]


def _window_hits(reason: str, news_text: str, grams4: set) -> str | None:
    """在异动原因的 token 中找出现在新闻里的最长子串窗口（≥4 字；3 字 token 整词匹配）。

    用新闻 4-gram 集合预过滤，避免大量全文扫描。
    """
    best = None
    for tok in _tokenize_reason(reason):
        L = len(tok)
        if L == 3:
            if tok in news_text and best is None:
                best = tok
            continue
        for n in range(min(L, 10), 3, -1):
            for i in range(L - n + 1):
                w = tok[i:i + n]
                if w[:4] not in grams4:
                    continue
                if w in news_text:
                    if best is None or len(w) > len(best):
                        best = w
                    break
            if best is not None and len(best) >= n:
                break
    return best


def _matched_reason(reason: str, window: str | None, loc_hit: str | None = None) -> str:
    """抽取异动原因中与「本次命中概念」直接相关的语义片段，作为关注逻辑素材。

    按概念分隔符（+ 、/ ；等）切分原因，仅保留含命中窗口 window 的片段
    （3 字整词命中同样处理）；strong-loc 额外保留含新闻地域词的片段。
    window 片段优先于地域片段，命中片段内保持原文顺序——即使命中概念不是
    原因首词，也能把「本次新闻实际关注的角度」顶到最前，剔除与本次新闻
    无关的并存概念（如完整原因里的"商业航天/固态电池"等）。
    无法抽取任何片段时退回完整原因（如板块标签命中，无 reason 片段可截）。
    """
    segments = [s.strip() for s in re.split(r"[+/、；]+", reason or "") if s.strip()]
    keep = []
    for s in segments:
        if window and window in s and s not in keep:
            keep.append(s)
    if loc_hit:
        for s in segments:
            if loc_hit in s and s not in keep:
                keep.append(s)
    return "，".join(keep) if keep else (reason or "")


def _build_relevance_pool(yd_rows: list, news_text: str, records: list) -> list:
    """构建强关联个股池，返回去重后的池（最多 YD_POOL_MAX 条，强候选优先）。

    池1 主体直接命中（strong-entity）：异动原因 token 内 ≥4 字窗口原样出现在新闻
      且窗口非泛概念词（如「长江存储」），涵盖 参股/持股/供货/代理 等直接关系。
    池1b 产业+地域双重命中（strong-loc）：窗口为泛概念词（如「智能机器」）但
      原因同时含新闻地域词（如「深圳」）→ 同样置顶候选。
    池2 概念/板块命中（weak）：泛概念窗口或板块标签命中，供模型关联参考。
    """
    if not yd_rows or not news_text:
        return []
    # 新闻 4-gram 集合（预过滤用）
    grams4 = {news_text[i:i + 4] for i in range(len(news_text) - 3)}
    # 新闻命中的板块集合（与 boards.filter_by_news 同规则）
    sectors = {r["sector"] for r in records if r.get("sector")}
    matched_sectors = {s for s in sectors if s and s in news_text}
    # 新闻出现的地域词
    news_locs = {loc for loc in yd_reason.LOCATIONS if loc in news_text}
    # 泛概念词库：板块名 ∪ 全量 labels ∪ 地域词，用于降级泛命中
    generic = set(matched_sectors) | set(yd_reason.LOCATIONS)
    for row in yd_rows:
        for lb in row.get("labels", []):
            if lb:
                generic.add(lb)

    strong, weak, seen = [], [], set()
    for row in yd_rows:
        code = row["stock_code"]
        if not code or code in seen:
            continue
        seen.add(code)  # 无论入池与否均标记，保持与库顺序一致的"首个优先"
        reason = row["reason"] or ""
        entry = dict(row)

        window = _window_hits(reason, news_text, grams4)
        is_generic = bool(window) and any(window in g for g in generic)
        loc_hit = next((loc for loc in news_locs if loc in reason), None)

        if window and not is_generic:
            entry["pool_type"] = "strong-entity"
            entry["match"] = window
            entry["reason"] = _matched_reason(reason, window)
            strong.append(entry)
        elif window and loc_hit:
            entry["pool_type"] = "strong-loc"
            entry["match"] = f"{window}+{loc_hit}(地域)"
            entry["reason"] = _matched_reason(reason, window, loc_hit)
            strong.append(entry)
        elif window:
            entry["pool_type"] = "weak-concept"
            entry["match"] = window
            entry["reason"] = _matched_reason(reason, window)
            weak.append(entry)
        elif matched_sectors:
            blob = reason + "".join(row.get("labels", []))
            sec = next((s for s in matched_sectors if s in blob), None)
            if sec:
                entry["pool_type"] = "weak-sector"
                entry["match"] = sec
                entry["reason"] = _matched_reason(reason, sec)
                weak.append(entry)

    # 强候选按命中窗口长度降序（越长越具体），弱候选按库序
    strong.sort(key=lambda e: len(e["match"]), reverse=True)
    pool = strong + weak
    if len(pool) > config.YD_POOL_MAX:
        pool = pool[: config.YD_POOL_MAX]
    n_e = sum(1 for p in pool if p["pool_type"] == "strong-entity")
    n_l = sum(1 for p in pool if p["pool_type"] == "strong-loc")
    print(f"[GEN] 强关联池: 主体命中 {n_e} + 产业+地域 {n_l} + 概念候选 {len(pool) - n_e - n_l}，共 {len(pool)} 条")
    return pool


def _build_news_text(events: list) -> str:
    # Gemini 1M 上下文，放宽上限：最多取前 400 条，单条正文 3000 字
    events = events[:400]
    lines = []
    for i, e in enumerate(events, 1):
        detail = (e.get("detail") or e.get("summary") or "")[:3000]
        lines.append(f"【事件{i}】信源:{e.get('source','')} | 标题:{e.get('title','')}\n{detail}")
    return "\n\n".join(lines)


def _drop_placeholder_lines(text: str) -> tuple:
    """移除含 <......> 占位符的行，返回 (清理后文本, 移除行数)。"""
    out, dropped = [], 0
    for line in text.splitlines():
        if re.search(r"<[^>\n]{1,80}>", line):
            dropped += 1
            continue
        out.append(line)
    return "\n".join(out), dropped


def _norm_sentence(s: str) -> str:
    return re.sub(r"[\s\-–—]", "", s)


def _template_leaks(text: str, template: str) -> list:
    """找出输出中与模板逐字雷同的长句（≥15 个有效字符，跳过表头行）。"""
    out_n = _norm_sentence(text)
    leaks = []
    for seg in re.split(r"[。；\n]", template):
        if "\t" in seg:
            continue
        ns = _norm_sentence(seg)
        if len(ns) >= 15 and ns in out_n:
            leaks.append(seg.strip())
    return leaks


def _filter_company_rows(text: str, poster_data: list) -> tuple:
    """删除第三段「公司与个股」中不在公告数据内的公司行，返回 (文本, 删除行数)。"""
    names = {a.get("股票名称") for a in (poster_data or []) if a.get("股票名称")}
    if not names:
        return text, 0
    out, dropped, in_sec = [], 0, False
    for line in text.splitlines():
        if line.strip().startswith("三、公司与个股"):
            in_sec = True
        elif line.strip().startswith("四、"):
            in_sec = False
        if in_sec and "\t" in line:
            cols = [c.strip() for c in line.split("\t")]
            if len(cols) >= 3 and cols[0] not in ("公司", "股票名称"):
                if cols[0] not in names and not any(cols[0].startswith(n) or n.startswith(cols[0]) for n in names):
                    print(f"[GEN][WARN] 第三段公司缺少公告依据，已删除: {cols[0]}")
                    dropped += 1
                    continue
        out.append(line)
    return "\n".join(out), dropped


def _ensure_asia_section(text: str, market_text: str) -> str:
    """第四段缺少日韩行情时，用真实行情数据自动补一条。"""
    if not market_text or ("日经" in text and ("韩国" in text or "KOSPI" in text)):
        return text
    lines = market_text.splitlines()
    try:
        i = next(idx for idx, l in enumerate(lines) if "亚太市场今日开盘" in l)
    except StopIteration:
        return text
    asia = [l.strip()[2:].strip() for l in lines[i + 1:] if l.strip().startswith("- ")]
    if not asia:
        return text

    heads = [l for l in asia if "涨跌幅" in l]
    title_parts = []
    for h in heads:
        name = h.split("：")[0]
        m = re.search(r"涨跌幅([+-]?\d+\.\d+)%", h)
        if m:
            title_parts.append(f"{name}{'涨' if float(m.group(1)) >= 0 else '跌'}{abs(float(m.group(1))):.2f}%")
    if not title_parts:
        return text
    body = "；".join(h.replace("涨跌幅", "涨跌幅") for h in heads)

    block = text.splitlines()
    start = next((idx for idx, l in enumerate(block) if l.strip().startswith("四、")), None)
    if start is None:
        return text
    end = next((idx for idx, l in enumerate(block) if idx > start and l.strip().startswith("五、")), len(block))
    seg = block[start:end]
    numbers = [int(m.group(1)) for l in seg for m in [re.match(r"^\s*(\d+)\.", l)] if m]
    num = (max(numbers) + 1) if numbers else 1
    insert_at = end
    while insert_at > start and not block[insert_at - 1].strip():
        insert_at -= 1
    new_lines = [f"{num}. 日韩股市：{'、'.join(title_parts)}", body, ""]
    block[insert_at:insert_at] = new_lines
    print("[GEN][WARN] 模型漏写日韩股市，已用实时行情补入第四段")
    return "\n".join(block)


def _fact_check(text: str, board_records: list, yd_rows: list) -> None:
    """生成后事实自检：个股来源、跨主题重复、无依据的指数权重断言。仅告警。"""
    known = {r.get("stock_name") for r in board_records if r.get("stock_name")}
    known |= {r.get("stock_name") for r in (yd_rows or []) if r.get("stock_name")}

    seen = {}
    for line in text.splitlines():
        cols = line.split("\t")
        if len(cols) < 3:
            continue
        name, perf = cols[0].strip(), cols[1].strip()
        if not name or name in ("股票名称", "公司") or not ("板（" in perf or "强关联" in perf):
            continue
        if known and name not in known:
            print(f"[GEN][WARN] 个股未在板块梯队/异动原因库中: {name}")
        seen.setdefault(name, []).append(perf)

    dup = {n: v for n, v in seen.items() if len(v) > 1}
    for n, v in dup.items():
        print(f"[GEN][WARN] 个股跨主题重复出现: {n} × {len(v)}")

    for m in re.finditer(r"[^。\n]*(?:纳入|计入)[^。\n]*(?:指数|综指|权重)[^。\n]*", text):
        print(f"[GEN][WARN] 指数/权重类断言需人工核对: {m.group(0)[:80]}")


def _sanitize_advice_words(text: str) -> tuple:
    """统一「策略见解」标题并清除「建议/推荐」等投资建议字样，返回 (文本, 替换次数)。"""
    origin = text
    text = text.replace("核心策略", "策略见解")
    text = text.replace("盘前总结与配置建议", "盘前总结与策略见解")
    text = text.replace("建议投资者", "投资者可")
    text = text.replace("建议关注", "关注")
    text = text.replace("推荐关注", "关注")
    text = text.replace("建议：", "思路：")
    text = text.replace("建议:", "思路：")
    text = text.replace("建议", "")
    text = text.replace("推荐", "")
    text = re.sub(r"[，,]\s*[。；]", "。", text)
    text = re.sub(r"[，,]{2,}", "，", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    changed = len(re.findall(r"建议|推荐|核心策略", origin))
    if changed:
        print(f"[GEN][WARN] 清除投资建议类措辞 {changed} 处（建议/推荐/核心策略）")
    return text, changed


def run(events: list, board_records: list, date8: str, out_dir: str,
        yd_rows: list = None, poster_data: list = None,
        events_limit_down: list = None, prev_trade_date: str = None,
        market_text: str = "") -> str:
    os.makedirs(out_dir, exist_ok=True)
    template = _read_template()
    news_text = _build_news_text(events)
    cn_date = date_utils.cn_date_from_8(date8)

    # 新闻时间窗：[上一交易日 15:00, 现在]
    if prev_trade_date:
        window_text = (
            f"{date_utils.cn_date_from_8(prev_trade_date)} 15:00（上一交易日收盘）至现在"
        )
    else:
        window_text = f"{cn_date} 00:00 至现在"

    # 昨日 events 跌停清单（作为"昨日调整/风险提示"唯一数据源之一；无可省略）
    events_ld = events_limit_down or []
    events_ld_text = "\n".join(events_ld) if events_ld else "（无跌停记录）"

    # 按新闻筛选相关板块个股，降低 token 量
    relevant = boards.filter_by_news(board_records, news_text)
    import json
    boards_json = json.dumps(relevant, ensure_ascii=False, indent=2)

    # 强关联个股池（异动原因库 × 新闻）
    pool = _build_relevance_pool(yd_rows or [], news_text, board_records)
    pool_json = json.dumps(pool, ensure_ascii=False, indent=2)

    # 公告数据格式化（供"正面信息"/"负面信息"使用）
    poster_lines = []
    for ann in (poster_data or []):
        poster_lines.append(
            f"{ann.get('股票名称','')}\t{ann.get('公告标题','')}\t{ann.get('公告类型','')}"
        )
    poster_text = "\n".join(poster_lines) if poster_lines else "（无公告数据）"

    system = (
        "你是专业的 A 股盘前资讯分析师。请严格依据提供的去重新闻与板块梯队数据，"
        "按给定模板的版式生成盘前纪要。"
    )
    user = f"""# 任务
依据下方「去重新闻」与「板块梯队数据」，严格按照「模板示例」的七段版式生成《A股盘前纪要》。
只分析新闻对 A 股沪深两市的影响，不分析 ST / *ST 股票；输出内容中不要出现文件名。

# 标题日期的硬性要求（最重要）
- 本篇纪要的标题必须是「{cn_date} A股盘前纪要」，日期严禁使用其它任何日期。
- 即使下方新闻中提及了其它日期（如次一交易日），标题与开篇日期也必须固定为 {cn_date}。

# 新闻时效要求
- 本纪要的新闻有效时间窗为：{window_text}，只能使用该时间窗内的新闻。
- 新闻正文中夹带的历史数据（如「截至8月」「去年」「上月」「一季度」等早于时间窗的统计值）不得当作当日或最新数据引用，尤其不得写入「大势与宏观」「近期表现」；无法确认时点的数据一律不写。
- 「板块梯队数据」的 trade_date 同样受限：只使用最近 {config.BOARDS_RECENT_DAYS} 个交易日内的记录。

# 上一交易日与亚太市场数据（真实行情）
- 「大势与宏观」第一段必须描述上一交易日行情：主要指数收盘点位、涨跌幅、两市成交额/市场情绪，数字只能取自下方「上一交易日市场数据」；该数据缺失时只写宏观判断，严禁编造点位或使用记忆中的数字。
- 「国际市场与商品」必须写入日韩股市今日开盘情况（日经225、韩国KOSPI 的涨跌与开盘/现价），数据取自下方「上一交易日市场数据」，即使新闻未提及也不得省略；无该数据时才可省略。

# 用词与合规要求
- 全文禁止出现「建议」「推荐」以及「建议投资者」「建议关注」等字样，不得向读者给出任何投资操作指令。
- 第七段结尾统一使用「策略见解：」作为标题（不得写「核心策略」），只陈述市场逻辑、观察思路与仓位节奏，语气为客观陈述。
- 需要表达方向偏好时，用「关注」「观察」「留意」等中性表述，替代「建议买入/建议配置」这类措辞。

# 分类与标注要求
- 领域标签：宏观经济、行业政策、国际市场、公司个股、商品价格、国际股市等。
- 影响指数：重大利好 / 一般利好 / 中性 / 一般利空 / 重大利空。
- 影响范围：大盘整体 / 特定板块 / 单一个股。对特定板块利好时，仅结合「板块梯队数据」给出板块中容易大涨（尤其涨停）的个股；若梯队数据中无相关个股，则不列个股（严禁自行补充或联网检索）。
- 亚洲其他市场强制写入：若新闻中包含日本股市、韩国股市等亚洲其他市场（尤其开盘表现、涨跌、重要异动），必须写入「国际市场与商品」部分，不得省略。
- 判断可溯源：「重大产业与政策」每条开篇的「X受高度关注/倍受关注」等定性判断，必须由该条新闻全文直接支撑；新闻中未出现、或不能谨慎推出的概念，禁止写入该条判断。多条概念并存时，按新闻原文的强调顺序与篇幅标注重点，严禁因个股关联池或板块梯队中存在某概念就抬高其关注度。
- 昨日调整数据约束：「昨日调整明显方向」「风险提示」中涉及个股跌幅/跌停/涨停/连板的描述，只能引用「昨日个股异动」中的跌停/触及跌停记录，或当日新闻中明确出现的内容。若「昨日个股异动」为"（无跌停记录）"且当日新闻也未提及相关调整，则该板块的风险提示改为「短线情绪需观察板块内分化」或直接省略，禁止凭空编造个股涨跌。
- 模板骨架约束：模板示例中的 `<......>` 均为待填占位符，必须替换为当日真实内容；严禁把尖括号占位符本身、或占位符内的说明文字（如「取自当日新闻」）输出到纪要中。模板中的段落顺序与表格列名可以沿用，其余文字一律全新撰写。
- 模板内容禁用：模板示例（下方「模板示例」段）仅提供版式参考，不得逐句复用其表述；任何与模板长句雷同的句子都视为错误。
- 空段处理：模板中的「（……则省略）」提示表示该段可整段不输出，不要保留提示文字或写「无数据」。
- 近期表现列强制带日期：格式必须为「X天X板（M/D）」，日期取自板块梯队数据的 trade_date 字段（YYYYMMDD 转为 M/D，如 20260827 → 8/27）。同一只个股即使多日涨停，也只列最近一次涨停的信息，不重复列举历史涨停日。

# 强关联个股规则（置顶规则，优先级高于涨停梯队排序）
- 「个股关联池」来自异动原因库，每条含 stock_name/reason/labels 及 pool_type（命中方式）与 match（命中片段）：
  · strong-entity：reason 中存在新闻主体直接关联（如「长江存储IPO」↔ reason「参股长江存储」「供货长江存储」），最强信号。
  · strong-loc：产业概念命中 + reason 同时含新闻地域（如「深圳机器人方案」↔ reason 含「机器人」且含「深圳」），同置顶。
  · weak-concept / weak-sector：仅概念/板块重合，供参考，不算强关联。
- 新闻涉及特定主体（公司/项目/产品/指数）且池中个股与其有 参股/持股/供货/代理/中标/合作/收购 等直接关系 → 该股为该新闻「强关联股」。
- 强关联股必须排在对应主题个股表的最前面（先于涨停梯队股）。
- 强关联股即使不在涨停梯队中，也必须纳入该主题的个股表：近期表现列填「强关联」，关注逻辑以其异动原因中的「命中片段」为主。
- 关注逻辑溯源：个股表「关注逻辑」列只能写本次新闻实际命中的概念（个股关联池的 match 命中片段 / reason 中与 match 相关的片段），严禁照抄完整异动原因。reason 已剔除与本次新闻无关的并存概念；若 reason 内仍含无关概念（如商业航天、固态电池等），也不得写入关注逻辑。
- 表题一致：某主题个股表下的每只股，其「关注逻辑」必须与该主题直接相关；命中概念≠异动原因首词时，以命中概念为准；若个股命中的概念与当前主题表不符，则该股不应出现在此表（写入其命中概念对应的主题表）。
- 仅泛概念重合（同属"机器人"概念但无主体/地域直接关联）不算强关联，不得置顶。

# 正面/负面信息规则（第三段「公司与个股」）
- 「正面信息」和「负面/需关注信息」必须且只能使用「公告数据」中的真实公司公告，严禁使用「个股关联池」（异动原因库）中的内容。
- 表格第一列的公司名必须出现在「公告数据」中；不在其中的公司（包括关联池里带「公告Q1增长」等历史异动原因的个股）一律不得写入本段。
- 「公告数据」的公告标题已包含季度口径（如「前三季度」「第三季度」），照标题表述，不得改写为「一季度」等过期口径。
- 公告数据格式：股票名称\t公告标题\t公告类型。从中筛选利好/利空事件填入表格。
- 若公告数据为空，该段写"暂无重要公告"即可，切勿编造。

# 模板示例（严格参照其结构与风格，仅参考版式，不要照搬其日期与内容）
{template}

# 板块梯队数据（JSON，仅含最近 {config.BOARDS_RECENT_DAYS} 个交易日的活跃涨停个股，供你关联个股使用）
{boards_json}

# 个股关联池（异动原因库，命中当日新闻；reason 为其历史异动原因，labels 为概念标签）
{pool_json}

# 公告数据（东方财富公告 API，上个交易日15:00至当前的公司公告，含公告标题与类型）
{poster_text}

# 昨日个股异动（跌停/触及跌停，来自上一交易日 events 文档；"昨日调整明显方向/风险提示"唯一数据源）
{events_ld_text}

# 上一交易日市场数据（真实行情：指数收盘、市场情绪、亚太市场开盘；大势与宏观/国际市场必须以此为准）
{market_text or "（无数据）"}

# 去重新闻（已跨源去重，每条标注首个信源）
{news_text}

请直接输出完整纪要正文（必须以「{cn_date} A股盘前纪要」作为首行标题）。"""

    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]
    print(
        f"[GEN] 送入模型: 提示词 {len(system) + len(user)} 字符，硬超时 {config.MODEL_CALL_BUDGET_SEC:.0f}s",
        flush=True,
    )
    text = agnes.agnes_chat(messages, temperature=0.3, max_tokens=65500, retries=3)
    print(f"[GEN] 模型返回 {len(text or '')} 字符", flush=True)

    # 占位符泄漏清理：删除含 <......> 占位符的行（模板占位未被替换时）
    text, dropped = _drop_placeholder_lines(text)
    if dropped:
        print(f"[GEN][WARN] 已移除 {dropped} 行未替换的模板占位符")

    # 第三段公司行必须来自公告数据（防止误用个股关联池历史原因）
    text, dropped = _filter_company_rows(text, poster_data)
    if dropped:
        print(f"[GEN][WARN] 已移除 {dropped} 行无公告依据的公司行")

    # 第四段日韩行情兜底
    text = _ensure_asia_section(text, market_text)

    # 统一「策略见解」标题并清除投资建议类措辞
    text, _ = _sanitize_advice_words(text)

    # 模板长句雷同自检（仅告警，不自动改写）
    leaks = _template_leaks(text, template)
    if leaks:
        print(f"[GEN][WARN] 与模板雷同的长句 {len(leaks)} 处：")
        for s in leaks:
            print(f"  - {s[:80]}")

    # 事实自检（个股来源 / 跨主题重复 / 指数权重断言）
    _fact_check(text, board_records, yd_rows or [])

    # 强制规范化标题日期：无论模型输出何种日期，统一为运行日
    text = re.sub(
        r"\d{1,2}月\d{1,2}日\s*A股盘前纪要",
        f"{cn_date} A股盘前纪要",
        text,
    )

    # 文末固定追加 AI 免责声明（程序化追加，不交给模型生成，保证逐字稳定）
    if config.PANQ_DISCLAIMER:
        text = text.rstrip() + "\n\n" + config.PANQ_DISCLAIMER + "\n"

    out_path = os.path.join(out_dir, f"{date8}_analyz_panq.txt")
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(text)
    print(f"[GEN] 纪要已生成: {out_path} ({len(text)} 字符)")
    return out_path
