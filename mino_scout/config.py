"""Node config.

Development lives in ``~/.mino-dev/scout``. Production lives in ``~/.mino/scout``.
Scout persists ``scout_id`` here on first run. CLI flags ``--nexus`` / ``--token``
override the file. ``nexus_url`` is an HTTP origin; this module derives the
WebSocket ``/node`` URL.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import ipaddress
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

def development() -> bool:
    return not getattr(sys, "frozen", False)


LAN_HOST = "mino.local"
SCOUT_ID_LEN = 16


def _expand_dir(raw: str) -> Path:
    return Path(os.path.expandvars(raw)).expanduser().resolve()


def _environment_dir(dev: bool) -> Path:
    if dev:
        explicit = str(os.environ.get("MINO_SCOUT_DEV_HOME") or "").strip()
        if explicit:
            return _expand_dir(explicit)
        # Edge/container plugins installed as unfrozen Python packages pass MINO_SCOUT_HOME
        # together with MINO_SLOT_NODE_ID; normal local dev still stays isolated in ~/.mino-dev.
        if str(os.environ.get("MINO_SLOT_NODE_ID") or "").strip():
            managed_home = str(os.environ.get("MINO_SCOUT_HOME") or "").strip()
            if managed_home:
                return _expand_dir(managed_home)
        return Path.home() / ".mino-dev" / "scout"
    override = str(os.environ.get("MINO_SCOUT_HOME") or "").strip()
    if override:
        return _expand_dir(override)
    return Path.home() / ".mino" / "scout"



def config_dir() -> Path:
    selected = _environment_dir(development()).resolve()
    home = Path.home()
    reserved = ([home / ".mino" / "scout",
                 home / "Library/Application Support/Mino/scout",
                 home / "Library/Application Support/MinoScout",
                 home / ".config/minoscout",
                 Path(os.environ.get("APPDATA") or home) / "MinoScout"]
                if development() else [home / ".mino-dev" / "scout"])
    for other in reserved:
        other = other.resolve()
        if selected == other or selected in other.parents or other in selected.parents:
            raise ValueError("开发与正式 Scout 配置目录必须完全独立，不能相同或互相包含")
    # Marker makes separate invocations with different override environments fail closed.
    marker = selected / ".scout-environment"
    expected = "development" if development() else "production"
    if marker.exists() and marker.read_text(encoding="utf-8").strip() != expected:
        raise ValueError("Scout 配置目录属于另一环境，禁止共用")
    return selected


def claim_environment() -> None:
    directory = config_dir()
    directory.mkdir(parents=True, exist_ok=True)
    marker = directory / ".scout-environment"
    expected = "development" if development() else "production"
    try:
        with marker.open("x", encoding="utf-8") as stream:
            stream.write(expected)
    except FileExistsError:
        if marker.read_text(encoding="utf-8").strip() != expected:
            raise ValueError("Scout 配置目录属于另一环境，禁止共用")


def config_path() -> Path:
    return config_dir() / "config.json"


def load_config(path: Path | None = None) -> dict[str, Any]:
    target = path or config_path()
    if not target.is_file():
        return {}
    try:
        data = json.loads(target.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("scout_config_unreadable") from exc
    if not isinstance(data,dict): raise ValueError("scout_config_object_required")
    return data


def set_nexus_url(url: str, path: Path | None = None) -> Path:
    ws, _ = resolve_runtime(nexus=url, config={})
    cfg = load_config(path)
    previous = nexus_ws_url(str(cfg.get("nexus_url") or ""))
    if previous != ws:
        for key in ("token", "token_nexus_url", "pending_install_token", "pending_nexus_url",
                    "authenticated_owner_user_id", "authenticated_nexus_origin", "scout_id"):
            cfg.pop(key, None)
    cfg["nexus_url"] = nexus_origin(ws)
    return save_config(cfg, path)


def save_config(data: dict[str, Any], path: Path | None = None) -> Path:
    if path is None or path.resolve() == config_path():
        claim_environment()
    target = path or config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(payload, encoding="utf-8")
    tmp.replace(target)
    return target


def sanitize_scout_id(raw: str) -> str:
    """Letters and digits only; lowercase. Hyphens / underscores / dots are dropped."""
    return "".join(c for c in str(raw or "").lower() if c.isalnum())


def _machine_id() -> str:
    for candidate in (Path("/etc/machine-id"), Path("/var/lib/dbus/machine-id")):
        try:
            text = candidate.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if text:
            return text
    if sys.platform == "darwin":
        try:
            import subprocess

            proc = subprocess.run(
                ["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
                capture_output=True, text=True, timeout=5,
            )
            for line in (proc.stdout or "").splitlines():
                if "IOPlatformUUID" in line:
                    return line.split("=", 1)[-1].strip().strip('"')
        except (OSError, subprocess.TimeoutExpired):
            pass
    if os.name == "nt":
        try:
            import subprocess

            proc = subprocess.run(
                ["reg", "query", r"HKLM\SOFTWARE\Microsoft\Cryptography", "/v", "MachineGuid"],
                capture_output=True, text=True, timeout=5,
            )
            for line in (proc.stdout or "").splitlines():
                if "MachineGuid" in line:
                    return line.strip().split()[-1]
        except (OSError, subprocess.TimeoutExpired):
            pass
    return platform.node() or "scout"


def generate_scout_id() -> str:
    """16 lowercase hex from hostname + machine-id. No hyphens / underscores / dots."""
    material = f"{platform.node()}|{_machine_id()}"
    if development():
        material += "|development|" + str(config_dir())
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:SCOUT_ID_LEN]


def resolve_studio_id() -> str:
    return sanitize_scout_id(str(load_config().get("studio_id") or ""))


def resolve_hostname() -> str:
    return platform.node() or ""


def resolve_scout_id(*, override: str = "", persist: bool = True) -> str:
    """CLI `--node-id` wins (sanitized). Else `MINO_SLOT_NODE_ID`. Else `config.scout_id`. Else generate once."""
    sid = sanitize_scout_id(override)
    if sid:
        return sid
    from mino_scout.runtime.slot import slot_node_id
    managed_slot = slot_node_id()
    path = config_path()
    cfg = load_config(path)
    if managed_slot:
        if persist and cfg.get("scout_id") != managed_slot:
            cfg["scout_id"] = managed_slot
            save_config(cfg, path)
        return managed_slot
    existing = sanitize_scout_id(str(cfg.get("scout_id") or ""))
    if existing:
        if persist and cfg.get("scout_id") != existing:
            cfg["scout_id"] = existing
            save_config(cfg, path)
        return existing
    generated = generate_scout_id()
    if persist:
        cfg["scout_id"] = generated
        save_config(cfg, path)
    return generated


def nexus_origin(raw: str) -> str:
    """Canonical control-plane identity, independent of HTTP/WebSocket spelling."""
    value = str(raw or "").strip()
    if not value or len(value) > 500 or any(c.isspace() or ord(c) < 32 for c in value):
        raise ValueError("nexus_url_required_or_invalid")
    try:
        parsed = urlsplit(value)
        port = parsed.port
        host = (parsed.hostname or "").lower()
    except ValueError:
        raise ValueError("nexus_url_invalid") from None
    scheme = {"ws": "http", "wss": "https"}.get(parsed.scheme, parsed.scheme)
    if (scheme not in {"http", "https"} or not host or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment
            or parsed.path not in {"", "/", "/node"}):
        raise ValueError("nexus_url_invalid")
    if scheme == "https" and port in {443, 8443} or scheme == "http" and port == 80:
        port = None
    if host in {"127.0.0.1", "localhost", "::1"} and port == 50101:
        host = "127.0.0.1"
    authority = f"[{host}]" if ":" in host else host
    if port is not None:
        authority += f":{port}"
    return f"{scheme}://{authority}"


def nexus_ws_url(raw: str) -> str:
    if not str(raw or "").strip():
        return ""
    return nexus_origin(raw).replace("https://", "wss://").replace("http://", "ws://") + "/node"


def resolve_runtime(*, nexus: str = "", token: str = "", config: dict[str, Any] | None = None) -> tuple[str, str]:
    """Explicit destinations; persisted credentials cannot follow an origin override."""
    cfg = config if config is not None else load_config()
    pending = str(cfg.get("pending_nexus_url") or "").strip()
    configured = pending or str(cfg.get("nexus_url") or "").strip()
    env_nexus = str(os.environ.get("MINO_NEXUS_URL") or "").strip()
    destination = str(nexus or "").strip() or env_nexus or configured
    if not destination:
        if not development():
            raise ValueError("nexus_url_required: 请通过云端安装请求绑定 Scout")
        destination = "http://127.0.0.1:50101"
    origin = nexus_origin(destination)
    target = urlsplit(origin)
    from mino_scout.runtime.slot import slot_managed
    managed_slot = slot_managed()
    allow_private_nexus = str(os.environ.get("MINO_ALLOW_PRIVATE_NEXUS") or "").strip().lower() in {"1", "true", "yes"}
    allow_insecure_http = str(os.environ.get("MINO_ALLOW_INSECURE_HTTP") or "").strip().lower() in {"1", "true", "yes"}
    if development() and not managed_slot:
        if target.hostname != "127.0.0.1" or target.port != 50101:
            raise ValueError("开发 Scout 只能连接本机 Nexus :50101；请检查开发配置")
    elif managed_slot and allow_private_nexus:
        # Private/LAN/Tailscale Nexus access requires explicit deployment policy opt-in;
        # plaintext HTTP is still rejected unless loopback/dev or explicitly opted in.
        if target.scheme not in {"http", "https"} or not target.hostname:
            raise ValueError("托管槽位 Scout 需要有效的 HTTP/HTTPS Nexus 地址")
        if target.scheme != "https" and not (
            allow_insecure_http or (development() and target.hostname in {"127.0.0.1", "localhost", "::1"})
        ):
            raise ValueError("托管槽位访问私网 Nexus 必须使用 HTTPS（明文 HTTP 需显式 MINO_ALLOW_INSECURE_HTTP=1）")
    else:
        if target.scheme != "https" or target.port is not None:
            raise ValueError("正式 Scout 必须使用无开发端口的 HTTPS Nexus 入口")
        host = target.hostname or ""
        if host in {"localhost", "mino.local"} or host.endswith((".localhost", ".local")):
            raise ValueError("正式 Scout 不能连接本机或内网发现入口")
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            if "." not in host:
                raise ValueError("正式 Scout 需要公网 Nexus 域名") from None
        else:
            if not address.is_global:
                raise ValueError("正式 Scout 不能连接本机或私网 Nexus")
    env_token = str(os.environ.get("MINO_NODE_TOKEN") or "").strip()
    env_token_origin = str(os.environ.get("MINO_NODE_TOKEN_ORIGIN") or "").strip()
    if env_token and env_token_origin and nexus_origin(env_token_origin) != origin:
        raise ValueError("node_token_origin_mismatch: MINO_NODE_TOKEN 与预期 Nexus 源不一致")
    tok = str(token or "").strip() or env_token
    if not tok:
        pending_token = str(cfg.get("pending_install_token") or "").strip()
        if pending_token:
            if not pending or nexus_origin(pending) != origin:
                raise ValueError("install_token_origin_mismatch")
            tok = pending_token
        else:
            tok = str(cfg.get("token") or "").strip()
            saved_origin = str(cfg.get("token_nexus_url") or cfg.get("nexus_url") or "").strip()
            if tok and (not saved_origin or nexus_origin(saved_origin) != origin):
                raise ValueError("node_token_origin_mismatch: 换服务必须重新绑定")
    return nexus_ws_url(origin), tok


def configure_proxy_bypass() -> None:
    """Dial mino.local without going through a system HTTP proxy."""
    extra = ["localhost", "127.0.0.1", "::1", LAN_HOST, "0.0.0.0"]
    for key in ("no_proxy", "NO_PROXY"):
        cur = [p.strip() for p in str(os.environ.get(key) or "").split(",") if p.strip()]
        for host in extra:
            if host not in cur:
                cur.append(host)
        os.environ[key] = ",".join(cur)


def runtime_identity() -> dict[str, Any]:
    """Public deployment identity; never returns tokens or URL credentials.

    Source and frozen runtimes are separate environments. Destination aliases
    do not select the storage namespace; neither runtime may cross environments.
    """
    from urllib.parse import urlsplit
    from mino_scout.tools.update.app_version import process_build_identity
    ws, _ = resolve_runtime()
    target = urlsplit(ws)
    host = target.hostname or ""
    port = target.port
    local = host in {"127.0.0.1", "localhost", "::1"}
    environment = "development" if local and port == 50101 else (
        "production" if (local or host == LAN_HOST) and port == 50104 else "custom")
    authority = f"[{host}]" if ":" in host else host
    if port is not None:
        authority += f":{port}"
    return {
        "environment": "development" if development() else "production",
        "destination_environment": environment,
        "runtime_kind": "source" if development() else "frozen",
        "config_dir": str(config_dir()),
        "nexus_origin": f"{target.scheme}://{authority}",
        "scout_id": resolve_scout_id(persist=False),
        "process_build": process_build_identity(),
        "executable": str(Path(sys.executable).absolute()),
        "python_prefix": sys.prefix,
        "python_base_prefix": sys.base_prefix,
        "source_root": str(Path(__file__).resolve().parent),
    }
