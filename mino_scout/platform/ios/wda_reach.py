"""Per-device WDA reachability: USB iproxy + CoreDevice LAN tunnel.

WDA routes are scoped to the selected hardware identity. USB routes are held
by a process-local iproxy and a cross-process port lease; CoreDevice routes use
the selected device's tunnel IP.
"""
from __future__ import annotations

import atexit
import errno
import hashlib
import ipaddress
import json
import os
import re
import socket
import stat
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

import psutil

from mino_scout.tools.keep_alive.log import SLog

TAG = "WdaReach"

_PORT_BASE = 18100
_PORT_COUNT = 700
_FORWARD_IDLE_SEC = 120.0
_ORPHAN_AGE_SEC = 24 * 3600
_LEASE_REFRESH_SEC = 300.0
_JANITOR_INTERVAL_SEC = 5.0
_JANITOR_BATCH = 4
_ORPHAN_DEADLINE_SEC = .4
_MARKER_NAME = re.compile(r"([0-9]{1,5})\.lease\.json\Z")
_SHA256 = re.compile(r"[a-f0-9]{64}\Z")
_FORWARD_LOCK = threading.RLock()
_FORWARD_STRIPES = tuple(threading.RLock() for _ in range(64))


def _forward_lock(key):
    return _FORWARD_STRIPES[hash(key) % len(_FORWARD_STRIPES)]


@dataclass(frozen=True)
class _Lease:
    version: int
    owner: int
    udid_hash: str
    port: int
    device_port: int
    parent_pid: int
    parent_start: float
    child_pid: int = 0
    child_start: float = 0.0


@dataclass
class _Forward:
    key: tuple[str, int, bool]
    port: int
    fd: int
    process: subprocess.Popen
    users: int = 0
    last_used: float = 0
    closing: bool = False
    lease_root: Path | None = None
    lease: _Lease | None = None
    marker_written: float = 0.0


@dataclass(frozen=True)
class WdaRoute:
    url: str
    forward: _Forward | None = None


_FORWARDS: dict[tuple[str, int, bool], _Forward] = {}
_next_janitor_at = 0.0
_janitor_cursor = 0


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_WDA_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def wda_port() -> int:
    try:
        return max(1, min(int(os.environ.get("MINO_WDA_PORT") or 8100), 65535))
    except (TypeError, ValueError):
        return 8100


def _device_key(value: str) -> str:
    return str(value or "").strip().lower().replace("-", "")


def _device_hash(value: str) -> str:
    return hashlib.sha256(_device_key(value).encode()).hexdigest()


def _forward_ports(hardware_udid: str):
    offset = int(_device_hash(hardware_udid)[:16], 16) % _PORT_COUNT
    for hop in range(_PORT_COUNT):
        yield _PORT_BASE + (offset + hop) % _PORT_COUNT


def _url_identity(value: str):
    parsed = urllib.parse.urlsplit(value)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment):
        raise ValueError("wda_configured_url_invalid")
    host = parsed.hostname.rstrip(".").lower()
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        address = ipaddress.ip_address(host)
        loopback = address.is_loopback or bool(getattr(address, "ipv4_mapped", None) and address.ipv4_mapped.is_loopback)
    except ValueError:
        loopback = host == "localhost"
    if loopback and _PORT_BASE <= port < _PORT_BASE + _PORT_COUNT:
        raise ValueError("wda_configured_url_uses_reserved_port")
    return parsed.scheme, host, port, parsed.path.rstrip("/")


def configured_url(core_id: str, hardware_udid: str) -> str:
    aliases = {_device_key(value) for value in (hardware_udid, core_id) if value}
    if not aliases:
        return ""
    configured: list[tuple[str, str]] = [(k.removeprefix("MINO_WDA_URL_"), v)
        for k, v in os.environ.items() if k.startswith("MINO_WDA_URL_") and v.strip()]
    try:
        from mino_scout.config import load_config

        raw = load_config().get("wda_urls")
        if isinstance(raw, dict):
            configured.extend((k, v) for k, v in raw.items() if isinstance(k, str) and isinstance(v, str) and v.strip())
    except Exception:
        pass
    chosen = next((v.strip().rstrip("/") for key, v in configured if _device_key(key) in aliases), "")
    if not chosen:
        return ""
    identity = _url_identity(chosen)
    for key, v in configured:
        if _device_key(key) in aliases:
            continue
        try:
            other = _url_identity(v.strip().rstrip("/"))
        except ValueError:
            continue
        if other == identity:
            raise ValueError("wda_configured_url_shared_by_devices")
    return chosen


