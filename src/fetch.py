"""多源财经资讯抓取：东方财富早餐 / 财联社早报 / 第一财经盘前必读 / 同花顺早盘 / 同花顺7×24。"""
import csv
import json
import os
import re
import time

import requests
from bs4 import BeautifulSoup

try:
    import trafilatura
except Exception:  # noqa: BLE001
    trafilatura = None

import config
import date_utils
import alert

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9",
}

THS_HEADERS = dict(HEADERS)
THS_HEADERS.update({
    "Accept": "*/*",
    "Referer": "https://news.10jqka.com.cn/realtimenews.html",
    "X-Requested-With": "XMLHttpRequest",
    "Host": "news.10jqka.com.cn",
})
# 参考 Go 版同花顺 cookie（如失效需替换）
THS_COOKIE = (
    "_ga=GA1.1.1883804217.1713613833; "
    "Hm_lvt_69929b9dce4c22a060bd22d703b2a280=1771148447; "
    "v=A_pU3fQfR-y1N8uAoteMNRctSysYq36N8C_yKQTzpg1Y95Sf7DvOlcC_QjHX"
)


def _get(url: str, headers=None, params=None, retries=3, timeout=15) -> requests.Response:
    headers = headers or HEADERS
    last = None
    for i in range(1, retries + 1):
        try:
            r = requests.get(url, headers=headers, params=params, timeout=timeout)
            return r
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(2 * i)
    raise RuntimeError(f"请求失败 {url}: {last}")


def _docx_to_text(data: bytes) -> str:
    """从 docx 字节流提取纯文本（按段落拼接，段落间换行）。"""
    try:
        from zipfile import ZipFile
        import io
        with ZipFile(io.BytesIO(data)) as z:
            xml = z.read("word/document.xml").decode("utf-8", "ignore")
    except Exception as e:  # noqa: BLE001
        print(f"[FETCH] docx 读取失败: {e}")
        return ""
    paras = re.findall(r"<w:p[ >].*?</w:p>", xml, re.S)
    lines = []
    for p in paras:
        texts = re.findall(r"<w:t[^>]*>(.*?)</w:t>", p, re.S)
        line = "".join(texts).strip()
        if line:
            lines.append(line)
    return "\n".join(lines)


def _extract_limit_down(text: str) -> list:
    """从 events 文本中提取跌停/触及跌停个股片段。

    每行含多条记录（按「；」分隔，多带板块与个股），只保留含「跌停」的片段，
    返回如「|机器人|正裕工业触及跌停，13:20封跌停」的条目；无跌停返回 []。
    """
    if not text:
        return []
    out, seen = [], set()
    for line in text.splitlines():
        for seg in line.split("；"):
            seg = seg.strip()
            if "跌停" not in seg or not seg:
                continue
            # 去重（同一时刻多板块合并行可能重复出现同只股）
            if seg not in seen:
                seen.add(seg)
                out.append(seg)
    return out


def fetch_prev_events(date8: str) -> dict:
    """从公开 URL 抓取上一交易日 events docx，返回 {"date8":.., "text":.., "limit_down":[...]}。

    从 date8 前 1 天起依次往前尝试（最多 EVENTS_LOOKBACK_DAYS 天），命中即停；
    全部失败或不含跌停则原样返回（默认空值），不阻断主流程。
    """
    from datetime import datetime, timedelta as _td
    cur = datetime.strptime(date8, "%Y%m%d")
    for days in range(1, config.EVENTS_LOOKBACK_DAYS + 1):
        d = (cur - _td(days=days)).strftime("%Y%m%d")
        url = config.EVENTS_URL_TEMPLATE.format(date8=d)
        try:
            r = _get(url, timeout=15)
            if r.status_code != 200:
                print(f"[FETCH] events {d} 不存在 (HTTP {r.status_code})，继续往前")
                continue
            text = _docx_to_text(r.content)
            lds = _extract_limit_down(text)
            print(f"[FETCH] events {d} 获取成功: 文本 {len(text)} 字符，跌停条目 {len(lds)} 条")
            return {"date8": d, "text": text, "limit_down": lds}
        except Exception as e:  # noqa: BLE001
            print(f"[FETCH] events {d} 抓取失败: {e}")
    return {"date8": "", "text": "", "limit_down": []}


