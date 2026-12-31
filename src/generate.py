"""生成盘前纪要：依据去重新闻 + 板块梯队 + 模板，调用 Agnes 生成 analyz_panq.txt。"""
import os
import re

import agnes
import announcements
import boards
import chain
import config
import date_utils
import importance
import wenxin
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


def _build_chain_candidates(yd_rows: list, board_records: list, news_text: str) -> dict:
    """按产业链映射规则，从异动原因库挑出受益环节候选股（附板块梯队近期表现）。

    返回 {"logic", "links", "core_links", "stocks": [...]}；无规则命中或无候选返回 {}。
    候选只来自异动原因库，标注 stock_code/reason，模型不得再自行补充个股。
    """
    rules = chain.match(news_text)
    if not rules:
        return {}
    links = chain.terms(rules)
    if not links:
        return {}

    cutoff = boards.recent_cutoff(board_records)
    recent = {}
    for r in board_records or []:
        name, d = r.get("stock_name"), r.get("trade_date") or ""
        if not name or (cutoff and d < cutoff):
            continue
        if name not in recent or d > (recent[name].get("trade_date") or ""):
            recent[name] = r

    core, other, seen = [], [], set()
    for row in (yd_rows or []):
        name = row.get("stock_name")
        reason = row.get("reason") or ""
        if not name or name in seen:
            continue
        blob = reason + " " + " ".join(row.get("labels") or [])
        rank = next((i for i, t in enumerate(links) if t in blob), None)
        if rank is None:
            continue
        seen.add(name)
        rec = recent.get(name)
        perf = ""
        if rec and rec.get("tier") and rec.get("trade_date"):
            d = rec["trade_date"]
            perf = f"{rec['tier']}（{int(d[4:6])}/{int(d[6:8])}）"
        item = {
            "stock_name": name,
            "stock_code": row.get("stock_code") or "",
            "link": links[rank],
            "reason": reason[:120],
            "recent": perf,
            "high_end": any(k in blob for k in ("800G", "1.6T", "3.2T", "CPO", "硅光", "光芯片")),
            "leader": chain.leader_rank(name),
            "_rank": rank,
        }
        (core if (rank < 2 or item["leader"] < 99) else other).append(item)

    def _key(e):
        return (e["leader"] >= 99, e["leader"], e["_rank"], not e["high_end"],
                not e["recent"], e["stock_name"])

    core.sort(key=_key)
    other.sort(key=_key)
    max_core = max(r.get("max_core", 8) for r in rules)
    max_other = max(r.get("max_other", 4) for r in rules)
    stocks = core[:max_core] + other[:max_other]
    if not stocks:
        return {}
    for s in stocks:
        s.pop("_rank", None)
        s.pop("leader", None)
    print(
        f"[GEN] 产业链映射: {'/'.join(r['name'] for r in rules)}，"
        f"候选 {len(stocks)} 只（核心 {min(len(core), max_core)}）",
        flush=True,
    )
    return {
        "logic": chain.logic(rules),
        "links": links,
        "core_links": links[:2],
        "stocks": stocks,
    }


def _build_peer_candidates(pool: list, relevant: list, sectors_max: int = 6, per_sector: int = 6) -> dict:
    """按板块给出「同环节对手候选」：板块梯队中与新闻主体无强关联关系的个股。

    负面事件（主体特有）需要推导受益方时，模型从同板块非供应链个股中挑选，
    比让它凭空回忆竞争对手更可验证。返回 {板块: [个股名称...]}。
    """
    supply = {
        p.get("stock_name") for p in (pool or [])
        if p.get("pool_type") in ("strong-entity", "strong-loc") and p.get("stock_name")
    }
    groups = {}
    for r in relevant or []:
        sec, name = r.get("sector"), r.get("stock_name")
        if not sec or not name:
            continue
        names = groups.setdefault(sec, [])
        if name not in names:
            names.append(name)
    out = {}
    for sec, names in sorted(groups.items(), key=lambda kv: -len(kv[1]))[:sectors_max]:
        peers = [n for n in names if n not in supply][:per_sector]
        if peers:
            out[sec] = peers
    return out


def _build_news_text(events: list) -> str:
    # Gemini 1M 上下文，放宽上限：最多取前 400 条，单条正文 3000 字
    events = events[:400]
    lines = []
    for i, e in enumerate(events, 1):
        detail = (e.get("detail") or e.get("summary") or "")[:3000]
        meta = ""
        score = e.get("importance")
        if isinstance(score, (int, float)):
            reasons = "、".join(e.get("importance_reasons") or [])
            meta = f" | 重要性:{score}分/{e.get('importance_level', '一般')}"
            if reasons:
                meta += f"（{reasons}）"
        lines.append(
            f"【事件{i}】信源:{e.get('source', '')}{meta} | 标题:{e.get('title', '')}\n{detail}"
        )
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


def _norm_stock_name(name: str) -> str:
    # 去掉空白与竞价一字涨停标记「#」（板块梯队源表「爱丽家居#」与「爱丽家居」是同一只股票）
    s = (name or "").replace("Ａ", "A").replace("＊", "*")
    s = s.replace("#", "").replace("＃", "")
    return re.sub(r"[\s\u3000]+", "", s)


def _is_st_stock(name: str) -> bool:
    """ST / *ST / SST 等风险警示股：不进入个股表（板块梯队、异动原因库、文心候选一律剔除）。"""
    return "ST" in _norm_stock_name(name).upper()


_COMPANY_CAT_RE = re.compile(
    r"^(?:[-*#\s]*)(?:[一二三四五六七八九十]+[、.．]\s*|\d+[、.．]\s*)?"
    r"[【\[（(]?\s*(日常公告|停复牌|地雷阵|异动公告)\s*[】\]）)]?\s*[:：]?$"
)
_COMPANY_LINE_RE = re.compile(r"^(?:[-*•·\s]+)?([^：:\t]{1,24})[：:]\s*(.+)$")


def _detect_company_category(line: str):
    s = (line or "").strip().replace("**", "").replace("__", "")
    m = _COMPANY_CAT_RE.match(s)
    return m.group(1) if m else None


def _resolve_company_name(raw: str, exact_map: dict, loose_map: dict):
    norm = _norm_stock_name(raw)
    if not norm:
        return None
    if norm in exact_map:
        return exact_map[norm]
    key = norm.lstrip("*")
    if key in loose_map:
        return loose_map[key]
    cands = {
        canonical for k, canonical in exact_map.items()
        if len(norm) >= 2 and (k.startswith(norm) or norm.startswith(k))
    }
    if len(cands) == 1:
        return next(iter(cands))
    return None


def _select_company_announcements(poster_data: list) -> dict:
    """程序化四分类并筛选展示条目（提示词与确定性兜底共用同一份结果）。"""
    selected = announcements.select_announcements(poster_data or [])
    if poster_data:
        counts = {c: len(selected.get(c) or []) for c in announcements.CATEGORY_ORDER}
        print(
            f"[GEN] 公告预分类: 日常 {counts['日常公告']} / 停复牌 {counts['停复牌']} / "
            f"地雷阵 {counts['地雷阵']} / 异动 {counts['异动公告']}",
            flush=True,
        )
    return selected


def _render_company_section(selected: dict) -> list:
    """确定性渲染第三段四分类（兜底用）。"""
    lines = ["三、公司与个股"]
    for cat in announcements.CATEGORY_ORDER:
        lines.append(f"【{cat}】")
        items = (selected or {}).get(cat) or []
        if not items:
            lines.append("无")
            continue
        for ann in items:
            line = announcements.one_liner(ann, cat)
            if line:
                lines.append(line)
    return lines


def _normalize_company_section(text: str, poster_data: list, selected: dict) -> tuple:
    """规范化第三段「公司与个股」为四分类，并校验公司名必须来自 poster_data。

    - 识别【日常公告/停复牌/地雷阵/异动公告】标题（容忍一、/1. 等写法）；
    - 只保留「公司名：事件」且公司名可溯源到公告数据的行；
    - 模型完全没按格式输出时，按预分类确定性重建第三段。
    返回 (文本, 删除行数)。
    """
    lines = text.splitlines()
    lo = next((i for i, l in enumerate(lines) if re.match(r"^[ \t]*三、", l)), None)
    hi = (
        next((i for i, l in enumerate(lines) if i > lo and re.match(r"^[ \t]*[四]、", l)), len(lines))
        if lo is not None else len(lines)
    )
    expect_tail = hi < len(lines)
    had_section = lo is not None

    def _replace_section(rendered: list):
        nonlocal lines
        block = rendered + ([""] if expect_tail else [])
        if had_section:
            lines[lo:hi] = block
        else:
            idx = next(
                (i for i, l in enumerate(lines) if re.match(r"^[ \t]*[四]、", l)),
                None,
            )
            if idx is not None:
                lines[idx:idx] = block
            else:
                if lines and lines[-1].strip():
                    lines.append("")
                lines.extend(rendered)
        return "\n".join(lines)

    total_selected = sum(len(v or []) for v in (selected or {}).values())
    if not poster_data or total_selected == 0:
        if had_section:
            print("[GEN][WARN] 公告数据为空，第三段已重置为「暂无重要公告」", flush=True)
        return _replace_section(["三、公司与个股", "暂无重要公告"]), 0

    exact_map, loose_map = {}, {}
    for ann in poster_data or []:
        name = (ann.get("股票名称") or "").strip()
        if not name:
            continue
        key = _norm_stock_name(name)
        if key:
            exact_map[key] = name
            loose_map.setdefault(key.lstrip("*"), name)

    # 公司 → 可归属分类（用于纠正模型把公告放错分类）
    allowed_cats = {}
    for cat, items in announcements.classify_all(poster_data).items():
        for ann in items:
            name = (ann.get("股票名称") or "").strip()
            if name:
                allowed_cats.setdefault(_norm_stock_name(name), set()).add(cat)

    buckets = {cat: [] for cat in announcements.CATEGORY_ORDER}
    cur_cat = None
    valid, dropped = 0, 0
    drop_logs = []
    moved = 0
    if had_section:
        for line in lines[lo + 1:hi]:
            s = line.strip()
            if not s:
                continue
            cat = _detect_company_category(s)
            if cat:
                cur_cat = cat
                continue
            s_clean = s.replace("**", "").replace("__", "").strip()
            if s_clean in ("暂无重要公告", "无", "（无）", "(无)"):
                continue
            m = _COMPANY_LINE_RE.match(s_clean)
            canonical = None
            event = ""
            if m:
                raw_name, event = m.group(1).strip(), m.group(2).strip()
                event = re.sub(r"\s+", " ", event)
                if event and event not in ("无", "暂无"):
                    canonical = _resolve_company_name(raw_name, exact_map, loose_map)
            if not canonical:
                dropped += 1
                if len(drop_logs) < 6:
                    drop_logs.append(s_clean[:60])
                continue
            allowed = allowed_cats.get(_norm_stock_name(canonical), set())
            target = cur_cat
            if target is None or (allowed and target not in allowed):
                target = next((c for c in announcements.CATEGORY_ORDER if c in allowed), None) or cur_cat or announcements.CAT_DAILY
                if cur_cat is not None and target != cur_cat:
                    moved += 1
            if not any(n == canonical and e == event for n, e in buckets[target]):
                buckets[target].append((canonical, event))
            valid += 1

    if valid == 0:
        print(
            f"[GEN][WARN] 第三段无有效公告行（删除 {dropped} 行），已按公告数据确定性重建四分类",
            flush=True,
        )
        return _replace_section(_render_company_section(selected)), dropped

    # 模型漏写的分类：用程序预分类补全，保证四类覆盖
    for cat in announcements.CATEGORY_ORDER:
        if buckets[cat] or not (selected or {}).get(cat):
            continue
        for ann in selected[cat]:
            line = announcements.one_liner(ann, cat)
            m = _COMPANY_LINE_RE.match(line)
            if m:
                name, event = m.group(1).strip(), m.group(2).strip()
                if name and event and not any(n == name for n, _ in buckets[cat]):
                    buckets[cat].append((name, event))
        if buckets[cat]:
            print(f"[GEN][WARN] 第三段缺少【{cat}】，已按公告数据补入 {len(buckets[cat])} 条", flush=True)

    rendered = ["三、公司与个股"]
    for cat in announcements.CATEGORY_ORDER:
        rendered.append(f"【{cat}】")
        if buckets[cat]:
            rendered.extend(f"{name}：{event}" for name, event in buckets[cat])
        else:
            rendered.append("无")

    new_text = _replace_section(rendered)
    if dropped:
        for d in drop_logs:
            print(f"[GEN][WARN] 第三段公司行缺少公告依据或格式无效，已删除: {d}")
    if moved:
        print(f"[GEN][WARN] 第三段 {moved} 条公告分类与公告数据不符，已归位")
    print(
        "[GEN] 第三段公告四分类规范化："
        + " / ".join(f"{c} {len(buckets[c])}" for c in announcements.CATEGORY_ORDER),
        flush=True,
    )
    return new_text, dropped


def _apply_abnormal_downgrade(text: str, denials: list) -> tuple:
    """异动公告联动校验：题材关联列表中的个股若被异动公告否认，移除并降级为风险提示。"""
    if not denials:
        return text, 0
    denied = {}
    for d in denials:
        name = (d.get("stock_name") or "").strip()
        key = _norm_stock_name(name)
        if not key:
            continue
        snippet = (d.get("snippet") or "异动公告提示相关题材无收入或收入占比极低").strip()
        denied[key] = (name, snippet)
    if not denied:
        return text, 0

    lines = text.splitlines()
    total = 0
    for lo, hi in reversed(_policy_item_spans(lines)):
        hits = []
        drop = set()
        # 1) 个股表：移除被证伪的个股行；表内全被删则连同表头一起移除
        for ts, te in _tables_in(lines, lo, hi):
            kept_rows = 0
            for k in range(ts + 1, te):
                cols = [c.strip() for c in lines[k].split("\t")]
                if not cols or not cols[0]:
                    continue
                key = _norm_stock_name(cols[0])
                if key in denied:
                    nm, sn = denied[key]
                    if nm not in [h[0] for h in hits]:
                        hits.append((nm, sn))
                    drop.add(k)
                else:
                    kept_rows += 1
            if kept_rows == 0:
                drop.add(ts)

        # 2) 关联标的行：移除被证伪的个股
        new_item = []
        for k in range(lo, hi):
            if k in drop:
                continue
            line = lines[k]
            s = line.strip()
            s_body = s.lstrip("-*•· ")
            if s_body.startswith("关联标的"):
                sep = "：" if "：" in s_body else (":" if ":" in s_body else "")
                body = s_body.split(sep, 1)[1] if sep else s_body[len("关联标的"):]
                remain = []
                for tok in [t.strip() for t in re.split(r"[、,，/;；\s]+", body) if t.strip()]:
                    key = _norm_stock_name(tok)
                    if key in denied:
                        nm, sn = denied[key]
                        if nm not in [h[0] for h in hits]:
                            hits.append((nm, sn))
                    else:
                        remain.append(tok)
                if remain:
                    new_item.append("关联标的：" + "、".join(remain))
                continue
            new_item.append(line)

        if not hits:
            lines[lo:hi] = new_item
            hi = lo + len(new_item)
            continue

        phrases = []
        for nm, sn in hits:
            sn = re.sub(r"\s+", "", sn or "").strip("；;。，,")
            if len(sn) > 110:
                sn = sn[:110]
            phrases.append(f"{nm}异动公告称：{sn}")
        risk_add = "；".join(phrases)
        risk_idx = next((i for i, l in enumerate(new_item) if "风险提示" in l), None)
        if risk_idx is not None:
            existing = new_item[risk_idx].rstrip()
            if risk_add not in existing:
                sep = "" if existing.endswith(("：", ":", "；", ";", "。")) else "；"
                new_item[risk_idx] = existing + sep + risk_add
        else:
            pos = len(new_item)
            while pos > 0 and not new_item[pos - 1].strip():
                pos -= 1
            new_item.insert(pos, f"⚠️ 风险提示：{risk_add}；相关题材关联需谨慎。")

        lines[lo:hi] = new_item
        hi = lo + len(new_item)
        total += len(hits)
        title = re.sub(r"^\d+[.、]\s*", "", lines[lo].strip()) if lo < len(lines) else ""
        print(
            f"[GEN][WARN] 异动公告证伪：{'、'.join(n for n, _ in hits)} 出现在《{title[:36]}》关联列表，"
            "已从个股表/关联标的移除并降级为风险提示",
            flush=True,
        )
    if total:
        print(f"[GEN] 异动公告联动校验：共降级 {total} 个证伪标的", flush=True)
    return "\n".join(lines), total


_RELATED_STOP = {
    # 通用词/公告词
    "公司", "股份", "有限", "集团", "控股", "其他", "其它", "相关", "业务", "产品",
    "项目", "公告", "投资", "发展", "科技", "电子", "材料", "设备", "行业", "市场",
    "方案", "合作", "供应", "客户", "订单", "业绩", "增长", "回购", "减持", "增持",
    "股票", "交易", "异常", "波动", "风险", "提示", "亿元", "万元", "同比", "环比",
    "股东", "董事会", "子公司", "年度", "季度", "报告", "经营", "活动", "本次",
    "目前", "以及", "通过", "进行", "实现", "推进", "持续", "进一步", "主要",
    "重要", "重大", "事项", "情况", "影响", "预期", "已经", "开始", "其中",
    "包括", "有限公司", "股份有限公司", "上市公司", "代码", "概念", "板块",
    "方向", "主线", "催化", "政策", "产业", "经济", "宏观", "全球", "国际",
    "国内", "我国", "国家", "政府", "部门", "要求", "支持", "推动", "加强",
    "完善", "优化", "提升", "促进", "加快", "建设", "实施", "开展", "举行",
    "召开", "发布", "表示", "指出", "认为", "预计", "上涨", "下跌", "涨幅",
    "跌幅", "收涨", "收跌", "指数", "点位", "成交额", "资金", "工作", "会议",
    # 金融/宏观/机构类，避免「中国人民银行」「西部证券」误命中
    "银行", "人民银行", "中国人民银行", "央行", "证券", "保险", "基金", "期货",
    "信托", "资本市场", "流动性", "债券", "国债", "收益率", "利率", "汇率",
    "财政", "货币", "赤字", "赤字率", "证监会", "美联储", "加息", "降息",
    "通胀", "关税", "特朗普", "美元", "人民币", "内需", "民间", "居民",
    # 国家/地区名（纯地域标签不作为题材匹配；完整地域题材如「海南自贸港」不受影响）
    "美国", "欧洲", "日本", "韩国", "俄罗斯", "乌克兰", "以色列", "伊朗", "古巴",
    "中东", "地缘", "军事", "战争", "冲突", "避险",
    "北京", "上海", "深圳", "广东", "广州", "浙江", "杭州", "江苏", "南京",
    "山东", "四川", "成都", "湖北", "武汉", "湖南", "长沙", "河南", "郑州",
    "河北", "福建", "厦门", "安徽", "合肥", "江西", "陕西", "西安", "重庆",
    "天津", "海南", "新疆", "西藏", "云南", "贵州", "广西", "山西", "辽宁",
    "沈阳", "大连", "吉林", "长春", "黑龙江", "哈尔滨", "内蒙古", "甘肃",
    "兰州", "青海", "宁夏", "西部", "东部", "中部", "东北", "华北", "华东",
    "华南", "西南", "西北", "长三角", "珠三角", "京津冀", "粤港澳",
}

# 机构/公司名后缀：命中词紧跟这些后缀时视为机构名的一部分（如「西部证券」中的「西部」）
_ORG_SUFFIXES = (
    "证券", "银行", "基金", "期货", "保险", "集团", "股份", "公司", "大学", "政府",
    "委员会", "交易所", "协会", "研究院", "研究所", "医院", "时报", "日报", "新闻",
    "财经", "早报", "晚报", "报", "局", "厅", "部", "委", "办", "行", "社", "台", "网",
)


def _split_match_terms(text: str) -> list:
    parts = re.split(r"[+、,/，；;\s（）()【】\[\]|:：]+", text or "")
    return [p.strip() for p in parts if len(p.strip()) >= 2 and p.strip() not in _RELATED_STOP]


def _is_org_context(blob: str, term: str) -> bool:
    """term 在 blob 中是否只作为机构/公司名的一部分出现。"""
    start, found = 0, False
    while True:
        idx = blob.find(term, start)
        if idx < 0:
            break
        found = True
        after = blob[idx + len(term): idx + len(term) + 4]
        before = blob[max(0, idx - 2): idx]
        if term == "银行" and before in ("人民", "中国"):
            start = idx + 1
            continue
        if not any(after.startswith(suf) for suf in _ORG_SUFFIXES):
            return False
        start = idx + 1
    return found