def probe_url(route: WdaRoute, *, timeout_sec: float = 1.5) -> bool:
    try:
        req = urllib.request.Request(route.url + "/status", method="GET")
        with request_route(route, req, timeout=timeout_sec) as resp:
            return 200 <= int(resp.status) < 300
    except (RuntimeError, urllib.error.URLError, TimeoutError, OSError, ValueError):
        return False


def format_tunnel_url(tunnel_ip: str, port: int | None = None) -> str:
    tip = str(tunnel_ip or "").strip()
    if not tip:
        return ""
    try:
        ip = ipaddress.ip_address(tip)
    except ValueError:
        return ""
    if ip.is_loopback or ip.is_unspecified or ip.is_multicast or getattr(ip, "ipv4_mapped", None):
        return ""
    port = wda_port() if port is None else int(port)
    if ":" in tip and not tip.startswith("["):
        return f"http://[{tip}]:{port}"
    return f"http://{tip}:{port}"


_USBMUX_CACHE: dict[str, tuple[float, set[str]]] = {}


def usbmux_udids(*, network: bool = False) -> set[str]:
    """UDIDs visible to libimobiledevice (USB or ``idevice_id -n``)."""
    kind = "n" if network else "l"
    cached = _USBMUX_CACHE.get(kind)
    now = time.monotonic()
    if cached and now - cached[0] < 5.0:
        return set(cached[1])
    cmd = ["idevice_id", "-n" if network else "-l"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        _USBMUX_CACHE[kind] = (now, set())
        return set()
    if proc.returncode != 0:
        _USBMUX_CACHE[kind] = (now, set())
        return set()
    values = {line.strip() for line in (proc.stdout or "").splitlines() if line.strip()}
    _USBMUX_CACHE[kind] = (now, values)
    return set(values)


def _port_lock_dir() -> Path:
    suffix = str(os.getuid()) if hasattr(os, "getuid") else ""
    root = Path(tempfile.gettempdir()) / f"mino-scout-wda-ports-{suffix}"
    root.mkdir(mode=0o700, exist_ok=True)
    info = root.lstat()
    if (not stat.S_ISDIR(info.st_mode)
            or hasattr(os, "getuid") and (info.st_uid != os.getuid() or info.st_mode & 0o077)):
        raise RuntimeError("wda_port_lock_directory_invalid")
    return root


def _private_file(info) -> bool:
    return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            and (not hasattr(os, "getuid") or info.st_uid == os.getuid() and not info.st_mode & 0o077))


def _open_lock(path: Path) -> int | None:
    fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), 0o600)
    keep = False
    try:
        if not _private_file(os.fstat(fd)):
            raise RuntimeError("wda_port_lock_file_invalid")
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                return None
            raise
        keep = True
        return fd
    finally:
        if not keep:
            os.close(fd)


def _reserve_port(root: Path, port: int) -> int | None:
    fd = _open_lock(root / f"{port}.lock")
    if fd is None:
        return None
    keep = False
    try:
        # The lease is needed through listener verification. An unmanaged
        # listener can still prevent bind, even though it holds no Scout lock.
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            if os.name == "nt":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            try:
                sock.bind(("127.0.0.1", port))
            except OSError as exc:
                if exc.errno in {errno.EACCES, errno.EADDRINUSE} or getattr(exc, "winerror", None) == 10048:
                    return None
                raise
        keep = True
        return fd
    finally:
        if not keep:
            os.close(fd)


def _marker(root: Path, port: int) -> Path:
    return root / f"{port}.lease.json"


