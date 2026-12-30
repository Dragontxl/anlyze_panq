"""主流程编排：日期校验 → 多源抓取 → 去重 → 重要性打分 → 板块合并 → 公告爬取 → 生成纪要 → 上传 R2。"""
import json
import os
import sys
import time
import traceback

import config
import date_utils
import fetch
import dedup
import importance
import boards
import market
import poster
import generate
import wenxin
import yd_reason
import r2_client
import alert
import wecom


def _wecom_success(cn_date_val: str, news_count: int, poster_count: int, r2_panq_key: str, r2_poster_key: str) -> None:
    """成功推送：运行摘要 + R2 预签名链接。"""
    if config.PANQ_NO_UPLOAD:
        print("[MAIN] PANQ_NO_UPLOAD=1：产物未上传 R2，跳过企业微信成功通知。", flush=True)
        return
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


def _stage(name: str, t0: float = None) -> float:
    """打印阶段进度。必须 flush：GitHub Actions 下 stdout 走管道，
    默认块缓冲，进程被 SIGKILL 时缓冲区内容全部丢失（此前定位失败的痛点）。"""
    if t0 is None:
        print(f"[MAIN] >> 开始: {name}", flush=True)
        return time.time()
    print(f"[MAIN] OK 完成: {name}（{time.time() - t0:.1f}s）", flush=True)
    return time.time()


def _write_trading_day_marker(date8_val: str, cn_date_val: str) -> bool:
    """尽早探测东财「财经早餐」并写交易日标记到 R2。

    独立于 fetch.run 的后续抓取耗时，判出「今天是交易日」后立刻落盘，
    保证 9:15 客户端能读到。失败或非交易日不写标记（客户端按「无标记=非交易日」
    处理），由阿里云服务器 09:05 备份脚本幂等兜底补写。
    """
    try:
        breakfast = fetch.find_eastmoney_breakfast(cn_date_val)
        if not breakfast:
            print(f"[MAIN] 交易日标记: 未找到「东方财富财经早餐 {cn_date_val}」，非交易日，不写标记。", flush=True)
            return False
        key = f"{config.TRADING_DAY_PREFIX}{date8_val}.json"
        r2_client.upload_json({
            "date": date8_val,
            "trading": True,
            "source": "panq",
            "ts": int(time.time()),
        }, key)
        if config.PANQ_NO_UPLOAD:
            print(f"[MAIN] 交易日标记：PANQ_NO_UPLOAD=1，未写入 R2（{key}）", flush=True)
        else:
            print(f"[MAIN] 交易日标记已写: {config.TRADING_DAY_CDN_BASE}/{key}", flush=True)
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[MAIN] 交易日标记写入失败（不阻断流程）: {e}", flush=True)
        return False


