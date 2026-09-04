"""异动原因库（R2 yd_reason/yd_reason.csv）：加载解析，供生成纪要时构建强关联个股池。"""
import csv
import os
import tempfile

import config
import date_utils
import r2_client
import alert

# 主要城市/地域词：用于「新闻地域 ↔ 异动原因地域」强关联判定
LOCATIONS = [
    "深圳", "上海", "北京", "杭州", "广州", "苏州", "成都", "武汉", "合肥",
    "西安", "南京", "重庆", "长沙", "青岛", "厦门", "天津", "佛山", "东莞",
    "珠海", "宁波", "无锡", "福州", "济南", "郑州", "昆明", "贵阳", "南昌",
    "沈阳", "大连", "哈尔滨", "石家庄", "太原", "兰州", "海南", "新疆",
]


def load() -> list:
    """从 R2 下载并解析 yd_reason.csv，返回个股列表。

    返回: [{"stock_name", "stock_code"(6位补零), "reason"(异动原因B列), "labels"(概念标签)}]
    按股票代码去重（保留首条）；失败 → 邮件告警并返回 []（不阻断主流程）。
    """
    try:
        with tempfile.TemporaryDirectory() as tmp:
            local = os.path.join(tmp, "yd_reason.csv")
            r2_client.download_file(config.YD_REASON_KEY, local)
            with open(local, encoding="utf-8-sig", newline="") as f:
                rows = list(csv.reader(f))
        if len(rows) < 2:
            raise RuntimeError(f"行数不足: {len(rows)}")
        header = rows[0]
        idx_name = header.index("股票名称")
        idx_reason = header.index("异动原因")
        idx_code = header.index("stock_code")

        out, seen = [], set()
        for r in rows[1:]:
            if len(r) <= max(idx_name, idx_reason, idx_code):
                continue
            name = (r[idx_name] or "").strip()
            reason = (r[idx_reason] or "").strip()
            code = (r[idx_code] or "").strip()
            # 修复丢失的前导零（如 '2212' → '002212'）及浮点串（如 '2212.0'）
            try:
                code = str(int(float(code))).zfill(6)
            except Exception:  # noqa: BLE001
                code = code.zfill(6) if code.isdigit() else ""
            labels = [c.strip() for c in r[idx_code + 1:] if c and c.strip()]
            if not name or not code:
                continue
            if code in seen:
                continue
            seen.add(code)
            out.append({
                "stock_name": name,
                "stock_code": code,
                "reason": reason,
                "labels": labels,
            })
        print(f"[YD] 异动原因库加载成功: {len(out)} 只")
        return out
    except Exception as e:  # noqa: BLE001
        print(f"[YD] 异动原因库加载失败: {e}")
        alert.send_source_alert("异动原因库", str(e), date_utils.date8())
        return []