def _write_lease(root: Path, lease: _Lease) -> None:
    # One staging path per port, serialized by the held lifetime lock.
    staged = root / f"{lease.port}.lease.tmp"
    fd = os.open(staged, os.O_CREAT | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        if not _private_file(os.fstat(fd)):
            raise RuntimeError("wda_port_lease_file_invalid")
        handle.truncate(0)
        json.dump(asdict(lease), handle, separators=(",", ":"))
        handle.flush()
        os.fsync(fd)
    os.replace(staged, _marker(root, lease.port))


def _read_lease(root: Path, port: int, *, check_age=True) -> _Lease | None:
    try:
        fd = os.open(_marker(root, port), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(fd)
            if (not _private_file(info) or not 0 < info.st_size <= 512
                    or (check_age and not 0 <= time.time() - info.st_mtime <= _ORPHAN_AGE_SEC)):
                return None
            lease = _Lease(**json.loads(handle.read(513)))
        if (type(lease.version) is not int or lease.version != 1 or type(lease.owner) is not int
                or not hasattr(os, "getuid") or lease.owner != os.getuid()
                or type(lease.port) is not int or lease.port != port
                or type(lease.device_port) is not int or not 1 <= lease.device_port <= 65535
                or not isinstance(lease.udid_hash, str) or _SHA256.fullmatch(lease.udid_hash) is None
                or type(lease.parent_pid) is not int or not 1 < lease.parent_pid < 2**31
                or type(lease.parent_start) not in (float, int) or not 0 < lease.parent_start < 1e12
                or type(lease.child_pid) is not int or not 0 <= lease.child_pid < 2**31
                or type(lease.child_start) not in (float, int)
                or (lease.child_pid == 0 and lease.child_start != 0)
                or (lease.child_pid != 0 and (lease.child_pid in {1, lease.parent_pid}
                    or not lease.parent_start <= lease.child_start < 1e12))):
            return None
        return lease
    except (OSError, ValueError, TypeError):
        return None


def _clear_lease(root: Path, lease: _Lease) -> None:
    try:
        if _read_lease(root, lease.port, check_age=False) == lease:
            _marker(root, lease.port).unlink(missing_ok=True)
    except OSError:
        pass


def _process_listens(process, port: int) -> bool:
    return any(conn.status == psutil.CONN_LISTEN and conn.laddr == ("127.0.0.1", port)
               for conn in process.net_connections(kind="tcp4"))


def _owner_uid(process, uid) -> bool:
    ids = process.uids()
    return ids.real == ids.effective == uid


def _orphan(lease: _Lease):
    """Check every component; an inaccessible or recycled PID is never proof."""
    if not lease.child_pid or lease.child_pid == os.getpid() or lease.parent_pid == os.getpid():
        return None
    try:
        psutil.Process(lease.parent_pid).create_time()
        # Even a reused parent PID or an unreaped zombie is not a kill grant.
        return None
    except psutil.NoSuchProcess:
        pass
    process = psutil.Process(lease.child_pid)
    if process.create_time() != lease.child_start or not _owner_uid(process, lease.owner):
        return None
    argv = process.cmdline()
    if (len(argv) != 7 or Path(argv[0]).name != "iproxy" or Path(process.exe()).name != "iproxy"
            or argv[1] != "-u" or not _valid_udid(argv[2]) or _device_hash(argv[2]) != lease.udid_hash
            or argv[3:5] != ["-s", "127.0.0.1"] or argv[5] not in {"-l", "-n"}
            or argv[6] != f"{lease.port}:{lease.device_port}" or not _process_listens(process, lease.port)
            or not process.is_running()):
        return None
    return process


def _process_gone(process) -> bool:
    try:
        return not process.is_running() or process.status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


def _reap_orphan(root: Path, port: int, *, udid_hash=None, device_port=None) -> int | None:
    """Return the ordinary bind-checked lifetime lease after verified cleanup."""
    if os.name != "posix" or not hasattr(os, "getuid"):
        return None
    janitor = None
    try:
        janitor = _open_lock(root / f"{port}.janitor.lock")
        if janitor is None:
            return None
        lease = _read_lease(root, port)
        if (lease is None or (udid_hash is not None and udid_hash != lease.udid_hash)
                or (device_port is not None and device_port != lease.device_port)):
            return None
        process = _orphan(lease)
        if process is None or _read_lease(root, port) != lease:
            return None
        deadline = time.monotonic() + _ORPHAN_DEADLINE_SEC
        # psutil guards against PID reuse immediately before signalling.
        process.terminate()
        try:
            process.wait(timeout=min(.12, max(0.0, deadline - time.monotonic())))
        except psutil.TimeoutExpired:
            # A reparented zombie is not ours to waitpid/reap, but it cannot
            # keep a listener or descriptor once the kernel closes it.
            pass
        while True:
            fd = _reserve_port(root, port) if _process_gone(process) else None
            if fd is not None:
                _clear_lease(root, lease)
                return fd
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            time.sleep(min(.025, remaining))
    except (psutil.Error, OSError, RuntimeError, ValueError):
        return None
    finally:
        if janitor is not None:
            os.close(janitor)


def _valid_udid(value: str) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-fA-F-]{8,64}", value) and _device_key(value))


def _start_proxy(cmd, fd, *, gated):
    if gated:
        # The parent arms this pipe only after committing the full identity.
        # EOF on SIGKILL cannot start iproxy; exec preserves PID, age and lock.
        return subprocess.Popen(
            ["/bin/sh", "-c", 'IFS= read -r ready && [ "$ready" = ready ] || exit 1; exec "$@" </dev/null',
             "scout-iproxy-gate", *cmd],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, pass_fds=(fd,),
        )
    return subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _listening(forward: _Forward) -> bool:
    if forward.process.poll() is not None:
        return False
    try:
        return _process_listens(psutil.Process(forward.process.pid), forward.port)
    except psutil.Error:
        return False


def _close_forward(forward: _Forward) -> None:
    """Caller owns the forward table lock. Do not release a live listener's lease."""
    if _FORWARDS.get(forward.key) is not forward:
        return
    forward.closing = True
    if forward.users:
        return
    proc = forward.process
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=1)
    except (OSError, subprocess.TimeoutExpired):
        if proc.poll() is None:
            return
    with _FORWARD_LOCK:
        _FORWARDS.pop(forward.key)
    if forward.lease is not None:
        _clear_lease(forward.lease_root, forward.lease)
    os.close(forward.fd)


