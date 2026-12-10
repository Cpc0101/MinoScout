"""Bounded quota policy migration over a real SQLite WAL and leftover empty DB."""
import asyncio
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mino_scout.server_comm.model_rate_limit import ModelRateLimiter, ModelRateError


async def check(root):
    path = root / "quota.sqlite3"
    path.touch(mode=0o600)
    scope = "a" * 64
    original = ModelRateLimiter(root, rate=.5)
    deadline = time.monotonic() + 5
    await original.acquire(scope, deadline=deadline, check=lambda: None)
    await original.penalize(scope, 15, deadline=deadline)
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        penalty, = db.execute("SELECT penalty FROM bucket").fetchone()
    updated = ModelRateLimiter(root, rate=2)
    try:
        await updated.acquire(scope, deadline=deadline, check=lambda: None)
        raise AssertionError("existing penalty lost during migration")
    except ModelRateError as exc:
        assert exc.code == "model_budget_exceeded"
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT rate FROM clock").fetchone() == (2.,)
        assert db.execute("SELECT penalty FROM bucket").fetchone() == (penalty,)
    try:
        await original.acquire(scope, deadline=deadline, check=lambda: None)
        raise AssertionError("stale worker reverted quota policy")
    except ModelRateError as exc:
        assert exc.code == "model_rate_configuration_stale"
    print("OK: empty DB initialized, changed rate without resetting penalty, stale worker fenced")


if __name__ == "__main__":
    with TemporaryDirectory() as folder:
        asyncio.run(check(Path(folder)))
