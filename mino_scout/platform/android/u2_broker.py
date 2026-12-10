"""The Scout supervisor owns one UiAutomation lane and SDK session per ADB serial."""
from __future__ import annotations

import errno
import hashlib
import importlib.metadata
import json
import math
import multiprocessing
import os
import queue
import re
import stat
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mino_scout.platform.android.ime_activity import activity


SDK_VERSION = "3.7.0"
MAX_SECONDS = 15.0
MAX_XML_BYTES = 2 * 1024 * 1024
_MAX_REPLY_BYTES = MAX_XML_BYTES * 2 + 4096
_OBSERVATION_TTL = 4.0
_SERIAL = re.compile(r"[A-Za-z0-9_.:%\[\]-]{1,255}\Z")
_TOKEN = re.compile(r"[a-f0-9]{32}\Z")
_BUSY = "android_uiautomation_busy"
_STOPPED = "android_uiautomation_stopped"
_UNKNOWN = "android_uiautomation_write_unknown"
_STALE = "android_uiautomation_observation_stale"
_IPC = "android_uiautomation_ipc_unavailable"


class UiAutomationFault(RuntimeError):
    def __init__(self, code, started="no"):
        self.code, self.started = code, started
        super().__init__(code)


def _ensure_request(serial, op, args):
    if not isinstance(serial, str) or _SERIAL.fullmatch(serial) is None or type(args) is not dict:
        raise UiAutomationFault("android_uiautomation_request_invalid")
    if op == "dump" and set(args) == {"anchor"} and type(args["anchor"]) is bool:
        return
    if (op == "click" and set(args) == {"x", "y", "observation"}
            and all(type(args[key]) is int and 0 <= args[key] <= 65535 for key in ("x", "y"))
            and isinstance(args["observation"], str)
            and (args["observation"] == "" or _TOKEN.fullmatch(args["observation"]))):
        return
    raise UiAutomationFault("android_uiautomation_request_invalid")


def _require_owner_process():
    if multiprocessing.parent_process() is not None:
        raise UiAutomationFault("android_uiautomation_worker_requires_broker")


def _owner_root():
    if os.name == "nt":
        return Path.home() / "AppData" / "Local" / "MinoScout" / "u2-owner"
    return Path("/tmp") / f"mino-scout-u2-owner-{os.getuid()}"


def _owner_lease(serial):
    # Hold the fd until the owner process exits, including the SDK's atexit teardown.
    root = _owner_root()
    fd = None
    try:
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if root.is_symlink() or (os.name != "nt" and (root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077)):
            raise OSError(errno.EACCES, "invalid owner directory")
        path = root / (hashlib.sha256(serial.encode()).hexdigest() + ".lock")
        if path.is_symlink():
            raise OSError(errno.ELOOP, "invalid owner lock")
        fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or (os.name != "nt" and info.st_uid != os.getuid()):
            raise OSError(errno.EACCES, "invalid owner lock")
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except OSError as exc:
        if fd is not None:
            os.close(fd)
        if exc.errno in {errno.EAGAIN, errno.EACCES, errno.EDEADLK}:
            raise UiAutomationFault(_BUSY) from exc
        raise UiAutomationFault("android_uiautomation_owner_unavailable") from exc


class _Sdk:
    def __init__(self):
        _require_owner_process()
        try:
            if importlib.metadata.version("uiautomator2") != SDK_VERSION:
                raise UiAutomationFault("android_uiautomation_sdk_contract_unknown", "unknown")
            import uiautomator2 as u2
            from uiautomator2.core import _jsonrpc_call
        except (ImportError, importlib.metadata.PackageNotFoundError) as exc:
            raise UiAutomationFault("android_uiautomation_sdk_unavailable") from exc
        self.connect = u2.connect
        self._send_once = _jsonrpc_call

    def click_once(self, device, x, y, timeout):
        # Device.click/Device.jsonrpc would transparently recover and replay on HTTPError.
        return self._send_once(device._dev, device._device_server_port, "click", [x, y], timeout, False)


