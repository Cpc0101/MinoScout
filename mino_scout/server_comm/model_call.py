"""用例脚本的文本 / 视觉模型。配置来自 ``~/.mino/config.toml``。"""
from __future__ import annotations

import asyncio
import json
import math
import ssl
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, suppress
from datetime import timezone
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from mino_scout.server_comm.model_rate_limit import LIMITER, ModelRateError, fingerprint


_ATTEMPTS = 3
_RETRYABLE = frozenset({429, 500, 502, 503, 504})
_MAX_RESPONSE_BYTES = 1048576


def _provider():
    from mino_scout.runtime.script_contract import ScriptAbort
    from mino_scout.runtime.user_model_config import load_provider

    try:
        return load_provider()
    except ValueError as exc:
        raise ScriptAbort(str(exc) or "这台机器还没有配置模型（~/.mino/config.toml）", reason_code="model_unconfigured", status="blocked") from exc


def _invoke(case, kind, purpose, callback, *args, **kwargs):
    owner = getattr(case, "_case", case)
    started = time.monotonic()
    request_info = owner._model_gate.begin(kind, purpose)
    deadline = started + request_info["timeout_ms"] / 1000
    for limit in (getattr(owner, "deadline", None), getattr(getattr(owner, "flow", None), "deadline", None)):
        if limit:
            deadline = min(deadline, limit)
    usage = {}
    status, reason = "pass", ""
    try:
        result = callback(case, *args, deadline=deadline, usage=usage, check=owner._guard, **kwargs)
        _remaining(deadline)
        return result
    except BaseException as exc:
        status, reason = "blocked", str(getattr(exc, "reason_code", "model_empty"))
        if reason == "vlm_failed":
            status = "fail"
        if isinstance(exc, Exception):
            owner._latched_error = owner._latched_error or exc
        raise
    finally:
        owner._model_gate.finish(request_info, started, status=status, reason_code=reason, usage=usage or None)


def complete(case, prompt: str, text: str = "", schema: dict | None = None, *, purpose="text_assertion") -> Any:
    return _invoke(case, "llm", purpose, _complete, prompt, text=text, schema=schema)


def _budget_error():
    from mino_scout.runtime.script_contract import ScriptAbort

    return ScriptAbort("模型请求或退避超出本次耗时预算", reason_code="model_budget_exceeded", status="blocked")


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _budget_error()
    return remaining


def _retry_after(value):
    raw = (value or "").strip()
    if not raw:
        return None
    if raw.isascii() and raw.isdecimal():
        seconds = raw.lstrip("0")
        return math.inf if len(seconds) > 9 else float(seconds or "0")
    try:
        date = parsedate_to_datetime(raw)
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return max(0.0, date.timestamp() - time.time())
    except (ValueError, TypeError, OverflowError, OSError):
        return None


async def _send(url, key, payload, empty_message, *, deadline, scope, check):
    from mino_scout.runtime.script_contract import ScriptAbort

    async with httpx.AsyncClient(verify=ssl.create_default_context(), follow_redirects=False, headers={
        "Authorization": f"Bearer {key}", "Content-Type": "application/json", "Accept-Encoding": "identity",
    }) as client:
        for attempt in range(_ATTEMPTS):
            await LIMITER.acquire(scope, deadline=deadline, check=check)
            check()
            async with client.stream("POST", url, content=payload, timeout=_remaining(deadline)) as resp:
                status = resp.status_code
                if 200 <= status < 300:
                    collected = bytearray()
                    async for chunk in resp.aiter_bytes(chunk_size=16384):
                        check()
                        _remaining(deadline)
                        if len(collected) + len(chunk) > _MAX_RESPONSE_BYTES:
                            raise ScriptAbort(empty_message, reason_code="model_empty", status="blocked")
                        collected.extend(chunk)
                    return bytes(collected)
                if status in _RETRYABLE:
                    retry_after = _retry_after(resp.headers.get("Retry-After"))
                    delay = retry_after if retry_after is not None else 0.25 * (2 ** attempt)
                    await LIMITER.penalize(scope, delay, deadline=deadline)
                else:
                    raise ScriptAbort(f"模型请求失败：HTTP {status}", reason_code="model_empty", status="blocked")
            if attempt == _ATTEMPTS - 1:
                raise ScriptAbort(f"模型请求失败：HTTP {status}", reason_code="model_empty", status="blocked")
            if delay >= _remaining(deadline):
                raise _budget_error()


def _rate_error(exc):
    from mino_scout.runtime.script_contract import ScriptAbort

    if exc.code == "model_budget_exceeded":
        return _budget_error()
    return ScriptAbort("本机模型配额不可用，本次请求未继续发送", reason_code=exc.code, status="blocked")


async def _request_bytes(url, key, payload, empty_message, *, deadline, scope, check):
    from mino_scout.runtime.script_contract import ScriptAbort

    try:
        # One absolute budget covers quota, I/O and all retries. Check stop while
        # awaiting headers as well as while waiting for quota or streaming.
        async with asyncio.timeout(_remaining(deadline)):
            check()
            task = asyncio.create_task(_send(url, key, payload, empty_message, deadline=deadline, scope=scope, check=check))
            try:
                while not task.done():
                    await asyncio.wait((task,), timeout=min(.075, _remaining(deadline)))
                    if task.done():
                        break
                    check()
                return task.result()
            finally:
                if not task.done():
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task
                elif not task.cancelled():
                    task.exception()  # Retrieve a concurrent completion on timeout.
    except ModelRateError as exc:
        raise _rate_error(exc) from None
    except TimeoutError as exc:
        raise _budget_error() from exc
    except (httpx.HTTPError, httpx.InvalidURL, OSError) as exc:
        _remaining(deadline)
        raise ScriptAbort(empty_message, reason_code="model_empty", status="blocked") from exc


