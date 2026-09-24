"""企业微信 webhook 通知：运行结果推送。"""
import json
import requests

import config


def send(text: str) -> None:
    """发送 markdown 消息至企业微信 webhook。失败仅打印，不向上抛。"""
    if not config.WECOM_WEBHOOK_URL:
        print("[WECOM] 未配置 WECOM_WEBHOOK_URL，跳过企业微信通知。")
        return
    try:
        payload = {"msgtype": "markdown", "markdown": {"content": text}}
        resp = requests.post(config.WECOM_WEBHOOK_URL, json=payload, timeout=15)
        result = resp.json()
        if result.get("errcode") != 0:
            print(f"[WECOM] 发送失败: {result}")
        else:
            print("[WECOM] 企业微信通知已发送。")
    except Exception as e:  # noqa: BLE001
        print(f"[WECOM] 发送异常: {e}")