# ---------- 大概念下的子概念方向匹配 ----------
# 新闻命中「人工智能」这类大概念只能确定候选池；具体方向（AIGC / AI4S / AI智能体 / AI安全 …）
# 需要从候选股自身原因文本中抽取子概念，再与事件文本比对加权，避免同分时按名称截断。
_RELATED_MATCH_LIMIT = 8  # 关联标的与事件表格共用的同源候选上限
_DIR_SPLIT_RE = re.compile(r"[+、,/，；;（）()\s]+")
_DIR_MAX_LEN = 12
_DIR_NOISE_WORDS = (
    "收购", "股权", "创始人", "入主", "增持", "减持", "回购", "中标", "合同", "签订",
    "持股", "参股", "设立", "公告", "业绩", "预增", "扭亏", "摘帽", "更名", "重组",
    "注入", "转让", "定增", "可转债", "亏损", "收窄", "增长", "合作", "投资", "拟",
    "实控人", "控股", "子公司", "破产", "诉讼", "问询", "处罚", "解禁", "质押",
    "冻结", "分红", "送转", "配股", "募资", "上市", "退市", "停牌", "概念", "方向",
)
_CN_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")


def _norm_match_text(text: str) -> str:
    return re.sub(r"\s+", "", text or "").lower().replace("ａ", "a")


def _is_clean_direction_term(term: str) -> bool:
    """子概念词条清洗：过滤公司行为/业绩类噪声、纯数字和停用词。"""
    t = (term or "").strip()
    if len(t) < 3 or len(t) > _DIR_MAX_LEN:
        return False
    if t.lower() in _RELATED_STOP:
        return False
    if any(w in t for w in _DIR_NOISE_WORDS):
        return False
    if "%" in t or "％" in t:
        return False
    if t.isdigit():
        return False
    return True


def _build_subconcept_vocab(yd_rows: list, board_records: list) -> dict:
    """从异动原因库/板块梯队中学习「大概念 → 子概念」词表。

    只取原因片段中紧跟在概念标签后的部分（如「人工智能AIGC」→ AIGC），
    按股票+原因去重（避免板块梯队与原因库重复计数），出现 ≥2 次才采用。
    """
    seen, counts = set(), {}
    for row in list(yd_rows or []) + list(board_records or []):
        reason = row.get("reason") or row.get("limit_up_reason") or ""
        key = (row.get("stock_name") or "", reason)
        if key in seen:
            continue
        seen.add(key)
        broads = row.get("labels")
        if isinstance(broads, str):
            broads = [broads]
        if not broads:
            broads = [row.get("sector")] if row.get("sector") else []
        segs = [s.strip() for s in _DIR_SPLIT_RE.split(reason) if s.strip()]
        for broad in broads:
            b = str(broad).strip()
            if not b:
                continue
            for seg in segs:
                if seg.startswith(b) and len(seg) > len(b):
                    tail = seg[len(b):].strip()
                    if _is_clean_direction_term(tail):
                        low = tail.lower()
                        counts[low] = counts.get(low, 0) + 1
    return {k: v for k, v in counts.items() if v >= 2}


def _direction_terms(reason: str, broads: list, vocab: dict) -> list:
    """候选股在自身大概念标签下的子概念方向词（如「人工智能AIGC」→ AIGC）。"""
    segs = [s.strip() for s in _DIR_SPLIT_RE.split(reason or "") if s.strip()]
    terms, seen = [], set()
    for broad in broads or []:
        b = str(broad).strip()
        if not b:
            continue
        for seg in segs:
            if seg.startswith(b) and len(seg) > len(b):
                tail = seg[len(b):].strip()
                if _is_clean_direction_term(tail) and tail.lower() not in seen:
                    terms.append(tail)
                    seen.add(tail.lower())
    low = _norm_match_text(reason)
    for v in vocab:
        if v in low and v not in seen:
            terms.append(v)
            seen.add(v)
    return terms


def _match_direction(terms: list, news_n: str) -> tuple:
    """子概念方向与事件文本比对，返回 (加分, 方向key, 命中词条, 命中方式)。

    - 词条完整出现在事件文本：+(50 + 长度×10)；
    - 否则只允许词条首/尾的 ≥3 个汉字片段命中（如「AI智能体」与「办公智能体」共享
      「智能体」），+(30 + 片段长度×10)，避免「AI4」命中「AI4S」这类碎片。
    """
    best = (0, "", "", "")
    for term in terms:
        t_n = _norm_match_text(term)
        if len(t_n) < 3:
            continue
        if t_n in news_n:
            cand = (50 + len(t_n) * 10, t_n, term, "full")
        else:
            hit, kind = "", ""
            for n in range(min(len(t_n) - 1, _DIR_MAX_LEN), 2, -1):
                if t_n[-n:] in news_n:
                    hit, kind = t_n[-n:], f"suffix:{n}"
                    break
            if not hit:
                for n in range(min(len(t_n) - 1, _DIR_MAX_LEN), 2, -1):
                    if t_n[:n] in news_n:
                        hit, kind = t_n[:n], f"prefix:{n}"
                        break
            if not hit:
                continue
            if len(_CN_CHAR_RE.findall(hit)) < 3:
                continue
            cand = (30 + len(hit) * 10, hit, term, kind)
        if cand[0] > best[0]:
            best = cand
    return best


def _topic_variant(a: str, b: str) -> bool:
    """两个命中主题词是否属于同一主题的变体（如 锂电/锂电池/电池、人工智能/人工智能产业）。"""
    if not a or not b:
        return False
    if a == b:
        return True
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    diff = len(long_) - len(short)
    if diff <= 0 or diff > 2:
        return False
    # 2 字词只合并仅多 1 字的变体（锂电/锂电池、电池/锂电池），避免「智能」误并「人工智能」/「智能制造」
    if len(short) <= 2 and diff > 1:
        return False
    return long_.startswith(short) or long_.endswith(short)


def _group_topic_items(items: list) -> list:
    """按命中主题词分组并合并同题变体；组顺序按该主题最佳候选的全局排序。"""
    raw_keys = []
    for it in items:
        m = _norm_match_text(it.get("match") or "")
        if m and m not in raw_keys:
            raw_keys.append(m)
    parent = {k: k for k in raw_keys}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for i, a in enumerate(raw_keys):
        for b in raw_keys[i + 1:]:
            if _topic_variant(a, b):
                union(a, b)

    groups, order = {}, []
    for it in items:
        m = _norm_match_text(it.get("match") or "")
        root = find(m) if m else ""
        if root not in groups:
            groups[root] = []
            order.append(root)
        groups[root].append(it)
    return [groups[r] for r in order]


def _topic_stream(items: list):
    """同一主题内：先按子概念方向轮流覆盖，所有方向耗尽后才用无方向候选兜底。"""
    dirs, dir_order, rest = {}, [], []
    for it in items:
        k = it.get("direction_key") or ""
        if k:
            if k not in dirs:
                dirs[k] = []
                dir_order.append(k)
            dirs[k].append(it)
        else:
            rest.append(it)
    idx = {k: 0 for k in dir_order}
    while True:
        progressed = False
        for k in dir_order:
            if idx[k] < len(dirs[k]):
                yield dirs[k][idx[k]]
                idx[k] += 1
                progressed = True
        if not progressed:
            break
    for it in rest:
        yield it


def _select_related(items: list, limit: int) -> list:
    """两层轮转覆盖：外层按命中主题轮流覆盖，内层按子概念方向轮流；保证多主题事件各分支都有名额。"""
    if not items or limit <= 0:
        return []
    streams = [_topic_stream(group) for group in _group_topic_items(items)]
    picked = []
    while len(picked) < limit and streams:
        progressed = False
        alive = []
        for st in streams:
            if len(picked) >= limit:
                alive.append(st)
                continue
            try:
                picked.append(next(st))
                progressed = True
                alive.append(st)
            except StopIteration:
                pass
        streams = alive
        if not progressed:
            break
    return picked[:limit]


def _match_related_stocks(theme_blob: str, body_blob: str, yd_rows: list, board_records: list,
                          limit: int = _RELATED_MATCH_LIMIT, vocab: dict = None) -> list:
    """把事件匹配到异动原因库/板块梯队中的同题材历史涨停股（可追溯来源）。

    - 2 字短词（如「银行」「北京」「西部」）只在事件标题/影响范围/板块影响中匹配，
      避免正文里的「中国人民银行」「在北京召开」「西部证券」造成误命中；
    - 3 字及以上题材词可在正文中匹配；
    - 命中词若只是机构名的一部分（如「西部证券」中的「西部」）则跳过；
    - 大概念命中确定候选池后，再用候选股自身的子概念（如人工智能下的 AIGC / AI4S /
      AI安全）匹配事件文本并加权；方向命中者优先，且多个方向轮流覆盖；
    - 事件同时命中多个主题（如光伏 / 锂电池 / 智能制造）时，外层按主题轮流覆盖，
      同主题变体（锂电 / 锂电池 / 电池）合并，避免单一主题挤占全部名额。
    """
    if not (theme_blob or body_blob) or not (yd_rows or board_records):
        return []
    if vocab is None:
        vocab = _build_subconcept_vocab(yd_rows, board_records)
    theme_n = re.sub(r"\s+", "", theme_blob or "").replace("Ａ", "A")
    body_n = re.sub(r"\s+", "", body_blob or "").replace("Ａ", "A")
    news_n = _norm_match_text((theme_blob or "") + "\n" + (body_blob or ""))
    best = {}

    def _match_term(tok: str):
        tok_n = re.sub(r"\s+", "", tok or "")
        if len(tok_n) < 2 or tok_n in _RELATED_STOP:
            return 0, ""
        score, match = 0, ""
        if tok_n in theme_n and not _is_org_context(theme_n, tok_n):
            score = len(tok_n) * 10 + 8
            match = tok_n
        if len(tok_n) >= 3 and tok_n in body_n and not _is_org_context(body_n, tok_n):
            s = len(tok_n) * 10
            if s > score:
                score, match = s, tok_n
        return score, match

    def _upd(name, source, score, match, date="", tier=0,
             dir_key="", dir_term="", dir_kind=""):
        if not name or _is_st_stock(name):
            return
        # 展示名同样去掉竞价一字涨停标记「#」，与归一化 key 保持一致
        name = (name or "").replace("#", "").replace("＃", "").strip()
        key = _norm_stock_name(name)
        cur = best.get(key)
        cand_key = (score, bool(dir_key), source == "板块梯队", date, tier)
        cur_key = (
            (
                cur["score"], bool(cur.get("direction_key")), cur["source"] == "板块梯队",
                cur.get("trade_date", ""), cur.get("tier", 0),
            )
            if cur else None
        )
        if cur is None or cand_key > cur_key:
            best[key] = {
                "stock_name": name,
                "source": source,
                "score": score,
                "match": match,
                "direction_key": dir_key,
                "direction": dir_term,
                "direction_kind": dir_kind,
                "trade_date": date,
                "tier": tier,
            }

    # 板块梯队：同题材历史涨停股
    cutoff = boards.recent_cutoff(board_records) if board_records else ""
    dates = [r.get("trade_date") or "" for r in (board_records or []) if r.get("trade_date")]
    latest_date = max(dates) if dates else ""
    for r in board_records or []:
        name = (r.get("stock_name") or "").strip()
        if not name:
            continue
        d = r.get("trade_date") or ""
        if cutoff and d < cutoff:
            continue
        sector = (r.get("sector") or "").strip()
        reason = r.get("limit_up_reason") or ""
        score, match = _match_term(sector)
        for tok in _split_match_terms(reason):
            s, m = _match_term(tok)
            if s > score:
                score, match = s, m
        if not score:
            continue
        bonus, dkey, dterm, dkind = _match_direction(
            _direction_terms(reason, [sector], vocab), news_n
        )
        score += bonus
        tier_count = int(r["tier_count"]) if str(r.get("tier_count", "")).isdigit() else 0
        score += min(tier_count, 5) * 2
        if d == latest_date:
            score += 3
        name_n = re.sub(r"\s+", "", name)
        if len(name_n) >= 2 and name_n in body_n:
            score += 30
            match = match or name_n
        _upd(name, "板块梯队", score, match or sector, d, tier_count, dkey, dterm, dkind)

    # 异动原因库
    for row in yd_rows or []:
        name = (row.get("stock_name") or "").strip()
        if not name:
            continue
        reason = row.get("reason") or ""
        labels = row.get("labels") or []
        if isinstance(labels, str):
            labels = [labels]
        score, match = 0, ""
        terms = _split_match_terms(reason) + [str(l).strip() for l in labels if l]
        terms += _tokenize_reason(reason)
        for tok in terms:
            s, m = _match_term(tok)
            if s > score:
                score, match = s, m
        if not score:
            continue
        bonus, dkey, dterm, dkind = _match_direction(
            _direction_terms(reason, [str(l).strip() for l in labels if l], vocab), news_n
        )
        score += bonus
        name_n = re.sub(r"\s+", "", name)
        if len(name_n) >= 2 and name_n in body_n:
            score += 40
            match = match or name_n
        _upd(name, "异动原因库", score, match,
             dir_key=dkey, dir_term=dterm, dir_kind=dkind)

    items = list(best.values())
    items.sort(
        key=lambda x: (
            x["score"],
            bool(x.get("direction_key")),
            x["source"] == "板块梯队",
            x.get("trade_date", ""),
            x.get("tier", 0),
            x["stock_name"],
        ),
        reverse=True,
    )
    return _select_related(items, limit)


def _augment_boards_with_directions(relevant: list, board_records: list, news_text: str,
                                    yd_rows: list, vocab: dict = None) -> tuple:
    """把最近 N 个交易日中子概念方向命中当日新闻的板块梯队记录并入提示词候选。

    大概念（如「人工智能」）只定候选池；方向命中的记录加上 direction_match=true 与
    direction 字段，并在同板块内排到最前，避免只按最近交易日/连板高度挤掉方向股。
    返回 (merged, 新增条数, 方向命中总数)。
    """
    if not board_records:
        return list(relevant or []), 0, 0
    if vocab is None:
        vocab = _build_subconcept_vocab(yd_rows or [], board_records)
    news_n = _norm_match_text(news_text)
    cutoff = boards.recent_cutoff(board_records)
    matched_sectors = {
        s for s in {r.get("sector") for r in board_records if r.get("sector")}
        if s and s in (news_text or "")
    }
    if not matched_sectors:
        return list(relevant or []), 0, 0

    def _dir_of(rec: dict):
        sector = (rec.get("sector") or "").strip()
        reason = rec.get("limit_up_reason") or ""
        bonus, _key, term, kind = _match_direction(
            _direction_terms(reason, [sector], vocab), news_n
        )
        if bonus <= 0:
            return None
        return bonus, term, kind

    # 最近 N 日方向命中记录：同板块同股票取最新一条
    dir_recs = {}
    for rec in board_records:
        d = rec.get("trade_date") or ""
        if cutoff and d < cutoff:
            continue
        sector = (rec.get("sector") or "").strip()
        if sector not in matched_sectors:
            continue
        info = _dir_of(rec)
        if not info:
            continue
        key = (sector, rec.get("stock_code") or rec.get("stock_name"))
        prev = dir_recs.get(key)
        if prev is None or (d, info[0]) > (prev[0].get("trade_date") or "", prev[1][0]):
            dir_recs[key] = (rec, info)

    picked, order_keys = {}, []
    for rec in relevant or []:
        item = dict(rec)
        sector = (item.get("sector") or "").strip()
        key = (sector, item.get("stock_code") or item.get("stock_name"))
        if key not in picked:
            picked[key] = (item, 0, False)
            order_keys.append(key)

    dir_count = added_count = 0
    for key, (rec, info) in dir_recs.items():
        bonus, term, kind = info
        dir_count += 1
        item = dict(rec)
        item["direction_match"] = True
        item["direction"] = term
        item["direction_kind"] = kind
        if key in picked:
            old_item, _, _ = picked[key]
            old_info = _dir_of(old_item)
            if old_info:
                old_item["direction_match"] = True
                old_item["direction"] = old_info[1]
                old_item["direction_kind"] = old_info[2]
                picked[key] = (old_item, old_info[0], True)
            else:
                picked[key] = (item, bonus, True)
        else:
            picked[key] = (item, bonus, True)
            order_keys.append(key)
            added_count += 1

    by_sector, sector_order = {}, []
    for key in order_keys:
        item, bonus, is_dir = picked[key]
        sector = (item.get("sector") or "").strip()
        if sector not in by_sector:
            by_sector[sector] = []
            sector_order.append(sector)
        by_sector[sector].append((item, bonus, is_dir))
    merged = []
    for sector in sector_order:
        rows = by_sector[sector]
        dir_rows = [x for x in rows if x[2]]
        other_rows = [x for x in rows if not x[2]]

        def _dir_sort(x):
            it = x[0]
            tc = int(it["tier_count"]) if str(it.get("tier_count", "")).isdigit() else 0
            return (x[1], it.get("trade_date") or "", tc)

        dir_rows.sort(key=_dir_sort, reverse=True)
        merged.extend(it for it, _, _ in dir_rows)
        merged.extend(it for it, _, _ in other_rows)
    return merged, added_count, dir_count


def _event_blobs(lines: list, lo: int, hi: int) -> tuple:
    """从事件条目 [lo, hi) 中提取标题/影响范围（theme）与正文（body）文本。"""
    theme_parts, body_parts = [], []
    for k in range(lo, hi):
        raw = lines[k]
        s = raw.strip()
        if not s or "\t" in raw or s.startswith("|"):
            continue
        s_clean = s.strip("*").strip()
        if s_clean.startswith(("关联标的", "⚠️", "风险提示", "替代方向", "股票名称")):
            continue
        if k == lo:
            title = re.sub(r"^\d+[.、]\s*", "", s_clean)
            theme_parts.append(title)
            body_parts.append(title)
            continue
        if "影响指数" in s_clean or "影响范围" in s_clean:
            theme_parts.append(s_clean)
            continue
        if s_clean.startswith("板块影响"):
            theme_parts.append(s_clean)
            body_parts.append(s_clean)
            continue
        body_parts.append(s_clean)
    return "\n".join(theme_parts), "\n".join(body_parts)


_SOURCE_TITLE_NAMES = {"东方财富财经早餐", "财联社早报", "第一财经盘前必读", "同花顺早盘", "同花顺7×24"}
_SOURCE_TITLE_RE = re.compile(
    r"《新闻联播》|新闻联播.{0,8}要闻|要闻\d+条|^早报$|早盘$|早报$|盘前必读|财经早餐|^(?:东方财富|财联社|同花顺|第一财经)"
)
_SOURCE_LIKE_RE = re.compile(
    r"^(?:\d{1,2}月\d{1,2}日(?:周[一二三四五六日])?\s*)?[《【\[]?"
    r"(?:新闻联播[》】\]]?(?:\s*要闻)?|要闻\d+条|同花顺(?:早盘|7×24)?|财联社(?:早报)?"
    r"|东方财富(?:财经早餐)?|第一财经(?:盘前必读)?|盘前必读|财经早餐|7×24|(?:早报|早盘)(?:精选|汇总)?)$"
)


def _is_source_title(title: str) -> bool:
    """整页早报/栏目名/新闻联播要闻汇总类标题（不是单一事件，不参与文心匹配和标题输出）。"""
    t = re.sub(r"\s+", "", title or "")
    if not t:
        return False
    if t in _SOURCE_TITLE_NAMES:
        return True
    return bool(_SOURCE_TITLE_RE.search(t))


_GROUND_SPLIT_RE = re.compile(r"[+、,/，；;|｜\s（）()【】\[\]：:]+")


def _ground_tokens(text: str) -> set:
    """把个股在异动原因库/板块梯队里的概念文本切成可用于新闻比对的词（≥2 字，去公司行为噪声）。

    长词组额外拆出 2~4 字子词，覆盖「机器人减速器」「算力租赁与阿里共建数据中心」这类连写原因。
    """
    out = set()
    for part in _GROUND_SPLIT_RE.split(text or ""):
        part = part.strip()
        if len(part) < 2:
            continue
        # 只拆 3~4 字子词（不拆 2 字：「半导体设备龙头」拆出「设备」会误命中「设备更新」）
        cand = [part]
        if len(part) > 3:
            for n in (3, 4):
                for i in range(max(0, len(part) - n + 1)):
                    cand.append(part[i:i + n])
        for t in cand:
            if len(t) < 2 or t.isascii() or t in out:
                continue
            if any(w in t for w in _DIR_NOISE_WORDS):
                continue
            out.add(t)
    return out