def _janitor_sweep() -> None:
    global _janitor_cursor
    if os.name != "posix" or not hasattr(os, "getuid"):
        return
    try:
        root = _port_lock_dir()
        values = [int(match[1]) for row in root.iterdir() if (match := _MARKER_NAME.fullmatch(row.name))]
    except (OSError, ValueError, RuntimeError):
        return
    ports = sorted(port for port in values if _PORT_BASE <= port < _PORT_BASE + _PORT_COUNT)
    if not ports:
        return
    offset = _janitor_cursor % len(ports)
    for port in (ports[offset:] + ports[:offset])[:_JANITOR_BATCH]:
        fd = _reap_orphan(root, port)
        if fd is not None:
            os.close(fd)
    _janitor_cursor = (offset + _JANITOR_BATCH) % len(ports)


def reap_iproxy() -> None:
    global _next_janitor_at
    with _FORWARD_LOCK:
        now = time.monotonic()
        idle = now - _FORWARD_IDLE_SEC
        forwards = list(_FORWARDS.values())
        sweep = now >= _next_janitor_at
        if sweep:
            _next_janitor_at = now + _JANITOR_INTERVAL_SEC
    for forward in forwards:
        with _forward_lock(forward.key):
            if _FORWARDS.get(forward.key) is not forward:
                continue
            if (forward.closing or forward.process.poll() is not None
                    or (not forward.users and forward.last_used < idle)):
                _close_forward(forward)
            elif forward.lease is not None and now - forward.marker_written >= _LEASE_REFRESH_SEC:
                try:
                    _write_lease(forward.lease_root, forward.lease)
                    forward.marker_written = now
                except (OSError, RuntimeError):
                    pass
    if sweep:
        _janitor_sweep()


