"""百度文心预研：对「重大产业与政策」候选新闻逐条请文心判断「影响大盘」还是「刺激个股」，
刺激个股的再让文心给出个股清单，供生成阶段的大模型使用。

链路（main.py 在板块梯队合并之后、生成纪要之前调用 enrich()）：
  1. select_events() 按重要性顺序挑出「重大产业与政策」候选事件（只跳过整页早报汇总与海外行情回顾）；
  2. build_question() 为每条事件构造提问：要求文心先判断「影响大盘」（按大盘整体模板，不列个股）或「刺激个股」（再输出“股票名称：关注原因”、最多 N 条、总字数不超过 M 字）；
  3. 通过 node 子进程调用 chatbaidu 项目的 src/bridge.js（Playwright 驱动文心网页版）：
     - 本机：复用持久化登录态目录（chatbaidu/data/baidu-profile，npm run login 生成）；
     - 流水线：用 WENXIN_COOKIES_FILE 指向的 Cookie JSON（GitHub Secret WENXIN_COOKIES_JSON 写出），注入全新浏览器上下文；
  4. parse_verdict()/parse_picks() 把文心回复解析成 verdict（market/stocks）、note、picks 写入报告（落盘 pqian/wenxin/<date8>_wenxin.json，由 main.py 上传 R2）。

任何一步失败（未找到 chatbaidu / node / 登录态、登录失效、游客登录墙、超时、风控无有效回答）都只记录原因并返回空结果；
generate.run() 拿不到文心结果时自然沿用 panq 原有方法（板块梯队 + 异动原因库 + 产业链映射），即备用方案。
"""
import json
import os
import re
import shutil
import subprocess

import chain
import config
import importance

# 负面词：标题出现（或正文开头出现）即视为利空/风险事件，不交给文心；利空事件仍由 panq 原有方法处理
NEGATIVE_WORDS = (
    "减持", "处罚", "立案", "下修", "召回", "下滑", "亏损", "制裁", "退市", "停产",
    "造假", "暴跌", "辞职", "辞任", "免职", "被查", "失联", "退单", "跌停", "降价",
    "价格战", "产能过剩", "禁令", "反倾销", "诉讼", "冻结", "事故", "终止", "违规",
)

# 元信息词：文心回复里偶尔夹带「按新闻原文格式判断」「说明：…」这类说明行，
# 不能当成股票名解析（如「按新闻原文格式判断：…」）
_META_WORDS = re.compile(
    r"(方向|标的|关注|如下|以下|总结|结论|逻辑|股票|个股|梯队|板块|思路|建议|原因|映射"
    r"|判断|格式|原文|新闻|回复|回答|输出|说明|要求|规则|模板|提示|示例|按照|上述)"
)
_SOURCE_TITLE_RE = re.compile(
    r"《新闻联播》|新闻联播.{0,8}要闻|要闻\d+条|^早报$|早盘$|早报$|盘前必读|财经早餐|^(?:东方财富|财联社|同花顺|第一财经)"
)


def _is_roundup_title(title: str) -> bool:
    """整页早报、新闻联播要闻汇总等不是单一事件，不交给文心。"""
    t = re.sub(r"\s+", "", title or "")
    return bool(t) and bool(_SOURCE_TITLE_RE.search(t))


def resolve_chatbaidu_dir() -> str:
    """定位 chatbaidu 项目（含 src/bridge.js）：优先环境变量 CHATBAIDU_DIR，其次仓库同级/上级目录。"""
    root = config.WORKSPACE_ROOT
    cands = []
    if config.CHATBAIDU_DIR:
        cands.append(config.CHATBAIDU_DIR)
    cands += [
        os.path.join(os.path.dirname(root), "chatbaidu"),
        os.path.join(os.path.dirname(os.path.dirname(root)), "chatbaidu"),
        os.path.join(root, "chatbaidu"),
        # 仓库内同步的运行时副本（GitHub Actions 上没有本机 chatbaidu 时使用）
        os.path.join(root, "tools", "chatbaidu"),
    ]
    for c in cands:
        if c and os.path.isfile(os.path.join(c, "src", "bridge.js")):
            return os.path.abspath(c)
    return ""