def _grounding_universe(yd_rows: list, board_records: list) -> dict:
    """panq 已知个股 → 其在异动原因库/板块梯队里的概念词集合（按规范化股票名索引）。"""
    universe = {}
    for r in yd_rows or []:
        key = _norm_stock_name(r.get("stock_name"))
        if not key:
            continue
        txt = (r.get("reason") or "") + " " + " ".join(r.get("labels") or [])
        universe.setdefault(key, set()).update(_ground_tokens(txt))
    for r in board_records or []:
        key = _norm_stock_name(r.get("stock_name"))
        if not key:
            continue
        txt = " ".join(str(r.get(k) or "") for k in ("sector", "limit_up_reason"))
        universe.setdefault(key, set()).update(_ground_tokens(txt))
    return universe


# 相关性把关的概念别名族：(新闻侧用词, 库内概念词子串)。
# 新闻与异动原因库/板块梯队对同一方向的用词常常不同（如听证会「AI风险及监管」vs 库内「AI安全」、
# 谷歌「网络攻击/黑客窃取」vs「网络安全」、「组合驾驶辅助」vs「自动驾驶」）；源文命中任一新闻侧
# 用词时，库内概念词只要含任一库内侧子串即视为与新闻相关。只收语义明确同指一个方向的词，
# 不放宽到「半导体/人工智能」这类泛概念，避免把无关个股（如以旧换新时的半导体龙头）放进来。
_GROUND_CONCEPT_FAMILIES = (
    # AI 安全 / 网络安全 / 数据安全
    (
        ("ai安全", "ai风险", "ai监管", "安全监管", "网络安全", "网络攻击", "黑客",
         "窃密", "窃取", "数据泄露", "数据泄漏", "信息泄露", "信息安全", "数据安全",
         "ai治理", "代码被盗"),
        ("ai安全", "al安全", "网络安全", "数据安全", "信息安全", "算力安全",
         "安全通信", "星端安全", "卫星安全", "金融安全", "接口安全", "安全测试"),
    ),
    # 智能驾驶 / 组合驾驶辅助强标
    (
        ("组合驾驶辅助", "驾驶辅助", "辅助驾驶", "智能网联", "自动驾驶", "无人驾驶",
         "robotaxi", "自主驾驶", "智驾"),
        ("自动驾驶", "无人驾驶", "智能驾驶", "驾驶辅助", "智能座舱", "智慧座舱",
         "智慧座仓", "智驾", "车联网", "线控", "激光雷达"),
    ),
)


def _ground_family_hit(tokens: set, src_n: str) -> bool:
    """库内概念词与源文用词不同但同指一个方向（见 _GROUND_CONCEPT_FAMILIES）时视为相关。"""
    if not tokens or not src_n:
        return False
    norm_tokens = [_norm_match_text(t) for t in tokens]
    for src_terms, tok_terms in _GROUND_CONCEPT_FAMILIES:
        if any(t in src_n for t in src_terms):
            if any(tt in nt for nt in norm_tokens for tt in tok_terms):
                return True
    return False


_MATCH_SRC_MIN_COV = 0.12
_MATCH_SRC_MIN_SHARED = 6
_MATCH_NGRAM = 4


def _char_ngrams(text: str, n: int = _MATCH_NGRAM) -> set:
    """去掉空白/标点后取字符 n-gram，用于「源事件原文 ↔ 纪要条目正文」的相似度匹配。"""
    s = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", (text or "").lower())
    if len(s) < n:
        return set()
    return {s[i:i + n] for i in range(len(s) - n + 1)}


def _wenxin_items(report: dict, denied_names: set = None, events: list = None,
                  yd_rows: list = None, board_records: list = None) -> list:
    """把 wenxin.enrich() 的报告整理成「事件 → 文心判断与个股清单」。

    每项 {"idx", "title", "chunks", "verdict": "market"|"stocks", "note", "picks": [{"name","reason"}],
    "src_ngrams": 源事件原文 4-gram 集合（无 events 数据时为 None）}；
    文心判断为「影响大盘」的事件保留条目（verdict=market、picks 为空），供提示词按大盘整体模板写；
    判断为「刺激个股」的过滤 ST 与异动公告证伪的个股。
    相关性把关（有异动原因库/板块梯队数据且能取到源事件时）：
    1) 文心个股必须出现在 panq 的个股库（异动原因库 ∪ 板块梯队）里——不在库里的外推个股（如与
       「以旧换新」无基本面关联的半导体龙头）剔除；
    2) 该个股在库里的概念词（异动原因/概念标签/板块/涨停原因）至少有一个出现在本条新闻原文里
       （或与原文字词同指一个方向，见 _GROUND_CONCEPT_FAMILIES），否则视为与事件无关剔除。
       文心只负责在「与新闻有既有概念关联的已知个股」里优先排序并给关注原因。
    """
    denied = denied_names or set()
    ground = bool((yd_rows or board_records) and events)
    universe = _grounding_universe(yd_rows, board_records) if ground else {}
    items, dropped_unknown, dropped_unrelated = [], 0, 0
    for e in (report or {}).get("events") or []:
        if e.get("status") != "ok":
            continue
        title = (e.get("title") or "").strip()
        if not title or _is_source_title(title):
            continue
        chunks = _title_chunks(title)
        src_n, src4 = None, None
        if ground:
            idx = e.get("idx")
            src_ev = events[idx - 1] if isinstance(idx, int) and 1 <= idx <= len(events) else {}
            src_text = (
                ((src_ev.get("title") or title) + "\n"
                 + (src_ev.get("detail") or src_ev.get("summary") or ""))[:3000]
            )
            src_n = _norm_match_text(src_text)
            # 源事件原文的 4-gram 集合：纪要条目正文多由该事件原文改写而来，
            # 用覆盖率匹配可比「标题片段」更准地认回对应事件（模型改写标题时也不丢）
            src4 = _char_ngrams(src_text)
        if e.get("verdict") == "market":
            note = re.sub(r"\s+", " ", e.get("note") or "").strip()
            items.append({
                "idx": e.get("idx"), "title": title, "chunks": chunks,
                "verdict": "market", "note": note, "picks": [], "src_ngrams": src4,
            })
            continue
        picks, seen = [], set()
        for p in e.get("picks") or []:
            raw_name = (p.get("name") or "").strip()
            reason = re.sub(r"\s+", " ", p.get("reason") or "").strip()
            key = _norm_stock_name(raw_name)
            if not key or not reason or _is_st_stock(raw_name) or key in seen:
                continue
            if raw_name in denied or key in denied:
                continue
            if src_n is not None:
                tokens = universe.get(key)
                if not tokens:
                    dropped_unknown += 1
                    continue
                if not any(_norm_match_text(t) in src_n for t in tokens) and not _ground_family_hit(tokens, src_n):
                    dropped_unrelated += 1
                    continue
            seen.add(key)
            picks.append({"name": raw_name, "reason": reason})
        if not picks:
            continue
        items.append({
            "idx": e.get("idx"), "title": title, "chunks": chunks,
            "verdict": "stocks", "note": "", "picks": picks[:config.WENXIN_MAX_ITEMS],
            "src_ngrams": src4,
        })
    if dropped_unknown or dropped_unrelated:
        print(
            f"[GEN] 文心预研：相关性把关剔除 {dropped_unknown + dropped_unrelated} 只个股"
            f"（不在 panq 个股库 {dropped_unknown} 只、库内概念与本条新闻无交集 {dropped_unrelated} 只）",
            flush=True,
        )
    return items


def _wenxin_scores(blob: str, items: list) -> list:
    """计算每个文心条目与条目正文 blob 的匹配结果，返回 [(key, item)]（未达匹配条件的略过）。

    有源事件片段（src_ngrams）时：匹配度 = 源事件 4-gram 被 blob 覆盖的比例（cov），
    要求 cov ≥ 0.12 且至少共享 6 个 4-gram（实测正确事件 cov 0.25~0.65，无关事件 <0.05）；
    文心条目没有源事件片段时（无 events 数据）：退回标题片段匹配。
    """
    if not items or not blob:
        return []
    out = []
    if any(it.get("src_ngrams") for it in items):
        t4 = _char_ngrams(blob)
        if not t4:
            return []
        for order, it in enumerate(items):
            src4 = it.get("src_ngrams") or ()
            if len(src4) < 8:
                continue
            shared = len(src4 & t4)
            if shared < _MATCH_SRC_MIN_SHARED:
                continue
            cov = shared / len(src4)
            if cov < _MATCH_SRC_MIN_COV:
                continue
            out.append(((cov, -order), it))
        return out
    tn = _norm_match_text(blob)
    for order, it in enumerate(items):
        chunks = [_norm_match_text(c) for c in it.get("chunks") or []]
        strong = [c for c in chunks if len(c) >= 3 and c in tn]
        weak = {c for c in chunks if len(c) == 2 and c in tn}
        if not strong and len(weak) < 2:
            continue
        score = sum(len(c) for c in strong) * 10 + len(weak) * 3
        out.append(((score, -order), it))
    return out


def _wenxin_best_item(blob: str, items: list):
    """在文心条目中找与条目正文 blob 最匹配的一条，无匹配返回 None。"""
    scored = _wenxin_scores(blob, items)
    if not scored:
        return None
    return max(scored, key=lambda x: x[0])[1]


def _wenxin_for_blob(blob: str, wenxin_items: list, limit: int = None) -> list:
    """按条目正文识别对应的文心预研事件，返回该事件的文心个股清单（无匹配返回空）。

    只取最匹配的一条，不再跨事件合并候选（避免无关事件的文心个股串入本条，如把设备更新
    个股放进「六部门贴息」条）。需要跨条目去重时用 _wenxin_assignments()。
    """
    hit = _wenxin_best_item(blob, wenxin_items)
    picks = list(hit.get("picks") or []) if hit else []
    return picks[:limit] if limit else picks


def _wenxin_assignments(lines: list, wenxin_items: list) -> dict:
    """为「二、」各条目分配文心预研事件（一对一），返回 {条目起始行号: 文心条目}。

    模型可能把同一政策写成两条，同一条文心事件会同时像多个条目；按匹配度从高到低分配，
    每条文心事件只给最匹配的一个条目，其余条目回退 panq 原有方法。
    """
    if not wenxin_items:
        return {}
    cands = []
    for lo, hi in _policy_item_spans(lines):
        theme_blob, body_blob = _event_blobs(lines, lo, hi)
        blob = theme_blob + "\n" + body_blob
        for key, it in _wenxin_scores(blob, wenxin_items):
            cands.append((key, lo, id(it), it))
    if not cands:
        return {}
    cands.sort(key=lambda x: x[0], reverse=True)
    used_span, used_item, out = set(), set(), {}
    for _, lo, iid, it in cands:
        if lo in used_span or iid in used_item:
            continue
        used_span.add(lo)
        used_item.add(iid)
        out[lo] = it
    return out


def _merge_wenxin_matches(matches: list, wx_picks: list, limit: int) -> tuple:
    """把文心个股清单并入候选匹配结果：文心优先（按给出顺序），其余候选保持原顺序，按上限截断。

    返回 (合并后的候选, 文心个股 key 集合)。文心候选的 match 直接存关注原因，供「关注逻辑」列采用。
    文心个股的相关性把关已在上游 _wenxin_items 完成（须在 panq 个股库内且库内概念出现在本条新闻中），
    这里不再要求它出现在本条事件的同源候选 matches 里，避免把文心找到的库内个股再次筛掉。
    """
    matches = list(matches or [])
    if not wx_picks:
        return matches, set()
    out, seen, wx_keys = [], set(), set()
    for p in wx_picks:
        key = _norm_stock_name(p["name"])
        if not key or key in seen or _is_st_stock(p["name"]):
            continue
        seen.add(key)
        wx_keys.add(key)
        out.append({
            "stock_name": p["name"], "source": "文心", "score": 10 ** 6,
            "match": p["reason"], "direction_key": "", "direction": "",
            "direction_kind": "", "trade_date": "", "tier": 0,
        })
    for m in matches:
        key = _norm_stock_name(m.get("stock_name"))
        if not key or key in seen or _is_st_stock(m.get("stock_name")):
            continue
        seen.add(key)
        out.append(m)
    return out[:limit], wx_keys


def _attach_related_symbols(text: str, yd_rows: list, board_records: list,
                            limit: int = _RELATED_MATCH_LIMIT,
                            wenxin_items: list = None) -> tuple:
    """在「二、」每条事件下追加「关联标的」一行（确定性生成，模型不得自行补充）。

    有文心预研结果的事件：文心个股排在最前（最多 8 只），其余名额再由板块梯队/异动原因库候选补齐。
    """
    lines = text.splitlines()
    sec_lo = next((i for i, l in enumerate(lines) if re.match(r"^[ \t]*二、", l)), None)
    if sec_lo is None:
        return text, 0
    sec_hi = next(
        (i for i, l in enumerate(lines) if i > sec_lo and re.match(r"^[ \t]*三、", l)),
        len(lines),
    )
    # 清掉模型可能自行编写的关联标的行，统一由程序重建
    lines = [
        l for i, l in enumerate(lines)
        if not (sec_lo <= i < sec_hi and l.strip().lstrip("-*•· ").startswith("关联标的"))
    ]
    spans = _policy_item_spans(lines)
    vocab = _build_subconcept_vocab(yd_rows, board_records)
    assign = _wenxin_assignments(lines, wenxin_items or [])
    attached = 0
    wenxin_used = 0
    for lo, hi in reversed(spans):
        theme_blob, body_blob = _event_blobs(lines, lo, hi)
        matches = _match_related_stocks(
            theme_blob, body_blob, yd_rows, board_records, limit=limit, vocab=vocab
        )
        wx_picks = list((assign.get(lo) or {}).get("picks") or [])
        matches, wx_keys = _merge_wenxin_matches(matches, wx_picks, limit)
        wenxin_used += len(wx_keys)
        if not matches:
            continue
        names = []
        for m in matches:
            n = m.get("stock_name")
            if n and n not in names:
                names.append(n)
        if not names:
            continue
        line = "关联标的：" + "、".join(names)
        pos = next((k + 1 for k in range(lo, hi) if "影响指数" in lines[k]), None)
        if pos is None:
            pos = lo + 1
        lines.insert(pos, line)
        attached += 1
    if attached:
        extra = f"，其中文心预研个股 {wenxin_used} 只优先置顶" if wenxin_used else ""
        print(
            f"[GEN] 关联标的：已为 {attached} 条事件补充（来源：板块梯队/异动原因库，子概念方向优先{extra}）",
            flush=True,
        )
    return "\n".join(lines), attached


def _market_block_items(lines: list, idx: int) -> list:
    """取行情数据块中某个标题（如「亚太市场今日开盘（实时）」）下面的 "- " 列表项，
    遇到空行后的下一个标题或非列表行即停止，避免把休市/其它区块的行混进来。"""
    items = []
    for l in lines[idx + 1:]:
        s = l.strip()
        if not s:
            if items:
                break
            continue
        if not s.startswith("- "):
            break
        items.append(s[2:].strip())
    return items


def _append_section4_item(text: str, title: str, body: str) -> str:
    """在「四、」段末尾追加一条编号条目（自动续编号）。"""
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
    new_block = [f"{num}. {title}", body]
    if insert_at >= len(block) or block[insert_at].strip():
        new_block.append("")
    block[insert_at:insert_at] = new_block
    return "\n".join(block)


def _ensure_asia_section(text: str, market_text: str) -> str:
    """第四段缺少日韩行情时，用真实行情数据自动补一条。

    - 有今日开盘后实时行情（「亚太市场今日开盘（实时）」区块）→ 补「日韩股市：日经…、韩国…」；
    - 日韩当日休市或尚未开盘（数据块只有「日韩股市今日休市…/尚未开盘…」区块）→ 补
      「日韩股市：今日休市/尚未开盘」，只引用上一交易日收盘数据，绝不把昨日收盘写成今日开盘。
    """
    if not market_text:
        return text
    sec4 = _section(text, "四、", "五、") or ""
    has_live = "日经" in sec4 and ("韩国" in sec4 or "KOSPI" in sec4)
    lines = market_text.splitlines()

    live_idx = next((idx for idx, l in enumerate(lines) if "亚太市场今日开盘" in l), None)
    if live_idx is not None and not has_live:
        asia = [
            it for it in _market_block_items(lines, live_idx)
            if "休市" not in it and "尚未开盘" not in it
        ]
        heads = [l for l in asia if "涨跌幅" in l]
        title_parts = []
        for h in heads:
            name = h.split("：")[0]
            m = re.search(r"涨跌幅([+-]?\d+\.\d+)%", h)
            if m:
                title_parts.append(f"{name}{'涨' if float(m.group(1)) >= 0 else '跌'}{abs(float(m.group(1))):.2f}%")
        if title_parts:
            print("[GEN][WARN] 模型漏写日韩股市，已用实时行情补入第四段")
            return _append_section4_item(text, f"日韩股市：{'、'.join(title_parts)}", "；".join(heads))

    # 休市/尚未开盘兜底：第四段完全没提休市时补一条（只写休市事实 + 上一交易日收盘）
    if "休市" not in sec4 and "尚未开盘" not in sec4:
        halt_idx = next(
            (
                idx for idx, l in enumerate(lines)
                if l.strip().startswith("日韩股市今日休市") or l.strip().startswith("日韩股市尚未开盘")
            ),
            None,
        )
        if halt_idx is not None:
            items = _market_block_items(lines, halt_idx)
            if items:
                closed = lines[halt_idx].strip().startswith("日韩股市今日休市")
                print(
                    f"[GEN][WARN] 模型漏写日韩股市{'休市' if closed else '尚未开盘'}，"
                    "已用行情数据补入第四段（仅上一交易日收盘，不写成今日开盘）",
                    flush=True,
                )
                return _append_section4_item(
                    text,
                    "日韩股市：今日休市" if closed else "日韩股市：尚未开盘",
                    "；".join(items) + "。",
                )
    return text


# 「四、国际市场与商品」中属于日韩/亚太行情的条目标题关键词（只匹配标题冒号前部分，
# 避免误删正文里顺带提到日韩/日本的美股、大宗商品或宏观事件条目）
_ASIA_ITEM_TITLE_KEYS = ("日韩", "亚太", "日经", "KOSPI", "韩国股市", "日本股市", "韩国综合", "东京日经")


def _market_has_asia_block(market_text: str) -> bool:
    """行情数据块里是否真的带有日韩/亚太行情（实时、休市或尚未开盘任一区块）。"""
    if not market_text:
        return False
    return any(
        k in market_text
        for k in ("亚太市场今日开盘", "日韩股市今日休市", "日韩股市尚未开盘", "- 日经225", "- 韩国KOSPI")
    )


def _drop_asia_without_data(text: str, market_text: str) -> tuple:
    """行情数据块没有日韩/亚太行情（如东财接口失败/被拦截）时，删除「四、」段里模型自行写出的
    日韩股市/亚太市场条目（整条删除，含正文与影响行）并重排第四段编号。

    无数据时模型仍可能凭提示词或记忆写「日韩股市尚未开盘」「日韩股市今日休市」甚至旧点位，
    最诚实的做法是整条省略。返回 (新文本, 删除条数, 删除标题列表)。
    """
    if _market_has_asia_block(market_text):
        return text, 0, []
    lines = text.splitlines()
    sec_lo = next((i for i, l in enumerate(lines) if l.strip().startswith("四、")), None)
    if sec_lo is None:
        return text, 0, []
    sec_hi = next(
        (i for i in range(sec_lo + 1, len(lines)) if re.match(r"^[五六七]、", lines[i].strip())),
        len(lines),
    )
    starts = [i for i in range(sec_lo + 1, sec_hi) if re.match(r"^\s*\d+[.、]\s*\S", lines[i])]
    if not starts:
        return text, 0, []
    spans = []
    for k, s in enumerate(starts):
        e = starts[k + 1] if k + 1 < len(starts) else sec_hi
        while e > s + 1 and not lines[e - 1].strip():
            e -= 1
        spans.append((s, e))
    drop, titles = set(), []
    for s, e in spans:
        m = re.match(r"^\s*\d+[.、]\s*(.+)$", lines[s])
        body = m.group(1).strip() if m else ""
        title = re.sub(r"[*#\s]", "", re.split(r"[：:]", body, 1)[0])
        if any(k in title for k in _ASIA_ITEM_TITLE_KEYS):
            drop.update(range(s, e))
            titles.append(body[:40])
    if not drop:
        return text, 0, []
    new_lines = [l for i, l in enumerate(lines) if i not in drop]
    # 重排第四段编号
    new_lo = next((i for i, l in enumerate(new_lines) if l.strip().startswith("四、")), None)
    new_hi = next(
        (i for i in range((new_lo or 0) + 1, len(new_lines)) if re.match(r"^[五六七]、", new_lines[i].strip())),
        len(new_lines),
    )
    n = 0
    if new_lo is not None:
        for i in range(new_lo + 1, new_hi):
            m = re.match(r"^(\s*)(\d+)([.、])(.*)$", new_lines[i])
            if m:
                n += 1
                new_lines[i] = f"{m.group(1)}{n}{m.group(3)}{m.group(4)}"
        # 第四段删空：连同标题一并移除，避免留下空段落
        if not any(l.strip() for l in new_lines[new_lo + 1:new_hi]):
            del new_lines[new_lo:new_hi]
    out = re.sub(r"\n{3,}", "\n\n", "\n".join(new_lines))
    return out, len(titles), titles