@dataclass
class _Work:
    scope: str
    done: threading.Event = field(default_factory=threading.Event)
    abandoned: bool = False
    started: bool = False
    result: dict | None = None
    error: UiAutomationFault | None = None


@dataclass
class _Lane:
    owner_fd: int | None = None
    sdk: _Sdk | None = None
    device: Any = None
    active: _Work | None = None
    uncertain: bool = False
    uncertain_scope: str = ""
    read_failed: bool = False
    captures: dict[str, tuple[str, float]] = field(default_factory=dict)


class UiAutomationBroker:
    def __init__(self):
        self._lock = threading.Lock()
        self._lanes: dict[str, _Lane] = {}

    def call(self, serial, op, args, *, deadline, scope="", live=lambda: True):
        _require_owner_process()
        _ensure_request(serial, op, args)
        if not _is_live(live, deadline):
            raise UiAutomationFault(_STOPPED)
        with self._lock:
            # Stop proof observes work under this lock after marking the job closed.
            if not _is_live(live, deadline):
                raise UiAutomationFault(_STOPPED)
            lane = self._lanes.setdefault(serial, _Lane())
            if lane.active is not None:
                raise UiAutomationFault(_BUSY)
            if (lane.uncertain or lane.read_failed) and (op == "click" or args["anchor"]):
                raise UiAutomationFault(_STALE)
            observation = args.get("observation")
            if observation:
                capture_scope, when = lane.captures.get(observation, (None, float("-inf")))
                if capture_scope != scope or time.monotonic() - when > _OBSERVATION_TTL:
                    raise UiAutomationFault(_STALE)
            work = _Work(scope)
            lane.active = work
            thread = threading.Thread(target=self._run, args=(lane, work, serial, op, args, deadline, scope, live),
                                      name="scout-android-u2", daemon=True)
            try:
                thread.start()
            except BaseException:
                lane.active = None
                raise
        while not work.done.is_set() and _is_live(live, deadline):
            work.done.wait(max(0, min(.05, deadline - time.monotonic())))
        with self._lock:
            if not work.done.is_set():
                work.abandoned = True
                if work.started:
                    lane.uncertain = True
                    lane.uncertain_scope = scope
                    raise UiAutomationFault(_UNKNOWN, "unknown")
                raise UiAutomationFault(_STOPPED)
            if work.error is not None:
                raise work.error
            return work.result

    def attempt_state(self, serial, attempt_id):
        with self._lock:
            lane = self._lanes.get(serial)
            return (bool(lane and lane.active and lane.active.scope == attempt_id),
                    bool(lane and lane.uncertain and lane.uncertain_scope == attempt_id))

    def _run(self, lane, work, serial, op, args, deadline, scope, live):
        result = error = None
        try:
            with activity.use(serial) as admitted:
                if not admitted:
                    raise UiAutomationFault(_BUSY)
                result = self._perform(lane, work, serial, op, args, deadline, scope, live)
        except UiAutomationFault as exc:
            error = exc
        except Exception:
            error = UiAutomationFault(_UNKNOWN if work.started else "android_uiautomation_read_failed",
                                      "unknown" if work.started else "no")
            if not work.started:
                # A second Device would register another atexit stop for the same serial.
                # Explicit reads can recover through the original pinned SDK session.
                lane.read_failed = lane.device is not None
                lane.captures.clear()
        finally:
            still_live = _is_live(live, deadline)
            with self._lock:
                if error is not None and error.started == "unknown":
                    lane.uncertain = True
                    lane.uncertain_scope = scope
                    lane.captures.clear()
                if result is not None and not work.abandoned and still_live:
                    if op == "dump":
                        token = uuid.uuid4().hex
                        lane.captures[token] = (scope, time.monotonic())
                        while len(lane.captures) > 16:
                            lane.captures.pop(next(iter(lane.captures)))
                        if not args["anchor"]:
                            lane.uncertain = False
                            lane.uncertain_scope = ""
                            lane.read_failed = False
                        result["observation"] = token
                    work.result = result
                elif error is None:
                    if work.started:
                        lane.uncertain = True
                        lane.uncertain_scope = scope
                    error = UiAutomationFault(_UNKNOWN if work.started else _STOPPED,
                                              "unknown" if work.started else "no")
                work.error = error
                lane.active = None
                work.done.set()

    def _perform(self, lane, work, serial, op, args, deadline, scope, live):
        if not _is_live(live, deadline):
            raise UiAutomationFault(_STOPPED)
        if lane.owner_fd is None:
            lane.owner_fd = _owner_lease(serial)
        if lane.sdk is None:
            lane.sdk = _Sdk()
        if lane.device is None:
            lane.device = lane.sdk.connect(serial)
        still_live = _is_live(live, deadline)
        with self._lock:
            remaining = deadline - time.monotonic()
            if work.abandoned or not still_live or remaining <= 0:
                raise UiAutomationFault(_STOPPED)
            if op == "click":
                observation = args.get("observation")
                if observation:
                    capture_scope, when = lane.captures.get(observation, (None, float("-inf")))
                    if capture_scope != scope or time.monotonic() - when > _OBSERVATION_TTL:
                        raise UiAutomationFault(_STALE)
                work.started = True
                lane.captures.clear()
        if op == "click":
            if lane.sdk.click_once(lane.device, args["x"], args["y"], remaining) is not True:
                raise UiAutomationFault(_UNKNOWN, "unknown")
            return {"ok": True}
        xml = lane.device.dump_hierarchy(compressed=False)
        try:
            # Validate the observation before it can lift a prior write fence.
            if (not isinstance(xml, str) or len(xml.encode("utf-8")) > MAX_XML_BYTES
                    or "<!DOCTYPE" in xml
                    or len(json.dumps(xml, ensure_ascii=False).encode()) > _MAX_REPLY_BYTES - 256):
                raise ValueError("invalid hierarchy")
            root = ET.fromstring(xml)
            if root.tag != "hierarchy" or root.find(".//node") is None:
                raise ValueError("empty hierarchy")
            stack = [(root, 0)]
            while stack:
                node, depth = stack.pop()
                if depth > 128:
                    raise ValueError("hierarchy exceeds maximum depth")
                stack.extend((child, depth + 1) for child in node)
        except (ValueError, ET.ParseError) as exc:
            lane.captures.clear()
            raise UiAutomationFault("android_uiautomation_invalid_dump") from exc
        return {"xml": xml}