def sector_names(board_records: list) -> set:
    """板块梯队里出现过的板块名（含「A+B」组合拆分后的子名），用于判断新闻是否落到具体板块。"""
    names = set()
    for r in board_records or []:
        s = (r.get("sector") or "").strip()
        if len(s) >= 2:
            names.add(s)
        for part in re.split(r"[+、/，,]", s):
            part = part.strip()
            if len(part) >= 2:
                names.add(part)
    return names


def select_events(events: list, board_records: list = None, limit: int = None,
                  skipped: list = None) -> list:
    """挑选要交给文心判断的事件（按传入的重要性顺序取前 limit 条，即「重大产业与政策」候选）。

    不再按规则预先排除利空/宏观/泛板块/无主线新闻：筛选出的每条候选新闻都发给文心，
    由文心判断属于「影响大盘」（按大盘整体模板，不列个股）还是「刺激个股」（再给出个股清单）。
    只跳过两类不会进入「二、」的事件（写入 skipped，便于日志核对）：
      - 整页早报/要闻汇总（不是单一事件）；
      - 海外整体行情回顾（只在「四、国际市场与商品」体现）。
    tags 仅用于日志（命中的产业链/板块/全球龙头信号，不代表预先判定为刺激个股）。
    返回 [{"idx": 事件序号(1起), "event": 事件, "title", "tags": [命中信号]}]。
    """
    limit = config.WENXIN_MAX_EVENTS if limit is None else limit
    if limit <= 0:
        return []
    sectors = sector_names(board_records)
    picked = []
    for idx, e in enumerate(events or [], 1):
        title = (e.get("title") or "").strip()
        if not title:
            continue
        if _is_roundup_title(title):
            if skipped is not None:
                skipped.append({"idx": idx, "title": title, "reason": "整页早报/要闻汇总，非单一事件"})
            continue
        if importance.is_market_recap_event(title):
            if skipped is not None:
                skipped.append({"idx": idx, "title": title, "reason": "整体行情回顾（四、国际市场与商品体现）"})
            continue
        detail = (e.get("detail") or e.get("summary") or "")
        blob = f"{title} {detail}"

        tags = []
        rules = chain.match(blob)
        if rules:
            tags.append("产业链:" + "/".join(r["name"] for r in rules))
        hit_sectors = sorted({s for s in sectors if s in blob}, key=len, reverse=True)
        if hit_sectors:
            tags.append("板块:" + "/".join(hit_sectors[:2]))
        if any(k in blob for k in importance.GLOBAL_LEADER_TERMS):
            tags.append("全球龙头")

        picked.append({"idx": idx, "event": e, "title": title, "tags": tags})
        if len(picked) >= limit:
            break
    return picked


def _recent_hint(blob: str, board_records: list, max_n: int = 8) -> str:
    """该事件对应板块最近 N 日涨停/异动个股（板块梯队数据），作为「近期市场表现」的参考线索。"""
    if not board_records:
        return ""
    sectors = [s for s in sector_names(board_records) if s in blob]
    if not sectors:
        return ""
    dates = sorted({r.get("trade_date") or "" for r in board_records if r.get("trade_date")})
    if not dates:
        return ""
    cutoff = dates[-min(len(dates), config.BOARDS_RECENT_DAYS)]
    best = {}
    for r in board_records:
        if (r.get("sector") or "").strip() not in sectors:
            continue
        d = r.get("trade_date") or ""
        if cutoff and d < cutoff:
            continue
        name = (r.get("stock_name") or "").strip()
        if not name or "ST" in name.upper():
            continue
        cur = best.get(name)
        if cur is None or d > (cur.get("trade_date") or ""):
            best[name] = r
    if not best:
        return ""
    rows = sorted(best.values(), key=lambda r: (r.get("trade_date") or ""), reverse=True)[:max_n]
    parts = []
    for r in rows:
        d = r.get("trade_date") or ""
        md = f"{int(d[4:6])}/{int(d[6:8])}" if len(d) == 8 and d.isdigit() else d
        tier = (r.get("tier") or "").strip() or "涨停"
        parts.append(f"{r.get('stock_name', '')} {tier}（{md}）")
    return "、".join(parts)


