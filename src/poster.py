"""东方财富公告爬取：获取倒数第二个交易日公告，落盘 poster.csv。"""
import csv
import os
import re
import time
from datetime import datetime

import requests

import alert
import announcements
import config


# ---------- single_kline API（获取交易日列表） ----------
KLINE_URL = "https://quota-h.10jqka.com.cn/fuyao/common_hq_aggr/quote/v1/single_kline"
KLINE_HEADERS = {
    "authority": "quota-h.10jqka.com.cn",
    "accept": "*/*",
    "accept-language": "zh-CN,zh;q=0.9",
    "content-type": "application/json",
    "origin": "https://www.iwencai.com",
    "platform": "hxkline",
    "referer": "https://www.iwencai.com/",
    "user-agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/116.0.5845.97 Safari/537.36"
    ),
    "x-auth-appname": "AINVEST",
    "x-auth-progid": "7047",
    "x-auth-type": "ths",
    "x-auth-version": "1.0",
    "x-fuyao-auth": config.THS_FUYAO_AUTH,
    "sw8": (
        "REDACTED"
        "REDACTED"
        "REDACTED"
        "REDACTED"
        "REDACTED"
        "REDACTED"
    ),
}

KLINE_PAYLOAD = {
    "code_list": [{"codes": ["883421"], "market": "48"}],
    "trade_class": "intraday",
    "time_period": "day_1",
    "adjust_type": "forward",
    "begin_time": -10,
    "end_time": 0,
    "trade_date": -1,
    "gpid": 1,
}

# ---------- 东方财富公告 API（https://data.eastmoney.com/notices/ 数据接口） ----------
ANNOUNCEMENT_URL = (
    "https://np-anotice-stock.eastmoney.com/api/security/ann"
    "?page_size={page_size}&page_index={page_index}"
    "&ann_type=SHA,CYB,SZA,BJA,INV&client_source=web&f_node=0"
)
ANNOUNCEMENT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Referer": "https://data.eastmoney.com/notices/",
}

# 公告正文接口：用于抽取异动公告里的「不涉及/无收入/占比低」澄清要点
ANNOUNCEMENT_CONTENT_URL = (
    "https://np-cnotice-stock.eastmoney.com/api/content/ann"
    "?art_code={art_code}&client_source=web&page_index={page_index}"
)

ANN_PAGE_SIZE = 50
CSV_FIELDS = ["日期", "股票代码", "股票名称", "最新价", "涨跌幅", "公告标题", "公告链接", "公告类型"]


# ---------- single_kline：获取交易日列表 ----------

def _get_kline_dates() -> list:
    """调 single_kline API 获取近 10 个交易日，返回日期列表（近→远，YYYY-MM-DD）。

    失败重试 3 次，指数退避（3s → 6s → 9s）。
    """
    for attempt in range(1, 4):
        try:
            resp = requests.post(
                KLINE_URL, headers=KLINE_HEADERS, json=KLINE_PAYLOAD, timeout=30
            )
            if resp.status_code != 200:
                print(
                    f"[POSTER] single_kline 请求失败(第{attempt}次): "
                    f"HTTP {resp.status_code}"
                )
                time.sleep(3 * attempt)
                continue
            data = resp.json()
            quote_data = data.get("data", {}).get("quote_data", [])
            if not quote_data:
                print(f"[POSTER] single_kline 无数据(第{attempt}次)")
                time.sleep(3 * attempt)
                continue
            dates = []
            for item in quote_data:
                for val in item.get("value", []):
                    if len(val) < 1:
                        continue
                    ts = val[0]
                    if isinstance(ts, (int, float)):
                        if ts > 1e12:
                            ts = ts / 1000
                        dt = datetime.fromtimestamp(ts)
                        dates.append(dt.strftime("%Y-%m-%d"))
            dates.sort(reverse=True)
            if dates:
                print(f"[POSTER] single_kline 返回 {len(dates)} 个交易日")
                return dates
            print(f"[POSTER] single_kline 解析到 0 个交易日(第{attempt}次)")
        except Exception as e:
            print(f"[POSTER] single_kline 请求异常(第{attempt}次): {e}")
        time.sleep(3 * attempt)
    return []


