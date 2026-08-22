"""板块/个股梯队合并：从 R2 列举近 20 个交易日文件，合并为 xlsx + json。"""
import os
import re
import tempfile

import openpyxl

import config
import r2_client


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
        name = str(r[1]).strip() if len(r) > 1 and r[1] is not None else ""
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


def _rank_by_frequency(records: list, top_n: int = None) -> list:
    """按板块分组：同一股票跨交易日去重，按出现频次降序取每板块 Top-N（不足则取实际）。"""
    from collections import defaultdict

    top_n = top_n if top_n is not None else config.BOARDS_TOP_N
    by_sector = defaultdict(list)
    for r in records:
        sec = r.get("sector")
        code = r.get("stock_code")
        if not sec or not code:
            continue
        by_sector[sec].append(r)

    out = []
    for sec, recs in by_sector.items():
        freq = defaultdict(int)
        rep = {}
        for r in recs:
            freq[r["stock_code"]] += 1
            cur = rep.get(r["stock_code"])
            # 以最近交易日那条作为代表
            if cur is None or (r.get("trade_date", "") > cur.get("trade_date", "")):
                rep[r["stock_code"]] = r
        # 频次降序；同频次按交易日降序（稳定排序两步实现）
        ranked = sorted(rep.values(), key=lambda x: x.get("trade_date", ""), reverse=True)
        ranked.sort(key=lambda x: -freq[x["stock_code"]])
        out.extend(ranked[:top_n])
    return out


def filter_by_news(records: list, news_text: str) -> list:
    """按新闻内容筛选相关板块个股；无匹配则返回最近一个交易日的全部。
    返回结果已按板块做「跨日去重 + 频次 Top-N」收敛，控制 token 体量。"""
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
    return _rank_by_frequency(selected)