def build_question(event: dict, board_records: list = None) -> str:
    """构造发给文心的盘前新闻提问（与 chatbaidu/questions.txt 的格式约束一致）。"""
    title = (event.get("title") or "").strip()
    detail = re.sub(r"\s+", " ", event.get("detail") or event.get("summary") or "").strip()
    if len(detail) > 600:
        detail = detail[:600].rstrip("，。；、,; ") + "…"
    head = title if title.endswith(("。", "！", "？", "；")) else title + "。"
    body = f"{head}{detail}" if detail else head
    # 不再把「该主题近几日涨停/异动个股」的参考名单塞进提问：名单等于提前给了候选股，
    # 会引导文心只从名单里挑，因此提问只保留新闻标题+正文，让文心自行判断。
    tail = (
        "这是一条盘前新闻，请判断它对今天A股的影响属于哪一类，并严格按以下两类格式之一回复，"
        "不要输出这两类以外的任何文字（不要开场白、标题、编号、表格、总结、风险提示或免责声明）：\n"
        "第一类：如果这条新闻只影响大盘整体（如宏观政策、制度安排、普涨普跌），或只是泛泛的板块情绪、"
        "难以对应到具体受益个股，第一行写“影响大盘”，第二行用一句话（不超过30字）说明理由。\n"
        "第二类：如果这条新闻可能刺激具体个股今天上涨或涨停（包括监管收紧、利空类新闻里受益的替代/安全等方向），"
        f"第一行写“刺激个股”，第二行起每行一条，写成“股票名称：关注原因”；最多{config.WENXIN_MAX_ITEMS}条；"
        "每条关注原因必须是一句完整短句（不超过20字），只写该股与新闻的题材/业务关联，"
        "不要写连板天数、涨停、涨跌幅、主力资金等行情数据（这些由系统按真实行情填写）；"
        f"全文（含标点）不超过{config.WENXIN_MAX_CHARS}字。"
    )
    return body + tail


# 关注原因里不能作为句尾的悬空词（截断或模型写出半句时清理）
_REASON_TAIL = (
    "自身即为", "即为", "以及", "包括", "其中", "主要是", "主要", "有望", "等", "并", "且", "而",
)