def _get_second_last_trading_day() -> str | None:
    """返回倒数第二个交易日（YYYY-MM-DD）；失败返回 None。

    规则（参见 analyz_shpan + pilot）：
    - 今天在列表中 → dates[1]（倒数第二）
    - 今天不在列表中 → dates[0]（最近交易日）
    """
    dates = _get_kline_dates()
    if not dates:
        return None
    today_str = datetime.now().strftime("%Y-%m-%d")
    if today_str in dates:
        return dates[1] if len(dates) >= 2 else dates[0]
    return dates[0]


# ---------- 东方财富公告解析 ----------

def _parse_announcements_from_api(api_data: dict) -> list:
    """解析东财公告 API 响应，返回公告字典列表（含公告类型）。"""
    announcements = []
    try:
        data = api_data.get("data", {})
        for item in data.get("list", []):
            try:
                codes = item.get("codes", [])
                if codes:
                    stock_code = codes[0].get("stock_code", "")
                    stock_name = codes[0].get("short_name", "")
                else:
                    stock_code = ""
                    stock_name = ""

                title = item.get("title", "") or item.get("title_ch", "")

                columns = item.get("columns", [])
                ann_type = columns[0].get("column_name", "") if columns else ""

                # notice_date 与网页显示一致；display_time 为实际发布时间
                notice_date = item.get("notice_date", "")
                notice_date = notice_date.split(" ")[0] if notice_date else ""
                display_time = item.get("display_time", "")
                # 存完整发布时间（精确到秒），用于 display_time 过滤
                publish_date = display_time[:19] if display_time else notice_date

                art_code = item.get("art_code", "")
                ann_link = (
                    f"https://data.eastmoney.com/notices/ann/{art_code}.html"
                    if art_code else ""
                )

                announcements.append({
                    "日期": notice_date,
                    "发布日期": publish_date,
                    "股票代码": stock_code,
                    "股票名称": stock_name,
                    "最新价": "",
                    "涨跌幅": "",
                    "公告标题": title,
                    "公告链接": ann_link,
                    "公告类型": ann_type,
                })
            except Exception as e:  # noqa: BLE001
                print(f"[POSTER] 解析单条公告失败: {e}")
                continue
    except Exception as e:  # noqa: BLE001
        print(f"[POSTER] 解析API响应失败: {e}")
    return announcements


def _crawl_announcements(start_date: str, end_date: str, date8: str = "") -> list:
    """分页爬取 (start_date, end_date] 范围公告。

    API 加 begin_time/end_time 参数做服务端日期过滤，避免未来日期公告占满
    分页导致漏抓目标日期数据。实际发布时间(display_time)存入"发布日期"字段。
    按股票代码去重：同代码只保留首条。
    停止条件：
    - 当页无目标日期公告且有更早日期 → 停止
    - page * page_size >= total_hits → 最后一页
    """
    all_announcements = []
    seen_links = set()
    start_dt = datetime.strptime(start_date, "%Y-%m-%d")
    end_dt = datetime.strptime(end_date, "%Y-%m-%d")
    page = 1
    while True:
        try:
            url = ANNOUNCEMENT_URL.format(
                page_size=ANN_PAGE_SIZE, page_index=page
            ) + f"&begin_time={start_date}&end_time={end_date}"
            resp = requests.get(url, headers=ANNOUNCEMENT_HEADERS, timeout=15)
            if resp.status_code != 200:
                print(f"[POSTER] 公告页 {page} 请求失败: HTTP {resp.status_code}")
                if page == 1:
                    alert.send_source_alert(
                        "东方财富公告", f"HTTP {resp.status_code}", date8
                    )
                break
            api_data = resp.json()
            if not api_data.get("success"):
                print(f"[POSTER] API返回错误: {api_data.get('message', '未知错误')}")
                break
            announcements = _parse_announcements_from_api(api_data)
            if not announcements:
                print(f"[POSTER] 公告页 {page} 无数据，停止")
                break

            has_target = False
            has_older = False
            for ann in announcements:
                if not ann["日期"]:
                    continue
                # 公告去重：按公告链接（art_code）去重，同代码的多条公告全部保留
                link = ann["公告链接"]
                if link and link in seen_links:
                    continue
                seen_links.add(link)
                ann_dt = datetime.strptime(ann["日期"], "%Y-%m-%d")
                if start_dt < ann_dt <= end_dt:
                    all_announcements.append(ann)
                    has_target = True
                elif ann_dt <= start_dt:
                    has_older = True

            dates_in_page = [a["日期"] for a in announcements if a["日期"]]
            if dates_in_page:
                print(
                    f"[POSTER] 公告页 {page}: {len(announcements)} 条, "
                    f"{min(dates_in_page)}~{max(dates_in_page)}"
                )
                if not has_target and has_older:
                    print("[POSTER] 当前页已无目标日期公告，停止翻页")
                    break

            total_hits = api_data.get("data", {}).get("total_hits", 0)
            if page * ANN_PAGE_SIZE >= total_hits:
                print("[POSTER] 已到最后一页")
                break
            page += 1
            time.sleep(1)
        except Exception as e:  # noqa: BLE001
            print(f"[POSTER] 公告页 {page} 爬取异常: {e}")
            break
    return all_announcements


