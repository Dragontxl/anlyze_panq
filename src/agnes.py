"""Agnes AI API 封装（OpenAI 兼容 Chat Completions）。"""
import json
import time

import requests

import config


def agnes_chat(
    messages: list,
    temperature: float = 0.0,
    max_tokens: int = 8000,
    retries: int = 3,
) -> str:
    """调用 Agnes Chat Completions，返回 assistant 文本内容。"""
    url = f"{config.AGNES_BASE_URL}/chat/completions"
    headers = {
        "Authorization": f"Bearer {config.AGNES_API_KEY}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": config.AGNES_MODEL,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }

    last_err = None
    for attempt in range(1, retries + 1):
        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=config.AGNES_TIMEOUT)
            if resp.status_code != 200:
                body = resp.text[:800]
                raise RuntimeError(
                    f"HTTP {resp.status_code} {resp.reason}: {body}"
                )
            data = resp.json()
            content = data["choices"][0]["message"]["content"]
            if not content or not content.strip():
                raise RuntimeError(f"返回内容为空 (HTTP {resp.status_code})")
            return content
        except Exception as e:  # noqa: BLE001
            last_err = e
            print(f"[AGNES] 调用失败(第{attempt}次): {e}")
            time.sleep(3 * attempt)
    raise RuntimeError(f"Agnes 调用失败: {last_err}")


def agnes_chat_json(messages: list, max_tokens: int = 8000, retries: int = 3) -> object:
    """调用 Agnes 并尽量解析为 JSON 对象；失败抛异常由调用方降级。"""
    text = agnes_chat(messages, temperature=0.0, max_tokens=max_tokens, retries=retries)
    return _extract_json(text)


def _extract_json(text: str):
    """从模型输出中提取 JSON（兼容 ```json 代码块或裸 JSON）。"""
    text = text.strip()
    if text.startswith("```"):
        # 去掉 ```json ... ```
        text = text.split("```", 2)[1]
        if text.lower().startswith("json"):
            text = text[4:]
    start = text.find("[")
    end = text.rfind("]")
    if start != -1 and end != -1:
        frag = text[start : end + 1]
    else:
        start = text.find("{")
        end = text.rfind("}")
        frag = text[start : end + 1] if start != -1 and end != -1 else text
    return json.loads(frag)