def _ensure_us_section(text: str, market_text: str, raw_text: str = "") -> str:
    """第四段缺少美股行情时，用隔夜美股真实数据自动补一条。

    数据优先取结构化行情块「隔夜美股（…）收盘：」；行情接口失败时回退到原始信源里
    的「美股三大指数」整句，保证第四节不因去重阶段丢弃行情而缺美股。
    """
    sec = _section(text, "四、", "五、")
    if sec and any(k in sec for k in _US_MARKET_KEYS):
        return text

    body = ""
    if market_text:
        lines = market_text.splitlines()
        idx = next((i for i, l in enumerate(lines) if "隔夜美股" in l), None)
        if idx is not None:
            parts = []
            for l in lines[idx + 1:]:
                if not l.strip().startswith("- "):
                    break
                m = re.match(r"(.+?)：收[\d.]+，涨跌幅([+-]?\d+\.\d+)%", l.strip()[2:].strip())
                if m:
                    pct = float(m.group(2))
                    parts.append(f"{m.group(1)}{'涨' if pct >= 0 else '跌'}{abs(pct):.2f}%")
            if parts:
                body = "，".join(parts)
    if not body and raw_text:
        for line in raw_text.splitlines():
            if "美股三大指数" in line:
                body = re.sub(r"^\s*\d+[、.．]\s*", "", line.strip())
                break
    if not body:
        return text

    block = text.splitlines()
    start = next((i for i, l in enumerate(block) if l.strip().startswith("四、")), None)
    if start is None:
        return text
    end = next((i for i, l in enumerate(block) if i > start and l.strip().startswith("五、")), len(block))
    seg = block[start:end]
    numbers = [int(m.group(1)) for l in seg for m in [re.match(r"^\s*(\d+)\.", l)] if m]
    num = (max(numbers) + 1) if numbers else 1
    insert_at = end
    while insert_at > start and not block[insert_at - 1].strip():
        insert_at -= 1
    block[insert_at:insert_at] = [f"{num}. 隔夜美股：{body}", ""]
    print("[GEN][WARN] 模型漏写隔夜美股，已用真实行情补入第四段")
    return "\n".join(block)


# ---------- 方向一致性校验（负面事件的三方映射） ----------
RISK_WORDS = (
    "辞职", "辞去", "辞任", "免职", "被查", "留置", "立案", "调查", "处罚", "罚款",
    "诉讼", "冻结", "减持", "质押", "爆仓", "下滑", "亏损", "预亏", "终止", "失败",
    "事故", "召回", "停产", "退市", "造假", "违规", "警示", "下调",
)
NEG_LEVELS = ("利空", "偏空")
# 强负面事由：标「中性」也与其性质不符，至少应为「中性偏空」
PUNITIVE_WORDS = (
    "立案", "被查", "留置", "处罚", "罚款", "造假", "退市", "停产", "召回",
    "冻结", "爆仓", "警示",
)
RIVAL_BASIS = ("替代", "竞争", "同类", "国产", "可切换", "份额", "受益", "供货占比", "对标")

# 行业共性负面：打击整个行业，对手同样承压，不得推导「对手受益」
INDUSTRY_WORDS = (
    "价格战", "产能过剩", "供过于求", "需求下滑", "需求疲软", "库存高企", "去库存",
    "全行业", "行业性", "同业", "监管收紧", "关税", "加征", "降价", "景气下行",
    "集体下调", "毛利率下滑",
)
# 行业共性场景下把「受益/关注」类措辞改成承压措辞，避免风险敞口表里出现正向词
NEUTRAL_MAP = {
    "份额提升": "份额流失", "受益": "承压", "利好": "利空", "关注逻辑": "敞口",
    "关注": "敞口", "催化": "扰动", "低吸": "", "布局": "", "机会": "风险",
    "替代": "替代风险",
}


def _neutralize(text: str) -> str:
    """把个股依据里的正向措辞改成中性/承压措辞（单次替换，避免连锁重复）。"""
    pat = re.compile("|".join(map(re.escape, NEUTRAL_MAP)))
    return pat.sub(lambda m: NEUTRAL_MAP[m.group(0)], text)


def _policy_item_spans(lines: list) -> list:
    """返回「二、重大产业与政策」内各条目的 [start, end) 行号区间。"""
    lo = next((i for i, l in enumerate(lines) if l.strip().startswith("二、")), None)
    if lo is None:
        return []
    hi = next(
        (i for i, l in enumerate(lines) if i > lo and re.match(r"^[三四五六七]、", l.strip())),
        len(lines),
    )
    starts = [i for i in range(lo + 1, hi) if re.match(r"^\d+\.", lines[i].strip())]
    spans = []
    for k, st in enumerate(starts):
        end = starts[k + 1] if k + 1 < len(starts) else hi
        spans.append((st, end))
    return spans


_SINGLE_RISK_LIKE = (
    "立案", "留置", "被查", "调查", "处罚", "火灾", "事故", "爆炸", "召回",
    "退市", "面值", "首次低于", "风险警示", "ST", "亏损", "预亏", "预减",
    "减持", "质押", "解禁", "诉讼", "冻结", "终止", "控制权变更", "被执行",
)


def _split_company_title(title: str) -> tuple:
    """把「公司名 + 事项」标题拆成 (公司名, 事项)；拆不开时返回 ("", 标题)。"""
    m = re.match(
        r"^(.{2,12}?)(?=(?:实控人|控股|股东|董事长|总经理|董事|高管|监事|拟|全资|子公司|"
        r"发生|收到|因|被|终止|停牌|复牌|申请|披露|发布|签订|签署|中标|关于))",
        title or "",
    )
    if m:
        company = m.group(1).strip()
        if 2 <= len(company) <= 6:  # 过长说明把地点/工厂等也吃进了「公司名」，直接用原标题
            return company, title[m.end():].strip()
    return "", (title or "").strip()


def _demote_low_value_events(text: str) -> tuple:
    """模型仍把低价值单一个股事件写成「二、」独立条目时，程序把它迁回「三、公司与个股」。

    规则（与提示词一致）：
      - 单一个股的风险/公告类事件（立案、留置、火灾、解禁、理财、增持、控制权变更…）
        不得占「二、」条目，迁到「三、」的【日常公告】/【停复牌】/【地雷阵】；
      - 单公司重大资本开支/中标/收购只有金额 ≥ 50 亿元才保留；同一主题（主题标签相同）
        只留金额最大的一条，其余迁出；
      - 龙头公司且非风险类的事件保留。
    返回 (新文本, 迁出条数, 迁出标题列表)。
    """
    lines = text.splitlines()
    spans = _policy_item_spans(lines)
    if not spans:
        return text, 0, []
    kept_capex = {}   # theme -> (amount, pos_in_kept)
    cands = []        # (lo, hi, title, theme, keep, risk_like, amount)
    for lo, hi in spans:
        m = re.match(r"^\d+[.、]\s*(.+)$", lines[lo].strip())
        if not m:
            continue
        body = m.group(1).strip()
        if "——" in body:
            theme, title = body.split("——", 1)
        else:
            theme, title = "", body
        title = title.strip()
        if not importance.is_single_stock_event(title):
            continue
        risk = any(k in title for k in importance.SINGLE_RISK_TERMS)
        leader = any(k in title for k in importance.GLOBAL_LEADER_TERMS)
        capex = any(k in title for k in importance.CAPEX_TERMS)
        amt = importance._max_amount_yi("\n".join(lines[lo:hi]))
        risk_like = any(k in title for k in _SINGLE_RISK_LIKE)
        keep = (leader and not risk) or (capex and amt >= 50)
        cands.append([lo, hi, title, theme, keep, risk_like, amt])
        if keep and capex:
            key = theme or title[:4]
            if key not in kept_capex or amt > kept_capex[key]:
                kept_capex[key] = amt
    move = []
    for c in cands:
        lo, hi, title, theme = c[0], c[1], c[2], c[3]
        keep, risk_like, amt = c[4], c[5], c[6]
        if keep:
            if any(k in title for k in importance.CAPEX_TERMS):
                key = theme or title[:4]
                if kept_capex.get(key, 0) > amt:
                    keep = False  # 同主题保留金额最大的一条
        if keep:
            continue
        move.append((lo, hi, title, risk_like))
    if not move:
        return text, 0, []
    drop = set()
    for lo, hi, _, _ in move:
        drop.update(range(lo, hi))
    new_lines = [l for i, l in enumerate(lines) if i not in drop]
    # 二、重新编号
    sec_lo = next((i for i, l in enumerate(new_lines) if l.strip().startswith("二、")), None)
    sec_hi = next((i for i, l in enumerate(new_lines) if i > (sec_lo or 0) and re.match(r"^[三四五六七]、", l.strip())), len(new_lines))
    n = 0
    if sec_lo is not None:
        for i in range(sec_lo + 1, sec_hi):
            m = re.match(r"^(\d+)([.、])(.*)$", new_lines[i])
            if m and m.group(1).strip():
                n += 1
                new_lines[i] = f"{n}{m.group(2)}{m.group(3)}"
    # 迁入「三、」对应栏目（已出现同一公司则不重复添加）
    for _, _, title, risk_like in move:
        if any(k in title for k in ("停牌", "复牌")):
            cat = "停复牌"
        elif risk_like:
            cat = "地雷阵"
        else:
            cat = "日常公告"
        company, what = _split_company_title(title)
        entry = f"{company}：{what}" if company else title
        s3_lo = next((i for i, l in enumerate(new_lines) if l.strip().startswith("三、")), None)
        if s3_lo is None:
            continue
        s3_hi = next((i for i, l in enumerate(new_lines) if i > s3_lo and re.match(r"^[四五六七]、", l.strip())), len(new_lines))
        seg = "\n".join(new_lines[s3_lo:s3_hi])
        if company and company in seg:
            continue
        hdr = f"【{cat}】"
        hpos = next((i for i in range(s3_lo, s3_hi) if new_lines[i].strip().startswith(hdr)), None)
        if hpos is None:
            ins = s3_hi
            while ins > s3_lo and not new_lines[ins - 1].strip():
                ins -= 1
            new_lines.insert(ins, entry)
        else:
            j = hpos + 1
            while j < s3_hi and new_lines[j].strip() and not new_lines[j].strip().startswith("【"):
                j += 1
            new_lines.insert(j, entry)
    out = "\n".join(new_lines)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out, len(move), [m[2] for m in move]


def _drop_market_recap_items(text: str) -> tuple:
    """删除模型误写进「二、」的整体行情回顾条目（美股/欧股/日韩/港股指数涨跌汇总、每日盘面/行情综述）。

    这类整体情况统一在「四、国际市场与商品」体现，不应在「二、重大产业与政策」重复成条；
    判定取条目「——」后的事实标题（无分隔符则取整行标题）交给 importance.is_market_recap_event。
    删除整条（含影响指数行、个股表）并重排「二、」编号。返回 (新文本, 删除条数, 删除标题列表)。
    """
    lines = text.splitlines()
    spans = _policy_item_spans(lines)
    if not spans:
        return text, 0, []
    drop, titles = set(), []
    for lo, hi in spans:
        m = re.match(r"^\d+[.、]\s*(.+)$", lines[lo].strip())
        if not m:
            continue
        body = m.group(1).strip()
        title = body.split("——", 1)[1].strip() if "——" in body else body
        if importance.is_market_recap_event(title):
            drop.update(range(lo, hi))
            titles.append(title)
    if not drop:
        return text, 0, []
    new_lines = [l for i, l in enumerate(lines) if i not in drop]
    sec_lo = next((i for i, l in enumerate(new_lines) if l.strip().startswith("二、")), None)
    sec_hi = next(
        (i for i, l in enumerate(new_lines) if i > (sec_lo or 0) and re.match(r"^[三四五六七]、", l.strip())),
        len(new_lines),
    )
    n = 0
    if sec_lo is not None:
        for i in range(sec_lo + 1, sec_hi):
            m = re.match(r"^(\d+)([.、])(.*)$", new_lines[i])
            if m and m.group(1).strip():
                n += 1
                new_lines[i] = f"{n}{m.group(2)}{m.group(3)}"
    out = re.sub(r"\n{3,}", "\n\n", "\n".join(new_lines))
    return out, len(titles), titles


def _strip_overseas_market_paras(text: str) -> tuple:
    """「一、大势与宏观」只保留 A 股大势：删除其中误写的隔夜美股、亚太（日韩）、欧股等
    海外整体行情段落（「四、国际市场与商品」已统一承载，避免同一数据两处重复）。

    「宏观判断」「思路」「资金面」段落一律保留（其中可一句带过海外变动作为逻辑依据）。
    段落判定：首行冒号/句号后的内容命中 importance.is_market_recap_event，或段内同时含
    海外指数词与涨跌词且不含 A 股/资金面等关键词。返回 (新文本, 删除段数, 删除段首句列表)。
    """
    lines = text.splitlines()
    lo = next((i for i, l in enumerate(lines) if l.strip().startswith("一、")), None)
    if lo is None:
        return text, 0, []
    hi = next((i for i in range(lo + 1, len(lines)) if lines[i].strip().startswith("二、")), len(lines))
    keep_keys = ("资金面", "宏观判断", "思路", "上证", "深证", "创业板", "两市成交", "成交额", "两融", "融资余额", "北向")
    drop, dropped = set(), []
    i = lo + 1
    while i < hi:
        if not lines[i].strip():
            i += 1
            continue
        j = i
        while j < hi and lines[j].strip():
            j += 1
        para = " ".join(lines[i:j]).strip()
        probe = re.split(r"[：:]", para, 1)[1][:180] if re.match(r"^[^，。；]{1,14}[：:]", para) else para[:180]
        overseas = (
            not any(k in para for k in keep_keys)
            and (
                importance.is_market_recap_event(probe)
                or (
                    any(k in para[:60] for k in importance.RECAP_INDEX_TERMS + ("隔夜美股", "亚太市场", "海外市场"))
                    and any(k in para for k in importance.RECAP_MOVE_TERMS)
                    and not any(k in para for k in ("A股", "沪深", "沪指", "涨停", "跌停"))
                )
            )
        )
        if overseas:
            drop.update(range(i, j))
            dropped.append(para[:36])
        i = j
    if not drop:
        return text, 0, []
    out = "\n".join(l for k, l in enumerate(lines) if k not in drop)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out, len(dropped), dropped


_MD_SEP_CELL_RE = re.compile(r"^:?-{2,}:?$")


def _md_row_cells(line: str):
    """解析 Markdown 管道表的一行：返回单元格列表；分隔行返回 "sep"；非表格行返回 None。"""
    s = line.strip()
    if not s.startswith("|") or s.count("|") < 2:
        return None
    if not s.endswith("|"):
        s += "|"
    cells = [c.strip() for c in s[1:-1].split("|")]
    if cells and all((not c) or _MD_SEP_CELL_RE.match(c.replace(" ", "")) for c in cells):
        return "sep"
    return cells


def _normalize_markdown_tables(text: str) -> tuple:
    """把模型偶发的 Markdown 管道表（| a | b | c |）规范成模板要求的 TSV 表格。

    「关联标的」融合、表格方向对齐、负面事件拆分都只识别 TSV 行；模型输出管道表时这些后处理会被整体跳过，
    导致关联标的与个股表不一致、文心关注/无关个股残留。返回 (规范化后的文本, 转换的表格数)。
    """
    lines = text.splitlines()
    out, i, n, converted = [], 0, len(lines), 0
    while i < n:
        line = lines[i]
        if not (line.strip().startswith("|") and line.count("|") >= 2):
            out.append(line)
            i += 1
            continue
        block = []
        while i < n and lines[i].strip().startswith("|") and lines[i].count("|") >= 2:
            block.append(lines[i])
            i += 1
        rows = []
        for bl in block:
            cells = _md_row_cells(bl)
            if cells == "sep" or cells is None:
                continue
            if any(c for c in cells):
                rows.append("\t".join(cells))
        if len(rows) >= 2:
            out.extend(rows)
            converted += 1
        else:
            out.extend(block)
    return "\n".join(out), converted


def _fix_malformed_table_rows(text: str) -> tuple:
    """规范「二、」个股表里缺制表符的畸形行（如「生益科技 本次扩产主体，…」）。

    模型偶尔把一行写成「股票名 空白 内容」而没有 \t，下游的关联标的/方向对齐都把它当非表格行跳过。
    这里补成 name\t\t内容 三列，交给后续对齐逻辑按真实数据重建。返回 (文本, 修复行数)。
    """
    lines = text.splitlines()
    lo = next((i for i, l in enumerate(lines) if l.strip().startswith("二、")), None)
    if lo is None:
        return text, 0
    hi = next((i for i, l in enumerate(lines) if i > lo and re.match(r"^[三四五六七]、", l.strip())), len(lines))
    in_tbl, fixed = False, 0
    for i in range(lo, hi):
        s = lines[i].strip()
        if "\t" in lines[i]:
            if s.startswith("股票名称") or s.startswith("股票"):
                in_tbl = True
            continue
        if not s:
            in_tbl = False
            continue
        if not in_tbl:
            continue
        if s.startswith(("（", "(", "⚠", "**", "关联标的", "注", "说明", "——")):
            continue
        m = re.match(r"^([^\s\t]{2,10})\s+(\S.*)$", s)
        if not m:
            continue
        name = m.group(1)
        # 股票名不应含逗号/句号等标点
        if re.search(r"[，。；、：:,.!?！？]", name):
            continue
        lines[i] = f"{name}\t\t{m.group(2).strip()}"
        fixed += 1
    if not fixed:
        return text, 0
    return "\n".join(lines), fixed


_PLACEHOLDER_ROW_KWS = ("涨停梯队", "映射", "暂无对应", "无对应", "无直接", "无单一", "覆盖", "本条为", "本条利好")


def _is_placeholder_row(line: str) -> bool:
    """个股表里的占位说明行（「（本条为…无单一涨停梯队映射）」之类），不是真实个股行。"""
    s = line.strip()
    if not s or "\t" in s:
        return False
    if s.startswith(("⚠", "**", "关联标的", "#")):
        return False
    if s.startswith(("（", "(")):
        return True
    return any(k in s for k in _PLACEHOLDER_ROW_KWS) and len(s) > 12


def _apply_wenxin_market_verdict(text: str, wenxin_items: list) -> tuple:
    """文心判断为「影响大盘」的事件：强制按大盘整体模板输出。

    模型仍写成「特定板块」并给个股表时：影响范围改为「大盘整体」，删除该条下的个股表
    （股票名称为表头的 TSV 块）与「关联标的」行。返回 (新文本, 修正条数, 修正标题列表)。
    """
    if not any(it.get("verdict") == "market" for it in (wenxin_items or [])):
        return text, 0, []
    lines = text.splitlines()
    assign = _wenxin_assignments(lines, wenxin_items)
    if not assign:
        return text, 0, []
    drop, fixed, titles = set(), 0, []
    for lo, hi in _policy_item_spans(lines):
        hit = assign.get(lo)
        if not hit or hit.get("verdict") != "market":
            continue
        changed = False
        for k in range(lo, hi):
            s = lines[k].strip()
            if "影响范围" in s and re.search(r"影响范围[：:]\s*\**\s*(?!大盘整体)[^|*\n]+", s):
                lines[k] = re.sub(r"(影响范围[：:]\s*\**\s*)[^|*\n]+", r"\1大盘整体", lines[k])
                changed = True
            elif s.startswith("关联标的"):
                drop.add(k)
                changed = True
        for ts, te in reversed(_tables_in(lines, lo, hi)):
            header = [c.strip() for c in lines[ts].split("\t")]
            if len(header) >= 3 and header[0].startswith("股票名称"):
                drop.update(range(ts, te))
                changed = True
        if changed:
            fixed += 1
            titles.append(re.sub(r"^\d+[.、]\s*", "", lines[lo].strip())[:28])
    if not fixed:
        return text, 0, []
    out = "\n".join(l for k, l in enumerate(lines) if k not in drop)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out, fixed, titles


