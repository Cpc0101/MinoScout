"""Consistent offline SQLite evidence snapshots, including committed WAL pages."""
from __future__ import annotations

import hashlib
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import quote

from mino_scout.runtime.records import identifier


def export_database(root: Path, task_id: str, destination: Path) -> dict:
    root = root.resolve(strict=True)
    folder = root / quote(identifier(task_id), safe="-_.")
    source = folder / "records.sqlite3"
    if folder.is_symlink() or source.is_symlink() or not source.is_file():
        raise ValueError("record_missing_or_invalid")
    destination = destination.expanduser().absolute()
    parent = destination.parent.resolve(strict=True)
    target = parent / destination.name
    if target.is_relative_to(root) or target.is_symlink():
        raise ValueError("record_export_destination_invalid")
    fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    deadline = time.monotonic() + 30
    def progress(status, remaining, total):
        if time.monotonic() >= deadline:
            raise TimeoutError("record_export_timeout")
    try:
        # immutable=1 would ignore active WAL pages; never use it on the live source.
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=5)) as src:
            with closing(sqlite3.connect(target, timeout=5)) as dst:
                src.backup(dst, pages=256, progress=progress, sleep=0.05)
                dst.execute("PRAGMA journal_mode=DELETE")
                if dst.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise ValueError("record_export_integrity_failed")
                attempts = dst.execute("SELECT COUNT(*) FROM attempts").fetchone()[0]
        digest = hashlib.sha256()
        with target.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        return {"ok": True, "task_id": task_id, "output": str(target),
                "sha256": digest.hexdigest(), "bytes": target.stat().st_size,
                "attempts": attempts, "snapshot": "sqlite_online_backup"}
    except BaseException:
        target.unlink(missing_ok=True)
        raise
