"""Per-shard quarantine for exact, permanently rejected summary versions."""
import json
import time

PERMANENT = frozenset({
    "record_owner_mismatch", "record_run_mismatch", "record_store_changed",
    "record_version_invalid", "record_status_invalid", "record_terminal_unsealed",
    "record_manually_closed", "record_terminal_conflict", "record_verification_watermark_conflict",
    "record_summary_too_large", "record_report_invalid", "record_timestamp_invalid",
    "record_report_identity_mismatch", "record_report_evidence_mismatch",
    "record_pass_without_execution_contract_evidence", "record_report_purpose_mismatch",
    "record_assertions_invalid", "record_pass_without_assertions",
})


def quarantine(store, summary, code):
    if code not in PERMANENT:
        return False
    task, attempt, version = (summary[k] for k in ("task_id", "attempt_id", "summary_version"))
    store_id = summary.get("record_store_id", "")
    with store._db(task, expected_store_id=store_id) as db:
        db.execute("BEGIN IMMEDIATE")
        item = db.execute("SELECT payload FROM outbox WHERE attempt_id=? AND version=?", (attempt, version)).fetchone()
        if not item or json.loads(item["payload"]) != summary:
            return False
        db.execute("""CREATE TABLE IF NOT EXISTS record_dead_letters(
            attempt_id TEXT NOT NULL, version INTEGER NOT NULL, reason TEXT NOT NULL,
            rejected_at REAL NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(attempt_id,version))""")
        db.execute("INSERT OR REPLACE INTO record_dead_letters VALUES(?,?,?,?,?)",
                   (attempt, version, code, time.time(), item["payload"]))
        db.execute("DELETE FROM outbox WHERE attempt_id=? AND version=?", (attempt, version))
    store._prune_pending(task, attempt, expected_store_id=store_id)
    return True


def list_rejected(store, task):
    with store._db(task, query_only=True) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='record_dead_letters'").fetchone():
            return []
        return [dict(row) for row in db.execute(
            "SELECT attempt_id,version,reason,rejected_at FROM record_dead_letters ORDER BY attempt_id,version")]


def requeue(store, task, attempt, version):
    from mino_scout.runtime.records import identifier
    identifier(attempt)
    if type(version) is not int or version < 1:
        raise ValueError("record_version_invalid")
    with store._db(task) as db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='record_dead_letters' AND type='table'").fetchone():
            raise ValueError("record_dead_letter_missing")
        item = db.execute("SELECT payload FROM record_dead_letters WHERE attempt_id=? AND version=?",
                          (attempt, version)).fetchone()
        if not item:
            raise ValueError("record_dead_letter_missing")
        row = store._row(db, attempt)
        summary = json.loads(item["payload"])
        if (row["summary_version"] != version or row["acked_version"] >= version
                or summary.get("attempt_id") != attempt or summary.get("task_id") != task
                or summary.get("summary_version") != version
                or summary.get("owner_user_id") != json.loads(row["metadata"]).get("owner_user_id")
                or summary.get("record_store_id") and summary["record_store_id"] != store._store_identity(db)):
            raise ValueError("record_dead_letter_superseded")
        # Same lock order as _publish: a crash leaves at most a stale wakeup.
        store._pending_index.mark(task, attempt)
        db.execute("INSERT INTO outbox VALUES(?,?,?)", (attempt, version, item["payload"]))
        db.execute("DELETE FROM record_dead_letters WHERE attempt_id=? AND version=?", (attempt, version))
    return {"task_id": task, "attempt_id": attempt, "summary_version": version,
            "state": "summary_requeued", "execution_replayed": False}
