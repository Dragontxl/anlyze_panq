"""生成盘前纪要：依据去重新闻 + 板块梯队 + 模板，调用 Agnes 生成 analyz_panq.txt。"""
import os
import re

import agnes
import boards
import config
import date_utils


def _read_template() -> str:
    with open(config.EXAMPLE_TEMPLATE, "r", encoding="utf-8") as f:
        return f.read()


def _build_news_text(events: list) -> str:
    # Gemini 1M 上下文，放宽上限：最多取前 400 条，单条正文 3000 字
    events = events[:400]
    lines = []
    for i, e in enumerate(events, 1):
        detail = (e.get("detail") or e.get("summary") or "")[:3000]
        lines.append(f"【事件{i}】信源:{e.get('source','')} | 标题:{e.get('title','')}\n{detail}")
    return "\n\n".join(lines)


def run(events: list, board_records: list, date8: str, out_dir: str) -> str:
    os.makedirs(out_dir, exist_ok=True)
    template = _read_template()
    news_text = _build_news_text(events)
    cn_date = date_utils.cn_date_from_8(date8)

    # 按新闻筛选相关板块个股，降低 token 量
    relevant = boards.filter_by_news(board_records, news_text)
    import json
    boards_json = json.dumps(relevant, ensure_ascii=False, indent=2)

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

# 分类与标注要求
- 领域标签：宏观经济、行业政策、国际市场、公司个股、商品价格、国际股市等。
- 影响指数：重大利好 / 一般利好 / 中性 / 一般利空 / 重大利空。
- 影响范围：大盘整体 / 特定板块 / 单一个股。对特定板块利好时，仅结合「板块梯队数据」给出板块中容易大涨（尤其涨停）的个股；若梯队数据中无相关个股，则不列个股（严禁自行补充或联网检索）。
- 亚洲其他市场强制写入：若新闻中包含日本股市、韩国股市等亚洲其他市场（尤其开盘表现、涨跌、重要异动），必须写入「国际市场与商品」部分，不得省略。
- 近期表现列强制带日期：格式必须为「X天X板（M/D）」，日期取自板块梯队数据的 trade_date 字段（YYYYMMDD 转为 M/D，如 20260827 → 8/27）。同一只个股即使多日涨停，也只列最近一次涨停的信息，不重复列举历史涨停日。

# 模板示例（严格参照其结构与风格，仅参考版式，不要照搬其日期与内容）
{template}

# 板块梯队数据（JSON，含近 20 交易日活跃涨停个股，供你关联个股使用）
{boards_json}

# 去重新闻（已跨源去重，每条标注首个信源）
{news_text}

请直接输出完整纪要正文（必须以「{cn_date} A股盘前纪要」作为首行标题）。"""

    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]
    text = agnes.agnes_chat(messages, temperature=0.3, max_tokens=65500, retries=3)

    # 强制规范化标题日期：无论模型输出何种日期，统一为运行日
    text = re.sub(
        r"\d{1,2}月\d{1,2}日\s*A股盘前纪要",
        f"{cn_date} A股盘前纪要",
        text,
    )

    out_path = os.path.join(out_dir, f"{date8}_analyz_panq.txt")
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(text)
    print(f"[GEN] 纪要已生成: {out_path} ({len(text)} 字符)")
    return out_path
