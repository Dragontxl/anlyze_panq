"""板块/个股梯队合并：从 R2 列举近 20 个交易日文件，合并为 xlsx + json。"""
import os
import re
import tempfile

import openpyxl

import config
import r2_client


def list_trade_dates() -> list:
    """列举 R2 boardstidui/ 下所有交易日（YYYYMMDD，升序）。失败时返回空列表。"""
    try:
        keys = r2_client.list_objects(config.BOARDSTIDUI_PREFIX)
    except Exception as e:  # noqa: BLE001
        print(f"[BOARDS] 列举交易日失败: {e}")
        return []
    dates = {_parse_date_from_key(k) for k in keys}
    return sorted(d for d in dates if d)


def _recent_cutoff(records: list, days: int) -> str:
    """返回最近 days 个交易日中最早一天的日期（用于裁剪过期板块记录）。"""
    dates = sorted({r["trade_date"] for r in records if r.get("trade_date")}, reverse=True)
    if not dates:
        return ""
    days = max(1, days or 1)
    return dates[min(days, len(dates)) - 1]


def _parse_date_from_key(key: str):
    m = re.search(r"(\d{8})_boards_tidui\.xlsx", key)
    return m.group(1) if m else None


def _parse_xlsx(path: str, fallback_date: str) -> list:
    """解析单个 {date}_boards_tidui.xlsx 为个股级记录列表。"""
    wb = openpyxl.load_workbook(path, data_only=True)
    ws = wb[wb.sheetnames[0]]
    rows = list(ws.iter_rows(values_only=True))
    wb.close()
    if not rows:
        return []

    records = []
    current_sector = None
    current_board_count = None
    current_trade_date = fallback_date

    for r in rows[1:]:  # 跳过表头
        if not r or r[0] is None:
            continue
        c0 = str(r[0]).strip()
        code = str(r[2]).strip() if len(r) > 2 and r[2] is not None else ""
        trade_date = str(r[6]).strip() if len(r) > 6 and r[6] is not None and str(r[6]).strip() else ""
        if trade_date:
            current_trade_date = trade_date

        if not code:
            # 板块标题行，如 医药(38)
            m = re.match(r"^(.*?)(?:\((\d+)\))?$", c0)
            current_sector = m.group(1) if m else c0
            current_board_count = int(m.group(2)) if m and m.group(2) else None
            continue

        # 个股行
        tier = None
        tier_count = None
        m = re.match(r"^(.*?)(?:\((\d+)\))?$", c0)
        if m:
            tier = m.group(1)
            tier_count = int(m.group(2)) if m.group(2) else None
        # 源表个股名后缀「#」表示竞价一字涨停（如「爱丽家居#」），与不带「#」是同一只股票；
        # 一字板强度由 limit_up_time == 09:25 判断，这里去掉标记，后续按名称/代码合并去重。
        name = str(r[1]).strip() if len(r) > 1 and r[1] is not None else ""
        name = name.replace("#", "").replace("＃", "").strip()
        limit_up_time = str(r[3]).strip() if len(r) > 3 and r[3] is not None else ""
        cap = str(r[4]).strip() if len(r) > 4 and r[4] is not None else ""
        reason = str(r[5]).strip() if len(r) > 5 and r[5] is not None else ""

        records.append({
            "trade_date": current_trade_date,
            "sector": current_sector,
            "board_count": current_board_count,
            "tier": tier,
            "tier_count": tier_count,
            "stock_name": name,
            "stock_code": code,
            "limit_up_time": limit_up_time,
            "float_market_cap": cap,
            "limit_up_reason": reason,
        })
    return records


def run(date8: str, out_dir: str) -> list:
    """列举 R2 boardstidui/，取最近 20 个交易日文件，合并并落盘 xlsx+json。"""
    os.makedirs(out_dir, exist_ok=True)
    keys = r2_client.list_objects(config.BOARDSTIDUI_PREFIX)
    dated = {}
    for k in keys:
        d = _parse_date_from_key(k)
        if d:
            dated[d] = k
    # 按日期降序，取最近 N 个（仅交易日有文件，等于近 N 个交易日）
    dates = sorted(dated.keys(), reverse=True)[: config.BOARDS_MERGE_COUNT]
    print(f"[BOARDS] 命中 {len(dates)} 个板块文件，日期范围 {dates[-1] if dates else '-'}~{dates[0] if dates else '-'}")

    all_records = []
    with tempfile.TemporaryDirectory() as tmp:
        for d in dates:
            local = os.path.join(tmp, f"{d}_boards_tidui.xlsx")
            try:
                r2_client.download_file(dated[d], local)
                recs = _parse_xlsx(local, d)
                all_records.extend(recs)
                print(f"[BOARDS] {d}: {len(recs)} 条")
            except Exception as e:  # noqa: BLE001
                print(f"[BOARDS] 下载/解析失败 {d}: {e}")

    if not all_records:
        raise RuntimeError("未能从 R2 读取任何板块数据")

    # 写 xlsx
    xlsx_path = os.path.join(out_dir, "boards_tidui_20.xlsx")
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "合并数据"
    cols = ["trade_date", "sector", "board_count", "tier", "tier_count",
            "stock_name", "stock_code", "limit_up_time", "float_market_cap", "limit_up_reason"]
    ws.append(cols)
    for rec in all_records:
        ws.append([rec.get(c) for c in cols])
    wb.save(xlsx_path)

    # 写 json
    json_path = os.path.join(out_dir, "boards_tidui_20.json")
    import json
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(all_records, f, ensure_ascii=False, indent=2)

    # 上传回 R2
    r2_client.upload_file(xlsx_path, f"{config.BOARDSTIDUI_PREFIX}boards_tidui_20.xlsx")
    r2_client.upload_file(json_path, f"{config.BOARDSTIDUI_PREFIX}boards_tidui_20.json")

    return all_records