def extract_article(url: str) -> str:
    """抽取网页正文，优先 trafilatura，回退 BeautifulSoup。"""
    try:
        html = _get(url).text
    except Exception as e:  # noqa: BLE001
        return f"[抓取失败] {e}"

    text = ""
    if trafilatura is not None:
        try:
            text = trafilatura.extract(html, include_comments=False) or ""
        except Exception:  # noqa: BLE001
            text = ""
    if len(text) < 200:
        try:
            soup = BeautifulSoup(html, "html.parser")
            for tag in soup(["script", "style", "nav", "footer", "header", "aside"]):
                tag.decompose()
            article = soup.find("article")
            nodes = article.find_all("p") if article else soup.find_all("p")
            text = "\n".join(p.get_text(strip=True) for p in nodes if p.get_text(strip=True))
        except Exception:  # noqa: BLE001
            text = ""
    return text.strip()


def _find_first_link_with_keyword(url: str, keyword: str):
    """在列表页中找首个标题含 keyword 的 <a>，返回 (title, href)。"""
    html = _get(url).text
    soup = BeautifulSoup(html, "html.parser")
    for a in soup.find_all("a"):
        txt = a.get_text(strip=True)
        if keyword in txt and a.get("href"):
            href = a["href"]
            if href.startswith("//"):
                href = "https:" + href
            elif href.startswith("/"):
                from urllib.parse import urljoin
                href = urljoin(url, href)
            return txt, href
    return None


# 东方财富「财经早餐」栏目（czpnc）列表由 JS 动态加载，静态页抓不到标题，
# 改为直连其数据接口（栏目 ID=1207）。返回 JSONP。
_EASTMONEY_BREAKFAST_API = (
    "https://np-listapi.eastmoney.com/comm/web/getNewsByColumns"
    "?client=web&biz=web_news_col&column=1207&order=1&needInteractData=0"
    "&page_index=1&page_size=30&req_trace={trace}&"
    "fields=code,showTime,title,mediaName,summary,image,url,uniqueUrl,Np_dst"
    "&types=1,20&callback=_emcb"
)
_EASTMONEY_BREAKFAST_HEADERS = dict(HEADERS)
_EASTMONEY_BREAKFAST_HEADERS.update({"Referer": "https://stock.eastmoney.com/a/czpnc.html"})


def find_eastmoney_breakfast(cn_date: str):
    """东方财富财经早餐存在性校验 + 定位正文链接（走列表数据接口）。"""
    import uuid

    api = _EASTMONEY_BREAKFAST_API.format(trace=uuid.uuid4())
    try:
        resp = _get(api, headers=_EASTMONEY_BREAKFAST_HEADERS)
        text = resp.text.strip()
        if text.startswith("_emcb("):
            text = text[6:]
        if text.endswith(");"):
            text = text[:-2]
        elif text.endswith(")"):
            text = text[:-1]
        data = json.loads(text)
        items = (data.get("data") or {}).get("list", []) or []
    except Exception as e:  # noqa: BLE001
        print(f"[FETCH] 东方财富早餐接口解析失败: {e}")
        return None

    target = f"东方财富财经早餐 {cn_date}"
    for it in items:
        title = it.get("title", "") or ""
        if target in title:
            href = it.get("url") or it.get("uniqueUrl") or ""
            if href.startswith("//"):
                href = "https:" + href
            elif href.startswith("/"):
                from urllib.parse import urljoin
                href = urljoin(api, href)
            return title, href
    return None


def fetch_eastmoney(cn_date: str):
    """返回 (标题, 正文)；不存在返回 (None, None)。"""
    found = find_eastmoney_breakfast(cn_date)
    if not found:
        return None, None
    title, url = found
    return title, extract_article(url)