# 行情表现类表述：文心回复/模型偶尔把「X天X板、涨停、涨超N%、主力净流入」写进关注原因，
# 这些数据未经行情/板块梯队核对（如「荣联科技：三天两板」实际板块梯队最新为 1 天 1 板），
# 容易与实际不符；近期表现只以表格「近期表现」列（板块梯队真实数据）为准，关注原因只保留题材逻辑。
_PERF_CLAIM_RES = (
    re.compile(r"[一二三四五六七八九十两\d]+\s*[天日]\s*[一二三四五六七八九十两\d]+\s*板"),
    re.compile(r"[一二三四五六七八九十两\d]+\s*连板"),
    re.compile(r"\d+\s*cm\s*(?:涨停|跌停)", re.I),
    re.compile(r"(?:首板|涨停|跌停|封板|一字板|地天板|晋级)"),
    re.compile(r"(?:涨|跌)(?:超|近|逾|约)?\s*\d+(?:\.\d+)?\s*%"),
    re.compile(r"封单[^，,。；;、]*"),
    re.compile(r"主力(?:净)?(?:流入|流出|抢筹|加仓|减仓)[^，,。；;、]*"),
    re.compile(r"资金(?:承接|抢筹|回流|流入|关注)[^，,。；;、]*"),
    re.compile(r"近\s*\d+\s*[日个]"),
    re.compile(r"连续(?:调整|回调|下跌|上涨|大涨|大跌)"),
    re.compile(r"回调|反弹预期"),
    re.compile(r"(?:缩量|放量|连阴|连阳|超跌|回踩|洗盘)"),
    re.compile(r"\d+\s*板"),
)
# 去掉行情表述后残留在分句首尾的虚词（只在命中行情表述的分句上做首尾清理）
_PERF_EDGE_TOKENS = (
    "盘中一度", "今日", "昨日", "今天", "昨天", "早盘", "盘中", "盘初", "开盘", "收盘", "尾盘",
    "一度", "近期", "此前", "前期", "目前", "当前", "斩获", "走出", "录得", "封上", "封住", "现报",
    "仍有", "连续", "顺势", "且", "并", "又", "已", "现", "后", "曾", "仍", "封", "则", "也", "均", "都",
    "涨", "跌", "超", "近", "逾", "约", "达", "收", "报", "即",
)
_PERF_EDGE_HEAD_RE = re.compile(
    "(?:" + "|".join(re.escape(t) for t in sorted(_PERF_EDGE_TOKENS, key=len, reverse=True)) + ")+"
)
_PERF_EDGE_TAIL_RE = re.compile(
    "(?:" + "|".join(re.escape(t) for t in sorted(_PERF_EDGE_TOKENS, key=len, reverse=True)) + ")$"
)


def _strip_perf_edges(clause: str) -> str:
    c = clause.strip(" ，,、")
    for _ in range(8):
        m = _PERF_EDGE_HEAD_RE.match(c)
        if m and m.end() > 0:
            c = c[m.end():].strip(" ，,、")
            continue
        m = _PERF_EDGE_TAIL_RE.search(c)
        if m and m.start() < len(c):
            c = c[:m.start()].strip(" ，,、")
            continue
        break
    return c


def strip_perf_claims(text: str) -> str:
    """去掉关注原因里的行情表现类表述（X天X板/涨停/涨超N%/主力净流入…），只保留题材逻辑。

    按分句处理：命中行情类表述的分句，去掉该表述及首尾虚词后若不足 4 字（整句都是行情数据）
    则整句删除；剩余部分（如「网安龙头11天7板」→「网安龙头」）保留。
    """
    s = str(text or "")
    if not any(r.search(s) for r in _PERF_CLAIM_RES):
        return s
    parts = re.split(r"([，,；;。])", s)
    out = []
    for k in range(0, len(parts), 2):
        clause, sep = parts[k], (parts[k + 1] if k + 1 < len(parts) else "")
        if clause and any(r.search(clause) for r in _PERF_CLAIM_RES):
            for r in _PERF_CLAIM_RES:
                clause = r.sub("", clause)
            clause = _strip_perf_edges(clause)
            if len(clause) < 4:
                continue  # 整句都是行情表现，丢弃
        clause = clause.strip()
        if clause:
            out.append((clause, sep))
    if not out:
        return ""
    res = "".join(c + sp for c, sp in out).strip("，,；;。 ")
    return res


