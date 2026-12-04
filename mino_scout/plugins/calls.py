"""Webhook 通知的本机调用。密钥从本机私有文件读，不放进回执。"""
from __future__ import annotations

from typing import Any

import httpx

from mino_scout.plugins.state import secret_value


class PluginCallError(Exception):
    def __init__(self, message: str, *, code: Any = None):
        super().__init__(message)
        self.code = code


def _need(node_id: str, kind: str, plugin_id: str, hint: str) -> None:
    from mino_scout.plugins.state import configured

    if not configured(node_id, kind, plugin_id):
        raise PluginCallError(hint)


def bot_send(node_id: str, kind: str, text: str) -> dict[str, Any]:
    plugin_id = "feishu_bot" if kind == "feishu_bot" else "wecom" if kind == "wecom" else ""
    if not plugin_id:
        raise PluginCallError("只支持飞书机器人和企业微信")
    hint = "请在这台节点的 Bot 里填写 Webhook"
    _need(node_id, "bot", plugin_id, hint)
    webhook = secret_value(node_id, "bot", plugin_id, "webhook_url")
    if not webhook.startswith("https://"):
        raise PluginCallError(hint)
    body = str(text or "").strip() or "Mino 测试消息"
    if plugin_id == "feishu_bot":
        payload = {"msg_type": "text", "content": {"text": body}}
    else:
        payload = {"msgtype": "text", "text": {"content": body}}
    data = _json("POST", webhook, json_body=payload)
    code = data.get("errcode", data.get("code", data.get("StatusCode")))
    if code not in (0, None, "0"):
        raise PluginCallError(str(data.get("errmsg") or data.get("msg") or "发送失败"))
    return {"ok": True, "kind": plugin_id, "summary": "测试消息已发到群里"}


def _json(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    params: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    try:
        resp = httpx.request(method, url, headers=headers, params=params, json=json_body, timeout=60)
    except httpx.HTTPError as exc:
        raise PluginCallError(f"请求失败: {exc}") from exc
    try:
        data = resp.json()
    except Exception as exc:
        raise PluginCallError(f"响应不是 JSON（HTTP {resp.status_code}）") from exc
    if not isinstance(data, dict):
        raise PluginCallError("响应不是对象")
    return data
