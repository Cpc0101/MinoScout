"""Per-account wakeup keys; the task SQLite outbox owns payloads and ACKs."""
from __future__ import annotations

import sqlite3
import threading
from contextlib import closing


class PendingIndex:
    def __init__(self, root):
        self.path = root / ".record-pending.v1.sqlite3"
        self._ready = False
        self._lock = threading.Lock()

    def _db(self):
        with self._lock:
            if self.path.is_symlink():
                raise ValueError("record_pending_path_invalid")
            if not self._ready:
                with closing(sqlite3.connect(self.path, timeout=8)) as db, db:
                    db.execute("PRAGMA journal_mode=WAL")
                    db.execute("PRAGMA synchronous=FULL")
                    db.execute("CREATE TABLE IF NOT EXISTS pending ("
                               "task_id TEXT NOT NULL, attempt_id TEXT NOT NULL, "
                               "PRIMARY KEY(task_id,attempt_id)) WITHOUT ROWID")
                self._ready = True
        db = sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=8)
        try:
            db.execute("PRAGMA synchronous=FULL")
            return db
        except BaseException:
            db.close()
            raise

    def mark(self, task_id, attempt_id):
        with closing(self._db()) as db, db:
            if not db.execute("SELECT 1 FROM pending WHERE task_id=? AND attempt_id=?",
                              (task_id, attempt_id)).fetchone():
                db.execute("INSERT OR IGNORE INTO pending VALUES(?,?)", (task_id, attempt_id))

    def seed(self, task_id, attempts):
        if attempts:
            with closing(self._db()) as db, db:
                db.executemany("INSERT OR IGNORE INTO pending VALUES(?,?)", ((task_id, attempt) for attempt in attempts))

    def remove(self, task_id, attempt_id):
        with closing(self._db()) as db, db:
            db.execute("DELETE FROM pending WHERE task_id=? AND attempt_id=?", (task_id, attempt_id))

    def candidates(self, limit, after):
        with closing(self._db()) as db:
            order = " ORDER BY task_id,attempt_id LIMIT ?"
            select = "SELECT task_id,attempt_id FROM pending"
            if after is None:
                return db.execute(select + order, (limit,)).fetchall()
            # Read both halves from the same rotation snapshot, then release before opening any shard.
            db.execute("BEGIN")
            rows = db.execute(select + " WHERE (task_id,attempt_id)>(?,?)" + order, (*after, limit)).fetchall()
            if len(rows) < limit:
                rows.extend(db.execute(select + " WHERE (task_id,attempt_id)<=(?,?)" + order,
                                       (*after, limit - len(rows))).fetchall())
            return rows
