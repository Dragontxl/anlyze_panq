"""日期工具：全部以 Asia/Shanghai 时区计算。"""
from datetime import datetime, timezone, timedelta

_SHANGHAI = timezone(timedelta(hours=8))


def now_shanghai() -> datetime:
    return datetime.now(_SHANGHAI)


def date8(dt: datetime = None) -> str:
    """8 位日期 YYYYMMDD，如 20260821。"""
    dt = dt or now_shanghai()
    return dt.strftime("%Y%m%d")


def cn_date(dt: datetime = None) -> str:
    """中文月日，无前导零，如 8月21日。"""
    dt = dt or now_shanghai()
    return f"{dt.month}月{dt.day}日"


def cn_date_from_8(date8_str: str) -> str:
    """由 YYYYMMDD 推导中文月日，如 20260822 -> 8月22日。"""
    dt = datetime.strptime(date8_str, "%Y%m%d")
    return f"{dt.month}月{dt.day}日"


def today_start_ts(dt: datetime = None) -> int:
    """当日 00:00:00 (Asia/Shanghai) 的 Unix 秒级时间戳。"""
    dt = dt or now_shanghai()
    start = dt.replace(hour=0, minute=0, second=0, microsecond=0)
    return int(start.timestamp())