def tidy_reason(reason: str, limit: int = 24) -> str:
    """把关注原因整理成一句完整短句：去掉悬空尾词，过长时截到分句边界。

    文心/模型输出偶尔是半句话（如「…自身即为」）或长篇罗列，这里统一收敛为
    一句完整短句（默认不超过 24 字；表格「关注逻辑」列用 30 字）。
    """
    s = re.sub(r"\s+", " ", str(reason or "")).strip().strip("*\x60 ")

    def _strip_tail(x: str) -> str:
        changed = True
        while changed and x:
            changed = False
            x = x.rstrip(" ，,、；;：:—-")
            for t in _REASON_TAIL:
                if x.endswith(t) and len(x) > len(t):
                    x = x[: -len(t)]
                    changed = True
                    break
        return x

    def _clean(x: str) -> str:
        x = _strip_tail(x)
        # 去掉不成句的日期尾巴（如「…，12月28」缺「日」）、孤立数字尾巴
        x2 = re.sub(r"[，,、；;]?\s*\d{1,2}月(?:\d{1,2})?$", "", x)
        if x2 != x:
            x = _strip_tail(x2)
        x2 = re.sub(r"[，,、；;]?\s*\d+(?:\.\d+)?$", "", x)
        if x2 != x and len(x) > len(x2) + 4:  # 只剩「涨超14」这类残尾才去掉
            x = _strip_tail(x2)
        return x

    s = _clean(strip_perf_claims(s))
    if len(s) > limit:
        cut = max(s.rfind(ch, 0, limit + 1) for ch in "，,；;、。")
        s = s[:cut] if cut >= 6 else s[:limit]
        s = _clean(s)
    return s


_VERDICT_MARKET_RE = re.compile(r"(只?影响大盘|仅影响大盘|大盘整体|利好大盘|利空大盘)")
_VERDICT_STOCKS_RE = re.compile(r"(刺激个股|影响个股|利好个股|个股)")


def parse_verdict(answer: str) -> tuple:
    """解析文心回复第一行的判断：返回 (verdict, note)。

    verdict ∈ {"market"（影响大盘）, "stocks"（刺激个股）, ""（首行未按格式写判断）}；
    note 为文心给的一句话理由（影响大盘时）或首行冒号后的补充（可能为空）。
    兼容「影响大盘」单独一行 + 下一行理由，以及「影响大盘：理由」同一行两种写法。
    """
    lines = [re.sub(r"\s+", " ", l).strip().strip("*`# ") for l in str(answer or "").splitlines()]
    lines = [l for l in lines if l]
    if not lines:
        return "", ""
    first = lines[0]
    m = re.match(r"^([^：:，,。；;]{1,12})[：:]\s*(.*)$", first)
    if m:
        key, tail = m.group(1).strip(), m.group(2).strip()
    else:
        key, tail = first, ""
    if _VERDICT_MARKET_RE.search(key):
        note = tail
        if not note and len(lines) > 1:
            nxt = lines[1]
            # 下一行是「股票名称：关注原因」条目或又一条判断时，不当理由
            if not re.match(r"^[^：:，,。；;]{2,12}[：:]", nxt) and not _VERDICT_STOCKS_RE.search(nxt[:8]):
                note = nxt
        return "market", tidy_reason(note, limit=40)
    if _VERDICT_STOCKS_RE.search(key):
        return "stocks", tidy_reason(tail, limit=40) if tail else ""
    # 首行无冒号：开头直接是判断词（如「影响大盘，政策托底提振信心」）
    for pat, verdict in ((_VERDICT_MARKET_RE, "market"), (_VERDICT_STOCKS_RE, "stocks")):
        mm = pat.search(first[:14])
        if mm:
            rest = first[mm.end():].strip("：:，,。 ")
            return verdict, tidy_reason(rest, limit=40) if verdict == "market" else ""
    return "", ""


