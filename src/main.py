"""主流程编排：日期校验 → 多源抓取 → 去重 → 板块合并 → 公告爬取 → 生成纪要 → 上传 R2。"""
import os
import sys
import traceback

import config
import date_utils
import fetch
import dedup
import boards
import market
import poster
import generate
import yd_reason
import r2_client
import alert
import wecom


def _wecom_success(cn_date_val: str, news_count: int, poster_count: int, r2_panq_key: str, r2_poster_key: str) -> None:
    """成功推送：运行摘要 + R2 预签名链接。"""
    lines = [
        f"✅ 盘前纪要已生成 · {cn_date_val}",
        f"新闻事件: {news_count} 条",
        f"公告: {poster_count} 条",
    ]
    if r2_poster_key:
        lines.append(f"[查看公告 CSV]({r2_client.presigned_url(r2_poster_key)})")
    lines.append(f"[查看纪要]({r2_client.presigned_url(r2_panq_key)})")
    wecom.send("\n".join(lines))


def _wecom_failure(cn_date_val: str, err: str) -> None:
    """失败推送。"""
    wecom.send(
        f"❌ 盘前纪要生成失败 · {cn_date_val}\n"
        f"错误: {err[:200]}"
    )



def _upload_dir(local_dir: str, r2_prefix: str):
    for root, _, files in os.walk(local_dir):
        for fn in files:
            local_path = os.path.join(root, fn)
            rel = os.path.relpath(local_path, local_dir).replace(os.sep, "/")
            r2_client.upload_file(local_path, f"{r2_prefix}{rel}")


def main():
    date8_val = date_utils.date8()
    cn_date_val = date_utils.cn_date()
    print(f"==== 盘前纪要生成 运行日期: {date8_val} ({cn_date_val}) ====")

    base = config.WORKSPACE_ROOT
    raw_dir = os.path.join(base, "pqian", "raw", date8_val)
    dedup_dir = os.path.join(base, "pqian", "dedup", date8_val)
    boards_dir = os.path.join(base, "boardstidui")
    poster_dir = os.path.join(base, "poster")
    out_dir = os.path.join(base, "pqian")
    os.makedirs(raw_dir, exist_ok=True)
    os.makedirs(dedup_dir, exist_ok=True)
    os.makedirs(boards_dir, exist_ok=True)
    os.makedirs(poster_dir, exist_ok=True)
    os.makedirs(out_dir, exist_ok=True)

    # ⓪ 交易日历（R2 boardstidui 文件日期）→ 上一交易日，用于新闻时间窗 [上一交易日15:00, now]
    trade_dates = boards.list_trade_dates()
    prev_day = date_utils.prev_trade_date(date8_val, trade_dates)
    print(f"[MAIN] 新闻时间窗起点: {prev_day} 15:00")

    # ⓪.5 上一交易日收盘数据 + 亚太市场开盘行情（大势与宏观/国际市场唯一数据源）
    market_data = market.run(prev_day)
    if market_data["text"]:
        with open(os.path.join(raw_dir, "market_prev.txt"), "w", encoding="utf-8") as f:
            f.write(market_data["text"])

    # ① 多源抓取（东方财富早餐存在性 = 交易日判定）
    fetch_result = fetch.run(date8_val, cn_date_val, raw_dir, force=config.FORCE_RUN,
                             prev_trade_date=prev_day)
    if not fetch_result.get("breakfast_found"):
        if config.FORCE_RUN:
            print(f"[MAIN] 未找到「东方财富财经早餐 {cn_date_val}」，但 FORCE_RUN 已启用，强制继续全流程。")
        else:
            print(f"[MAIN] 未找到「东方财富财经早餐 {cn_date_val}」，判定为非交易日，正常退出。")
            return 0
    # 上传原始抓取
    _upload_dir(raw_dir, f"{config.PQIAN_PREFIX}raw/{date8_val}/")

    # ② 跨源去重
    events = dedup.run(fetch_result, date8_val, dedup_dir, prev_trade_date=prev_day)
    r2_client.upload_file(
        os.path.join(dedup_dir, "news_dedup.json"),
        f"{config.PQIAN_PREFIX}dedup/{date8_val}/news_dedup.json",
    )

    # ③ 板块梯队合并（R2 列举 + 合并 + 上传）
    records = boards.run(date8_val, boards_dir)

    # ③.5 公告爬取（独立存储，不进纪要）
    poster_data = poster.run(date8_val, cn_date_val, poster_dir)
    if poster_data:
        r2_client.upload_file(
            os.path.join(poster_dir, f"{date8_val}_poster.csv"),
            f"poster/{date8_val}_poster.csv",
        )

    # ④ 生成纪要（含异动原因库构建的强关联个股池）
    yd_rows = yd_reason.load()
    events_ld = (fetch_result.get("events") or {}).get("limit_down") or []
    out_path = generate.run(
        events, records, date8_val, out_dir,
        yd_rows=yd_rows, poster_data=poster_data, events_limit_down=events_ld,
        prev_trade_date=prev_day, market_text=market_data["text"],
    )
    r2_client.upload_file(out_path, f"{config.PQIAN_PREFIX}{date8_val}_analyz_panq.txt")

    print(f"==== 完成：{out_path} ====")
    r2_poster_key = f"poster/{date8_val}_poster.csv" if poster_data else ""
    _wecom_success(
        cn_date_val, len(events), len(poster_data or []),
        f"{config.PQIAN_PREFIX}{date8_val}_analyz_panq.txt", r2_poster_key,
    )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        alert.send_fatal_alert(str(e), date_utils.date8())
        _wecom_failure(date_utils.cn_date(), str(e))
        sys.exit(1)
