"""模型调用封装：优先 Google Gemini，失败回退 Agnes hub（OpenAI 兼容）。"""
import contextlib
import json
import signal
import time

import requests

import config


class ModelTimeout(Exception):
    """单次模型调用超过总时限（墙钟硬超时），由调用方决定降级或失败。"""


_DEADLINE_DEPTH = 0


@contextlib.contextmanager
def _deadline(seconds: float):
    """给一段模型调用设置墙钟硬超时（Unix 主线程生效，Windows 自动跳过）。

    google-genai 的 httpx 客户端默认 timeout=None（不设读超时），上游连接一旦挂死
    就会永久阻塞，最终只能等 GitHub Actions 的 job 超时强杀（日志缓冲区一并丢失）。
    这里加一层兜底：超时抛 ModelTimeout，让上层回退 Agnes 或启发式降级。
    """
    global _DEADLINE_DEPTH
    if _DEADLINE_DEPTH or not seconds or not hasattr(signal, "SIGALRM"):
        yield
        return

    def _raise(signum, frame):  # noqa: ARG001
        raise ModelTimeout(f"模型调用超过 {seconds:.0f} 秒硬超时")

    try:
        old_handler = signal.signal(signal.SIGALRM, _raise)
    except ValueError:  # 非主线程无法安装信号处理器，退化为仅靠网络层超时
        yield
        return
    signal.setitimer(signal.ITIMER_REAL, seconds)
    _DEADLINE_DEPTH += 1
    try:
        yield
    finally:
        _DEADLINE_DEPTH -= 1
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old_handler)


_TIMEOUT_TYPES = {
    "TimeoutException", "ReadTimeout", "ConnectTimeout", "WriteTimeout",
    "PoolTimeout", "Timeout", "DeadlineExceeded",
}


def _is_timeout(err: BaseException) -> bool:
    """判断异常是否为超时/连接挂死类型（这类重试无意义，直接降级）。

    httpx/httpx2 的 ReadTimeout 等异常 str() 常为空串，不能只靠文本匹配，
    因此同时检查异常类名与 __cause__/__context__ 链。
    """
    seen = set()
    cur = err
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, (TimeoutError, ModelTimeout)):
            return True
        if {c.__name__ for c in type(cur).__mro__} & _TIMEOUT_TYPES:
            return True
        msg = str(cur).lower()
        if "timeout" in msg or "timed out" in msg:
            return True
        cur = cur.__cause__ or cur.__context__
    return False


# ---------- Google Gemini（优先，使用官方 google-genai SDK） ----------
# 一旦检测到当日额度耗尽(429)，本次进程内后续调用直接回退 Agnes，不再空耗额度
_GEMINI_EXHAUSTED = False


