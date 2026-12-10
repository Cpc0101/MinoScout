"""Owned scratch roots for unpacked script sources."""
from __future__ import annotations

import errno
import json
import math
import os
import re
import shutil
import stat
import time
import uuid
from pathlib import Path

from mino_scout.runtime.records import identifier

MANIFEST_VERSION = 1
TTL_SECONDS = 14 * 24 * 60 * 60
_LEAF = re.compile(r"[0-9a-f]{32}\Z")
_MARKER = "manifest.json"
_LOCK = ".lease"
_JANITOR_LOCK = ".janitor.lock"
_MAX_MANIFEST_BYTES = 8192
_MAX_SCAN = 256
_MAX_BATCH = 32


def _is_link(path: Path):
    try:
        info = path.lstat()
        reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        return (stat.S_ISLNK(info.st_mode)
                or bool(reparse and getattr(info, "st_file_attributes", 0) & reparse)
                or bool(getattr(os.path, "isjunction", lambda _: False)(path)))
    except OSError:
        return True


def workspace_root(store):
    """Keep disposable checkouts separate from the evidence shard."""
    execution_root = Path(store.root)
    if _is_link(execution_root) or not execution_root.is_dir():
        raise ValueError("script_workspace_root_invalid")
    parent = execution_root.parent
    if _is_link(parent):
        raise ValueError("script_workspace_root_invalid")
    root = parent / "script-scratch"
    try:
        root.mkdir(mode=0o700)
    except FileExistsError:
        pass
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or _is_link(root):
        raise ValueError("script_workspace_root_invalid")
    resolved = root.resolve(strict=True)
    if resolved.parent != parent.resolve(strict=True):
        raise ValueError("script_workspace_root_invalid")
    return resolved


def _lock_fd(path: Path, *, create: bool, blocking: bool = False, exclusive: bool = False):
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    if create:
        flags |= os.O_CREAT
        if exclusive:
            flags |= os.O_EXCL
    else:
        flags |= getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or _is_link(path):
            raise OSError("script_workspace_lock_invalid")
        if os.name == "nt" and info.st_size == 0:
            os.write(fd, b"\0")
            os.fsync(fd)
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    os.lseek(fd, 0, os.SEEK_SET)
                    mode = msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK
                    msvcrt.locking(fd, mode, 1)
                else:
                    import fcntl
                    mode = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
                    fcntl.flock(fd, mode)
                return fd
            except OSError as exc:
                if blocking and exc.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                    time.sleep(0.025)
                    continue
                os.close(fd)
                return None
    except BaseException:
        os.close(fd)
        raise


def _unlock_close(fd):
    if fd is None:
        return
    try:
        if os.name == "nt":
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass


def _manifest(path: Path):
    marker = path / _MARKER
    info = marker.lstat()
    if not stat.S_ISREG(info.st_mode) or _is_link(marker) or info.st_size > _MAX_MANIFEST_BYTES:
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(marker, flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode) or _is_link(marker):
            return None
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            fd = -1
            value = json.load(stream)
    finally:
        if fd >= 0:
            os.close(fd)
    return value if isinstance(value, dict) else None


def _valid_manifest(path: Path, value, *, owner: str | None = None):
    expected = {"version", "workspace_id", "task_id", "attempt_id", "owner_user_id", "record_store_id",
                "created_at", "ttl_seconds", "expires_at"}
    if not isinstance(value, dict) or set(value) != expected:
        return False
    if value.get("version") != MANIFEST_VERSION or value.get("workspace_id") != path.name or not _LEAF.fullmatch(path.name):
        return False
    try:
        identifier(value["task_id"])
        identifier(value["attempt_id"])
    except (TypeError, ValueError):
        return False
    recorded_owner = value.get("owner_user_id")
    store_id = value.get("record_store_id")
    if (not isinstance(recorded_owner, str) or not recorded_owner or len(recorded_owner) > 255
            or any(ord(c) < 32 for c in recorded_owner)
            or not isinstance(store_id, str) or re.fullmatch(r"[0-9a-f]{32}", store_id) is None
            or owner is not None and recorded_owner != owner):
        return False
    created, ttl, expires = value.get("created_at"), value.get("ttl_seconds"), value.get("expires_at")
    if (type(created) not in (int, float) or type(ttl) is not int or type(expires) not in (int, float)
            or ttl != TTL_SECONDS or not math.isfinite(created) or created <= 0
            or not math.isfinite(expires) or expires != created + ttl):
        return False
    return True