def _apply_wenxin_stock_verdict(text: str, yd_rows: list, board_records: list,
                                pool: list, wenxin_items: list, vocab: dict = None) -> tuple:
    """文心判断为「刺激个股」且有通过把关的个股、但模型写成「大盘整体」（无个股表）的事件：
    按刺激个股模板补一张关注逻辑个股表，并把影响范围改为「特定板块」。

    与 _apply_wenxin_market_verdict 互为反向：文心判断优先于模型写法。
    只处理没有任何个股表的条目（已有表的由 _align_tables_with_directions 用同一候选重建）。
    返回 (新文本, 补表条数, 标题列表)。
    """
    if not any(it.get("verdict") == "stocks" and it.get("picks") for it in (wenxin_items or [])):
        return text, 0, []
    lines = text.splitlines()
    assign = _wenxin_assignments(lines, wenxin_items)
    if not assign:
        return text, 0, []
    if vocab is None:
        vocab = _build_subconcept_vocab(yd_rows, board_records)
    strong_names = {
        _norm_stock_name(p.get("stock_name"))
        for p in (pool or [])
        if p.get("pool_type") in ("strong-entity", "strong-loc") and p.get("stock_name")
    }
    recent_board = _recent_board_by_name(board_records)
    fixed, titles = 0, []
    for lo, hi in reversed(_policy_item_spans(lines)):
        hit = assign.get(lo)
        if not hit or hit.get("verdict") != "stocks" or not hit.get("picks"):
            continue
        has_table = any(
            "\t" in lines[ts] and lines[ts].strip().startswith("股票名称")
            for ts, _te in _tables_in(lines, lo, hi)
        )
        # 已有个股表且不是「大盘整体」写法：交给 _align_tables_with_directions 用同一候选重建；
        # 写成「大盘整体」的条目即使模型给了表，后续也会被整表删除，这里要改影响范围并保留/重建表
        if has_table and "大盘整体" not in "\n".join(lines[lo:hi]):
            continue
        theme_blob, body_blob = _event_blobs(lines, lo, hi)
        matches = _match_related_stocks(
            theme_blob, body_blob, yd_rows, board_records,
            limit=_ALIGN_TABLE_MAX_ROWS, vocab=vocab,
        )
        matches, wx_keys = _merge_wenxin_matches(
            matches, list(hit.get("picks") or []), _ALIGN_TABLE_MAX_ROWS
        )
        rows, seen = [], set()
        for m in matches:
            name = (m.get("stock_name") or "").strip()
            key = _norm_stock_name(name)
            if not name or not key or key in seen or _is_st_stock(name):
                continue
            rec = recent_board.get(key)
            if rec is not None:
                perf = _fmt_recent_perf(rec)
            elif key in strong_names:
                perf = "强关联"
            elif key in wx_keys:
                perf = ""
            else:
                perf = "异动关联"
            logic = _direction_display_logic(m) or m.get("match") or "异动关联"
            rows.append((name, perf, logic))
            seen.add(key)
            if len(rows) >= _ALIGN_TABLE_MAX_ROWS:
                break
        if not rows:
            continue
        # 影响范围改为「特定板块」；行内没有影响范围时补在影响指数行末尾
        scope_idx = next((k for k in range(lo, hi) if "影响范围" in lines[k]), None)
        if scope_idx is None:
            scope_idx = next((k for k in range(lo, hi) if "影响指数" in lines[k]), None)
            if scope_idx is None:
                continue
            s = lines[scope_idx].rstrip()
            star = "**" if s.endswith("**") else ""
            core = s[:-2].rstrip() if star else s
            lines[scope_idx] = f"{core} | 影响范围：特定板块{star}"
        elif "特定板块" not in lines[scope_idx]:
            lines[scope_idx] = re.sub(
                r"(影响范围[：:]\s*\**\s*)[^|*\n]+", r"\1特定板块", lines[scope_idx]
            )
        if not has_table:
            block = ["股票名称\t近期表现\t关注逻辑"] + [f"{n}\t{p}\t{l}" for n, p, l in rows] + [""]
            lines[scope_idx + 1:scope_idx + 1] = block
        fixed += 1
        titles.append(re.sub(r"^\d+[.、]\s*", "", lines[lo].strip())[:28])
    if not fixed:
        return text, 0, []
    out = re.sub(r"\n{3,}", "\n\n", "\n".join(lines))
    return out, fixed, titles


def _drop_market_wide_tables(text: str) -> tuple:
    """删除「大盘整体」事件或无任何真实个股行的占位个股表。

    两种情况不需要显示「股票名称	近期表现	关注逻辑」表头及其下方内容：
      1. 本条影响范围含「大盘整体」（制度性/宏观安排，不映射到单一梯队）；
      2. 表内没有任何真实个股行，只有「（本条为…无单一涨停梯队映射）」这类占位说明。
    返回 (新文本, 删除的表格数)。
    """
    lines = text.splitlines()
    lo = next((i for i, l in enumerate(lines) if l.strip().startswith("二、")), None)
    if lo is None:
        return text, 0
    hi = next((i for i, l in enumerate(lines) if i > lo and re.match(r"^[三四五六七]、", l.strip())), len(lines))
    drop = set()
    dropped = 0
    i = lo
    scope = ""
    while i < hi:
        s = lines[i].strip()
        if re.match(r"^\d+[.、]", s):
            scope = ""
        if "影响范围" in s:
            scope = s
        if "\t" in lines[i] and s.startswith("股票名称"):
            j = i + 1
            while j < hi and lines[j].strip() and not lines[j].strip().startswith(("⚠", "**", "关联标的", "股票名称")):
                if re.match(r"^\d+[.、]", lines[j].strip()):
                    break
                j += 1
            body = lines[i + 1:j]
            real_rows = [b for b in body if "\t" in b]
            placeholder_only = (not real_rows) and any(_is_placeholder_row(b) for b in body)
            market_wide = "大盘整体" in scope
            if market_wide or placeholder_only:
                drop.update(range(i, j))
                dropped += 1
            i = j
            continue
        i += 1
    if not dropped:
        return text, 0
    out = "\n".join(l for k, l in enumerate(lines) if k not in drop)
    return re.sub(r"\n{3,}", "\n\n", out), dropped


def _drop_st_rows(text: str) -> tuple:
    """兜底清理：任何个股表中首列为 ST / *ST 等风险警示股的行一律删除。

    候选池（板块梯队/异动原因库/文心）已在匹配阶段剔除 ST，这里再对模型直接写出或
    其他路径残留的 ST 行兜底；表内若删到只剩表头，连表头一并删除。
    返回 (新文本, 删除的 ST 行数)。
    """
    lines = text.splitlines()
    drop, dropped, i, n = set(), 0, 0, len(lines)
    while i < n:
        if "\t" in lines[i] and lines[i].strip() and not lines[i].strip().startswith("|"):
            j = i + 1
            while j < n and "\t" in lines[j] and lines[j].strip():
                j += 1
            st_rows = [k for k in range(i + 1, j) if _is_st_stock(lines[k].split("\t")[0])]
            if st_rows:
                drop.update(st_rows)
                dropped += len(st_rows)
                if (j - i - 1) - len(st_rows) <= 0:
                    drop.add(i)  # 只剩表头
            i = j
            continue
        i += 1
    if not dropped:
        return text, 0
    out = "\n".join(l for k, l in enumerate(lines) if k not in drop)
    return re.sub(r"\n{3,}", "\n\n", out), dropped


def _dedupe_stock_table_rows(text: str) -> tuple:
    """兜底合并个股表：首列股票名去掉竞价一字涨停标记「#」（「爱丽家居#」=「爱丽家居」），
    同一只股票只保留信息最新的一行（按「近期表现」里的日期取最大，无日期者让位），
    避免同一张表出现两行同一只股票。返回 (新文本, 合并/清理的行数)。
    """
    lines = text.splitlines()
    drop, fixed, changed, i, n = set(), 0, False, 0, len(lines)

    def _date_key(perf: str) -> str:
        m = re.search(r"[（(](\d{1,2})/(\d{1,2})[）)]", perf or "")
        return f"{int(m.group(1)):02d}{int(m.group(2)):02d}" if m else ""

    while i < n:
        if "\t" in lines[i] and lines[i].strip() and not lines[i].strip().startswith("|"):
            j = i + 1
            while j < n and "\t" in lines[j] and lines[j].strip():
                j += 1
            head = "\t".join(lines[i].split("\t")[:2])
            if any(k in head for k in ("股票名称", "关注逻辑", "风险敞口", "替代逻辑")):
                groups = {}
                for k in range(i + 1, j):
                    cols = lines[k].split("\t")
                    raw = cols[0]
                    name = raw.replace("#", "").replace("＃", "").strip()
                    if not name:
                        continue
                    key = _norm_stock_name(name)
                    if not key:
                        continue
                    perf = cols[1].strip() if len(cols) > 1 else ""
                    groups.setdefault(key, []).append((k, name, (_date_key(perf), bool(perf))))
                for g in groups.values():
                    keep = max(g, key=lambda x: x[2])  # 同分取表格中靠前的一行
                    for k, _name, _rk in g:
                        if k != keep[0]:
                            drop.add(k)
                            fixed += 1
                    cols = lines[keep[0]].split("\t")
                    if cols[0] != keep[1]:
                        cols[0] = keep[1]
                        lines[keep[0]] = "\t".join(cols)
                        changed = True
            i = j
            continue
        i += 1
    if not fixed and not changed:
        return text, 0
    out = "\n".join(l for k, l in enumerate(lines) if k not in drop)
    return re.sub(r"\n{3,}", "\n\n", out), fixed


def _tidy_logic_columns(text: str) -> tuple:
    """把个股表「关注逻辑/风险敞口/替代逻辑」列整理成一句完整短句（去半句、过长裁到分句边界）。"""
    lines = text.splitlines()
    in_tbl, col, fixed = False, 2, 0
    for idx, line in enumerate(lines):
        if "\t" not in line:
            in_tbl = False
            continue
        cols = line.split("\t")
        if cols[0].strip() in ("股票名称", "股票", "公司名称"):
            in_tbl = True
            col = next(
                (k for k, c in enumerate(cols) if any(c.strip().endswith(suf) for suf in _TABLE_LOGIC_SUFFIX)),
                len(cols) - 1,
            )
            continue
        if not in_tbl or len(cols) <= col:
            continue
        old = cols[col].strip()
        new = wenxin.tidy_reason(old, limit=30)
        if new and new != old:
            cols[col] = new
            lines[idx] = "\t".join(cols)
            fixed += 1
    if not fixed:
        return text, 0
    return "\n".join(lines), fixed



def _tables_in(lines: list, lo: int, hi: int) -> list:
    """返回 [lo, hi) 内的表格区间列表（连续含制表符的行，首行为表头）。"""
    out, i = [], lo
    while i < hi:
        if "\t" in lines[i] and i + 1 < hi and "\t" in lines[i + 1]:
            st = i
            while i < hi and "\t" in lines[i]:
                i += 1
            out.append((st, i))
        else:
            i += 1
    return out


_ALIGN_TABLE_MAX_ROWS = _RELATED_MATCH_LIMIT


def _recent_board_by_name(board_records: list) -> dict:
    """最近 N 个交易日每只股票最新一条板块梯队记录（按规范化股票名索引）。"""
    if not board_records:
        return {}
    cutoff = boards.recent_cutoff(board_records)
    latest = {}
    for rec in board_records:
        key = _norm_stock_name(rec.get("stock_name"))
        if not key:
            continue
        d = rec.get("trade_date") or ""
        if cutoff and d < cutoff:
            continue
        cur = latest.get(key)
        if cur is None or d > (cur.get("trade_date") or ""):
            latest[key] = rec
    return latest


def _fmt_recent_perf(rec: dict) -> str:
    """板块梯队记录的「近期表现」格式：X天X板（M/D）。"""
    tier = (rec.get("tier") or "").strip()
    if not tier:
        tc = rec.get("tier_count")
        if str(tc).isdigit() and int(tc) > 0:
            tier = f"{tc}天{tc}板"
        else:
            tier = "涨停"
    d = (rec.get("trade_date") or "").strip()
    if len(d) == 8 and d.isdigit():
        d = f"{int(d[4:6])}/{int(d[6:8])}"
    return f"{tier}（{d}）" if d else tier


def _direction_display_logic(m: dict) -> str:
    """把子概念方向匹配结果转成「关注逻辑」展示文本（如 人工智能AIGC）。"""
    broad = (m.get("match") or "").strip()
    dterm = (m.get("direction") or m.get("direction_key") or "").strip()
    if broad and dterm and not _norm_match_text(dterm).startswith(_norm_match_text(broad)):
        return broad + dterm
    return dterm or broad


def _align_tables_with_directions(text: str, yd_rows: list, board_records: list,
                                  pool: list = None, vocab: dict = None,
                                  wenxin_items: list = None) -> tuple:
    """生成后表格与「关联标的」融合：用同一候选列表重建事件个股表。

    - 处理所有事件的「关注逻辑」表（含影响指数标利空、但给出正面关注逻辑的事件）；
      利空/偏空事件的「风险敞口/替代逻辑」表由 _check_direction_consistency 处理；
    - 候选与「关联标的」共用 `_match_related_stocks` 的同一次匹配逻辑与同一上限（8 只）；
      有文心预研结果的事件，文心个股排在最前（与关联标的同序），其余名额由同源候选补齐，
      彻底移除模型跨事件/跨概念混入的个股行；
    - 近期表现：板块梯队有近期记录 → X天X板（M/D）；强关联池 → 强关联；其余（含有文心预研但无梯队记录的个股）→ 留空，不写「文心关注」等字样；
    - 关联标的无候选时保留原表不动；已有行若关注逻辑已含命中方向/概念则沿用。
    返回 (text, 发生改动的事件数)。
    """
    lines = text.splitlines()
    if vocab is None:
        vocab = _build_subconcept_vocab(yd_rows, board_records)
    strong_names = {
        _norm_stock_name(p.get("stock_name"))
        for p in (pool or [])
        if p.get("pool_type") in ("strong-entity", "strong-loc") and p.get("stock_name")
    }
    recent_board = _recent_board_by_name(board_records)
    assign = _wenxin_assignments(lines, wenxin_items or [])
    removed_rows = added_rows = dropped_tables = fixed_events = 0

    for lo, hi in reversed(_policy_item_spans(lines)):
        body = "\n".join(lines[lo:hi])
        m = re.search(r"影响指数[：:]\s*\**\s*([^|*\n]+)", body)
        level = m.group(1).strip() if m else ""
        if not level:
            continue
        logic_tables = []
        for ts, te in _tables_in(lines, lo, hi):
            header = [c.strip() for c in lines[ts].split("\t")]
            if len(header) >= 3 and "关注逻辑" in header[-1]:
                logic_tables.append((ts, te))
        if not logic_tables:
            continue
        theme_blob, body_blob = _event_blobs(lines, lo, hi)
        if not (theme_blob or body_blob):
            continue
        matches = _match_related_stocks(
            theme_blob, body_blob, yd_rows, board_records,
            limit=_ALIGN_TABLE_MAX_ROWS, vocab=vocab,
        )
        wx_picks = list((assign.get(lo) or {}).get("picks") or [])
        matches, wx_keys = _merge_wenxin_matches(
            matches, wx_picks, _ALIGN_TABLE_MAX_ROWS
        )
        if not matches:
            continue

        # 现有所有关注逻辑表的行（用于沿用有效逻辑、统计增删）
        existing_rows = {}
        old_names = set()
        for ts, te in logic_tables:
            for k in range(ts + 1, te):
                cols = [c.strip() for c in lines[k].split("\t")]
                if not cols or not cols[0]:
                    continue
                name = cols[0]
                key = _norm_stock_name(name)
                if not key:
                    continue
                old_names.add(key)
                if key not in existing_rows:
                    existing_rows[key] = (
                        cols[1] if len(cols) > 1 else "",
                        cols[-1] if len(cols) > 2 else "",
                    )

        rows, seen = [], set()
        for it in matches:
            name = (it.get("stock_name") or "").strip()
            key = _norm_stock_name(name)
            if not name or not key or key in seen or _is_st_stock(name):
                continue
            rec = recent_board.get(key)
            if rec is not None:
                perf = _fmt_recent_perf(rec)
            elif key in strong_names:
                perf = "强关联"
            elif key in wx_keys:
                perf = ""
            else:
                perf = "异动关联"
            logic = _direction_display_logic(it)
            hit = _norm_match_text(
                it.get("direction_key") or it.get("direction") or it.get("match") or ""
            )
            old = existing_rows.get(key)
            if old and hit and hit in _norm_match_text(old[1]):
                logic = old[1]
            if not logic:
                logic = it.get("match") or "异动关联"
            rows.append((name, perf, logic))
            seen.add(key)
            if len(rows) >= _ALIGN_TABLE_MAX_ROWS:
                break
        if not rows:
            continue

        new_names = seen
        removed_rows += len([k for k in old_names if k not in new_names])
        added_rows += len([k for k in new_names if k not in old_names])

        event_changed = False
        main_ts, main_te = logic_tables[0]
        # 同一事件只保留第一张关注逻辑表，重复表删除，避免两处列表再次不一致
        for ts, te in reversed(logic_tables[1:]):
            lines[ts:te] = []
            dropped_tables += 1
            event_changed = True
        new_block = [lines[main_ts]] + [f"{n}\t{p}\t{l}" for n, p, l in rows]
        if new_block != lines[main_ts:main_te]:
            lines[main_ts:main_te] = new_block
            event_changed = True
        if event_changed:
            fixed_events += 1

    if not fixed_events:
        return text, 0
    out = re.sub(r"\n{3,}", "\n\n", "\n".join(lines))
    print(
        f"[GEN] 表格与关联标的融合：{fixed_events} 条事件的个股表已按同一候选重建"
        f"（移除不符旧行 {removed_rows} 行，补入同源候选 {added_rows} 行，合并重复表 {dropped_tables} 处）",
        flush=True,
    )
    return out, fixed_events