def _is_live(live, deadline):
    try:
        return time.monotonic() < deadline and live()
    except Exception:
        return False


BROKER = UiAutomationBroker()


class WorkerUiClient:
    def __init__(self, pipe, serial, run_id, attempt_id, *, write_live=lambda: True):
        self.pipe, self.serial, self.run_id, self.attempt_id = pipe, serial, run_id, attempt_id
        self.write_live = write_live
        self._lock = threading.Lock()
        self._replies = queue.Queue(1)
        self._reader = None
        self._failed = False
        self._next_request_id = 1

    def _read(self):
        # A partially transferred XML frame must not keep the caller past its deadline.
        try:
            while True:
                self._replies.put(json.loads(self.pipe.recv_bytes(_MAX_REPLY_BYTES)))
        except (OSError, EOFError, ValueError):
            self._replies.put(None)

    def __call__(self, serial, op, args, *, deadline, live=lambda: True):
        mail_request = isinstance(op, str) and op.startswith("mail.")
        if not mail_request:
            _ensure_request(serial, op, args)
        if serial != self.serial:
            raise UiAutomationFault("android_uiautomation_scope_mismatch")
        if not self._lock.acquire(timeout=max(0, deadline - time.monotonic())):
            raise UiAutomationFault(_BUSY)
        try:
            if self.pipe is None or self._failed:
                raise UiAutomationFault(_IPC)
            if not _is_live(live, deadline):
                raise UiAutomationFault(_STOPPED)
            if self._reader is None:
                self._reader = threading.Thread(target=self._read, name="scout-android-u2-reply", daemon=True)
                self._reader.start()
            request_id = self._next_request_id
            pending = json.dumps({"id": request_id, "serial": serial, "run_id": self.run_id,
                                  "attempt_id": self.attempt_id, "op": op, "args": args,
                                  "deadline": deadline}, separators=(",", ":")).encode()
            if len(pending) > 4096:
                raise UiAutomationFault("android_uiautomation_request_invalid")
            try:
                self._next_request_id += 1
                self.pipe.send_bytes(pending)
                while _is_live(live, deadline):
                    try:
                        reply = self._replies.get(timeout=max(0, min(.05, deadline - time.monotonic())))
                    except queue.Empty:
                        continue
                    if not isinstance(reply, dict) or type(reply.get("id")) is not int or reply["id"] != request_id:
                        break
                    if reply.get("error"):
                        if not isinstance(reply["error"], str) or reply.get("started") not in {"no", "unknown"}:
                            break
                        raise UiAutomationFault(reply["error"], reply["started"])
                    result = reply["result"]
                    if ((mail_request and isinstance(result, dict))
                            or (op == "click" and result == {"ok": True}) or (op == "dump"
                            and isinstance(result.get("xml"), str) and _TOKEN.fullmatch(result["observation"]))):
                        return result
                    break
            except (OSError, EOFError, ValueError, TypeError, KeyError, AttributeError):
                pass
            self._failed = True  # No second send on a possibly desynchronized pipe.
            raise UiAutomationFault(_IPC, "unknown" if op == "click" else "no")
        finally:
            self._lock.release()