def _run_transport(url, key, payload, empty_message, *, deadline, scope, check):
    def run():
        # Not waiting on default-executor teardown keeps a stuck OS resolver out of the caller's deadline.
        with closing(asyncio.new_event_loop()) as loop:
            return loop.run_until_complete(_request_bytes(url, key, payload, empty_message,
                                                          deadline=deadline, scope=scope, check=check))

    try:
        running_loop = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None
    if running_loop is None:
        return run()
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="scout-model-http")
    try:
        return pool.submit(run).result(timeout=_remaining(deadline))
    except TimeoutError as exc:
        raise _budget_error() from exc
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def _chat(cfg, body, deadline, usage, empty_message, check):
    from mino_scout.runtime.script_contract import ScriptAbort

    base = cfg["base_url"]
    url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    try:
        scope = fingerprint(url, cfg["model"], cfg["api_key"])
    except ModelRateError as exc:
        raise _rate_error(exc) from None
    response = _run_transport(url, cfg["api_key"], payload, empty_message, deadline=deadline, scope=scope, check=check)
    try:
        raw = json.loads(response)
        usage.update(_usage(raw))
        content = _content(raw)
        parsed = json.loads(content) if content else {}
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ScriptAbort(empty_message, reason_code="model_empty", status="blocked") from exc
    if not isinstance(parsed, dict):
        raise ScriptAbort(empty_message, reason_code="model_empty", status="blocked")
    return parsed


def _complete(case, prompt: str, text: str = "", schema: dict | None = None, *, deadline, usage, check) -> Any:
    cfg = _provider()
    user = str(prompt or "")
    extra = str(text or "")
    if extra:
        user = f"{user}\n\n{extra}"
    body: dict[str, Any] = {
        "model": cfg["model"],
        "temperature": 0.1,
        "max_tokens": 1024,
        "messages": [
            {"role": "system", "content": "返回 JSON。没有单独 schema 时只含 text 字段，回答放进 text。"},
            {"role": "user", "content": user[:8000]},
        ],
        "response_format": {"type": "json_object"},
    }
    if schema:
        body["messages"][0]["content"] = "按调用方给出的 JSON 结构返回，不要添加解释。"
        body["messages"].append({"role": "user", "content": json.dumps(schema, ensure_ascii=False)[:4000]})
    parsed = _chat(cfg, body, deadline, usage, "模型没有返回结果", check)
    if schema:
        return parsed
    return str(parsed.get("text") or "")


def see(case, prompt: str, *, verdict: str = "", index: int | None = None) -> str:
    return _invoke(case, "vlm", "visual_assertion" if verdict == "pass" else "exploration",
                   _see, prompt, verdict=verdict, index=index)


def _see(case, prompt: str, *, verdict: str = "", index: int | None = None, deadline, usage, check) -> str:
    from mino_scout.runtime.script_contract import ScriptAbort

    shot = getattr(case, "_shot", None)
    if shot is None or not getattr(shot, "has_image", lambda: False)():
        raise ScriptAbort("没有可用截图，不能做视觉判断", reason_code="observation_missing", status="blocked")
    cfg = _provider()
    ask = str(prompt or "")[:4000]
    if index is not None:
        ask = f"第 {index} 帧。{ask}"
    if verdict == "pass":
        ask += '\n只返回 JSON：{"passed": true 或 false, "text": "看到了什么"}'
    else:
        ask += '\n只返回 JSON：{"text": "看到了什么"}'
    mime = str(getattr(shot, "image_mime", "") or "image/png")
    encoded = str(getattr(shot, "image_base64", "") or "")
    body = {
        "model": cfg["model"],
        "temperature": 0.1,
        "max_tokens": 1024,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": ask},
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}"}},
            ],
        }],
        "response_format": {"type": "json_object"},
    }
    parsed = _chat(cfg, body, deadline, usage, "视觉模型没有返回结果", check)
    summary = str(parsed.get("text") or "")
    if verdict == "pass":
        if parsed.get("passed") is False:
            raise ScriptAbort(summary or "视觉断言未通过", reason_code="vlm_failed")
        if parsed.get("passed") is not True:
            raise ScriptAbort(summary or "视觉模型没有给出明确结论", reason_code="model_inconclusive", status="blocked")
    return summary


def _content(raw: Any) -> str:
    if not isinstance(raw, dict):
        return ""
    choices = raw.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    message = choices[0].get("message") if isinstance(choices[0], dict) else None
    if not isinstance(message, dict):
        return ""
    return str(message.get("content") or "")


def _usage(raw):
    value = raw.get("usage") if isinstance(raw, dict) else None
    return {k: v for k, v in value.items() if k in {"prompt_tokens", "completion_tokens", "total_tokens"}
            and type(v) is int and v >= 0} if isinstance(value, dict) else {}
