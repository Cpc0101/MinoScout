"""Host-user model attempt quota. SQLite holds only scope fingerprints and timing state."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import math
import os
import sqlite3
import stat
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit


_BURST = 2
_RATE = 0.5
_MAX_SCOPES = 128
_MAX_QUEUE = 32
_MAX_TOTAL_QUEUE = 128
_MAX_QUEUE_AGE = 60.0
_TICKET_LEASE = 1.5
_IDLE_PRUNE = 24 * 3600.0
_LOCK_RETRY = 0.4
_POLL = 0.075
_EPOCH_DRIFT = 5.0


class ModelRateError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


class _Busy(Exception):
    pass


def _root():
    if os.name == "nt":
        return Path.home() / "AppData" / "Local" / "MinoScout" / "model-quota"
    return Path("/var/tmp") / f"mino-scout-model-quota-{os.getuid()}"


def fingerprint(url, model, key):
    """Collapse provider aliases that use the same completion endpoint and credential."""
    try:
        parsed = urlsplit(url)
        scheme = parsed.scheme.lower()
        host = parsed.hostname
        if (scheme not in {"https", "http"} or not host or parsed.username is not None
                or parsed.password is not None or parsed.fragment or not model or not key):
            raise ValueError()
        port = parsed.port
        host = host.encode("idna").decode("ascii").lower().rstrip(".")
        authority = f"[{host}]" if ":" in host else host
        if port is not None and (scheme, port) not in {("http", 80), ("https", 443)}:
            authority += f":{port}"
        endpoint = urlunsplit((scheme, authority, parsed.path or "/", parsed.query, ""))
        label = json.dumps([endpoint, model], ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return hmac.new(key.encode("utf-8"), b"mino-scout:model-rate:v1\0" + label, hashlib.sha256).hexdigest()
    except (ValueError, TypeError, AttributeError):
        raise ModelRateError("model_rate_scope_invalid") from None


def _secure(path, *, directory):
    info = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if not kind(info.st_mode) or (not directory and info.st_nlink != 1):
        raise ModelRateError("model_rate_state_unavailable")
    if os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise ModelRateError("model_rate_state_unavailable")


class ModelRateLimiter:
    def __init__(self, directory=None, *, burst=_BURST, rate=None):
        if rate is None:
            raw_rate = str(os.environ.get("MINO_SCOUT_MODEL_RATE_PER_SECOND", "")).strip()
            rate = float(raw_rate) if raw_rate else _RATE
        if not (type(burst) is int and 1 <= burst <= 8 and type(rate) in (int, float) and 0 < rate <= 20):
            raise ValueError("invalid model limiter parameters")
        self.directory = Path(directory) if directory is not None else None
        self.burst, self.rate = burst, float(rate)
        self._configured_at = time.time()

    def _connect(self):
        root = self.directory if self.directory is not None else _root()
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        _secure(root, directory=True)
        db = root / "quota.sqlite3"
        try:
            fd = os.open(db, os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        _secure(db, directory=False)
        # No sqlite busy handler: all contention waits are worked into the caller's budget.
        return db, sqlite3.connect(db, timeout=0, isolation_level=None)

    def _tx(self, operation):
        connection = None
        try:
            path, connection = self._connect()
            connection.execute("PRAGMA trusted_schema=OFF")
            if connection.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                if connection.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                    raise ModelRateError("model_rate_state_unavailable")
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute("BEGIN IMMEDIATE")
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                if connection.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone() is not None:
                    raise ModelRateError("model_rate_state_unavailable")
                connection.execute("""CREATE TABLE clock(
                    id INTEGER PRIMARY KEY CHECK(id=1), mono REAL NOT NULL, wall REAL NOT NULL,
                    burst INTEGER NOT NULL, rate REAL NOT NULL)""")
                connection.execute("""CREATE TABLE bucket(
                    scope TEXT PRIMARY KEY CHECK(length(scope)=64), tokens REAL NOT NULL,
                    updated REAL NOT NULL, penalty REAL NOT NULL) WITHOUT ROWID""")
                connection.execute("""CREATE TABLE waiter(
                    position INTEGER PRIMARY KEY AUTOINCREMENT, token TEXT UNIQUE NOT NULL,
                    scope TEXT NOT NULL, expires REAL NOT NULL)""")
                connection.execute("CREATE INDEX waiter_scope_position ON waiter(scope,position)")
                connection.execute("CREATE INDEX waiter_expiry ON waiter(expires)")
                connection.execute("PRAGMA user_version=1")
                connection.execute("INSERT INTO clock VALUES(1,?,?,?,?)",
                                   (time.monotonic(), time.time(), self.burst, self.rate))
            elif version != 1:
                raise ModelRateError("model_rate_state_unavailable")
            old = connection.execute("SELECT mono,wall,burst,rate FROM clock WHERE id=1").fetchone()
            if (old is None or not all(self._finite(t) and t > 0 for t in old[:2])
                    or type(old[2]) is not int or not 1 <= old[2] <= 8
                    or not self._finite(old[3]) or not 0 < old[3] <= 20):
                raise ModelRateError("model_rate_state_unavailable")
            now, wall = time.monotonic(), time.time()
            rebase = now < old[0] or abs((wall - old[1]) - (now - old[0])) > _EPOCH_DRIFT
            changed = old[2:] != (self.burst, self.rate)
            if changed:
                connection.execute("CREATE TABLE IF NOT EXISTS policy_change(id INTEGER PRIMARY KEY, configured_at REAL NOT NULL)")
                applied = connection.execute("SELECT configured_at FROM policy_change WHERE id=1").fetchone()
                if applied and not rebase and self._configured_at < applied[0]:
                    raise ModelRateError("model_rate_configuration_stale")
            if rebase or changed:
                # On reboot or a clock discontinuity, do not award elapsed tokens or
                # shorten an outstanding provider penalty. Old tickets cannot settle.
                rows = connection.execute("SELECT scope,tokens,updated,penalty FROM bucket LIMIT ?",
                                          (_MAX_SCOPES + 1,)).fetchall()
                if len(rows) > _MAX_SCOPES:
                    raise ModelRateError("model_rate_state_unavailable")
                for scope, *row in rows:
                    tokens, updated, penalty = self._validate_bucket(row, old[0], burst=old[2])
                    remaining = (-1.0 if penalty == -1 else now + max(0.0, penalty - old[0])) if rebase else penalty
                    balance = 0.0 if rebase else min(self.burst, old[2], tokens + (now - updated) * old[3])
                    connection.execute("UPDATE bucket SET tokens=?,updated=?,penalty=? WHERE scope=?",
                                       (balance, now, remaining, scope))
                if changed:
                    connection.execute("UPDATE clock SET burst=?,rate=? WHERE id=1", (self.burst, self.rate))
                    connection.execute("INSERT OR REPLACE INTO policy_change VALUES(1,?)", (self._configured_at,))
                if rebase:
                    connection.execute("DELETE FROM waiter")
                self._touch(connection, now, wall)
            connection.execute("SAVEPOINT quota_operation")
            try:
                result = operation(connection, now, wall)
            except ModelRateError:
                # Persist a validated clock rebase even when this caller has
                # insufficient budget; do not persist partial ticket changes.
                connection.execute("ROLLBACK TO quota_operation")
                connection.execute("RELEASE quota_operation")
                connection.execute("COMMIT")
                raise
            connection.execute("RELEASE quota_operation")
            connection.execute("COMMIT")
            return result
        except (OSError, sqlite3.Error) as exc:
            code = getattr(exc, "sqlite_errorcode", 0)
            if type(code) is int and code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise _Busy() from None
            raise ModelRateError("model_rate_state_unavailable") from None
        finally:
            if connection is not None:
                connection.close()

    @staticmethod
    def _finite(value):
        return type(value) in (int, float) and math.isfinite(value)

    def _validate_bucket(self, row, now, *, burst=None):
        tokens, updated, penalty = row
        if (not all(self._finite(v) for v in row) or not 0 <= tokens <= (self.burst if burst is None else burst)
                or not 0 < updated <= now or not -1 <= penalty <= 1e15 or -1 < penalty < 0):
            raise ModelRateError("model_rate_state_unavailable")
        return tokens, updated, penalty

    @staticmethod
    def _touch(connection, now, wall):
        connection.execute("UPDATE clock SET mono=?,wall=? WHERE id=1", (now, wall))

    def _take(self, connection, now, wall, scope, token, deadline, enqueue):
        if now >= deadline:
            raise ModelRateError("model_budget_exceeded")
        connection.execute("DELETE FROM waiter WHERE expires<=?", (now,))
        row = connection.execute("SELECT tokens,updated,penalty FROM bucket WHERE scope=?", (scope,)).fetchone()
        if row is None:
            connection.execute("""DELETE FROM bucket WHERE updated<? AND penalty BETWEEN 0 AND ?
                                  AND NOT EXISTS (SELECT 1 FROM waiter WHERE waiter.scope=bucket.scope)""",
                               (now - _IDLE_PRUNE, now))
            if connection.execute("SELECT count(*) FROM bucket").fetchone()[0] >= _MAX_SCOPES:
                raise ModelRateError("model_rate_capacity")
            row = (float(self.burst), now, 0.)
            connection.execute("INSERT INTO bucket VALUES(?,?,?,?)", (scope, *row))

        tokens, updated, blocked = self._validate_bucket(row, now)
        if blocked == -1 or blocked >= deadline:
            raise ModelRateError("model_budget_exceeded")
        available = min(self.burst, tokens + (now - updated) * self.rate)
        pending = connection.execute("SELECT token,expires FROM waiter WHERE scope=? ORDER BY position LIMIT ?",
                                     (scope, _MAX_QUEUE + 1)).fetchall()
        if len(pending) > _MAX_QUEUE or any(not self._finite(expires) or expires > now + _TICKET_LEASE + .01
                                           for _, expires in pending):
            raise ModelRateError("model_rate_state_unavailable")
        if now >= blocked and available >= 1.0 and (not pending or pending[0][0] == token):
            connection.execute("UPDATE bucket SET tokens=?,updated=? WHERE scope=?", (available - 1, now, scope))
            connection.execute("DELETE FROM waiter WHERE token=?", (token,))
            self._touch(connection, now, wall)
            return True, 0.0
        existing = next((expires for key, expires in pending if key == token), None)
        if existing is None:
            if (len(pending) >= _MAX_QUEUE
                    or connection.execute("SELECT count(*) FROM waiter").fetchone()[0] >= _MAX_TOTAL_QUEUE):
                raise ModelRateError("model_rate_capacity")
            connection.execute("INSERT INTO waiter(token,scope,expires) VALUES(?,?,?)",
                               (token, scope, min(enqueue, now + _TICKET_LEASE)))
            self._touch(connection, now, wall)
        elif existing < min(enqueue, now + _TICKET_LEASE / 2):
            connection.execute("UPDATE waiter SET expires=? WHERE token=?",
                               (min(enqueue, now + _TICKET_LEASE), token))
            self._touch(connection, now, wall)
        if pending and pending[0][0] != token:
            return False, _POLL
        next_ready = max(blocked, now + max(0.0, 1.0 - available) / self.rate)
        if next_ready >= deadline:
            raise ModelRateError("model_budget_exceeded")
        return False, min(_POLL, max(.003, next_ready - now))

    async def acquire(self, scope, *, deadline, check):
        """Admit one send or cancel a bounded FIFO ticket. No token is refunded."""
        token = uuid.uuid4().hex
        enqueue = min(deadline, time.monotonic() + _MAX_QUEUE_AGE)
        lock_until = None
        granted = False
        registered = False
        try:
            while True:
                check()
                if time.monotonic() >= enqueue:
                    raise ModelRateError("model_budget_exceeded")
                try:
                    granted, delay = self._tx(lambda c, n, w: self._take(c, n, w, scope, token, deadline, enqueue))
                    if granted:
                        return
                    registered = True
                    lock_until = None
                except _Busy:
                    now = time.monotonic()
                    lock_until = min(enqueue, now + _LOCK_RETRY) if lock_until is None else lock_until
                    if now >= lock_until:
                        raise ModelRateError("model_rate_state_unavailable") from None
                    delay = min(.02, lock_until - now)
                await asyncio.sleep(min(delay, max(0, enqueue - time.monotonic())))
        finally:
            if registered and not granted:
                try:
                    self._tx(lambda c, n, w: c.execute("DELETE FROM waiter WHERE token=?", (token,)))
                except (ModelRateError, _Busy):
                    pass  # The stored ticket expiry remains a bounded crash/lock fallback.

    async def penalize(self, scope, delay, *, deadline):
        """Extend, never shorten, provider cooldown. Includes the final HTTP failure."""
        def save(connection, now, wall):
            row = connection.execute("SELECT tokens,updated,penalty FROM bucket WHERE scope=?", (scope,)).fetchone()
            if row is None:
                raise ModelRateError("model_rate_state_unavailable")
            _, _, previous = self._validate_bucket(row, now)
            until = -1 if previous == -1 or not math.isfinite(delay) or delay > 1e14 else max(previous, now + max(0, delay))
            connection.execute("UPDATE bucket SET penalty=? WHERE scope=?", (until, scope))
            self._touch(connection, now, wall)

        # Persist provider 429 cooldown even if the caller's request deadline just expired.
        until = max(deadline, time.monotonic()) + _LOCK_RETRY
        while True:
            try:
                self._tx(save)
                return
            except _Busy:
                remaining = until - time.monotonic()
                if remaining <= 0:
                    raise ModelRateError("model_rate_state_unavailable") from None
                await asyncio.sleep(min(.02, remaining))


LIMITER = ModelRateLimiter()