def main():
    date8_val = date_utils.date8()
    cn_date_val = date_utils.cn_date()
    print(f"==== 盘前纪要生成 运行日期: {date8_val} ({cn_date_val}) ====", flush=True)

    # ⓪.3 交易日标记：尽早探测并写 R2（独立于 fetch.run 耗时，供客户端 9:15 判定「今天是交易日」）
    t0 = _stage("交易日标记")
    _write_trading_day_marker(date8_val, cn_date_val)
    _stage("交易日标记", t0)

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
    t0 = _stage("交易日历")
    trade_dates = boards.list_trade_dates()
    prev_day = date_utils.prev_trade_date(date8_val, trade_dates)
    print(f"[MAIN] 新闻时间窗起点: {prev_day} 15:00", flush=True)
    _stage("交易日历", t0)

    # ⓪.5 上一交易日收盘数据 + 亚太市场开盘行情（大势与宏观/国际市场唯一数据源）
    t0 = _stage("上一交易日行情")
    market_data = market.run(prev_day)
    if market_data["text"]:
        with open(os.path.join(raw_dir, "market_prev.txt"), "w", encoding="utf-8") as f:
            f.write(market_data["text"])
    _stage("上一交易日行情", t0)

    # ① 多源抓取（东方财富早餐存在性 = 交易日判定）
    t0 = _stage("多源抓取")
    fetch_result = fetch.run(date8_val, cn_date_val, raw_dir, force=config.FORCE_RUN,
                             prev_trade_date=prev_day)
    _stage("多源抓取", t0)
    if not fetch_result.get("breakfast_found"):
        if config.FORCE_RUN:
            print(f"[MAIN] 未找到「东方财富财经早餐 {cn_date_val}」，但 FORCE_RUN 已启用，强制继续全流程。", flush=True)
        else:
            print(f"[MAIN] 未找到「东方财富财经早餐 {cn_date_val}」，判定为非交易日，正常退出。", flush=True)
            return 0
    # 上传原始抓取
    t0 = _stage("上传原始数据")
    _upload_dir(raw_dir, f"{config.PQIAN_PREFIX}raw/{date8_val}/")
    _stage("上传原始数据", t0)

    # ② 跨源去重
    t0 = _stage("跨源去重")
    events = dedup.run(fetch_result, date8_val, dedup_dir, prev_trade_date=prev_day)
    _stage("跨源去重", t0)

    # ③ 板块梯队合并（R2 列举 + 合并 + 上传）——提前到打分之前：重要性打分的「板块映射」
    # 信号需要知道事件是否落到近期有涨停记录的板块
    t0 = _stage("板块梯队")
    records = boards.run(date8_val, boards_dir)
    _stage("板块梯队", t0)

    # ②.5 新闻重要性打分：按跨源印证/主体层级/影响范围等信号排序，
    # 生成阶段与头条校验均以此顺序为准（去重模型输出顺序不作为重要性依据）
    t0 = _stage("新闻重要性打分")
    events = importance.rank(events, fetch_result, records)
    with open(os.path.join(dedup_dir, "news_dedup.json"), "w", encoding="utf-8") as f:
        json.dump(events, f, ensure_ascii=False, indent=2)
    r2_client.upload_file(
        os.path.join(dedup_dir, "news_dedup.json"),
        f"{config.PQIAN_PREFIX}dedup/{date8_val}/news_dedup.json",
    )
    _stage("新闻重要性打分", t0)

    # ③.2 百度文心预研：对可能刺激个股涨停的新闻，先让文心给出「股票名称：关注原因」清单，
    # 作为生成纪要的首选个股素材；文心不可用（未登录/失效/超时/风控/未安装）时为空，生成阶段自动沿用原有方法。
    t0 = _stage("文心预研")
    wenxin_dir = os.path.join(base, "pqian", "wenxin")
    wenxin_report = wenxin.enrich(events, records, date8_val, wenxin_dir)
    wenxin_file = os.path.join(wenxin_dir, f"{date8_val}_wenxin.json")
    if os.path.isfile(wenxin_file):
        try:
            r2_client.upload_file(
                wenxin_file, f"{config.PQIAN_PREFIX}wenxin/{date8_val}_wenxin.json"
            )
        except Exception as e:  # noqa: BLE001
            print(f"[MAIN][WARN] 文心预研报告上传失败（不阻断流程）: {e}", flush=True)
    _stage("文心预研", t0)

    # ③.5 公告爬取（独立存储，不进纪要）
    t0 = _stage("公告爬取")
    poster_data = poster.run(date8_val, cn_date_val, poster_dir)
    if poster_data:
        r2_client.upload_file(
            os.path.join(poster_dir, f"{date8_val}_poster.csv"),
            f"poster/{date8_val}_poster.csv",
        )
    _stage("公告爬取", t0)

    # ④ 生成纪要（含异动原因库构建的强关联个股池）
    t0 = _stage("生成纪要")
    yd_rows = yd_reason.load()
    events_ld = (fetch_result.get("events") or {}).get("limit_down") or []
    out_path = generate.run(
        events, records, date8_val, out_dir,
        yd_rows=yd_rows, poster_data=poster_data, events_limit_down=events_ld,
        prev_trade_date=prev_day, market_text=market_data["text"],
        fetch_result=fetch_result, wenxin_report=wenxin_report,
    )
    r2_client.upload_file(out_path, f"{config.PQIAN_PREFIX}{date8_val}_analyz_panq.txt")
    _stage("生成纪要", t0)

    print(f"==== 完成：{out_path} ====", flush=True)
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
        if config.PANQ_NO_UPLOAD:
            print("[MAIN] PANQ_NO_UPLOAD=1：跳过邮件告警与企业微信失败通知。", flush=True)
        else:
            alert.send_fatal_alert(str(e), date_utils.date8())
            _wecom_failure(date_utils.cn_date(), str(e))
        sys.exit(1)
