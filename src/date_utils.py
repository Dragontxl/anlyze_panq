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


def ts_at_1500(date8_str: str) -> int:
    """指定日期 15:00:00 (Asia/Shanghai) 的 Unix 秒级时间戳。"""
    dt = datetime.strptime(date8_str, "%Y%m%d").replace(hour=15, minute=0, second=0, microsecond=0)
    return int(dt.replace(tzinfo=_SHANGHAI).timestamp())


def prev_trade_date(date8_str: str, trade_dates=None) -> str:
    """返回 date8_str 之前最近的一个交易日 YYYYMMDD。

    trade_dates 为已知交易日列表（如 R2 boardstidui 文件日期）；缺失或不含可用值时，
    回退为「前一个工作日」。
    """
    if trade_dates:
        earlier = [d for d in trade_dates if d and d < date8_str]
        if earlier:
            return max(earlier)
    dt = datetime.strptime(date8_str, "%Y%m%d")
    while True:
        dt -= timedelta(days=1)
        if dt.weekday() < 5:
            return dt.strftime("%Y%m%d")