def stop_iproxy() -> None:
    with ExitStack() as stack:
        for stripe in _FORWARD_STRIPES:
            stack.enter_context(stripe)
        for forward in list(_FORWARDS.values()):
            _close_forward(forward)


atexit.register(stop_iproxy)


def _proxy_route(forward: _Forward) -> WdaRoute:
    return WdaRoute(f"http://127.0.0.1:{forward.port}", forward)


def ensure_iproxy(hardware_udid: str, *, device_port: int | None = None, network: bool = False) -> WdaRoute:
    """Reserve an exclusive loopback port and verify this device's spawned listener."""
    udid = str(hardware_udid or "").strip()
    if not _valid_udid(udid):
        raise RuntimeError("iproxy 硬件 UDID 无效")
    device_port = wda_port() if device_port is None else int(device_port)
    if not 1 <= device_port <= 65535:
        raise ValueError("wda_device_port_invalid")
    key = (_device_key(udid), device_port, network)
    with _forward_lock(key):
        old = _FORWARDS.get(key)
        if old is not None:
            if not old.closing and _listening(old):
                return _proxy_route(old)
            _close_forward(old)
            if key in _FORWARDS:
                raise RuntimeError("wda_forward_retirement_unconfirmed")
        root = _port_lock_dir()
        device_hash = _device_hash(udid)
        inspections = 0
        for port in _forward_ports(udid):
            fd = _reserve_port(root, port)
            if fd is None and inspections < _JANITOR_BATCH:
                fd = _reap_orphan(root, port, udid_hash=device_hash, device_port=device_port)
                inspections += 1
            if fd is not None:
                break
        else:
            raise RuntimeError("wda_no_free_forward_port")
        cmd = ["iproxy", "-u", udid, "-s", "127.0.0.1", "-n" if network else "-l", f"{port}:{device_port}"]
        lease = None
        try:
            if os.name == "posix" and hasattr(os, "getuid"):
                parent = psutil.Process(os.getpid())
                uid = os.getuid()
                if not _owner_uid(parent, uid):
                    raise RuntimeError("wda_proxy_owner_unavailable")
                lease = _Lease(1, uid, device_hash, port, device_port, parent.pid, parent.create_time())
                _write_lease(root, lease)
            proc = _start_proxy(cmd, fd, gated=lease is not None)
        except BaseException:
            if lease is not None:
                _clear_lease(root, lease)
            os.close(fd)
            raise
        forward = _Forward(key, port, fd, proc, last_used=time.monotonic(), lease_root=root, lease=lease)
        with _FORWARD_LOCK:
            _FORWARDS[key] = forward
        try:
            if lease is not None:
                try:
                    child = psutil.Process(proc.pid)
                    if not _owner_uid(child, lease.owner):
                        raise RuntimeError("wda_proxy_owner_unavailable")
                    child_start = child.create_time()
                    if proc.pid == lease.parent_pid or not lease.parent_start <= child_start < 1e12:
                        raise RuntimeError("wda_proxy_identity_unavailable")
                    committed = replace(lease, child_pid=proc.pid, child_start=child_start)
                    forward.lease = committed
                    _write_lease(root, committed)
                    forward.marker_written = time.monotonic()
                    proc.stdin.write(b"ready\n")
                    proc.stdin.flush()
                except BaseException:
                    _clear_lease(root, lease)
                    raise
                finally:
                    proc.stdin.close()
            deadline = time.monotonic() + 1.0
            while proc.poll() is None and time.monotonic() < deadline:
                if _listening(forward):
                    SLog.i(TAG, f"iproxy {udid} → 127.0.0.1:{port} network={network}")
                    return _proxy_route(forward)
                time.sleep(0.05)
            raise RuntimeError("wda_iproxy_listener_unverified")
        except BaseException:
            _close_forward(forward)
            raise