def _check_direction_consistency(text: str, pool: list) -> str:
    """强制「负面事件 ≠ 全链条利好」：纠正方向标注、切换表头、剔除跑题个股。

    - 影响指数写「利好」但正文含辞职/立案/减持等风险词（或行业性负面词）→ 纠正方向；
    - 主体特有负面：供应链股归「风险敞口」，对手/替代股归「替代逻辑」；
    - 行业共性负面（价格战/产能过剩/需求下滑等）：同业一起承压，统一只出「风险敞口」；
    - 与本条主题和替代依据都无关的个股行/风险提示行 → 删除。
    """
    lines = text.splitlines()
    supply = {
        p.get("stock_name") for p in (pool or [])
        if p.get("pool_type") in ("strong-entity", "strong-loc") and p.get("stock_name")
    }
    fixed_level = table_fix = dropped = 0
    missing_rival = 0
    industry_cnt = 0

    # 从后往前处理：条目内表格行数会变化，倒序可保证前面条目的行号不失效
    for lo, hi in reversed(_policy_item_spans(lines)):
        body = "\n".join(lines[lo:hi])
        m = re.search(r"影响指数[：:]\s*\**\s*([^|*\n]+)", body)
        level = m.group(1).strip() if m else ""
        risk_hit = [w for w in RISK_WORDS if w in body]
        industry_hit = [w for w in INDUSTRY_WORDS if w in body]
        is_industry = bool(industry_hit)

        # 1) 方向标注与事件性质冲突 → 纠正
        new_level, why = "", ""
        if level and "利好" in level and (risk_hit or industry_hit):
            new_level = "一般利空" if is_industry else ("中性偏空" if "中性" in level else "一般利空")
            why = "/".join((industry_hit or risk_hit)[:3])
        elif level and "中性" in level and "偏空" not in level and (
            industry_hit or (set(risk_hit) & set(PUNITIVE_WORDS))
        ):
            new_level = "中性偏空"
            why = "/".join((industry_hit or sorted(set(risk_hit) & set(PUNITIVE_WORDS)))[:3])

        if new_level:
            for k in range(lo, hi):
                if "影响指数" in lines[k]:
                    lines[k] = re.sub(
                        r"(影响指数[：:]\s*\**\s*)[^|*\n]+?(?=\s*[|*])",
                        lambda mm: mm.group(1) + new_level,
                        lines[k],
                        count=1,
                    )
                    break
            print(f"[GEN][WARN] 方向自相矛盾（出现「{why}」却标「{level}」），已纠正为「{new_level}」")
            level, fixed_level = new_level, fixed_level + 1

        if not any(k in level for k in NEG_LEVELS):
            continue

        if is_industry:
            industry_cnt += 1
            print(
                f"[GEN][WARN] 判定为行业共性负面（{'/'.join(industry_hit[:3])}）："
                f"同业一起承压，只保留「风险敞口」，不输出对手受益表"
            )

        # 2) 主题词：标题按「——」「/」拆分
        title = re.sub(r"^\d+\.\s*", "", lines[lo].strip())
        topics = {t for t in re.split(r"[——/、，,：:\s]+", title) if len(t) >= 2}

        # 3) 承压方与受益方必须分表：供应链股/行业共性 → 风险敞口，其余 → 替代逻辑
        tables = _tables_in(lines, lo, hi)
        rebuild = {}
        supply_names, rival_names = set(), set()
        for ts, te in tables:
            header = [c.strip() for c in lines[ts].split("\t")]
            col2 = header[1] if len(header) > 1 else "近期表现"
            if not is_industry and any("关注逻辑" in h for h in header):
                # 标利空但给出「关注逻辑」表（事件本身利空有限、同题材受关注/受益）：
                # 保留该表（已由 _align_tables_with_directions 按同源候选重建），不按承压方整表删除，
                # 也不再加「替代方向」提示；关联标的由 _sync_related_with_tables 与表同步。
                for k in range(ts + 1, te):
                    cols = [c.strip() for c in lines[k].split("\t")]
                    if cols and cols[0]:
                        rival_names.add(cols[0])
                continue
            risk_rows, rival_rows = [], []
            for k in range(ts + 1, te):
                cols = [c.strip() for c in lines[k].split("\t")]
                if not cols or not cols[0]:
                    continue
                name = cols[0]
                perf = cols[1] if len(cols) > 2 else ""
                basis = cols[-1]
                if is_industry:
                    # 行业共性：同业无差别承压，全部归入风险敞口
                    risk_rows.append((name, perf, _neutralize(basis)))
                elif name in supply:
                    risk_rows.append((name, perf, basis))
                elif any(w in basis for w in RIVAL_BASIS):
                    rival_rows.append((name, perf, basis))
                else:
                    dropped += 1
                    print(f"[GEN][WARN] 个股既非承压方也无可验证替代依据，已删除: {name}（{basis}）")

            block = []
            if risk_rows:
                block.append(f"股票名称\t{col2}\t风险敞口")
                block += [f"{n}\t{p}\t{b}" for n, p, b in risk_rows]
            if rival_rows:
                if block:
                    block.append("")
                block.append(f"股票名称\t{col2}\t替代逻辑")
                block += [f"{n}\t{p}\t{b}" for n, p, b in rival_rows]

            if block != [l for l in lines[ts:te]]:
                rebuild[ts] = (block, te)
                table_fix += 1
                if is_industry:
                    print(f"[GEN][WARN] 行业共性个股表已统一为「风险敞口」：{len(risk_rows)} 只")
                else:
                    print(f"[GEN][WARN] 利空事件个股表已重构：承压 {len(risk_rows)} 只 / 受益 {len(rival_rows)} 只")
            supply_names |= {n for n, _, _ in risk_rows}
            rival_names |= {n for n, _, _ in rival_rows}

        has_rival = bool(rival_names) and not is_industry

        # 4) 应用表格重构（按条目内偏移安全替换）
        if rebuild:
            new_block, i = [], lo
            while i < hi:
                if i in rebuild:
                    block, te = rebuild[i]
                    new_block.extend(block)
                    i = te
                else:
                    new_block.append(lines[i])
                    i += 1
            lines[lo:hi] = new_block
            hi = lo + len(new_block)

        # 5) 主体特有负面必须给出受益方向：模型没写就补一行方向说明（不点名个股）
        if not has_rival and not is_industry:
            primary = title.split("——")[0].split("/")[0].strip() or title
            pos = lo
            for k in range(lo, hi):
                if lines[k] is not None and lines[k].strip():
                    pos = k + 1
            has_related = any(
                lines[k] is not None and lines[k].strip().startswith("关联标的")
                for k in range(lo, hi)
            )
            has_alt = any(
                lines[k] is not None and lines[k].strip().startswith("替代方向")
                for k in range(lo, hi)
            )
            if not has_alt:
                if has_related:
                    lines.insert(
                        pos,
                        f"替代方向：{primary}同环节的竞争/可替代厂商，可结合本条目「关联标的」中的同题材历史涨停股观察。",
                    )
                else:
                    lines.insert(pos, f"替代方向：{primary}同环节的竞争/可替代厂商，本次未匹配到可验证标的。")
                hi += 1

        # 6) 风险提示必须与本条主题同源
        for k in range(lo, hi):
            if lines[k] is None:
                continue
            s = lines[k].strip()
            if "风险提示" in s and topics and not any(t in s for t in topics):
                lines[k] = None
                dropped += 1
                print(f"[GEN][WARN] 风险提示与本条主题无关，已删除: {s[:40]}")

        if not has_rival and not is_industry:
            missing_rival += 1
            print(f"[GEN][WARN] 利空事件缺少「受益方（对手/替代）」表: {title[:40]}")

    if fixed_level or table_fix or dropped:
        print(
            f"[GEN] 方向一致性校验：纠正方向 {fixed_level} 处，重构个股表 {table_fix} 处，"
            f"删除跑题行 {dropped} 行，行业共性仅承压 {industry_cnt} 条"
        )
    if missing_rival:
        print(f"[GEN][WARN] 共 {missing_rival} 条利空事件未给出对手受益方向（规则要求必须给出）")

    out = "\n".join(l for l in lines if l is not None)
    return re.sub(r"\n{3,}", "\n\n", out)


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


_TITLE_SPLIT = re.compile(
    r"[，。、；：！？《》【】（）()\[\]\s|·—\-/]+|"
    r"(?:恢复|宣布|表示|公告|称|拟|将|已|被|与|和|及|的|了|在|重新|担任|出任|复职|回归)"
)


_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")


def _title_chunks(title: str) -> list:
    """把事件标题切成可用于正文比对的片段（去掉动作/连接词，长片段补 3-gram）。

    只保留纯汉字片段（至少 2 个汉字）：避免「2027年」「3个类别」里的
    「202」「027」「27年」这类数字碎片被当成关键词，把无关事件误匹配到同一文心结果。
    """
    chunks, seen = [], set()
    for part in _TITLE_SPLIT.split(title or ""):
        for seg in _CJK_RUN_RE.findall(part or ""):
            seg = seg.strip()
            if len(seg) < 2:
                continue
            cand = [seg]
            # 长片段补 3-gram：长片段降到 5 字（如「国会听证会」→「听证会」），
            # 避免模型改写标题后（如「美国众议院AI安全听证会」）无法命中原事件
            if len(seg) >= 5:
                cand.extend(seg[i:i + 3] for i in range(len(seg) - 2))
            for c in cand:
                if c not in seen:
                    seen.add(c)
                    chunks.append(c)
    return chunks


def _section(text: str, start: str, end: str) -> str:
    """截取 start 到 end 之间的正文（end 缺失时截到文末）。"""
    i = text.find(start)
    if i < 0:
        return ""
    j = text.find(end, i + len(start))
    return text[i:j] if j > 0 else text[i:]


def _importance_top_n(events: list, default: int = 5, cap: int = 8) -> int:
    """覆盖校验的条目数：至少前 default 条，并覆盖所有「核心」事件（上限 cap）。"""
    n = default
    for i, e in enumerate(events[:cap]):
        if e.get("importance_level") == "核心":
            n = max(n, i + 1)
    return min(n, cap)


def _is_critical_gap(event: dict, idx: int, kind: str) -> bool:
    """该缺口是否必须修复：由程序打分决定，而非写死某条新闻/某个名次。

    - 「核心」事件（分数 ≥ CORE_SCORE）被并入/缺失/仅散见 → 必须修复；
    - 「重要」事件缺失，或高居第 1 却未单独成条 → 必须修复；
    - 事件未带分数（老数据/单测）时，退回「第 1 条被并入或前 3 条缺失」。
    """
    score = event.get("importance")
    lvl = event.get("importance_level")
    if isinstance(score, (int, float)):
        if idx == 1 and kind in ("buried", "missing", "elsewhere"):
            return True
        if lvl == "核心" and kind in ("buried", "missing", "elsewhere"):
            return True
        if lvl == "重要" and kind in ("buried", "missing"):
            return True
        return False
    return (idx == 1 and kind in ("buried", "missing")) or (
        idx <= 3 and kind == "missing"
    )


def _top_event_gaps(text: str, events: list, top_n: int = None) -> list:
    """返回重要性排序前 N 条事件的头条覆盖缺口（空列表=全部已单独成条）。

    每项 {"idx", "title", "kind", "critical"}：
      kind=buried     只出现在「二、」其它条目正文，未单独成条；
      kind=elsewhere  只散见于其它段落；
      kind=missing    全文未出现。
    critical 由事件的重要性分数决定（见 _is_critical_gap）。
    """
    gaps = []
    if not events:
        return gaps
    if top_n is None:
        top_n = _importance_top_n(events)
    sec = _section(text, "二、", "三、")
    if not sec:
        # 连第二段都没有时，前 3 条全部视为缺失
        for idx, e in enumerate(events[:min(3, top_n)], 1):
            title = (e.get("title") or "").strip()
            if title:
                gaps.append({"idx": idx, "title": title, "kind": "missing",
                             "critical": True})
        return gaps
    heads = [
        line.strip() for line in sec.splitlines()
        if re.match(r"^\d+[.、]\s*", line.strip())
    ]
    head_text = "\n".join(heads)

    for idx, e in enumerate(events[:top_n], 1):
        title = (e.get("title") or "").strip()
        chunks = _title_chunks(title)
        if not chunks:
            continue
        if any(c in head_text for c in chunks):
            continue
        if any(c in sec for c in chunks):
            kind = "buried"
        elif any(c in text for c in chunks):
            kind = "elsewhere"
        else:
            kind = "missing"
        critical = _is_critical_gap(e, idx, kind)
        gaps.append({"idx": idx, "title": title, "kind": kind,
                     "critical": critical,
                     "importance": e.get("importance"),
                     "level": e.get("importance_level")})
    return gaps


def _check_top_events(text: str, events: list, top_n: int = None) -> None:
    """校验重要性排序前 N 条事件是否在「二、」中单独成条。仅告警。"""
    gaps = _top_event_gaps(text, events, top_n)
    if not gaps:
        return
    counts = {"buried": 0, "elsewhere": 0, "missing": 0}
    for g in gaps:
        counts[g["kind"]] += 1
        label = {
            "buried": "仅出现在条目正文、未单独成条",
            "elsewhere": "未列入第二段（仅散见于其它段落）",
            "missing": "未写入纪要",
        }[g["kind"]]
        tag = "【需修复】" if g["critical"] else ""
        print(f"[GEN][WARN] {tag}重要性第{g['idx']}条（{g.get('importance')}分）{label}: {g['title']}")
    print(
        f"[GEN][WARN] 头条覆盖校验（重要性前 {min(top_n or _importance_top_n(events), len(events))} 条）："
        f"被并入条目 {counts['buried']} 条、仅散见其它段落 {counts['elsewhere']} 条、"
        f"缺失 {counts['missing']} 条",
        flush=True,
    )


_US_MARKET_KEYS = ("纳指", "纳斯达克", "标普", "道指", "道琼斯", "费城半导体", "费半")


def _raw_market_hint(fetch_result: dict) -> str:
    """把原始信源拼成一段文本，仅用于判断「当天新闻里是否含美股数据」。"""
    if not fetch_result:
        return ""
    parts = [
        fetch_result.get("eastmoney") or "",
        fetch_result.get("cls") or "",
        fetch_result.get("yicai") or "",
        fetch_result.get("ths_zaopan") or "",
    ]
    for it in (fetch_result.get("ths_7x24") or []):
        parts.append(f"{it.get('title', '')} {it.get('digest', '')}")
    return "\n".join(parts)


def _check_us_market(text: str, news_text: str, raw_text: str = "") -> None:
    """原始/去重新闻含美股数据、但第四段无美股条目时告警。仅告警。"""
    src = (news_text or "") + "\n" + (raw_text or "")
    hits = [k for k in _US_MARKET_KEYS if k in src]
    if len(hits) < 2:
        return
    sec = _section(text, "四、", "五、")
    if not sec:
        print("[GEN][WARN] 未找到「四、国际市场与商品」段落，美股表现无处写入")
        return
    if not any(k in sec for k in _US_MARKET_KEYS):
        print(
            f"[GEN][WARN] 新闻含美股数据（{'/'.join(hits)}），"
            f"但「四、国际市场与商品」未写美股",
            flush=True,
        )


def _check_chain_coverage(text: str, chain_data: dict) -> None:
    """产业链映射候选存在、但正文未落地核心环节/候选个股时告警。仅告警。"""
    if not chain_data or not chain_data.get("stocks"):
        return
    links = chain_data.get("links") or []
    core = chain_data.get("core_links") or links[:2]
    if core and not any(t in text for t in core):
        names = "/".join(s.get("stock_name", "") for s in chain_data["stocks"][:5])
        print(
            f"[GEN][WARN] 产业链映射未落地：正文未提核心环节 {'/'.join(core)}"
            f"（候选 {names} 等 {len(chain_data['stocks'])} 只）",
            flush=True,
        )
        return
    names = [s.get("stock_name") for s in chain_data["stocks"] if s.get("stock_name")]
    if names and not any(n in text for n in names):
        print(
            f"[GEN][WARN] 产业链映射：已提环节但未使用任何候选个股（{'/'.join(names[:5])} 等）",
            flush=True,
        )


_NEGATIVE_HINTS = (
    "减持", "处罚", "立案", "下修", "召回", "下滑", "亏损", "制裁", "退市",
    "停产", "造假", "暴跌", "辞职", "被查", "退单",
)


def _first_sentence(detail: str, limit: int = 200) -> str:
    """取事件详情的第一句，供程序化补录时作为条目正文。"""
    t = (detail or "").strip().replace("\n", " ")
    if not t:
        return ""
    m = re.search(r"[。！？]", t)
    s = t[:m.end()] if m else t
    return s[:limit]


def _event_impact(event: dict) -> str:
    """程序化补录时的影响指数：方向看事件文本，量级看重要性分数（不臆测）。"""
    blob = f"{event.get('title', '')} {event.get('detail', '')}"
    if any(k in blob for k in _NEGATIVE_HINTS):
        return "偏空"
    score = event.get("importance")
    if isinstance(score, (int, float)) and score >= importance.CORE_SCORE:
        return "重大利好"
    if isinstance(score, (int, float)) and score >= importance.IMPORTANT_SCORE:
        return "一般利好"
    return "中性"


def _repair_note(gaps: list, chain_data: dict) -> str:
    """生成「整篇重写」的修复要求，附在首次提示词与首版成稿之后。"""
    lines = [
        "",
        "# 成稿修复要求（上一版遗漏头条，必须整篇重写，不能只补一句）",
        "上一版《A股盘前纪要》存在下列头条覆盖问题。请依据「去重新闻」重写完整纪要，",
        "七段版式与已有真实数据保持不变，只确保下列事件成为独立条目：",
    ]
    for g in gaps:
        score = g.get("importance")
        tag = f"（程序打分 {score} 分/{g.get('level', '')}）" if score is not None else ""
        lines.append(
            f"- 重要性第{g['idx']}条「{g['title']}」{tag}：必须作为「二、重大产业与政策」的独立条目，"
            "首行格式为「N. 主题——标题」，条目正文和个股表必须与标题同一主题；"
            "不得并入其它条目，也不得只出现在其它段落。"
        )
    if chain_data and chain_data.get("stocks"):
        core = "/".join(chain_data.get("core_links") or [])
        names = "、".join(s.get("stock_name", "") for s in chain_data["stocks"][:8])
        lines.append(
            f"- 命中产业链映射的全球/产业级事件，必须写明受益环节 {core} 及传导逻辑，"
            f"个股表优先使用「产业链映射候选」中的标的（如 {names}）；"
            "近期表现列照抄候选的 recent，为空写「产业链关联」。"
        )
    lines.append(
        "- 修复后二段条目从 1 起连续编号；大势、公司公告、国际市场、策略见解等段落"
        "保持上一版的真实数据，不得删减。"
    )
    return "\n".join(lines)


def _inject_missing_events(text: str, events: list, gaps: list,
                           chain_data: dict = None) -> tuple:
    """确定性补录：把仍未成条的头条插到「二、」顶部并重新编号。

    模型两版都漏写时的最后兜底。正文只取事件 detail 首句，不新增未经提供的事实；
    命中产业链规则时附候选个股表（标的来自异动原因库）。返回 (文本, 补录条数)。
    """
    if not gaps or not events:
        return text, 0
    m = re.search(r"(?m)^[ \t]*二、", text)
    if not m:
        return text, 0
    nl = text.find("\n", m.start())
    if nl < 0:
        return text, 0
    head, rest = text[:nl + 1], text[nl + 1:]
    j = rest.find("\n三、")
    if j < 0:
        j = rest.find("三、")
    sec, tail = (rest[:j], rest[j:]) if j >= 0 else (rest, "")

    blocks = []
    for g in gaps:
        idx = g["idx"] - 1
        if idx < 0 or idx >= len(events):
            continue
        e = events[idx]
        title = (e.get("title") or "").strip()
        if not title:
            continue
        body = _first_sentence(e.get("detail") or "")
        blob = f"{title} {body}"
        use_chain = bool(chain_data and chain_data.get("stocks") and chain.match(blob))
        if use_chain:
            links = chain_data.get("links") or []
            core = chain_data.get("core_links") or links[:2]
            body = (body + " " if body else "") + (
                f"该事件指向 {'/'.join(links[:4])} 等 A 股产业链环节，"
                f"核心受益方向为 {'/'.join(core)}。"
            )
        block = [
            f"1. {title}",
            body,
            f"**影响指数：** {_event_impact(e)} | 影响范围：特定板块",
        ]
        if use_chain:
            rows = ["股票名称\t近期表现\t关注逻辑"]
            for s in chain_data["stocks"][:6]:
                rows.append(
                    f"{s.get('stock_name', '')}\t{s.get('recent') or '产业链关联'}"
                    f"\t{s.get('link', '')}（AI算力互联）"
                )
            block.append("\n".join(rows))
        blocks.append("\n".join(x for x in block if x))

    if not blocks:
        return text, 0

    sec = "\n\n".join(blocks) + "\n\n" + sec.lstrip("\n")
    counter = [0]

    def _renum(_m):
        counter[0] += 1
        return f"{counter[0]}. "

    sec = re.sub(r"(?m)^[ \t]*\d+[.、][ \t]*", _renum, sec)
    print(
        f"[GEN][WARN] 模型两版均遗漏头条，已程序化补录 {len(blocks)} 条并重编号",
        flush=True,
    )
    return head + sec + tail, len(blocks)


def _collapse_spaces_outside_tables(text: str) -> str:
    """把连续空格/制表符压成一个空格，但保留 TSV 表格行原样（表格行用 \t 分列，空单元格不能压掉）。"""
    return "\n".join(
        l if "\t" in l else re.sub(r"[ \t]{2,}", " ", l)
        for l in text.split("\n")
    )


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
    # 注意：不能对含制表符的 TSV 表格行做空白收敛——「股票名\t\t逻辑」（近期表现为空）
    # 的两个连续制表符会被压成一个空格，整行变成缺列的畸形行
    text = _collapse_spaces_outside_tables(text)
    changed = len(re.findall(r"建议|推荐|核心策略", origin))
    if changed:
        print(f"[GEN][WARN] 清除投资建议类措辞 {changed} 处（建议/推荐/核心策略）")
    return text, changed


