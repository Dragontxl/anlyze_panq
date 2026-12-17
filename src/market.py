"""上一交易日收盘数据与亚太市场开盘行情（东方财富公开接口 + 收盘分析文档）。"""
import time

import requests

import config

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0 Safari/537.36"}

INDEX_LIST = [
    ("1.000001", "上证指数"),
    ("0.399001", "深证成指"),
    ("0.399006", "创业板指"),
]

# 隔夜美股三大指数（东财 secid：100.DJIA=道指、100.NDX=纳指、100.SPX=标普500）
US_INDEX_LIST = [
    ("100.DJIA", "道指"),
    ("100.NDX", "纳指"),
    ("100.SPX", "标普500"),
]

ASIA_LIST = [
    ("100.N225", "日经225"),
    ("100.KS11", "韩国KOSPI"),
]

def _get(url: str, params=None, timeout=20, retries=3):
    last = None
    for i in range(retries):
        try:
            return requests.get(url, params=params, headers=HEADERS, verify=False, timeout=timeout)
        except Exception as e:  # noqa: BLE001
            last = e
            if i + 1 < retries:
                time.sleep(1 + i)
    raise last


def fetch_prev_shpan(prev_day: str) -> str:
    """获取上一交易日收盘分析全文（失败返回空串）。"""
    url = config.SHPAN_URL_TEMPLATE.format(date8=prev_day)
    try:
        r = _get(url, timeout=30)
        if r.status_code != 200:
            print(f"[MARKET] 收盘分析 {prev_day} 不存在 (HTTP {r.status_code})")
            return ""
        text = r.text
        print(f"[MARKET] 收盘分析 {prev_day} 获取成功: {len(text)} 字符")
        return text
    except Exception as e:  # noqa: BLE001
        print(f"[MARKET] 收盘分析 {prev_day} 抓取失败: {e}")
        return ""


def fetch_prev_indices(prev_day: str) -> list:
    """获取指数在 prev_day 的收盘数据（东财日K，失败返回空列表）。"""
    url = "http://push2his.eastmoney.com/api/qt/stock/kline/get"
    out = []
    want = f"{prev_day[:4]}-{prev_day[4:6]}-{prev_day[6:]}"
    for secid, name in INDEX_LIST:
        try:
            r = _get(url, params={
                "secid": secid,
                "fields1": "f1,f2,f3,f4,f5,f6",
                "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
                "klt": 101, "fqt": 0, "end": "20500101", "lmt": 10,
            }, timeout=15)
            klines = (r.json().get("data") or {}).get("klines") or []
            row = next((k for k in klines if k.startswith(want)), None)
            if not row:
                continue
            p = row.split(",")
            out.append({
                "name": name,
                "date": p[0],
                "open": float(p[1]),
                "close": float(p[2]),
                "high": float(p[3]),
                "low": float(p[4]),
                "amount": float(p[6]),
                "pct": float(p[8]),
            })
        except Exception as e:  # noqa: BLE001
            print(f"[MARKET] {name} 日K获取失败: {e}")
    return out


def fetch_prev_us_indices(prev_day: str) -> list:
    """获取隔夜美股三大指数在 prev_day 的收盘数据（东财日K，失败返回空列表）。

    美股夜盘在北京时间次日凌晨收盘，其交易日历与 A 股基本对齐（prev_day 即隔夜交易日）；
    遇美股休市则当日无 K 线，自动跳过，不阻塞其它数据。
    """
    url = "http://push2his.eastmoney.com/api/qt/stock/kline/get"
    out = []
    want = f"{prev_day[:4]}-{prev_day[4:6]}-{prev_day[6:]}"
    for secid, name in US_INDEX_LIST:
        try:
            r = _get(url, params={
                "secid": secid,
                "fields1": "f1,f2,f3,f4,f5,f6",
                "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
                "klt": 101, "fqt": 0, "end": "20500101", "lmt": 10,
            }, timeout=15)
            klines = (r.json().get("data") or {}).get("klines") or []
            row = next((k for k in klines if k.startswith(want)), None)
            if not row:
                continue
            p = row.split(",")
            out.append({
                "name": name,
                "date": p[0],
                "open": float(p[1]),
                "close": float(p[2]),
                "high": float(p[3]),
                "low": float(p[4]),
                "amount": float(p[6]),
                "pct": float(p[8]),
            })
        except Exception as e:  # noqa: BLE001
            print(f"[MARKET] 美股{name}日K获取失败: {e}")
    return out