@contextmanager
def request_route(route: WdaRoute, request: urllib.request.Request, *, timeout: float):
    if not request.full_url.startswith(route.url + "/"):
        raise ValueError("wda_request_outside_route")
    forward = route.forward
    if forward is not None:
        with _forward_lock(forward.key):
            if _FORWARDS.get(forward.key) is not forward or forward.closing or not _listening(forward):
                raise RuntimeError("wda_forward_binding_lost")
            forward.users += 1
    try:
        with _WDA_OPENER.open(request, timeout=timeout) as response:
            yield response
    finally:
        if forward is not None:
            with _forward_lock(forward.key):
                forward.users -= 1
                forward.last_used = time.monotonic()
                if forward.closing:
                    _close_forward(forward)


def _direct_routes(link: dict[str, Any]):
    core_id = str(link.get("udid") or link.get("core_id") or "").strip()
    hardware = str(link.get("hardware_udid") or "").strip() or core_id
    tunnel = "" if link.get("inventory_stale") else format_tunnel_url(link.get("tunnel_ip", ""))
    addrs = (configured_url(core_id, hardware), tunnel)
    return [WdaRoute(url) for url in dict.fromkeys(addrs) if url]


def resolve_wda_route(link: dict[str, Any], *, start_forward: bool = True) -> WdaRoute:
    """Resolve only addresses belonging to the requested device."""
    core_id = str(link.get("udid") or link.get("core_id") or "").strip()
    hardware = str(link.get("hardware_udid") or "").strip() or core_id
    if not hardware:
        raise ValueError("wda_target_identity_required")
    if link.get("state") == "disconnected":
        raise RuntimeError("wda_target_disconnected")
    reap_iproxy()
    for route in _direct_routes(link):
        if probe_url(route):
            return route
    errors: list[str] = []
    if start_forward:
        usb = _device_key(hardware) in {_device_key(udid) for udid in usbmux_udids(network=False)}
        net = not usb and _device_key(hardware) in {_device_key(udid) for udid in usbmux_udids(network=True)}
        if usb or net or str(link.get("transport") or "").strip().lower() in {"wired", "usb"}:
            try:
                route = ensure_iproxy(hardware, network=net)
                if probe_url(route):
                    return route
            except (OSError, RuntimeError, ValueError) as exc:
                errors.append(str(exc))
    refreshed = refresh_link_tunnel(link)
    if (refreshed and refreshed.get("state") != "disconnected"
            and _device_key(refreshed.get("hardware_udid") or core_id) == _device_key(hardware)):
        for route in _direct_routes(refreshed):
            if probe_url(route):
                return route
    detail = "；".join(errors) or "没有可用的独立地址"
    raise RuntimeError(
        f"设备 {link.get('name') or hardware} 的 WDA 不可达（{detail}）。"
        "请启动本设备的 WDA，或为本设备配置 MINO_WDA_URL_<udid> / config.wda_urls。"
    )


def resolve_wda_url(link: dict[str, Any], *, start_forward: bool = True) -> str:
    return resolve_wda_route(link, start_forward=start_forward).url


def refresh_link_tunnel(link: dict[str, Any]) -> dict[str, Any] | None:
    core_id = str(link.get("udid") or "").strip()
    if not core_id:
        return None
    try:
        from mino_scout.platform.ios.wda_session import describe_device

        fresh = describe_device(core_id)
    except Exception:
        return None
    if not fresh:
        return None
    merged = dict(link)
    merged.update(fresh)
    return merged


def wait_reachable(link: dict[str, Any], *, timeout_sec: float = 45.0) -> str:
    deadline = time.monotonic() + max(1.0, float(timeout_sec))
    last = ""
    while time.monotonic() < deadline:
        try:
            return resolve_wda_url(link, start_forward=True)
        except Exception as exc:
            last = str(exc)
            time.sleep(1.0)
    raise RuntimeError(last or "等待 WDA 超时")


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def parse_devicectl_json(raw: str) -> dict[str, Any]:
    text = str(raw or "").strip()
    if not text:
        return {}
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        if start < 0:
            return {}
        try:
            payload = json.loads(text[start:])
        except json.JSONDecodeError:
            return {}
    return payload if isinstance(payload, dict) else {}
