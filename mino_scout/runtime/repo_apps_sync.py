"""从本地已提交的脚本仓 config.yaml 同步应用身份清单到 Nexus。

职责边界：
- 只读取指定 commit 的 `config.yaml`（`git show <commit>:config.yaml`），绝不同步未提交草稿；
- 本地先剥离 fixtures 等非身份字段，并拒绝任何疑似密钥字段，防止敏感信息离开本机；
- 使用本机已注册 Scout 的 node_id + 长期节点凭证调用 Nexus `PUT /runtime/node/repo-apps`，
  不新开 WebSocket 连接（不抢占运行中的 Scout daemon），也不需要用户/Agent 手工调 MCP `repo_apps_sync`。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request, urlopen

from mino_scout.config import (
    load_config,
    nexus_origin,
    resolve_runtime,
    resolve_scout_id,
)
from mino_scout.runtime.script_exec import parse_yaml

_KEY = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,31}$")
_PLATFORMS = frozenset({"android", "ios", "web", "mac", "win", "api"})
_IDENTITY = ("package", "bundle_id", "url")
_SECRET_WORDS = ("password", "passwd", "token", "otp", "secret", "key", "credential")
_SAFE_SHA = re.compile(r"^[0-9a-fA-F]{7,64}$")
_MAX_APPS = 32
_GIT_ENV = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}


class RepoAppsSyncError(RuntimeError):
    def __init__(self, code: str, message: str, *, status: int = 0):
        self.code = code
        self.status = status
        super().__init__(message)


def _git(repo: Path, *args: str, check: bool = True) -> bytes:
    try:
        proc = subprocess.run(
            ["git", "--literal-pathspecs", *args],
            cwd=repo,
            capture_output=True,
            timeout=30,
            env=_GIT_ENV,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RepoAppsSyncError("git_unavailable", f"git 执行失败: {exc}") from exc
    if check and proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RepoAppsSyncError("git_command_failed", detail or f"git {args[0]} 失败")
    return proc.stdout


def strip_repo_credentials(url: str) -> str:
    text = str(url or "").strip()
    if not text or "://" not in text:
        return text
    parts = urlsplit(text)
    if parts.username is None and parts.password is None:
        return text
    host = parts.hostname or ""
    if parts.port:
        host = f"{host}:{parts.port}"
    return urlunsplit((parts.scheme, host, parts.path, "", ""))


def _no_secrets(label: str, row: dict[str, Any]) -> None:
    for field in row:
        low = str(field).lower()
        if any(word in low for word in _SECRET_WORDS):
            raise RepoAppsSyncError(
                "repo_apps_secret_rejected",
                f"应用 {label} 包含敏感字段 {field}，已拒绝上报（登录/OTP 策略属于 Nexus 环境配置）",
            )


def _pick_identity(
    label: str,
    row: dict[str, Any],
    into: dict[str, Any],
    *,
    allowed: set[str],
    ignored: dict[str, list[str]],
    prefix: str = "",
) -> None:
    app_key = label.split(".envs.", 1)[0]
    for field in row:
        if field not in allowed:
            bucket = ignored.setdefault(app_key, [])
            name = f"{prefix}{field}"
            if name not in bucket:
                bucket.append(name)
    for field in _IDENTITY:
        if field not in row:
            continue
        value = row[field]
        if not isinstance(value, str) or not value.strip():
            raise RepoAppsSyncError("repo_apps_invalid", f"应用 {label} 的 {field} 必须是非空字符串")
        cleaned = value.strip()
        if field == "url" and not re.match(r"^https?://\S+$", cleaned):
            raise RepoAppsSyncError("repo_apps_invalid", f"应用 {label} 的 url 必须以 http:// 或 https:// 开头")
        into[field] = cleaned


def extract_apps_payload(config_text: str) -> tuple[dict[str, dict[str, Any]], dict[str, list[str]]]:
    """解析 config.yaml 并只投影应用身份字段（platform / package / bundle_id / url / envs）。"""
    try:
        doc = parse_yaml(config_text)
    except Exception as exc:
        raise RepoAppsSyncError("config_invalid", f"config.yaml 解析失败: {exc}") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("apps"), dict) or not doc["apps"]:
        raise RepoAppsSyncError("config_invalid", "config.yaml 顶层必须包含非空 apps 对象")
    raw_apps = doc["apps"]
    if len(raw_apps) > _MAX_APPS:
        raise RepoAppsSyncError("repo_apps_invalid", f"apps 最多 {_MAX_APPS} 个应用")
    out: dict[str, dict[str, Any]] = {}
    ignored: dict[str, list[str]] = {}
    for key, row in raw_apps.items():
        name = str(key)
        if not _KEY.match(name):
            raise RepoAppsSyncError("repo_apps_invalid", f"应用 key {name!r} 不合法")
        if not isinstance(row, dict):
            raise RepoAppsSyncError("repo_apps_invalid", f"应用 {name} 必须是对象")
        _no_secrets(name, row)
        platform = str(row.get("platform") or "").strip().lower()
        if platform not in _PLATFORMS:
            raise RepoAppsSyncError("repo_apps_invalid", f"应用 {name} 的 platform={platform!r} 不合法")
        clean: dict[str, Any] = {"platform": platform}
        _pick_identity(
            name,
            row,
            clean,
            allowed={"platform", "envs", *_IDENTITY},
            ignored=ignored,
            prefix="",
        )
        envs = row.get("envs")
        if envs is not None:
            if not isinstance(envs, dict):
                raise RepoAppsSyncError("repo_apps_invalid", f"应用 {name}.envs 必须是对象")
            env_out: dict[str, dict[str, Any]] = {}
            for env_name, block in envs.items():
                label = f"{name}.envs.{env_name}"
                if not isinstance(block, dict):
                    raise RepoAppsSyncError("repo_apps_invalid", f"应用 {label} 必须是对象")
                _no_secrets(label, block)
                picked: dict[str, Any] = {}
                _pick_identity(
                    label,
                    block,
                    picked,
                    allowed=set(_IDENTITY),
                    ignored=ignored,
                    prefix=f"envs.{env_name}.",
                )
                if picked:
                    env_out[str(env_name)] = picked
            if env_out:
                clean["envs"] = env_out
        out[name] = clean
    return out, {k: sorted(v) for k, v in sorted(ignored.items())}


def _resolve_node_http_auth(*, nexus_url: str = "") -> tuple[str, str, str]:
    cfg = load_config()
    if cfg.get("pending_install_token") and not cfg.get("token"):
        raise RepoAppsSyncError("scout_not_registered", "Scout 尚未完成首次注册，请先运行 mino-scout 完成绑定")
    ws_url, tok = resolve_runtime(nexus=nexus_url, config=cfg)
    if not tok:
        raise RepoAppsSyncError("scout_token_missing", "本机 Scout 缺少节点凭证，请先完成 Scout 安装绑定")
    node_id = resolve_scout_id(persist=False)
    if not node_id:
        raise RepoAppsSyncError("scout_id_missing", "本机 Scout 缺少 node_id")
    return nexus_origin(ws_url), node_id, tok


def sync_repo_apps(
    repo: Path | str,
    *,
    project_id: str = "",
    revision: str = "",
    branch: str = "",
    remote: str = "origin",
    nexus_url: str = "",
    timeout: float = 30.0,
) -> dict[str, Any]:
    root = Path(repo).expanduser().resolve()
    if not root.is_dir():
        raise RepoAppsSyncError("repo_missing", f"仓库目录不存在: {root}")
    toplevel = Path(_git(root, "rev-parse", "--show-toplevel").decode("utf-8").strip()).resolve()
    rev = str(revision or "").strip()
    if not rev:
        rev = _git(toplevel, "rev-parse", "HEAD").decode("utf-8").strip()
    else:
        rev = _git(toplevel, "rev-parse", "--verify", f"{rev}^{{commit}}").decode("utf-8").strip()
    if not _SAFE_SHA.fullmatch(rev):
        raise RepoAppsSyncError("invalid_revision", f"无效的提交 SHA: {rev}")
    br = str(branch or "").strip()
    if not br:
        br = _git(toplevel, "symbolic-ref", "--quiet", "--short", "HEAD", check=False).decode("utf-8").strip()
    raw_remote = _git(toplevel, "remote", "get-url", remote, check=False).decode("utf-8").strip()
    repo_url = strip_repo_credentials(raw_remote)
    blob = _git(toplevel, "show", f"{rev}:config.yaml", check=False)
    if not blob:
        raise RepoAppsSyncError("config_missing", f"提交 {rev[:12]} 中不存在 config.yaml")
    apps, local_ignored = extract_apps_payload(blob.decode("utf-8"))
    origin, node_id, token = _resolve_node_http_auth(nexus_url=nexus_url)
    body = {
        "project_id": str(project_id or "").strip(),
        "repo_url": repo_url,
        "revision": rev,
        "branch": br,
        "apps": apps,
        "replace_all": True,
    }
    req = Request(
        url=f"{origin}/runtime/node/repo-apps",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        method="PUT",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Mino-Node-Id": node_id,
            "X-Mino-Node-Token": token,
        },
    )
    try:
        with urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except HTTPError as exc:
        err_text = exc.read().decode("utf-8", errors="replace")
        code = f"nexus_http_{exc.code}"
        msg = err_text or str(exc)
        try:
            parsed = json.loads(err_text)
            detail = parsed.get("detail") if isinstance(parsed, dict) else None
            if isinstance(detail, dict):
                code = str(detail.get("reason_code") or code)
                msg = str(detail.get("message") or msg)
            elif isinstance(detail, str) and detail:
                msg = detail
        except json.JSONDecodeError:
            pass
        raise RepoAppsSyncError(code, msg, status=int(exc.code)) from exc
    except URLError as exc:
        raise RepoAppsSyncError("nexus_unreachable", f"无法连接 Nexus ({origin}): {exc.reason}") from exc

    try:
        envelope = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RepoAppsSyncError("nexus_invalid_response", "Nexus 返回了非 JSON 响应") from exc
    data = envelope.get("data") if isinstance(envelope, dict) and isinstance(envelope.get("data"), dict) else envelope
    if not isinstance(data, dict):
        raise RepoAppsSyncError("nexus_invalid_response", "Nexus 返回结构无效")
    result = {
        "ok": True,
        "project_id": str(data.get("project_id") or project_id or ""),
        "revision": str(data.get("revision") or rev),
        "branch": str(data.get("branch") or br),
        "repo_url": repo_url,
        "apps": data.get("apps") if isinstance(data.get("apps"), dict) else {},
        "synced_by": str(data.get("synced_by") or ""),
        "synced_at": int(data.get("synced_at") or 0),
        "node_id": node_id,
    }
    if local_ignored:
        result["ignored_fields"] = local_ignored
    elif data.get("ignored_fields"):
        result["ignored_fields"] = data["ignored_fields"]
    return result


def command(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="mino-scout sync-repo-apps")
    parser.add_argument("--repo", default=".", help="本地脚本仓路径（默认当前目录）")
    parser.add_argument("--project-id", default="", help="可选：显式指定 Nexus project_id；省略时按 repo_url 自动匹配")
    parser.add_argument("--revision", default="", help="可选：已提交的 commit SHA（默认 HEAD）")
    parser.add_argument("--branch", default="", help="可选：分支名（默认当前分支）")
    parser.add_argument("--remote", default="origin", help="Git remote 名（默认 origin）")
    parser.add_argument("--nexus-url", default="", help="可选：显式指定 Nexus origin（受环境隔离规则校验）")
    parser.add_argument("--timeout", type=float, default=30.0, help="请求超时秒数（默认 30）")
    ns = parser.parse_args(argv)
    try:
        out = sync_repo_apps(
            ns.repo,
            project_id=ns.project_id,
            revision=ns.revision,
            branch=ns.branch,
            remote=ns.remote,
            nexus_url=ns.nexus_url,
            timeout=ns.timeout,
        )
    except (RepoAppsSyncError, ValueError) as exc:
        code = exc.code if isinstance(exc, RepoAppsSyncError) else "repo_apps_sync_failed"
        payload = {"ok": False, "reason_code": code, "message": str(exc)}
        if isinstance(exc, RepoAppsSyncError) and exc.status:
            payload["status"] = exc.status
        print(json.dumps(payload, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0