def serve_worker(pipe, *, serial, run_id, attempt_id, stopped, write_allowed, broker=None, mail=None, mail_only=False):
    try:
        return _serve_worker(pipe, serial, run_id, attempt_id, stopped, write_allowed, broker, mail, mail_only)
    finally:
        if mail is not None:
            mail.close()


def _serve_worker(pipe, serial, run_id, attempt_id, stopped, write_allowed, broker, mail, mail_only):
    from mino_scout.plugins.mail_otp import MailOtpError
    from mino_scout.server_comm.mail_ipc import OPS

    broker = BROKER if broker is None else broker
    with pipe:
        next_request_id = 1
        while not stopped():
            try:
                if not pipe.poll(.1):
                    continue
                raw = json.loads(pipe.recv_bytes(4096))
            except (OSError, EOFError, ValueError):
                return
            if (not isinstance(raw, dict) or type(raw.get("id")) is not int or raw["id"] != next_request_id):
                return
            next_request_id += 1
            op = None
            try:
                if (set(raw) != {"id", "serial", "run_id", "attempt_id", "op", "args", "deadline"}
                        or (raw["serial"], raw["run_id"], raw["attempt_id"]) != (serial, run_id, attempt_id)):
                    raise UiAutomationFault("android_uiautomation_scope_mismatch")
                value = raw["deadline"]
                if (type(value) not in (int, float) or not -1e16 < value < 1e16 or not math.isfinite(value)):
                    raise UiAutomationFault("android_uiautomation_request_invalid")
                op = raw["op"]
                deadline = min(value, time.monotonic() + MAX_SECONDS)
                if type(op) is str and op in OPS and mail is not None:
                    reply = {"result": mail.dispatch(op, raw["args"], deadline)}
                elif mail_only:
                    raise UiAutomationFault("android_uiautomation_scope_mismatch")
                else:
                    reply = {"result": broker.call(
                        serial, op, raw["args"], deadline=deadline, scope=attempt_id,
                        live=lambda op=op: not stopped() and (op != "click" or write_allowed()),
                    )}
            except UiAutomationFault as exc:
                reply = {"error": exc.code, "started": exc.started}
            except MailOtpError as exc:
                reply = {"error": str(exc), "started": "no"}
            secret_reply = type(op) is str and op == "mail.status" and "code" in reply.get("result", {})
            packet = json.dumps({"id": raw["id"], **reply}, ensure_ascii=False).encode()
            if secret_reply:
                packet = bytearray(packet)
            try:
                pipe.send_bytes(packet)
            except (OSError, EOFError):
                return
            finally:
                if secret_reply:
                    packet[:] = b"\0" * len(packet)
                reply.clear()