def _clean_event_title(title: str) -> str:
    """去掉事件标题尾部的信源/栏目名（如「——同花顺早盘」「——12月29日《新闻联播》要闻」）。"""
    t = (title or "").strip()
    if not t:
        return t
    m = re.search(r"\s*[（(【\[]([^（）()【】\[\]]{2,24})[）)】\]]\s*$", t)
    if m and _SOURCE_LIKE_RE.search(m.group(1).strip()):
        t = t[:m.start()].strip()
    while True:
        parts = re.split(r"\s*[—–]{1,2}\s*", t)
        if len(parts) >= 2 and _SOURCE_LIKE_RE.search(parts[-1].strip()):
            t = "——".join(p.strip() for p in parts[:-1]).strip()
            continue
        break
    m2 = re.search(
        r"[，,、\s]*(?:\d{1,2}月\d{1,2}日(?:周[一二三四五六日])?\s*)?[《【]?新闻联播[》】]?\s*要闻(?:\d+条)?\s*$"
        r"|[，,、\s]*(?:同花顺早盘|同花顺7×24|财联社早报|东方财富财经早餐|第一财经盘前必读|盘前必读|财经早餐)\s*$",
        t,
    )
    if m2 and m2.start() > 0:
        t = t[:m2.start()].strip(" ，,、—–-")
    return t.strip()


def _sanitize_source_titles(text: str) -> tuple:
    """清理「二、」每条事件标题尾部的信源/栏目名，返回 (文本, 修正条数)。"""
    lines = text.splitlines()
    lo = next((i for i, l in enumerate(lines) if l.strip().startswith("二、")), None)
    if lo is None:
        return text, 0
    hi = next(
        (i for i, l in enumerate(lines) if i > lo and re.match(r"^[三四五六七]、", l.strip())),
        len(lines),
    )
    fixed = 0
    for i in range(lo + 1, hi):
        m = re.match(r"^(\s*\d+[.、]\s*)(.*)$", lines[i])
        if not m:
            continue
        cleaned = _clean_event_title(m.group(2)) or "产业动态"
        if cleaned != m.group(2):
            lines[i] = m.group(1) + cleaned
            fixed += 1
    if fixed:
        print(f"[GEN] 事件标题已清理信源/栏目名 {fixed} 处", flush=True)
    return "\n".join(lines), fixed


_SOURCE_MENTION_RE = re.compile(
    r"东方财富财经早餐|财联社早报|第一财经盘前必读|同花顺早盘|同花顺7×24"
    r"|(?:\d{1,2}月\d{1,2}日(?:周[一二三四五六日])?\s*)?[《【]?新闻联播[》】]?\s*要闻(?:\d+条)?"
)


def _sanitize_source_mentions(text: str) -> tuple:
    """清理正文中残留的早报/栏目名表述（如「今日财联社早报核心增量信息」），返回 (文本, 清理处数)。"""
    fixed = len(_SOURCE_MENTION_RE.findall(text))
    if not fixed:
        return text, 0
    out = _SOURCE_MENTION_RE.sub("", text)
    out = _collapse_spaces_outside_tables(out)
    out = re.sub(r"(?m)^[ \t]*[：:，,、]\s*", "", out)
    return out, fixed


_TABLE_LOGIC_SUFFIX = ("关注逻辑", "风险敞口", "替代逻辑")


def _clear_wenxin_perf(text: str) -> tuple:
    """清空个股表「近期表现」列中的「文心关注」：该列只填板块梯队/强关联记录，无记录留空。"""
    lines = text.splitlines()
    lo = next((i for i, l in enumerate(lines) if l.strip().startswith("二、")), None)
    if lo is None:
        return text, 0
    hi = next(
        (i for i, l in enumerate(lines) if i > lo and re.match(r"^[三四五六七]、", l.strip())),
        len(lines),
    )
    fixed = 0
    for i in range(lo, hi):
        if "\t" not in lines[i]:
            continue
        cols = lines[i].split("\t")
        if len(cols) >= 3 and cols[1].strip().strip("*") == "文心关注":
            cols[1] = ""
            lines[i] = "\t".join(cols)
            fixed += 1
    if fixed:
        print(f"[GEN] 已清空个股表「近期表现」列中的「文心关注」{fixed} 处", flush=True)
    return "\n".join(lines), fixed


def _sync_related_with_tables(text: str) -> tuple:
    """个股清单只保留表格：删除每条事件下的「关联标的：…」行，并清理正文对它的引用。

    表格与关联标的本就同源同序（_align_tables_with_directions 用同一候选列表重建），
    两者并列显示属于重复信息，因此「关联标的」行一律不再输出：
    - 事件下方有表格（关注逻辑/风险敞口/替代逻辑）→ 删行，正文「结合本条目「关联标的」…」改为指向下方表格；
    - 事件下方没有任何表格 → 删行，替代方向说明改为「本次未匹配到可验证标的」，避免悬空引用。
    返回 (新文本, 删除/改写条数)。
    """
    lines = text.splitlines()
    dropped = 0
    for lo, hi in reversed(_policy_item_spans(lines)):
        rel_idx = next(
            (k for k in range(lo, hi) if lines[k] is not None and lines[k].strip().lstrip("-*•· ").startswith("关联标的")),
            None,
        )
        if rel_idx is None:
            continue
        names, seen = [], set()
        for ts, te in _tables_in(lines, lo, hi):
            header = [c.strip() for c in lines[ts].split("\t")]
            if not (len(header) >= 3 and any(h.endswith(_TABLE_LOGIC_SUFFIX) for h in header)):
                continue
            for k in range(ts + 1, te):
                cols = [c.strip() for c in lines[k].split("\t")]
                if cols and cols[0] and cols[0] not in seen:
                    seen.add(cols[0])
                    names.append(cols[0])
        lines[rel_idx] = None
        dropped += 1
        if not names:
            # 无表格可对照：引用「关联标的」的替代方向说明改为「本次未匹配到可验证标的」
            for k in range(lo, hi):
                if k != rel_idx and lines[k] and "「关联标的」" in lines[k]:
                    lines[k] = lines[k].replace(
                        "可结合本条目「关联标的」中的同题材历史涨停股观察", "本次未匹配到可验证标的"
                    ).replace("「关联标的」", "同题材历史涨停股")
        else:
            # 有表格：引用「关联标的」的表述改为指向下方个股表
            for k in range(lo, hi):
                if k != rel_idx and lines[k] and "「关联标的」" in lines[k]:
                    lines[k] = lines[k].replace(
                        "可结合本条目「关联标的」中的同题材历史涨停股观察", "可结合下方个股表中的同题材历史涨停股观察"
                    ).replace("「关联标的」", "下方个股表")
    if dropped:
        print(f"[GEN] 已移除「关联标的」行 {dropped} 处（个股清单以表格为准）", flush=True)
    out = "\n".join(l for l in lines if l is not None)
    return re.sub(r"\n{3,}", "\n\n", out), dropped


def run(events: list, board_records: list, date8: str, out_dir: str,
        yd_rows: list = None, poster_data: list = None,
        events_limit_down: list = None, prev_trade_date: str = None,
        market_text: str = "", fetch_result: dict = None,
        wenxin_report: dict = None) -> str:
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

    # 公告程序化四分类 + 异动公告证伪（先于个股池构建：被证伪个股不再进入题材关联）
    selected_announcements = _select_company_announcements(poster_data)
    poster_text = (
        announcements.format_for_prompt(selected_announcements)
        if poster_data else "（无公告数据）"
    )
    abnormal_denials = announcements.denied_stocks(poster_data)
    if abnormal_denials:
        print(
            f"[GEN] 异动公告证伪候选: {len(abnormal_denials)} 只（"
            + "、".join(d.get("stock_name", "") for d in abnormal_denials[:8])
            + "）",
            flush=True,
        )
    denied_names = {
        _norm_stock_name(d.get("stock_name")) for d in abnormal_denials
        if d.get("stock_name")
    }

    if denied_names:
        yd_effective = [
            r for r in (yd_rows or [])
            if _norm_stock_name(r.get("stock_name")) not in denied_names
        ]
        board_effective = [
            r for r in (board_records or [])
            if _norm_stock_name(r.get("stock_name")) not in denied_names
        ]
    else:
        yd_effective = yd_rows or []
        board_effective = board_records or []

    # 百度文心预研结果（可能刺激个股涨停的新闻先由文心给出个股清单；不可用时为空，自动沿用原有方法）
    # 相关性把关：有板块梯队/异动原因库数据时，文心个股须落在该事件的 panq 同源候选内，否则剔除
    wenxin_items = _wenxin_items(
        wenxin_report, denied_names, events=events,
        yd_rows=yd_effective, board_records=board_effective,
    )
    wenxin_block = wenxin.prompt_block(wenxin_items)
    if wenxin_items:
        n_market = sum(1 for it in wenxin_items if it.get("verdict") == "market")
        n_picks = sum(len(it.get("picks") or []) for it in wenxin_items)
        print(
            f"[GEN] 文心预研：{len(wenxin_items)} 条事件注入提示词（影响大盘 {n_market} 条、"
            f"刺激个股 {len(wenxin_items) - n_market} 条共 {n_picks} 只个股优先置顶；"
            + "；".join(f"{it['idx']}.{it['title'][:14]}" for it in wenxin_items[:5])
            + "）",
            flush=True,
        )
    else:
        print("[GEN] 文心预研：无可用结果，按 panq 原有方法选取个股", flush=True)

    # 按新闻筛选相关板块个股，降低 token 量
    relevant = boards.filter_by_news(board_effective, news_text)
    # 大概念定候选池、子概念定方向：把最近 N 日方向命中的板块记录并入提示词候选并优先排列
    relevant, dir_added, dir_total = _augment_boards_with_directions(
        relevant, board_effective, news_text, yd_effective
    )
    if dir_total:
        print(
            f"[GEN] 板块梯队方向候选：子概念方向命中 {dir_total} 条"
            f"（新增 {dir_added} 条，已优先排入提示词）",
            flush=True,
        )
    import json
    boards_json = json.dumps(relevant, ensure_ascii=False, indent=2)

    # 强关联个股池（异动原因库 × 新闻）
    pool = _build_relevance_pool(yd_effective, news_text, board_effective)
    pool_json = json.dumps(pool, ensure_ascii=False, indent=2)

    # 同板块对手候选（负面事件反向推导受益方时使用）
    peers = _build_peer_candidates(pool, relevant)
    peers_json = json.dumps(peers, ensure_ascii=False, indent=2) if peers else "（无候选）"

    # 产业链映射候选（全球级事件 → 光模块/CPO/光通信等受益环节）
    chain_data = _build_chain_candidates(yd_effective, board_effective, news_text)
    chain_json = json.dumps(chain_data, ensure_ascii=False, indent=2) if chain_data else "（无）"
    chain_rule = ""
    if chain_data:
        core_links = "/".join(chain_data.get("core_links") or [])
        other_links = "/".join((chain_data.get("links") or [])[2:]) or "同产业链其它环节"
        chain_rule = (
            "# 产业链映射规则（全球/产业级事件必查，优先级高于泛概念排序）\n"
            f"- 新闻主体命中「产业链映射候选」（如英伟达），除直接关联标的外，必须检查映射表："
            f"核心环节（{core_links}）优先，其次 {other_links} 等跟随环节。\n"
            "- 该主题个股表至少要列出核心环节的 2-3 只候选，即使它们当日没有涨停、不在板块梯队里；"
            "候选已给出可验证名称与代码，属于允许的数据源，不算「自行补充个股」。\n"
            "- 「近期表现」列：候选的 recent 非空则照抄；为空写「产业链关联」。\n"
            "- 「关注逻辑」列写「<link>（AI算力互联）」，可用「产业链映射候选.logic」解释传导关系；"
            "严禁写入候选之外的个股，严禁编造代码。\n"
            "- 本规则仅在全球级利好事件下启用；事件为利空时不适用。\n\n"
        )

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
- 「大势与宏观」只写 A 股：上一交易日 A 股指数收盘/成交/情绪、资金面（逆回购、汇率、两融等）、宏观判断与思路。
- 「大势与宏观」第一段必须描述上一交易日行情：主要指数收盘点位、涨跌幅、两市成交额/市场情绪，数字只能取自下方「上一交易日市场数据」；该数据缺失时只写宏观判断，严禁编造点位或使用记忆中的数字。
- 隔夜美股、欧股、日韩/亚太指数等海外整体行情只在「四、国际市场与商品」成条，严禁在「一、大势与宏观」再写一段（不得出现「隔夜美股三大指数…」「亚太市场今日开盘：日经225…」这类段落）；「宏观判断」「思路」可一句带过海外变动作为逻辑依据（如「隔夜费城半导体跌1.94%，存储链承压」），但不得复述海外指数点位与涨跌幅汇总。
- 「国际市场与商品」必须写入日韩股市今日行情（日经225、韩国KOSPI 的涨跌与开盘/现价），数据取自下方「上一交易日市场数据」，即使新闻未提及也不得省略；若下方数据标注「日韩股市今日休市」或「日韩股市尚未开盘」，则必须如实写成「日韩股市：今日休市」（或「日韩股市：尚未开盘」，可注明最新行情为上一交易日收盘），严禁把上一交易日收盘数据写成今日开盘或今日走势；若下方「上一交易日市场数据」中完全没有日韩/亚太行情区块（如行情接口失败），则本条整条省略，严禁自行判断「今日休市」「尚未开盘」，也不得用新闻中或记忆中的旧点位充数。
- 「国际市场与商品」必须写入隔夜美股三大指数（道指/纳指/标普500）收盘涨跌幅，数据取自下方「上一交易日市场数据」的「隔夜美股」区块，即使去重新闻未出现也不得省略；无该数据时才可省略。
- 第四段严禁写「海外主要股指暂无显著异动」「相关品种价格保持平稳」这类无数据支撑的断言：没有对应品种数据就只写有数据的品种，全无数据则整段省略。

# 用词与合规要求
- 全文禁止出现「建议」「推荐」以及「建议投资者」「建议关注」等字样，不得向读者给出任何投资操作指令。
- 第七段结尾统一使用「策略见解：」作为标题（不得写「核心策略」），只陈述市场逻辑、观察思路与仓位节奏，语气为客观陈述。
- 需要表达方向偏好时，用「关注」「观察」「留意」等中性表述，替代「建议买入/建议配置」这类措辞。

# 新闻重要性排序（程序打分，排序与成条依据）
- 「去重新闻」已按程序打分降序排列，每条标注 `重要性:X分/核心|重要|一般` 及命中信号。信号包括：跨源印证（多家信源独立报道）、信源层级、版面位置、主体层级（宏观/监管 > 全球龙头 > 产业政策 > 行业级 > 单一个股）、市场反应（指数/商品涨跌）、产业链宽度；传闻/旧闻/ST 扣分。
- 重要性前 3 条必须各自单独成条，并按分数从高到低排列，分数最高者为【事件1】；所有「核心」级别事件一条都不能漏。
- 不得因「A 股没有直接标的」而把全球级/宏观级事件降为中性或并入其它条目；也不得把低分的单一个股公告排在高分事件之前。
- 打分只决定排序与是否必须成条，不决定利好/利空方向；方向仍按事件原文判断。
- 「二、重大产业与政策」只收：宏观/监管政策、产业政策与行业标准、国际市场与全球龙头、行业级供需/技术/事件，以及金额特别重大（≥50 亿元）或龙头公司的资本开支/中标/并购。条目宁缺毋滥，不要为凑数把单只个股的小事写进来。
- 以下单一个股事件（非行业龙头）不得在「二、」单独成条，一律写到「三、公司与个股」对应栏目（日常公告 / 停复牌 / 地雷阵），且已在「三、」出现过的同一公司不要重复：实控人/董监高/股东层面的立案、留置、被查、减持、质押、解禁、回购、增减持、控制权变更；公司自身的火灾/事故/召回、业绩预告/亏损、理财/闲置资金、诉讼、退市或面值风险；子公司普通投资或定增（金额 < 50 亿元且非行业龙头）。
- 同一主题的多家公司个股公告（扩产/定增/解禁等）最多保留 1 条，选金额最大或行业龙头者。
- 与 A 股无关的海外社会新闻、军事事故/冲突花边、个股八卦不得在「二、」单独成条。
- 海外整体行情回顾（美股三大指数、费城半导体指数、欧股、日韩/港股指数收涨收跌及涨跌幅汇总）只在「四、国际市场与商品」体现，严禁写入「二、重大产业与政策」；二、只写具体的产业/政策/公司事件（如某公司被移出清单、听证会、发布会、政策、财报）。
- 「重要」事件优先选入计分依据里含「板块映射」（命中近期有涨停记录的板块）或「产业链」的；无映射、又只是单只个股风险的，优先级排在有映射的行业事件之后。

# 事件拆分与排序（强制，优先级仅次于标题日期）
- 一条主题只讲一个事件：严禁把两个及以上互不相关的独立事件合并到同一条目里凑板块，也不得为凑「板块」把主事件写成同条正文里的一个分句。
- 【事件1】= 程序打分最高的「核心」事件，本时间窗内最重要，必须单独成条（独立编号），标题直接取自该事件本身，不得与其它事件合并、不得降级为补充说明。
- 事件标题必须体现该条的核心事实；不得用同主题里另一件更小的事（如回购、并购、人事）做标题而把真正的头条写成一句插入语。
- 全球性重大事件（美股科技龙头、主要央行、大宗商品、地缘冲突）必须同时覆盖「事实」与「市场反应」两部分；市场反应（指数、期货、龙头个股涨跌幅）必须写入「四、国际市场与商品」，不得因为第二段已提及而省略。

# 分类与标注要求
- 领域标签：宏观经济、行业政策、国际市场、公司个股、商品价格、国际股市等。
- 影响指数：重大利好 / 一般利好 / 中性 / 一般利空 / 重大利空。
- 影响指数校准：涉及全球 AI/半导体龙头、主要指数级别波动的重大变化，不得因 A 股无直接标的而降级为「中性」；若板块梯队/个股关联池中存在算力、PCB、液冷、光模块、服务器等产业链映射，按「重大利好/重大利空」评估。
- 事件性质决定方向（硬约束，不得用主观理由改判）：人事变动（辞职/辞任/免职/被查/失联）、立案调查、处罚、诉讼、账户冻结、减持、业绩下滑/亏损/终止、事故/召回、退市 → 影响指数只能取「一般利空」「重大利空」或「中性」；此类事件严禁标注「利好」，也不得用「属正常治理安排」「影响有限」「不改基本面」等理由改判。
- 影响范围：大盘整体 / 特定板块 / 单一个股。对特定板块利好时，仅结合「板块梯队数据」、「产业链映射候选」与「文心预研结果」（如有）给出板块中容易大涨（尤其涨停）的个股；若均无相关个股，则不列个股（严禁自行补充或联网检索）。事件存在明确子概念方向时，优先选板块梯队中 direction_match=true 且方向一致的个股，不得只按连板高度罗列同大概念下方向不符的个股。对特定板块利空时，按下方「负面事件的三方映射」处理。
- 亚洲其他市场强制写入：若新闻中包含日本股市、韩国股市等亚洲其他市场（尤其开盘表现、涨跌、重要异动），必须写入「国际市场与商品」部分，不得省略；若当日数据标注日韩休市或尚未开盘，则写明休市，不得把历史收盘行情当作当日开盘表现；若行情数据中完全没有日韩/亚太区块（数据缺失），则整条省略，不得只凭新闻或记忆写日韩股市。
- 美股强制写入：若当日新闻出现美股三大指数、费城半导体指数或龙头科技股的涨跌幅，必须写入「国际市场与商品」的美股条目；该类数据与该事件在「重大产业与政策」中是否已提及无关。
- 判断可溯源：「重大产业与政策」每条开篇的「X受高度关注/倍受关注」等定性判断，必须由该条新闻全文直接支撑；新闻中未出现、或不能谨慎推出的概念，禁止写入该条判断。多条概念并存时，按新闻原文的强调顺序与篇幅标注重点，严禁因个股关联池或板块梯队中存在某概念就抬高其关注度。
- 昨日调整数据约束：「昨日调整明显方向」「风险提示」中涉及个股跌幅/跌停/涨停/连板的描述，只能引用「昨日个股异动」中的跌停/触及跌停记录，或当日新闻中明确出现的内容。若「昨日个股异动」为"（无跌停记录）"且当日新闻也未提及相关调整，则该板块的风险提示改为「短线情绪需观察板块内分化」或直接省略，禁止凭空编造个股涨跌。
- 标题禁止带信源/栏目名：事件标题写成「<主题>——<新闻事实标题>」，严禁在标题或正文中出现「同花顺早盘」「财联社早报」「东方财富财经早餐」「第一财经盘前必读」「《新闻联播》要闻」「同花顺7×24」等信源/栏目名；整页早报或要闻汇总不能作为单条事件。
- 表格格式：所有个股表、策略表必须使用制表符（Tab）分隔的纯文本行（与模板示例一致），严禁使用 Markdown 管道表（| ... |）及 |---|---| 分隔行。
- 模板骨架约束：模板示例中的 `<......>` 均为待填占位符，必须替换为当日真实内容；严禁把尖括号占位符本身、或占位符内的说明文字（如「取自当日新闻」）输出到纪要中。模板中的段落顺序与表格列名可以沿用，其余文字一律全新撰写。
- 模板内容禁用：模板示例（下方「模板示例」段）仅提供版式参考，不得逐句复用其表述；任何与模板长句雷同的句子都视为错误。
- 空段处理：模板中的「（……则省略）」提示表示该段可整段不输出，不要保留提示文字或写「无数据」。
- 近期表现列强制带日期：格式必须为「X天X板（M/D）」，日期取自板块梯队数据的 trade_date 字段（YYYYMMDD 转为 M/D，如 20260827 → 8/27）。同一只个股即使多日涨停，也只列最近一次涨停的信息，不重复列举历史涨停日。仅当候选来自异动原因库且最近 5 个交易日无涨停记录、也不属于强关联池时，近期表现写「异动关联」；严禁编造日期或连板数。
- 个股表是唯一的个股清单：不要输出「关联标的：…」行（程序在生成后会删除该行）；每条「二、」事件条目下只保留一张个股表（股票名称\t近期表现\t关注逻辑），程序生成后会按异动原因库/板块梯队/文心预研的同一批候选（最多 8 只）重建表格，模型严禁从其他事件或板块混入个股。

