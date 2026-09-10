"""主流程编排：日期校验 → 多源抓取 → 去重 → 板块合并 → 公告爬取 → 生成纪要 → 上传 R2。"""
import os
import sys
import traceback

import config
import date_utils
import fetch
import dedup
import boards
import poster
import generate
import yd_reason
import r2_client
import alert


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

    # ① 多源抓取（东方财富早餐存在性 = 交易日判定）
    fetch_result = fetch.run(date8_val, cn_date_val, raw_dir, force=config.FORCE_RUN)
    if not fetch_result.get("breakfast_found"):
        if config.FORCE_RUN:
            print(f"[MAIN] 未找到「东方财富财经早餐 {cn_date_val}」，但 FORCE_RUN 已启用，强制继续全流程。")
        else:
            print(f"[MAIN] 未找到「东方财富财经早餐 {cn_date_val}」，判定为非交易日，正常退出。")
            return 0
    # 上传原始抓取
    _upload_dir(raw_dir, f"{config.PQIAN_PREFIX}raw/{date8_val}/")

    # ② 跨源去重
    events = dedup.run(fetch_result, date8_val, dedup_dir)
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
    out_path = generate.run(events, records, date8_val, out_dir, yd_rows=yd_rows, poster_data=poster_data)
    r2_client.upload_file(out_path, f"{config.PQIAN_PREFIX}{date8_val}_analyz_panq.txt")

    print(f"==== 完成：{out_path} ====")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        alert.send_fatal_alert(str(e), date_utils.date8())
        sys.exit(1)
