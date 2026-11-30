"""Authoring files stay in place; execution data belongs to a task/attempt."""
from __future__ import annotations

import hashlib
import json
import os
import threading
from collections import OrderedDict
from pathlib import Path
from urllib.parse import quote

from mino_scout.runtime.records import identifier


def attempt_workspace(store, task_id: str, attempt_id: str) -> Path:
    root = store._folder(task_id) / "attempts" / quote(identifier(attempt_id), safe="-_.")
    if root.is_symlink() or not root.resolve().is_relative_to(store._folder(task_id).resolve()):
        raise ValueError("execution_workspace_invalid")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    return root


def authoring_workspace(value: str, execution_root: Path) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute() or not path.is_dir():
        raise ValueError("authoring_workspace_missing")
    path = path.resolve()
    execution_root = execution_root.resolve()
    if path == execution_root or path in execution_root.parents or execution_root in path.parents:
        raise ValueError("authoring_execution_workspace_overlap")
    if not (path / "config.yaml").is_file():
        raise ValueError("config_missing")
    return path


_CACHE = OrderedDict()
_CACHE_LOCK = threading.Lock()
_CACHE_BYTES = 0
_CACHE_LIMIT = 32 * 1024 * 1024


def _content(path):
    global _CACHE_BYTES
    def stamp(stat):
        return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    for _ in range(3):
        before = stamp(path.stat())
        if before[2] > _CACHE_LIMIT:
            raise ValueError("workspace_snapshot_too_large")
        key = str(path.resolve())
        with _CACHE_LOCK:
            cached = _CACHE.get(key)
            # Windows st_ctime is creation time, not the POSIX change clock.
            if os.name != "nt" and cached and cached[0] == before and before == stamp(path.stat()):
                _CACHE.move_to_end(key)
                return cached[1], cached[2]
        data = path.read_bytes()
        if before != stamp(path.stat()):
            continue
        hashed = hashlib.sha256(data).hexdigest()
        with _CACHE_LOCK:
            old = _CACHE.pop(key, None)
            if old:
                _CACHE_BYTES -= len(old[1])
            if os.name != "nt" and len(data) <= _CACHE_LIMIT:
                _CACHE[key] = (before, data, hashed)
                _CACHE_BYTES += len(data)
            while _CACHE_BYTES > _CACHE_LIMIT or len(_CACHE) > 10000:
                _, old = _CACHE.popitem(last=False)
                _CACHE_BYTES -= len(old[1])
        return data, hashed
    raise ValueError("workspace_changed_during_snapshot")


def source_snapshot(root: Path) -> tuple[dict[str, bytes], dict[str, str], str]:
    """Capture code/config and supported data inputs; generated output lives elsewhere."""
    files: dict[str, bytes] = {}
    hashes = {}
    size = 0
    for directory, children, names in os.walk(root, followlinks=False):
        children[:] = sorted(name for name in children if not name.startswith(".")
                             and name not in {"node_modules", "__pycache__", "venv", "build", "dist", "output", "outputs"}
                             and not (Path(directory) / name).is_symlink())
        for name in sorted(names):
            path = Path(directory) / name
            if path.suffix.lower() not in {".py", ".yaml", ".yml", ".json", ".csv", ".tsv", ".txt"} or path.is_symlink():
                continue
            if not path.resolve().is_relative_to(root.resolve()):
                raise ValueError("workspace_snapshot_path_invalid")
            data, hashed = _content(path)
            size += len(data)
            if size > 32 * 1024 * 1024 or len(files) >= 10000:
                raise ValueError("workspace_snapshot_too_large")
            relative = path.relative_to(root).as_posix()
            files[relative] = data
            hashes[relative] = hashed
    digest = hashlib.sha256(json.dumps(hashes, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return files, hashes, digest