def parse_picks(answer: str) -> list:
    """解析文心回复里的「股票名称：关注原因」条目，返回 [{"name","reason"}]（去重、剔除元信息行/ST、按上限截断）。"""
    picks, seen = [], set()
    for raw in str(answer or "").splitlines():
        line = raw.strip().replace("**", "").replace("`", "")
        line = re.sub(r"^(?:[-*•>]|\d+[.、)])\s*", "", line).strip()
        m = re.match(r"^([^：:。！？；，\s]{2,16})[：:]\s*(\S.*)$", line)
        if not m:
            continue
        name = re.sub(r"[（(].*?[）)]", "", m.group(1)).strip()
        reason = re.sub(r"\s+", " ", m.group(2)).strip()
        if len(name) < 2 or _META_WORDS.search(name):
            continue
        if re.search(r"[A-Za-z0-9]{4,}", name) or "ST" in name.upper():
            continue
        # 不是个股的泛称（如“英伟达概念股”“半导体板块”“AI算力方向”）不是股票名称
        if re.search(r"(概念|板块|题材|产业链|方向|指数|ETF|基金)", name):
            continue
        # 判断行（「刺激个股」「影响大盘」）不是股票名称
        if re.search(r"(刺激个股|影响大盘)", name):
            continue
        if not reason or name in seen:
            continue
        # 关注原因只保留题材逻辑：先去掉未经核实的行情表现（X天X板/涨停/涨跌幅/资金流），
        # 再收敛成完整短句；若原文全是行情数据，退回中性的「同题材活跃个股」
        reason = tidy_reason(reason) or "同题材活跃个股"
        seen.add(name)
        picks.append({"name": name, "reason": reason})
        if len(picks) >= config.WENXIN_MAX_ITEMS:
            break
    return picks