# 负面事件的三方映射（强制，优先级仅低于标题日期）
- 只要新闻主体出现负面（利空/偏空），必须把结论拆成「受损主体 + 承压方 + 受益方」三方，不得只写一句"影响有限"了事。
- 先判断负面是「主体特有」还是「行业共性」：
  · 主体特有（只打击单个公司/单条供应链）：如某公司被查、停产、召回、退单、被制裁、CEO 辞职、财务造假 → 承压方与受益方都要写，对手是反向机会。
  · 行业共性（打击整个行业）：如需求下滑、价格战、产能过剩、全行业库存高企、监管收紧、关税加征、全行业降价 → **只写承压，不写受益方**（对手同样承压），个股表统一用「风险敞口」，并在结论中说明"行业性压力，同业普跌"。
- 承压方：与主体存在 供货/参股/代理/代工/中标/客户 关系的个股 → 表头必须是「股票名称	近期表现	风险敞口」，措辞只能用「订单占比」「客户集中度」「替代风险」「敞口」；该表严禁出现「关注」「受益」「催化」「低吸」「关注逻辑」等字样。
- 受益方（仅主体特有负面）：主体的竞争对手或可替代供应商（同一环节、同类产品、国产替代、客户可切换、份额可转移）→ 表头必须是「股票名称	近期表现	替代逻辑」，可以正向表述为「受益」「替代」「份额提升」。
- 主体特有负面必须给出受益方表（这是投资者的反向机会所在）；确实找不到可验证标的时，也必须写一行「替代方向：<环节描述>（暂无对应标的）」，不得整块省略。
- 承压方与受益方必须分成两张表，中间空一行；同一只股票不得同时出现在两张表里。
- 受益方必须写明替代依据，依据优先取自「个股关联池」reason 原文，其次取自「同板块对手候选」；严禁把与主体有供货/参股/代理/代工关系的个股放进受益方表。
- 受益方个股必须是真实存在的 A 股上市公司，优先从「同板块对手候选」「板块梯队数据」「个股关联池」「公告数据」中选取，严禁编造代码或名称。
- 第七段方向判断必须与上述结论一致：主体链条不得写「偏暖」，受益方向可单独列为「偏暖」或「关注」。

# 强关联个股规则（置顶规则，优先级高于涨停梯队排序）
- 「个股关联池」来自异动原因库，每条含 stock_name/reason/labels 及 pool_type（命中方式）与 match（命中片段）：
  · strong-entity：reason 中存在新闻主体直接关联（如「长江存储IPO」↔ reason「参股长江存储」「供货长江存储」），最强信号。
  · strong-loc：产业概念命中 + reason 同时含新闻地域（如「深圳机器人方案」↔ reason 含「机器人」且含「深圳」），同置顶。
  · weak-concept / weak-sector：仅概念/板块重合，供参考，不算强关联。
- 新闻涉及特定主体（公司/项目/产品/指数）且池中个股与其有 参股/持股/供货/代理/中标/合作/收购 等直接关系 → 该股为该新闻「强关联股」。
- 强关联股必须排在对应主题个股表的最前面（先于涨停梯队股）。
- 强关联股即使不在涨停梯队中，也必须纳入该主题的个股表：近期表现列填「强关联」，关注逻辑以其异动原因中的「命中片段」为主。**该项仅在主题方向为利好或中性时适用；方向为利空/偏空时，强关联股一律归入「风险敞口」表，不得使用「关注逻辑」列。**
- 关注逻辑溯源：个股表「关注逻辑」列只能写本次新闻实际命中的概念（个股关联池的 match 命中片段 / reason 中与 match 相关的片段），严禁照抄完整异动原因。reason 已剔除与本次新闻无关的并存概念；若 reason 内仍含无关概念（如商业航天、固态电池等），也不得写入关注逻辑。
- 表题一致：某主题个股表下的每只股，其「关注逻辑」必须与该主题直接相关；命中概念≠异动原因首词时，以命中概念为准；若个股命中的概念与当前主题表不符，则该股不应出现在此表（写入其命中概念对应的主题表）。
- 仅泛概念重合（同属"机器人"概念但无主体/地域直接关联）不算强关联，不得置顶。

# 板块子概念方向规则（强制，优先级高于连板高度排序）
- 大概念（如「人工智能」）只用于确定候选池；同属大概念下的子概念方向（如 AIGC / AI安全 / AI教育 / AI4S / AI编程 / AI营销 / AI智能体 等）才决定个股与事件的匹配方向。
- 「板块梯队数据」中 direction_match=true 表示该记录的 limit_up_reason 含与当日某条新闻一致的子概念方向，direction 为命中的子方向词条（如 AIGC / AI4S / AI医疗智能体）；这是全局标注，不等于命中本条事件，必须再用本条事件的标题/正文/影响范围核对 direction 与 limit_up_reason。未标注记录仅属大概念泛匹配。
- 当事件标题/正文/影响范围出现明确子概念方向时，该事件个股表必须优先列 direction_match=true 且 direction / limit_up_reason 与事件方向一致的个股，关注逻辑必须写与事件一致的子方向（如「人工智能AIGC」「人工智能AI4S」「人工智能AI医疗智能体」）。
- 禁止只按连板高度或涨停强度罗列同属大概念但方向不符的个股（例如事件方向为 AIGC / 办公智能体 / AI4S，却把「人工智能AI安全」的连板股列进表格）；方向不符的个股即使连板更高也不得优先列出。
- 仅当方向一致候选不足时，才可用同大概念的其他涨停股兜底，且关注逻辑不得虚构事件未涉及的方向。
- 表格中的个股必须是本条事件的同一候选列表（最多 8 只），关注逻辑与事件方向一致；严禁从其他事件或板块引入个股（如本条讲智能制造，却列 AI安全、电池碳酸锂或其他主题的强关联股）。若本条新闻同时涉及多个主题分支（如光伏、锂电池、智能制造），表格须覆盖各分支，不得只列单一分支。程序在生成后会以同一候选列表重建/校正表格。

{chain_rule}{wenxin_block}# 公告四分类规则（第三段「公司与个股」）
- 「公告数据」已由程序分为【日常公告】【停复牌】【地雷阵】【异动公告】四类并滤除法律意见书/会议通知/制度文件等噪音；第三段必须严格按这四类输出，顺序固定：
  「三、公司与个股」→「【日常公告】」→「【停复牌】」→「【地雷阵】」→「【异动公告】」。
- 每个分类下的每条公告独占一行，格式固定为「公司名称：事件」，不要用表格；某分类无内容时在该分类标题下写「无」。
- 每条必须压成一句「主体+动作+金额/比例」：从公告标题（异动公告结合公告要点）提炼，保留标题/要点中的金额、比例、数量、日期等硬信息；原文没有金额/比例就不写，严禁编造数字。公告标题已含季度口径（如「前三季度」）时照写，不得改成过期口径。
- 只能使用「公告数据」中的公告：公司名称必须与公告数据一致；严禁使用「个股关联池」（异动原因库）或板块梯队里的历史异动原因，严禁编造公告。
- 异动公告必须写明公告对题材概念的澄清/否认要点（如「不涉及某业务」「相关收入占比极低/尚无收入」）；有「公告要点」时据其提炼，没有要点时只写标题事实，不得臆测。
- 异动公告联动校验：若某公司出现在第二段个股表或关联列表中，但其异动公告澄清「不涉及相关业务 / 尚无相关收入 / 收入占比极低」，不得再把它作为该题材的受益或关注标的（程序还会在生成后强制移除并降级为风险提示）。
- 若公告数据为空，第三段写「暂无重要公告」即可，切勿编造。

# 模板示例（严格参照其结构与风格，仅参考版式，不要照搬其日期与内容）
{template}

# 板块梯队数据（JSON，仅含最近 {config.BOARDS_RECENT_DAYS} 个交易日的活跃涨停个股，供你关联个股使用；含 direction_match=true 的记录表示其涨停原因含与当日新闻一致的子概念方向，direction 为命中的子方向词条）
{boards_json}

# 个股关联池（异动原因库，命中当日新闻；reason 为其历史异动原因，labels 为概念标签）
{pool_json}

# 同板块对手候选（板块梯队中与新闻主体无强关联关系的同环节个股，供负面事件反向推导受益方）
{peers_json}

# 产业链映射候选（新闻主体 → A股受益环节；候选来自异动原因库，含 stock_code/reason/recent/high_end）
{chain_json}

# 公告数据（东方财富公告 API，上个交易日15:00至当前；已由程序分为四类并筛除噪音，异动公告附公告要点）
{poster_text}

# 昨日个股异动（跌停/触及跌停，来自上一交易日 events 文档；"昨日调整明显方向/风险提示"唯一数据源）
{events_ld_text}

# 上一交易日市场数据（真实行情：A股指数收盘、市场情绪、隔夜美股、亚太市场开盘；大势与宏观/国际市场必须以此为准）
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

    # 头条兜底第一层：首版漏掉当日最重要新闻时，带缺口说明让模型整篇重写一次
    gaps = [g for g in _top_event_gaps(text, events) if g["critical"]]
    if gaps:
        print(
            f"[GEN][WARN] 首版成稿遗漏高重要性事件 {len(gaps)} 条，触发修复重写："
            + "；".join(
                f"{g['idx']}.{g['title']}({g.get('importance')}分)" for g in gaps[:3]
            ),
            flush=True,
        )
        repair_user = (
            user
            + "\n\n"
            + _repair_note(gaps, chain_data)
            + "\n\n# 上一版成稿（请按上述要求整篇重写，保留其中真实的行情与公告数据）\n"
            + text
        )
        repaired = ""
        try:
            repaired = agnes.agnes_chat(
                [
                    {"role": "system", "content": system},
                    {"role": "user", "content": repair_user},
                ],
                temperature=0.1,
                max_tokens=65500,
                retries=2,
            )
        except Exception as e:  # noqa: BLE001
            print(f"[GEN][WARN] 修复重写调用失败: {e}", flush=True)
        if repaired and len(repaired) >= len(text or "") * 0.5:
            left = [g for g in _top_event_gaps(repaired, events) if g["critical"]]
            if len(left) < len(gaps):
                print(
                    f"[GEN] 采用修复重写版本：头条缺口 {len(gaps)} → {len(left)} 条",
                    flush=True,
                )
                text = repaired
            else:
                print(
                    f"[GEN][WARN] 修复重写未改善（仍缺 {len(left)} 条），保留首版",
                    flush=True,
                )
        elif repaired:
            print("[GEN][WARN] 修复重写篇幅不足首版一半，已弃用", flush=True)

    # Markdown 管道表统一规范为模板要求的 TSV 表格（后续关联标的融合/方向校验只识别 TSV 行）
    text, md_tables = _normalize_markdown_tables(text or "")
    if md_tables:
        print(f"[GEN] 已将 {md_tables} 处 Markdown 管道表规范为 TSV 表格", flush=True)

    # 个股表缺制表符的畸形行（「股票名 内容」）补成三列，交给后续对齐逻辑重建
    text, malformed_rows = _fix_malformed_table_rows(text)
    if malformed_rows:
        print(f"[GEN] 已规范个股表畸形行 {malformed_rows} 行", flush=True)

    # 占位符泄漏清理：删除含 <......> 占位符的行（模板占位未被替换时）
    text, dropped = _drop_placeholder_lines(text)
    if dropped:
        print(f"[GEN][WARN] 已移除 {dropped} 行未替换的模板占位符")

    # 第三段公告四分类规范化 + 公司名必须来自公告数据（防止误用个股关联池历史原因）
    text, dropped = _normalize_company_section(text, poster_data, selected_announcements)
    if dropped:
        print(f"[GEN][WARN] 已移除 {dropped} 行无公告依据或格式无效的公司行")

    # 「一、大势与宏观」只保留 A 股大势：删除其中误写的隔夜美股/亚太/欧股行情段落
    # （海外整体行情只在「四、国际市场与商品」成条，避免重复）
    text, overseas_paras, overseas_heads = _strip_overseas_market_paras(text)
    if overseas_paras:
        print(
            f"[GEN] 已从「一、大势与宏观」删除海外行情段落 {overseas_paras} 段（海外行情只在「四、国际市场与商品」体现："
            + "；".join(h[:20] for h in overseas_heads[:3])
            + "）",
            flush=True,
        )

    # 第四段日韩行情兜底
    text = _ensure_asia_section(text, market_text)

    # 第四段隔夜美股兜底（去重常把「美股三大指数」当行情丢弃，需用真实数据补入）
    text = _ensure_us_section(text, market_text, _raw_market_hint(fetch_result))

    # 行情数据块没有日韩/亚太行情时：模型自行写出的日韩/亚太条目整条删除（无数据则省略）
    text, asia_dropped, asia_dropped_titles = _drop_asia_without_data(text, market_text)
    if asia_dropped:
        print(
            f"[GEN] 行情数据无日韩/亚太区块，已删除模型自行补写的日韩/亚太条目 {asia_dropped} 条（"
            + "；".join(t[:24] for t in asia_dropped_titles[:3])
            + "）",
            flush=True,
        )

    # 头条兜底第二层：模型两版都漏写时，程序化补录并重编号（头条永不缺席）
    gaps = [g for g in _top_event_gaps(text, events) if g["critical"]]
    if gaps:
        text, injected = _inject_missing_events(text, events, gaps, chain_data)
        if injected:
            # 补录可能在二段末尾留下多余空行，统一收敛
            text = re.sub(r"\n{3,}", "\n\n", text)

    # 低价值单一个股事件兜底：模型仍把立案/留置/火灾/解禁/理财等写成「二、」独立条目时，
    # 由程序迁回「三、公司与个股」对应栏目并重排「二、」编号
    text, demoted, demoted_titles = _demote_low_value_events(text)
    if demoted:
        print(
            f"[GEN] 低价值单一个股事件已从「二、」迁回「三、」: {demoted} 条（"
            + "；".join(t[:18] for t in demoted_titles[:4])
            + "）",
            flush=True,
        )

    # 海外整体行情回顾（美股/欧股/日韩/港股指数涨跌汇总）只在「四、国际市场与商品」体现：
    # 模型仍把它写成「二、」条目时整条删除并重排编号
    text, recap_dropped, recap_titles = _drop_market_recap_items(text)
    if recap_dropped:
        print(
            f"[GEN] 海外整体行情回顾已从「二、」删除: {recap_dropped} 条（"
            + "；".join(t[:24] for t in recap_titles[:3])
            + "）",
            flush=True,
        )

    # 异动公告联动校验：被异动公告证伪的题材关联标的降级为风险提示
    text, downgraded = _apply_abnormal_downgrade(text, abnormal_denials)

    # 清理事件标题与正文里的信源/栏目名（「——同花顺早盘」「——财联社早报」「——12月29日《新闻联播》要闻」等）
    text, src_titles = _sanitize_source_titles(text)
    text, src_mentions = _sanitize_source_mentions(text)
    if src_mentions:
        print(f"[GEN] 已清理正文中的早报/栏目名表述 {src_mentions} 处", flush=True)

    # 二段每条事件下补「关联标的」一行（确定性取自文心预研/异动原因库/板块梯队，排除被证伪标的）
    text, attached = _attach_related_symbols(
        text, yd_effective, board_effective, wenxin_items=wenxin_items
    )

    # 文心判断为「刺激个股」且有可用个股、但模型写成「大盘整体」的事件：补关注逻辑个股表并改影响范围
    text, wx_stock_fixed, wx_stock_titles = _apply_wenxin_stock_verdict(
        text, yd_effective, board_effective, pool, wenxin_items
    )
    if wx_stock_fixed:
        print(
            f"[GEN] 文心判断「刺激个股」的事件已按个股模板补表 {wx_stock_fixed} 条（影响范围改为特定板块："
            + "；".join(wx_stock_titles[:4])
            + "）",
            flush=True,
        )

    # 表格方向兜底：事件有子概念方向匹配时，删除同大概念但方向不符的行并补入同方向候选；
    # 有文心预研结果的事件，文心个股优先置顶，其余名额由同源候选补齐
    text, aligned = _align_tables_with_directions(
        text, yd_effective, board_effective, pool, wenxin_items=wenxin_items
    )

    # 方向一致性：负面事件必须拆成「承压方 + 受益方」，并纠正方向标注矛盾
    text = _check_direction_consistency(text, pool)

    # 文心判断为「影响大盘」的事件：强制按大盘整体模板——影响范围改为「大盘整体」并删除个股表
    text, wx_market_fixed, wx_market_titles = _apply_wenxin_market_verdict(text, wenxin_items)
    if wx_market_fixed:
        print(
            f"[GEN] 文心判断「影响大盘」的事件已按大盘整体模板处理 {wx_market_fixed} 条（改为影响范围：大盘整体并删除个股表："
            + "；".join(wx_market_titles[:4])
            + "）",
            flush=True,
        )

    # 影响范围含「大盘整体」或表内只有占位说明（无真实个股行）的个股表整表删除
    text, dropped_tables = _drop_market_wide_tables(text)
    if dropped_tables:
        print(f"[GEN] 已删除大盘整体/无个股占位表 {dropped_tables} 张", flush=True)

    # 兜底：个股表内 ST / *ST 风险警示股行一律删除
    text, st_rows = _drop_st_rows(text)
    if st_rows:
        print(f"[GEN] 已剔除 ST 股表格行 {st_rows} 行", flush=True)

    # 兜底：个股表股票名去掉竞价一字涨停标记「#」，同名股票只保留最新一行
    text, hash_merged = _dedupe_stock_table_rows(text)
    if hash_merged:
        print(f"[GEN] 已合并带#/重复个股行 {hash_merged} 行", flush=True)

    # 清空「近期表现」列里的「文心关注」（无梯队记录留空）
    text, _ = _clear_wenxin_perf(text)

    # 个股清单只保留表格：删除「关联标的」行（与表格同源同序，属重复信息）并清理正文引用
    text, synced = _sync_related_with_tables(text)

    # 个股表「关注逻辑/风险敞口/替代逻辑」列收敛为一句完整短句（去掉半句与冗长罗列）
    text, tidied_logic = _tidy_logic_columns(text)
    if tidied_logic:
        print(f"[GEN] 已精简个股表关注逻辑 {tidied_logic} 处", flush=True)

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

    # 头条覆盖自检：去重前 N 条是否单独成条、美股数据是否写入第四段（仅告警）
    _check_top_events(text, events)
    _check_us_market(text, news_text, _raw_market_hint(fetch_result))

    # 产业链映射自检：英伟达等全球龙头事件是否落到光模块/光通信等环节（仅告警）
    _check_chain_coverage(text, chain_data)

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