def _gemini_chat(
    messages: list,
    temperature: float = 0.0,
    max_tokens: int = 65500,
    retries: int = 3,
    json_mode: bool = False,
) -> str:
    """调用 Google Gemini（google-genai SDK）生成文本。"""
    global _GEMINI_EXHAUSTED
    if _GEMINI_EXHAUSTED:
        raise RuntimeError("Gemini 当日额度已耗尽，跳过以回退 Agnes")
    try:
        from google import genai
        from google.genai import types
    except ImportError as e:  # noqa: BLE001
        raise RuntimeError(f"未安装 google-genai: {e}")

    client_kwargs = {"api_key": config.GEMINI_API_KEY}
    if config.GEMINI_TIMEOUT_MS:
        # 关键：不显式给 timeout 时 httpx 为 None，读操作将无限等待
        client_kwargs["http_options"] = types.HttpOptions(timeout=config.GEMINI_TIMEOUT_MS)
    client = genai.Client(**client_kwargs)
    print(
        f"[GEMINI] 调用模型 {config.GEMINI_MODEL}（单次超时 {config.GEMINI_TIMEOUT_MS}ms）",
        flush=True,
    )

    sys_text = None
    contents = []
    for m in messages:
        role = m.get("role")
        text = m.get("content", "")
        if role == "system":
            sys_text = text
            continue
        contents.append(text)

    last_err = None
    for attempt in range(1, retries + 1):
        try:
            cfg_kwargs = dict(
                system_instruction=sys_text,
                temperature=temperature,
                max_output_tokens=max_tokens,
                # 关闭自动函数调用（AFC），既无需工具也会消除 SDK 的推荐警告
                automatic_function_calling=types.AutomaticFunctionCallingConfig(
                    disable=True
                ),
            )
            if json_mode:
                # JSON 模式：强制模型只输出合法 JSON，几乎消除“未找到 JSON”与格式错
                cfg_kwargs["response_mime_type"] = "application/json"
            resp = client.models.generate_content(
                model=config.GEMINI_MODEL,
                contents=contents,
                config=types.GenerateContentConfig(**cfg_kwargs),
            )
            text = getattr(resp, "text", None) or ""
            if not text or not text.strip():
                raise RuntimeError("返回内容为空")
            print(f"[GEMINI] 调用成功 (模型: {config.GEMINI_MODEL})", flush=True)
            return text
        except ModelTimeout:
            raise
        except Exception as e:  # noqa: BLE001
            last_err = e
            msg = str(e)
            # 429/额度耗尽：当日配额已用完，重试无意义，直接抛出让上层回退 Agnes
            if "429" in msg or "RESOURCE_EXHAUSTED" in msg or "quota" in msg.lower():
                _GEMINI_EXHAUSTED = True
                print(f"[GEMINI] 额度耗尽(429)，将回退 Agnes hub: {e}", flush=True)
                raise
            print(f"[GEMINI] 调用失败(第{attempt}次): {e}", flush=True)
            if _is_timeout(e):
                print("[GEMINI] 判定为超时/连接挂死，停止重试并回退", flush=True)
                break
            time.sleep(3 * attempt)
    raise RuntimeError(f"Gemini 调用失败: {last_err}")