class ScriptWorkspace:
    """A one-attempt source checkout. Abrupt exit leaves a locked orphan marker."""

    def __init__(self, path: Path, fd: int, marker: dict):
        self.path, self._fd, self.marker = path, fd, marker

    @classmethod
    def create(cls, store, task_id: str, attempt_id: str, owner_user_id: str):
        task_id, attempt_id = identifier(task_id), identifier(attempt_id)
        owner_user_id = str(owner_user_id or "")
        if not owner_user_id or len(owner_user_id) > 255 or any(ord(c) < 32 for c in owner_user_id):
            raise ValueError("script_workspace_owner_invalid")
        store_id = store.admission_store_id(task_id)
        status = store.status(task_id, attempt_id, expected_store_id=store_id)
        metadata = store.metadata(task_id, attempt_id, expected_store_id=store_id)
        if (status.get("sealed") or status.get("owner_user_id") != owner_user_id
                or metadata.get("owner_user_id") != owner_user_id):
            raise ValueError("script_workspace_scope_invalid")
        root = workspace_root(store)
        workspace_id = uuid.uuid4().hex
        path = root / workspace_id
        path.mkdir(mode=0o700)
        fd = None
        try:
            fd = _lock_fd(path / _LOCK, create=True, blocking=False, exclusive=True)
            if fd is None:
                raise OSError("script_workspace_lock_unavailable")
            created = time.time()
            marker = {"version": MANIFEST_VERSION, "workspace_id": workspace_id,
                      "task_id": task_id, "attempt_id": attempt_id,
                      "owner_user_id": owner_user_id, "record_store_id": store_id,
                      "created_at": created, "ttl_seconds": TTL_SECONDS,
                      "expires_at": created + TTL_SECONDS}
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            marker_fd = os.open(path / _MARKER, flags, 0o600)
            with os.fdopen(marker_fd, "w", encoding="utf-8") as stream:
                json.dump(marker, stream, sort_keys=True, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
            # The worker must replace this durable preparation fence before
            # executing any checkout code. An absent/old fence proves nothing.
            store.update_metadata(task_id, attempt_id, {"scratch_checkout": {
                "workspace_id": workspace_id, "phase": "preparing"}})
            return cls(path, fd, marker)
        except BaseException:
            _unlock_close(fd)
            try:
                shutil.rmtree(path)
            except OSError:
                pass
            raise

    def cleanup(self):
        fd, self._fd = self._fd, None
        _unlock_close(fd)
        try:
            root = workspace_root_from_path(self.path)
            if not _contained_leaf(root, self.path):
                return False
            marker = _manifest(self.path)
            if marker != self.marker:
                return False
            shutil.rmtree(self.path)
            return True
        except (OSError, ValueError, TypeError):
            return False

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.cleanup()


def workspace_root_from_path(path: Path):
    root = Path(path).parent
    if _is_link(root) or not root.is_dir():
        raise ValueError("script_workspace_root_invalid")
    resolved = root.resolve(strict=True)
    if resolved != root.absolute():
        raise ValueError("script_workspace_root_invalid")
    return resolved


def _contained_leaf(root: Path, path: Path):
    try:
        if path.parent != root or _is_link(path) or not path.is_dir():
            return False
        return path.resolve(strict=True).parent == root.resolve(strict=True)
    except OSError:
        return False


def _contains_symlink(root: Path):
    try:
        for current, dirs, files in os.walk(root, followlinks=False):
            for name in dirs + files:
                if _is_link(Path(current) / name):
                    return True
        return False
    except OSError:
        return True


def collect(store, owner_user_id: str, *, now: float | None = None, batch_limit: int = _MAX_BATCH):
    """Delete only stale, locked-out scratch whose durable record proves safety."""
    removed, examined = [], 0
    now = time.time() if now is None else now
    try:
        if type(now) not in (int, float) or not math.isfinite(now) or now <= 0:
            return removed
        limit = max(1, min(int(batch_limit), _MAX_BATCH))
    except (TypeError, ValueError, OverflowError):
        return removed
    try:
        root = workspace_root(store)
        janitor_fd = _lock_fd(root / _JANITOR_LOCK, create=True, blocking=False)
        if janitor_fd is None:
            return removed
    except (OSError, ValueError):
        return removed
    try:
        try:
            os.lseek(janitor_fd, 0, os.SEEK_SET)
            cursor = os.read(janitor_fd, 256).strip(b"\0").decode("ascii", "ignore")
            candidates = sorted(root.iterdir(), key=lambda p: (p.name <= cursor, p.name))
        except OSError:
            return removed
        for path in candidates:
            if examined >= _MAX_SCAN or len(removed) >= limit:
                break
            if not _LEAF.fullmatch(path.name):
                continue
            examined += 1
            cursor = path.name
            try:
                if not _contained_leaf(root, path):
                    continue
                if not stat.S_ISDIR(path.lstat().st_mode):
                    continue
                fd = _lock_fd(path / _LOCK, create=False, blocking=False)
                if fd is None:
                    continue
                try:
                    marker = _manifest(path)
                    if not _valid_manifest(path, marker, owner=owner_user_id):
                        continue
                    if now < marker["expires_at"] or now - marker["created_at"] < TTL_SECONDS:
                        continue
                    if _contains_symlink(path):
                        continue
                    safe = getattr(store, "script_workspace_gc_safe", None)
                    if not callable(safe) or not safe(marker["task_id"], marker["attempt_id"], owner_user_id,
                                                       marker["record_store_id"], workspace_id=path.name,
                                                       checkout_only=all(child.name in {_LOCK, _MARKER, "source"}
                                                                         for child in path.iterdir())):
                        continue
                    _unlock_close(fd)
                    fd = None
                    shutil.rmtree(path)
                    removed.append(path.name)
                except (OSError, ValueError, TypeError, KeyError):
                    continue
                finally:
                    _unlock_close(fd)
            except (OSError, ValueError, TypeError):
                continue
        if examined:
            os.lseek(janitor_fd, 0, os.SEEK_SET)
            os.write(janitor_fd, cursor.encode("ascii"))
            os.ftruncate(janitor_fd, len(cursor))
    finally:
        _unlock_close(janitor_fd)
    return removed