def fetch_cls(max_retries: int = 3, retry_wait: int = 60):
    """财联社【早报】可能略晚于东方财富早餐发布，故未在页面出现时重试。

    返回正文字符串；始终未取到返回 None（调用方可将其视作可选源跳过）。
    """
    url = "https://www.cls.cn/subject/1151"
    for attempt in range(1, max_retries + 1):
        try:
            found = _find_first_link_with_keyword(url, "【早报】")
        except Exception as e:  # noqa: BLE001
            print(f"[FETCH] 财联社早报列表请求失败(第{attempt}次): {e}")
            found = None
        if found:
            title, link = found
            text = extract_article(link)
            if text:
                print(f"[FETCH] 财联社早报获取成功: {len(text)} 字符 ({title})")
                return text
            print(f"[FETCH] 财联社早报链接已定位但正文为空(第{attempt}次)，将重试")
        else:
            print(f"[FETCH] 财联社早报链接未找到(第{attempt}次)")
        if attempt < max_retries:
            time.sleep(retry_wait)
    return None


def fetch_yicai():
    url = "https://www.yicai.com/news/"
    found = _find_first_link_with_keyword(url, "盘前必读")
    if not found:
        return None
    title, link = found
    return extract_article(link)


def fetch_ths_zaopan():
    url = "https://stock.10jqka.com.cn/zaopan/"
    return extract_article(url)


def extract_gonggao(text: str) -> list:
    """从同花顺早盘文本中提取【公司公告】表格，返回 [{"公司名称":.., "事项":..}, ...]。

    表格形如：
        【公司公告】
        | 公司名称 | 事项 |
        |---|---|
        | 新易盛 | 2026年上半年净利润75.29亿元，同比增长90.98% |
    """
    if not text:
        return []
    rows = []
    in_section = False
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("【") and s.endswith("】"):
            if "公司公告" in s:
                in_section = True
                continue
            if in_section:
                break
            continue
        if not in_section or not s.startswith("|"):
            continue
        cells = [c.strip() for c in s.strip("|").split("|")]
        cells = [c for c in cells if c != ""]
        if len(cells) < 2:
            continue
        if cells[0] == "公司名称":  # 表头
            continue
        if all(ch in "-: " for ch in "".join(cells)):  # 分隔行 |---|---|
            continue
        rows.append({"公司名称": cells[0], "事项": cells[1]})
    return rows


def fetch_ths_7x24(start_ts: int) -> list:
    """抓取 start_ts 起的同花顺7×24快讯；失败则邮件告警并返回空列表。"""
    items = []
    try:
        for page in range(1, config.THS_7X24_MAX_PAGES + 1):
            params = {
                "page": page,
                "tag": "",
                "track": "website",
                "pagesize": config.THS_7X24_PAGE_SIZE,
            }
            r = _get(config.THS_7X24_URL, headers=THS_HEADERS, params=params, timeout=15)
            if r.status_code != 200:
                raise RuntimeError(f"HTTP {r.status_code}")
            data = r.json()
            if data.get("code") != "200":
                raise RuntimeError(f"接口返回 code={data.get('code')} msg={data.get('msg')}")
            lst = data.get("data", {}).get("list", [])
            if not lst:
                break
            stop = False
            for it in lst:
                try:
                    ctime = int(it.get("ctime", "0"))
                except Exception:  # noqa: BLE001
                    ctime = 0
                if ctime < start_ts:
                    stop = True
                    break
                items.append({
                    "title": it.get("title", ""),
                    "ctime": ctime,
                    "digest": it.get("digest", ""),
                    "url": it.get("url", ""),
                    "stock": it.get("stock", []),
                })
            if stop:
                break
            time.sleep(1)
    except Exception as e:  # noqa: BLE001
        # 失效告警（不在纪要标注）
        alert.send_source_alert("同花顺7×24", str(e), date_utils.date8())
        return []
    return items