def _art_code_from_link(link: str) -> str:
    m = re.search(r"/ann/(AN[A-Za-z0-9]+)\.html", link or "")
    return m.group(1) if m else ""


def _fetch_announcement_summary(art_code: str) -> str:
    """抓取单条公告正文并抽取要点（异动公告否认句优先）；失败返回空串。"""
    texts = []
    total_pages = 1
    page = 1
    while page <= min(total_pages, 2):
        url = ANNOUNCEMENT_CONTENT_URL.format(art_code=art_code, page_index=page)
        data = None
        for attempt in (1, 2):
            try:
                resp = requests.get(url, headers=ANNOUNCEMENT_HEADERS, timeout=8)
                if resp.status_code == 200:
                    payload = resp.json()
                    data = payload.get("data") or {}
                    break
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.4 * attempt)
        if not data:
            break
        if page == 1:
            try:
                total_pages = max(1, min(int(data.get("page_size") or 1), 2))
            except (TypeError, ValueError):
                total_pages = 1
        content = data.get("notice_content") or ""
        if content:
            texts.append(content)
        if page >= total_pages:
            break
        page += 1
        time.sleep(0.15)
    if not texts:
        return ""
    return announcements.extract_abnormal_summary("\n".join(texts))


def _enrich_abnormal_announcements(items: list) -> None:
    """为异动公告补充「公告摘要」字段（只对异动公告发正文请求，失败不影响主流程）。"""
    abnormal = [a for a in (items or []) if announcements.is_abnormal(a)]
    if not abnormal:
        return
    ok = 0
    deadline = time.time() + 75  # 整体预算，避免正文接口挂起拖慢主流程
    attempted = 0
    for ann in abnormal:
        if time.time() >= deadline or attempted >= 20:
            break
        code = _art_code_from_link(ann.get("公告链接") or "")
        if not code:
            continue
        attempted += 1
        try:
            summary = _fetch_announcement_summary(code)
        except Exception as e:  # noqa: BLE001
            print(f"[POSTER] 异动公告正文抓取失败 {code}: {e}")
            summary = ""
        if summary:
            ann["公告摘要"] = summary
            ok += 1
        time.sleep(0.15)
    print(f"[POSTER] 异动公告正文要点抽取: {ok}/{len(abnormal)} 条（请求 {attempted} 条）")


# ---------- 主入口 ----------

def run(date8: str, cn_date: str, poster_dir: str) -> list:
    """主入口：获取倒数第二个交易日 → 爬取公告 → 写 CSV → 返回数据。

    返回公告列表（可能为空）。
    """
    print(f"\n[POSTER] === 公告爬取开始 ({cn_date}) ===")

    # 获取倒数第二个交易日
    second_last = _get_second_last_trading_day()
    if not second_last:
        print("[POSTER] 无法获取倒数第二个交易日，跳过公告爬取")
        return []
    today_str = datetime.now().strftime("%Y-%m-%d")
    print(f"[POSTER] 倒数第二个交易日: {second_last}, 今天: {today_str}")

    # 爬取公告
    poster_items = _crawl_announcements(second_last, today_str, date8)
    print(f"[POSTER] 共爬取 {len(poster_items)} 条公告")

    # 异动公告补充正文要点，供第三段分类与题材关联证伪使用
    _enrich_abnormal_announcements(poster_items)

    # 写 CSV
    csv_path = os.path.join(poster_dir, f"{date8}_poster.csv")
    with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for ann in poster_items:
            writer.writerow({k: ann.get(k, "") for k in CSV_FIELDS})
    print(f"[POSTER] CSV 已保存: {csv_path}")

    if not poster_items:
        print("[POSTER] 无公告数据（仅写表头）")
    else:
        print(f"[POSTER] === 公告爬取完成: {len(poster_items)} 条 ===")

    return poster_items