def _parse_stdout(text: str):
    for line in reversed((text or "").strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except Exception:  # noqa: BLE001
                continue
    return None


def prompt_block(items: list) -> str:
    """把已整理好的文心事件清单（generate._wenxin_items 的输出）转成注入生成提示词的片段。"""
    if not items:
        return ""
    lines = [
        "# 文心预研结果（程序已把下方「重大产业与政策」候选新闻逐条发给百度文心，由文心先判断是「影响大盘」还是「刺激个股」；刺激个股的再由文心给出个股清单）",
        "- 每条对应「去重新闻」中同编号的事件；文心已结合新闻内容给出判断。",
        "- 文心判断为「影响大盘」的事件：必须按大盘整体模板写——影响范围写「大盘整体」，正文用一两句说明政策/事件对市场或板块的整体影响，不列个股、不输出个股表（程序也会删除该条下的个股表）。",
        "- 文心判断为「刺激个股」的事件：这些个股属于允许的数据源，对应事件的个股表必须优先列入（按给出的顺序，表格最多取前 8 只），"
        "「关注逻辑」直接采用文心给出的关注原因（精简为一句完整短句、不超过24字，不得改变原意，不要写成半句或长篇数据罗列；"
        "不得写入连板天数/涨停/涨跌幅/主力资金等行情数据，近期表现只以「近期表现」列的真实板块梯队数据为准）；"
        "「近期表现」列仍按板块梯队数据填写（X天X板（M/D）），无记录留空；不要写「文心关注」等字样。",
        "- 文心只提供判断与个股：事件的影响指数（利好/利空）与利好/利空方向仍按新闻原文判断，不得因文心回复把利空当利好。",
        "- 文心未覆盖的事件（未出现在本段或本段未给判断的新闻），仍按原有规则从板块梯队/异动原因库/产业链映射中选取个股（或按大盘整体处理）。",
    ]
    for it in items:
        lines.append("")
        lines.append(f"【事件{it['idx']}】{it.get('title', '')}")
        if it.get("verdict") == "market":
            note = (it.get("note") or "").strip()
            lines.append("文心判断：影响大盘" + (f"（{note}）" if note else "") + " → 按大盘整体模板，不列个股")
        else:
            lines.append("文心判断：刺激个股")
            lines.append("文心回复：")
            lines.extend(f"{p['name']}：{p['reason']}" for p in it.get("picks") or [])
    return "\n".join(lines) + "\n\n"


def enrich(events: list, board_records: list = None, date8: str = "",
           out_dir: str = None, log=print) -> dict:
    """对可能刺激个股涨停的新闻逐条请文心给回复；任何失败都转为「不可用」报告，由生成阶段回退原方法。"""
    report = {
        "date": date8, "enabled": bool(config.WENXIN_ENABLED), "status": "",
        "error": "", "chatbaidu_dir": "", "events": [], "skipped": [],
    }

    def finish(status: str, error: str = "") -> dict:
        report["status"] = status
        report["error"] = error
        if out_dir and date8 and status != "disabled":
            try:
                os.makedirs(out_dir, exist_ok=True)
                with open(os.path.join(out_dir, f"{date8}_wenxin.json"), "w", encoding="utf-8") as f:
                    json.dump(report, f, ensure_ascii=False, indent=2)
            except Exception as e:  # noqa: BLE001
                log(f"[WENXIN][WARN] 报告落盘失败: {e}")
        return report

    if not report["enabled"]:
        log("[WENXIN] WENXIN_ENABLED=0，跳过文心预研，使用 panq 原有方法")
        return finish("disabled", "WENXIN_ENABLED=0")

    picked = select_events(events, board_records, skipped=report["skipped"])
    if report["skipped"]:
        brief = "；".join(f"{s['idx']}.{s['title'][:18]}（{s['reason']}）" for s in report["skipped"][:5])
        log(f"[WENXIN] 不询问文心的事件 {len(report['skipped'])} 条：{brief}{'…' if len(report['skipped']) > 5 else ''}")
    if not picked:
        log("[WENXIN] 当日没有需要文心判断的候选新闻，使用 panq 原有方法")
        return finish("no_events", "无可询问事件")

    base = resolve_chatbaidu_dir()
    if not base:
        log("[WENXIN] 未找到 chatbaidu 项目（src/bridge.js），文心不可用 → 回退 panq 原有方法")
        return finish("unavailable", "未找到 chatbaidu 项目")
    report["chatbaidu_dir"] = base
    node = shutil.which("node")
    if not node:
        log("[WENXIN] 未找到 node，文心不可用 → 回退 panq 原有方法")
        return finish("unavailable", "未找到 node")

    questions = []
    for p in picked:
        q = build_question(p["event"], board_records)
        p["question"] = q
        questions.append({"id": p["idx"], "question": q})
        log(f"[WENXIN] 事件{p['idx']}「{p['title'][:36]}」→ 请文心判断影响大盘还是刺激个股（{','.join(p['tags']) or '无预设信号'}）")
    log(
        f"[WENXIN] 调用文心：{len(questions)} 条问题，单条超时 {config.WENXIN_ANSWER_TIMEOUT_MS}ms，"
        f"总超时 {config.WENXIN_TOTAL_TIMEOUT_SEC:.0f}s"
    )

    # 登录态：WENXIN_COOKIES_FILE（流水线注入 Cookie）优先；否则用本机持久化登录态目录
    cookies_file = ""
    if config.WENXIN_COOKIES_FILE:
        if os.path.isfile(config.WENXIN_COOKIES_FILE):
            cookies_file = os.path.abspath(config.WENXIN_COOKIES_FILE)
        else:
            log(f"[WENXIN][WARN] WENXIN_COOKIES_FILE 指向的登录态文件不存在：{config.WENXIN_COOKIES_FILE}，改用本机登录态目录")
    report["auth"] = "cookies" if cookies_file else "profile"
    log("[WENXIN] 登录态：" + ("Cookie 文件注入（流水线模式）" if cookies_file else "本机登录态目录"))

    env = os.environ.copy()
    env["HEADLESS"] = "1" if config.WENXIN_HEADLESS else "0"
    env["ANSWER_TIMEOUT_MS"] = str(config.WENXIN_ANSWER_TIMEOUT_MS)
    if config.WENXIN_PROFILE_DIR and not cookies_file:
        env["BAIDU_PROFILE_DIR"] = config.WENXIN_PROFILE_DIR
    payload = {
        "questions": questions,
        "answerTimeoutMs": config.WENXIN_ANSWER_TIMEOUT_MS,
        "maxAttempts": 1,
    }
    if cookies_file:
        payload["cookiesFile"] = cookies_file
    resp, err = None, ""
    try:
        proc = subprocess.run(
            [node, os.path.join(base, "src", "bridge.js")],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=config.WENXIN_TOTAL_TIMEOUT_SEC, cwd=base, env=env,
        )
        resp = _parse_stdout(proc.stdout)
        if resp is None:
            tail = (proc.stderr or "").strip().splitlines()[-3:]
            err = f"bridge 输出无法解析（exit={proc.returncode}）：" + " | ".join(tail)
    except subprocess.TimeoutExpired:
        err = f"文心阶段超过总超时 {config.WENXIN_TOTAL_TIMEOUT_SEC:.0f}s"
    except Exception as e:  # noqa: BLE001
        err = f"调用 bridge 失败：{e}"

    if resp is None:
        report["events"] = [
            {"idx": p["idx"], "title": p["title"], "tags": p["tags"], "question": p["question"],
             "status": "failed", "answer": "", "picks": [], "verdict": "", "note": "", "error": err}
            for p in picked
        ]
        log(f"[WENXIN] 文心不可用（{err}）→ 回退 panq 原有方法")
        return finish("timeout" if "超时" in err else "error", err)

    by_id = {r.get("id"): r for r in resp.get("results") or []}
    bridge_err = resp.get("error") or resp.get("fatal") or "bridge 未返回该问题的结果"
    for p in picked:
        r = by_id.get(p["idx"])
        if not r:
            r = {"status": "failed", "error": bridge_err}
        item = {
            "idx": p["idx"], "title": p["title"], "tags": p["tags"], "question": p["question"],
            "status": r.get("status") or "failed", "answer": "", "picks": [],
            "verdict": "", "note": "",
            "error": r.get("error") or "", "via": r.get("via") or "",
            "durationMs": r.get("durationMs") or 0, "rules": r.get("rules") or [],
        }
        if item["status"] == "ok":
            item["answer"] = r.get("answer") or ""
            verdict, note = parse_verdict(item["answer"])
            if verdict == "market":
                # 文心判断只影响大盘：按大盘整体模板，不列个股
                item["verdict"] = "market"
                item["note"] = note
                item["picks"] = []
            else:
                picks = parse_picks(item["answer"])
                item["verdict"] = "stocks" if (verdict == "stocks" or picks) else ""
                item["note"] = note if verdict == "stocks" else ""
                item["picks"] = picks
                if not picks:
                    item["status"] = "unparsed"
                    item["error"] = "回复中没有“影响大盘”或“刺激个股”格式的条目"
        report["events"].append(item)

    ok_items = [
        e for e in report["events"]
        if e["status"] == "ok" and (e.get("verdict") == "market" or e.get("picks"))
    ]
    for e in report["events"]:
        if e["status"] == "ok" and e.get("verdict") == "market":
            log(
                f"[WENXIN] 事件{e['idx']} 文心判断：影响大盘（{e.get('note') or '未给理由'}）"
                "→ 按大盘整体模板，不列个股"
            )
        elif e["status"] == "ok":
            log(f"[WENXIN] 事件{e['idx']} 文心判断：刺激个股，给出 {len(e['picks'])} 只："
                + "、".join(p["name"] for p in e["picks"]))
        else:
            log(f"[WENXIN][WARN] 事件{e['idx']} 未取得结果（{e['status']}：{e['error'][:80]}）")

    if ok_items:
        n_market = sum(1 for e in ok_items if e.get("verdict") == "market")
        total = sum(len(e["picks"]) for e in ok_items)
        log(
            f"[WENXIN] 文心预研可用：{len(ok_items)}/{len(report['events'])} 条事件"
            f"（影响大盘 {n_market} 条、刺激个股 {len(ok_items) - n_market} 条共 {total} 只个股），将供生成模型使用"
        )
        return finish("ok", "")
    fatal = resp.get("fatal") or ""
    error = resp.get("error") or "文心未返回可用个股清单"
    log(f"[WENXIN] 文心不可用（{fatal or 'no_picks'}：{error[:100]}）→ 回退 panq 原有方法")
    return finish("unavailable", error)
