"""上一交易日收盘数据与亚太市场开盘行情（东方财富公开接口 + 收盘分析文档）。"""
import datetime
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
# 日韩交易所均为北京时间 08:00 开盘（东京/首尔 09:00，UTC+9）；用于判断行情快照是否为「今日开盘后」的实时行情
ASIA_OPEN_BJ_HOUR = 8
_BJ_TZ = datetime.timezone(datetime.timedelta(hours=8))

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
    """获取亚太市场实时（开盘）行情，并校验行情快照时间是否为今日开盘后。

    东财接口偶发返回 HTML 拦截页（JSON 解析报 ValueError），此时换协议/域名重试，
    否则第四段会因缺数据而写成"海外股指暂无显著异动"这种无依据断言。

    东财实时接口在休市日不会报错，而是继续返回上一交易日收盘的快照（f86 停留在上一交易日
    收盘时间）；若不校验 f86，休市日就会把昨日收盘数据当成「今日开盘（实时）」写入第四段。
    这里按北京时间判断：
      - f86 是今天且不早于 08:00 → live（今日开盘实时行情）
      - 当前早于 08:00 → preopen（尚未开盘，最新行情为上一交易日收盘）
      - 其余（f86 不是今天/早于今日 08:00）→ closed（今日休市，最新行情为上一交易日收盘）
    """
    now_bj = datetime.datetime.now(_BJ_TZ)
    open_bj = now_bj.replace(hour=ASIA_OPEN_BJ_HOUR, minute=0, second=0, microsecond=0)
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
                    r = _get(url, params={"secid": secid, "fields": "f43,f46,f57,f58,f60,f86,f169,f170"}, timeout=15)
                    body = r.json()
                    d = (body.get("data") if isinstance(body, dict) else None) or {}
                    break
                except Exception as e:  # noqa: BLE001
                    print(f"[MARKET] {name} 实时行情失败({url} 第{attempt + 1}次): {e}", flush=True)
                    time.sleep(1 + attempt)
            if d and d.get("f43"):
                break
        if not (d and isinstance(d.get("f43"), (int, float))):
            print(f"[MARKET] {name} 实时行情最终获取失败", flush=True)
            continue
        quote_dt = None
        try:
            if d.get("f86"):
                quote_dt = datetime.datetime.fromtimestamp(int(d["f86"]), tz=_BJ_TZ)
        except Exception:  # noqa: BLE001
            quote_dt = None
        if quote_dt is not None and quote_dt.date() == now_bj.date() and quote_dt >= open_bj:
            status = "live"
        elif now_bj < open_bj:
            status = "preopen"
        else:
            status = "closed"
        if status != "live":
            qtxt = quote_dt.strftime("%Y-%m-%d %H:%M") if quote_dt else "未知"
            print(
                f"[MARKET] {name} 行情快照时间 {qtxt}（北京时间），非今日开盘后行情 → "
                f"{'今日休市' if status == 'closed' else '尚未开盘'}，不写成今日开盘走势",
                flush=True,
            )
        out.append({
            "name": d.get("f58") or name,
            "status": status,
            "quote_date": quote_dt.strftime("%Y-%m-%d") if quote_dt else "",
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
    live = [it for it in (asia or []) if (it.get("status") or "live") == "live"]
    halted = [it for it in (asia or []) if (it.get("status") or "live") != "live"]
    if live:
        lines.append("")
        lines.append("亚太市场今日开盘（实时）：")
        for it in live:
            lines.append(
                f"- {it['name']}：现价{it['price']:.2f}，涨跌幅{it['pct']:+.2f}%，"
                f"今开{it['open']:.2f}，昨收{it['prev_close']:.2f}"
            )
    for st, head in (
        ("closed", "日韩股市今日休市（非今日实时行情，以下仅为上一交易日收盘数据，不得写成今日开盘或今日走势）："),
        ("preopen", "日韩股市尚未开盘（以下仅为上一交易日收盘数据，不得写成今日开盘或今日走势）："),
    ):
        group = [it for it in halted if it.get("status") == st]
        if not group:
            continue
        lines.append("")
        lines.append(head)
        for it in group:
            qd = it.get("quote_date") or ""
            md = f"{int(qd[5:7])}/{int(qd[8:10])} " if len(qd) == 10 else ""
            lines.append(
                f"- {it['name']}：今日{'休市' if st == 'closed' else '尚未开盘'}，"
                f"最新行情为 {md}收盘 {it['price']:.2f}，涨跌幅{it['pct']:+.2f}%"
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