def run(date8: str, cn_date: str, raw_dir: str, force: bool = False,
        prev_trade_date: str = None) -> dict:
    """执行全部抓取，原始内容落盘 raw_dir，返回各源文本/数据。

    force=True 时，即便未找到东方财富早餐（非交易日）也强制抓取其余源，
    用于本地/手动调试完整流水线。
    prev_trade_date: 上一交易日 YYYYMMDD；新闻起始时间取其 15:00（收盘）。
    """
    os.makedirs(raw_dir, exist_ok=True)
    result = {}

    # 1) 东方财富财经早餐（兼作交易日判定）
    title, text = fetch_eastmoney(cn_date)
    result["breakfast_found"] = title is not None
    if title is not None:
        result["eastmoney"] = text or ""
        with open(os.path.join(raw_dir, "eastmoney.txt"), "w", encoding="utf-8") as f:
            f.write(f"# {title}\n\n{text}")
    else:
        print("[FETCH] 未找到东方财富财经早餐（非交易日或尚未发布）。")
        if not force:
            print("[FETCH] 非 FORCE_RUN，跳过其余源抓取。")
            return result

    # 1.5) 上一交易日 events 文档（昨日调整/跌停数据源；失败不阻断）
    try:
        events = fetch_prev_events(date8)
        result["events"] = events
        if events["text"]:
            with open(os.path.join(raw_dir, "prev_events.txt"), "w", encoding="utf-8") as f:
                f.write(events["text"])
    except Exception as e:  # noqa: BLE001
        print(f"[FETCH] events 文档抓取流程失败: {e}")
        result["events"] = {"date8": "", "text": "", "limit_down": []}

    # 2) 财联社【早报】
    try:
        cls = fetch_cls()
        result["cls"] = cls or ""
        with open(os.path.join(raw_dir, "cls.txt"), "w", encoding="utf-8") as f:
            f.write(cls or "")
    except Exception as e:  # noqa: BLE001
        alert.send_source_alert("财联社早报", str(e), date8)
        result["cls"] = ""

    # 3) 第一财经盘前必读
    try:
        yicai = fetch_yicai()
        result["yicai"] = yicai or ""
        with open(os.path.join(raw_dir, "yicai.txt"), "w", encoding="utf-8") as f:
            f.write(yicai or "")
    except Exception as e:  # noqa: BLE001
        alert.send_source_alert("第一财经盘前必读", str(e), date8)
        result["yicai"] = ""

    # 4) 同花顺早盘
    try:
        zaopan = fetch_ths_zaopan()
        result["ths_zaopan"] = zaopan or ""
        with open(os.path.join(raw_dir, "ths_zaopan.txt"), "w", encoding="utf-8") as f:
            f.write(zaopan or "")
    except Exception as e:  # noqa: BLE001
        alert.send_source_alert("同花顺早盘", str(e), date8)
        result["ths_zaopan"] = ""
    else:
        # 公司公告（与 ths_zaopan.txt 同目录）：gonggao.json 供其它模块读取，gonggao.csv 供人工查看
        try:
            gonggao = extract_gonggao(result.get("ths_zaopan", ""))
            if gonggao:
                json_path = os.path.join(raw_dir, "gonggao.json")
                with open(json_path, "w", encoding="utf-8") as f:
                    json.dump(gonggao, f, ensure_ascii=False, indent=2)
                csv_path = os.path.join(raw_dir, "gonggao.csv")
                with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
                    w = csv.writer(f)
                    w.writerow(["公司名称", "事项"])
                    for row in gonggao:
                        w.writerow([row["公司名称"], row["事项"]])
                print(f"[FETCH] 公司公告生成成功: {len(gonggao)} 条 -> {json_path} / {csv_path}")
        except Exception as e:  # noqa: BLE001
            print(f"[FETCH] 公司公告生成失败: {e}")

    # 5) 同花顺 7×24（上一交易日 15:00 起）
    if prev_trade_date:
        start_ts = date_utils.ts_at_1500(prev_trade_date)
        print(f"[FETCH] 7×24 起始时间: {prev_trade_date} 15:00")
    else:
        start_ts = date_utils.today_start_ts()
    ths_7x24 = fetch_ths_7x24(start_ts)
    result["ths_7x24"] = ths_7x24
    with open(os.path.join(raw_dir, "ths_7x24.json"), "w", encoding="utf-8") as f:
        json.dump(ths_7x24, f, ensure_ascii=False, indent=2)

    return result