# ---------- Agnes hub（回退） ----------
def _agnes_hub_chat(
    messages: list,
    temperature: float = 0.0,
    max_tokens: int = 65500,
    retries: int = 3,
    json_mode: bool = False,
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
    if json_mode:
        # JSON 模式：要求 Agnes 仅返回 JSON 对象
        payload["response_format"] = {"type": "json_object"}

    last_err = None
    for attempt in range(1, retries + 1):
        try:
            resp = requests.post(
                url, headers=headers, json=payload, timeout=config.AGNES_TIMEOUT
            )
            if resp.status_code != 200:
                body = resp.text[:800]
                raise RuntimeError(f"HTTP {resp.status_code} {resp.reason}: {body}")
            data = resp.json()
            content = data["choices"][0]["message"]["content"]
            if not content or not content.strip():
                raise RuntimeError(f"返回内容为空 (HTTP {resp.status_code})")
            return content
        except ModelTimeout:
            raise
        except Exception as e:  # noqa: BLE001
            last_err = e
            print(f"[AGNES] 调用失败(第{attempt}次): {e}", flush=True)
            if _is_timeout(e):
                print("[AGNES] 判定为超时/连接挂死，停止重试", flush=True)
                break
            time.sleep(3 * attempt)
    raise RuntimeError(f"Agnes 调用失败: {last_err}")


def agnes_chat(
    messages: list,
    temperature: float = 0.0,
    max_tokens: int = 65500,
    retries: int = 3,
    json_mode: bool = False,
    budget_sec: float = None,
) -> str:
    """优先 Gemini；未配置或失败后回退 Agnes hub。整体带墙钟硬超时。"""
    budget = config.MODEL_CALL_BUDGET_SEC if budget_sec is None else budget_sec
    with _deadline(budget):
        if config.GEMINI_API_KEY:
            try:
                # 优先模型给更多重试，以挺过 Gemini 的瞬时 503 限流
                return _gemini_chat(messages, temperature, max_tokens, retries + 2, json_mode)
            except ModelTimeout:
                raise
            except Exception as e:  # noqa: BLE001
                print(f"[AGNES] Gemini 主模型失败，回退 Agnes hub: {e}", flush=True)
        return _agnes_hub_chat(messages, temperature, max_tokens, retries, json_mode)


def agnes_chat_json(messages: list, max_tokens: int = 16000, retries: int = 3) -> object:
    """调用模型并尽量解析为 JSON 对象；失败抛异常由调用方降级。

    若首次输出不是合法 JSON，会让模型做「自我修复」：把错误原文退回，
    仅要求返回修正后的合法 JSON，再解析一次，提升结构化场景的鲁棒性。
    """
    with _deadline(config.MODEL_JSON_BUDGET_SEC):
        return _agnes_chat_json(messages, max_tokens, retries)


def _agnes_chat_json(messages: list, max_tokens: int, retries: int) -> object:
    text = agnes_chat(messages, temperature=0.0, max_tokens=max_tokens, retries=retries, json_mode=True)
    try:
        return _extract_json(text)
    except Exception as first_err:  # noqa: BLE001
        print(f"[MODEL] JSON 解析失败，尝试自我修复: {first_err}", flush=True)
        if "未找到 JSON" in str(first_err):
            # 模型根本没输出 JSON：用强化指令重跑原任务，而非“修正”一段不存在的 JSON
            reinforce = list(messages) + [
                {"role": "user", "content": "重要：你必须且只能输出一个 JSON 数组，"
                 "不要任何解释文字、不要代码围栏。请重新基于原始素材生成。"}
            ]
            try:
                fixed = agnes_chat(reinforce, temperature=0.0, max_tokens=max_tokens, retries=2, json_mode=True)
                return _extract_json(fixed)
            except ModelTimeout:
                raise
            except Exception as e:  # noqa: BLE001
                print(f"[MODEL] 强化重跑仍失败: {e}", flush=True)
        else:
            # 有 JSON 但语法错误：退回让模型修正
            repair_msgs = [
                {"role": "system", "content": "你是 JSON 修复器，只输出修正后的合法 JSON，不要任何额外说明。"},
                {"role": "user", "content": f"以下 JSON 存在语法错误，请修正为合法 JSON 并仅输出该 JSON：\n{text}"},
            ]
            try:
                fixed = agnes_chat(repair_msgs, temperature=0.0, max_tokens=max_tokens, retries=2, json_mode=True)
                return _extract_json(fixed)
            except ModelTimeout:
                raise
            except Exception as e:  # noqa: BLE001
                print(f"[MODEL] 语法修复仍失败: {e}", flush=True)
        # Gemini 多次仍产出不了合法 JSON → 跨模型回退 Agnes hub 重新生成一次
        print("[MODEL] Gemini 多次未能产出合法 JSON，回退 Agnes hub 重新生成", flush=True)
        try:
            fixed = _agnes_hub_chat(messages, temperature=0.0, max_tokens=max_tokens, retries=retries, json_mode=True)
            return _extract_json(fixed)
        except ModelTimeout:
            raise
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"JSON 解析/修复失败: {e}")


def _extract_json(text: str):
    """从模型输出中提取 JSON（兼容 ```json 代码块、裸 JSON 及尾部附带说明文字）。

    使用 JSONDecoder.raw_decode 解析首个 JSON 值并忽略其后多余内容，
    避免模型在 JSON 后追加说明导致 json.loads 报 "Extra data"。
    """
    text = (text or "").strip()
    # 去掉 ```json ... ``` 代码围栏
    if text.startswith("```"):
        parts = text.split("```")
        if len(parts) >= 2:
            text = parts[1]
            if text.lower().lstrip().startswith("json"):
                text = text.lstrip()[4:]
            text = text.strip()
    # 找到首个 JSON 起始符
    start = -1
    for i, ch in enumerate(text):
        if ch in "[{":
            start = i
            break
    if start == -1:
        raise ValueError("模型输出中未找到 JSON 数组/对象")
    decoder = json.JSONDecoder()
    obj, _ = decoder.raw_decode(text[start:])
    # 若模型把数组包在对象里（如 {"events":[...]} / {"result":[...]}），
    # 自动取出其中的列表，提升对输出格式的容忍度
    if isinstance(obj, dict):
        for key in ("events", "event", "result", "results", "data", "items",
                    "list", "array", "news", "deduped"):
            if key in obj and isinstance(obj[key], list):
                return obj[key]
        for v in obj.values():
            if isinstance(v, list):
                return v
    return obj