def fetch_asia_open() -> list:
    """获取亚太市场实时（开盘）行情。

    东财接口偶发返回 HTML 拦截页（JSON 解析报 ValueError），此时换协议/域名重试，
    否则第四段会因缺数据而写成"海外股指暂无显著异动"这种无依据断言。
    """
    urls = [
        "http://push2.eastmoney.com/api/qt/stock/get",
        "https://push2.eastmoney.com/api/qt/stock/get",
        "http://push2his.eastmoney.com/api/qt/stock/get",
    ]
    out = []
    for secid, name in ASIA_LIST:
        d = None
        for url in urls:
            for attempt in range(2):
                try:
                    r = _get(url, params={"secid": secid, "fields": "f43,f46,f57,f58,f60,f169,f170"}, timeout=15)
                    body = r.json()
                    d = (body.get("data") if isinstance(body, dict) else None) or {}
                    break
                except Exception as e:  # noqa: BLE001
                    print(f"[MARKET] {name} 实时行情失败({url} 第{attempt + 1}次): {e}", flush=True)
                    time.sleep(1 + attempt)
            if d and d.get("f43"):
                break
        if not (d and d.get("f43")):
            print(f"[MARKET] {name} 实时行情最终获取失败", flush=True)
            continue
        out.append({
            "name": d.get("f58") or name,
            "price": d["f43"] / 100,
            "open": (d.get("f46") or 0) / 100,
            "prev_close": (d.get("f60") or 0) / 100,
            "chg": (d.get("f169") or 0) / 100,
            "pct": (d.get("f170") or 0) / 100,
        })
    return out


def _format(indices: list, asia: list, shpan: str, us: list = None) -> str:
    lines = []
    if indices:
        d = indices[0]["date"]
        lines.append(f"上一交易日（{d}）指数收盘：")
        for it in indices:
            lines.append(
                f"- {it['name']}：收{it['close']:.2f}，涨跌幅{it['pct']:+.2f}%，"
                f"成交额{it['amount'] / 1e8:.0f}亿元，开{it['open']:.2f}、高{it['high']:.2f}、低{it['low']:.2f}"
            )
    if us:
        d = us[0]["date"]
        lines.append("")
        lines.append(f"隔夜美股（{d}）收盘：")
        for it in us:
            lines.append(f"- {it['name']}：收{it['close']:.2f}，涨跌幅{it['pct']:+.2f}%")
    if shpan:
        lines.append("")
        lines.append("上一交易日收盘分析要点：")
        lines.append(shpan[: config.SHPAN_CHARS].strip())
    if asia:
        lines.append("")
        lines.append("亚太市场今日开盘（实时）：")
        for it in asia:
            lines.append(
                f"- {it['name']}：现价{it['price']:.2f}，涨跌幅{it['pct']:+.2f}%，"
                f"今开{it['open']:.2f}，昨收{it['prev_close']:.2f}"
            )
    return "\n".join(lines)


def run(prev_day: str) -> dict:
    shpan = fetch_prev_shpan(prev_day) if prev_day else ""
    indices = fetch_prev_indices(prev_day) if prev_day else []
    us = fetch_prev_us_indices(prev_day) if prev_day else []
    asia = fetch_asia_open()
    text = _format(indices, asia, shpan, us)
    if text:
        print(f"[MARKET] 行情数据块已生成: {len(text)} 字符")
    else:
        print("[MARKET] 行情数据为空（上一交易日无收盘数据）")
    return {"shpan": shpan, "indices": indices, "us": us, "asia": asia, "text": text}