def _rank_active_stocks(records: list, top_n: int = None) -> list:
    """按板块分组，对每只活跃股做「时效性 + 涨停强度」综合评分，取每板块 Top-N。

    评分维度（避免只按出现次数而漏掉近期强板股）：
      - 时效性 recency = 1/(1+距最近交易日的天数)，最近一日 = 1.0（唯一时效因子，避免重复加分）
      - 一字板 yizi：仅看最近一个交易日的 limit_up_time 是否为 09:25（开盘即封死）→ +60
      - 连板数 max_tier：仅取最近一个交易日的 tier_count（历史连板数不计入）→ +15/板
      - 出现次数 freq → +5/次（仅作辅助，统计全周期出现次数）
    同分按 最近交易日降序、频次降序。
    """
    from collections import defaultdict
    import datetime as _dt

    top_n = top_n if top_n is not None else config.BOARDS_TOP_N

    all_dates = [r["trade_date"] for r in records if r.get("trade_date")]
    latest_day = max(all_dates) if all_dates else ""
    latest_date_obj = None
    try:
        latest_date_obj = _dt.datetime.strptime(latest_day, "%Y%m%d").date()
    except Exception:  # noqa: BLE001
        latest_date_obj = None

    def _d(s):
        try:
            return _dt.datetime.strptime(s, "%Y%m%d").date()
        except Exception:  # noqa: BLE001
            return None

    by_sector = defaultdict(list)
    for r in records:
        sec = r.get("sector")
        code = r.get("stock_code")
        if not sec or not code:
            continue
        by_sector[sec].append(r)

    out = []
    for sec, recs in by_sector.items():
        stocks = defaultdict(list)
        for r in recs:
            stocks[r["stock_code"]].append(r)

        scored = []
        for code, rs in stocks.items():
            freq = len(rs)
            dated = [r for r in rs if r.get("trade_date")]
            latest_rec = max(dated, key=lambda r: r.get("trade_date", "")) if dated else rs[0]
            days_ago = None
            if latest_date_obj:
                d = _d(latest_rec.get("trade_date", ""))
                if d:
                    days_ago = (latest_date_obj - d).days
            recency = 1.0 / (1 + days_ago) if days_ago is not None else 0.0
            # 强度信号只看最近一个交易日，避免历史连板/一字板被计入当前强度
            yizi = 1 if str(latest_rec.get("limit_up_time", "")).strip() in ("09:25", "09:25:00") else 0
            max_tier = int(latest_rec["tier_count"]) if str(latest_rec.get("tier_count", "")).isdigit() else 0
            score = recency * 100 + yizi * 60 + max_tier * 15 + freq * 5
            scored.append((score, latest_rec.get("trade_date", ""), freq, latest_rec))
        # 分数降序；同分按最近交易日降序、频次降序
        scored.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
        out.extend([item[3] for item in scored[:top_n]])
    return out


def recent_cutoff(records: list, days: int = None) -> str:
    """最近 days 个交易日中最早一天的日期（供生成阶段裁剪过期记录）。"""
    return _recent_cutoff(records, days if days is not None else config.BOARDS_RECENT_DAYS)


def filter_by_news(records: list, news_text: str) -> list:
    """按新闻内容筛选相关板块个股；无匹配则返回最近一个交易日的全部。
    「近期表现」仅保留最近 BOARDS_RECENT_DAYS 个交易日，再按板块做「跨日去重 + 强度 Top-N」。"""
    cutoff = _recent_cutoff(records, config.BOARDS_RECENT_DAYS)
    if cutoff:
        fresh = [r for r in records if (r.get("trade_date") or "") >= cutoff]
        if fresh:
            records = fresh
    sectors = {r["sector"] for r in records if r.get("sector")}
    matched = set()
    for s in sectors:
        if s and s in news_text:
            matched.add(s)
    if matched:
        selected = [r for r in records if r.get("sector") in matched]
    else:
        # 兜底：最近交易日
        if records:
            latest = max(r["trade_date"] for r in records if r.get("trade_date"))
            selected = [r for r in records if r.get("trade_date") == latest]
        else:
            selected = records
    return _rank_active_stocks(selected)
