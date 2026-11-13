"""邮件告警：同花顺接口失效 / 任意单源抓取失败 / 流程失败时通知指定邮箱。"""
import smtplib
import ssl
import traceback
from email.mime.text import MIMEText

import config


def send_alert(subject: str, body: str) -> None:
    """发送告警邮件至 ALERT_TO。失败仅打印，不向上抛（避免掩盖主流程）。"""
    if not config.ALERT_SMTP_PASS:
        print("[ALERT] 未配置 SMTP 授权码，跳过邮件发送。")
        return
    try:
        msg = MIMEText(body, "plain", "utf-8")
        msg["Subject"] = subject
        msg["From"] = config.ALERT_SMTP_USER
        msg["To"] = config.ALERT_TO

        ctx = ssl.create_default_context()
        with smtplib.SMTP_SSL(
            config.ALERT_SMTP_HOST,
            config.ALERT_SMTP_PORT,
            context=ctx,
            timeout=config.ALERT_SMTP_TIMEOUT,
        ) as server:
            server.login(config.ALERT_SMTP_USER, config.ALERT_SMTP_PASS)
            server.send_message(msg)
        print(f"[ALERT] 已发送告警邮件 -> {config.ALERT_TO}: {subject}")
    except Exception as e:  # noqa: BLE001
        print(f"[ALERT] 邮件发送失败: {e}")
        traceback.print_exc()


def send_source_alert(source: str, err: str, date8: str = "") -> None:
    """单源抓取失败告警。"""
    subject = f"[盘前纪要] 数据源抓取失败：{source} ({date8})"
    body = (
        f"数据源：{source}\n"
        f"运行日期：{date8}\n"
        f"失败时间：{__import__('datetime').datetime.now()}\n"
        f"错误摘要：{err}\n\n"
        f"说明：该源缺失不影响其他源，但请在源站结构/接口/cookie 变动时检查修复。"
    )
    send_alert(subject, body)


def send_fatal_alert(err: str, date8: str = "") -> None:
    """流程致命失败告警。"""
    subject = f"[盘前纪要] 流程失败 ({date8})"
    body = (
        f"运行日期：{date8}\n"
        f"失败时间：{__import__('datetime').datetime.now()}\n"
        f"错误摘要：{err}\n"
    )
    send_alert(subject, body)
