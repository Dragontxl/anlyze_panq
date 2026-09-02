"""同花顺公告速递爬取：获取倒数第二个交易日公告，落盘 poster.csv。"""
import csv
import os
import re
import time
from datetime import datetime

import requests

import alert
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

# ---------- 公告速递页面 ----------
ANNOUNCEMENT_URL = (
    "http://data.10jqka.com.cn/market/ggsd/board/2/order/asc/"
    "page/{page}/ajax/1/free/1/"
)
ANNOUNCEMENT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html, */*; q=0.01",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "X-Requested-With": "XMLHttpRequest",
    "Referer": "http://data.10jqka.com.cn/market/ggsd/",
}

# 公告表格正则（与 pilot poster_scraper.py 一致）
_ROW_RE = re.compile(
    r"<tr>\s*<td>\d+</td>"
    r"\s*<td[^>]*>(\d{4}-\d{2}-\d{2})</td>"
    r"\s*<td[^>]*><a[^>]*href=\"[^\"]*?/(\d{6})/news/[^\"]*\"[^>]*>[^<]*</a></td>"
    r"\s*<td[^>]*><a[^>]*>([^<]*)</a></td>"
    r"\s*<td[^>]*>([^<]*)</td>"
    r"\s*<td[^>]*>([^<]*)</td>"
    r"\s*<td[^>]*>(.*?)</td>",
    re.DOTALL,
)
_LINK_RE = re.compile(r'href="(https?://[^"]+)"')
_TITLE_RE = re.compile(r'<a[^>]*href="https?://[^"]*"[^>]*>([^<]+)</a>')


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


# ---------- 公告速递页面解析 ----------

def _parse_announcements_from_html(html: str) -> list:
    """正则解析单页 HTML，返回 [{日期,股票代码,股票名称,最新价,涨跌幅,公告标题,公告链接}]。"""
    tbody_match = re.search(r"<tbody>(.*?)</tbody>", html, re.DOTALL)
    if not tbody_match:
        return []
    rows = _ROW_RE.findall(tbody_match.group(1))
    result = []
    for row in rows:
        date, code, name, price, change, ann_section = row
        link_match = _LINK_RE.search(ann_section)
        title_match = _TITLE_RE.search(ann_section)
        result.append({
            "日期": date,
            "股票代码": code,
            "股票名称": name.strip(),
            "最新价": price.strip(),
            "涨跌幅": change.strip(),
            "公告标题": title_match.group(1).strip() if title_match else "",
            "公告链接": link_match.group(1) if link_match else "",
        })
    return result


def _crawl_announcements(start_date: str, end_date: str, date8: str = "") -> list:
    """分页爬取 (start_date, end_date] 范围公告，遇 min_date <= start_date 停止。"""
    all_announcements = []
    # 先访问主页面获取 cookie（hexin-v 等反爬 token）
    session = requests.Session()
    try:
        session.get(
            "http://data.10jqka.com.cn/market/ggsd/",
            headers=ANNOUNCEMENT_HEADERS,
            timeout=15,
        )
    except Exception as e:
        print(f"[POSTER] 主页面 cookie 获取失败: {e}")

    page = 1
    while True:
        try:
            url = ANNOUNCEMENT_URL.format(page=page)
            resp = session.get(url, headers=ANNOUNCEMENT_HEADERS, timeout=15)
            if resp.status_code != 200:
                print(f"[POSTER] 公告页 {page} 请求失败: HTTP {resp.status_code}")
                if page == 1:
                    alert.send_source_alert(
                        "同花顺公告", f"HTTP {resp.status_code}", date8
                    )
                break
            announcements = _parse_announcements_from_html(resp.text)
            if not announcements:
                print(f"[POSTER] 公告页 {page} 无数据，停止")
                break
            # 过滤日期范围
            start_dt = datetime.strptime(start_date, "%Y-%m-%d")
            end_dt = datetime.strptime(end_date, "%Y-%m-%d")
            for ann in announcements:
                ann_dt = datetime.strptime(ann["日期"], "%Y-%m-%d")
                if start_dt < ann_dt <= end_dt:
                    all_announcements.append(ann)
            dates_in_page = [a["日期"] for a in announcements]
            min_date = min(dates_in_page)
            max_date = max(dates_in_page)
            print(f"[POSTER] 公告页 {page}: {len(announcements)} 条, {min_date}~{max_date}")
            if min_date <= start_date:
                print(f"[POSTER] 已覆盖到倒数第二个交易日，停止翻页")
                break
            page += 1
            time.sleep(1)
        except Exception as e:
            print(f"[POSTER] 公告页 {page} 爬取异常: {e}")
            break
    return all_announcements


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
    announcements = _crawl_announcements(second_last, today_str, date8)
    print(f"[POSTER] 共爬取 {len(announcements)} 条公告")

    # 写 CSV
    csv_path = os.path.join(poster_dir, f"{date8}_poster.csv")
    with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=["日期", "股票代码", "股票名称", "最新价", "涨跌幅", "公告标题", "公告链接"],
        )
        writer.writeheader()
        for ann in announcements:
            writer.writerow(ann)
    print(f"[POSTER] CSV 已保存: {csv_path}")

    if not announcements:
        print("[POSTER] 无公告数据（仅写表头）")
    else:
        print(f"[POSTER] === 公告爬取完成: {len(announcements)} 条 ===")

    return announcements
