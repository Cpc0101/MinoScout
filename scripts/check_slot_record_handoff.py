"""Contract regressions for the cross-machine handoff of durable execution records."""
import json
import re
import shutil
import sqlite3

import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mino_scout.runtime import slot_records as relay
from mino_scout.runtime.records import RecordStore


def terminal(root, task_id="r:1", *, ack=False):
    store = RecordStore(root)
    store.create(task_id, "a", {"run_id": task_id, "owner_user_id": "test"}, "d")
    store.artifact(task_id, "a", b"evidence", "image/png")
    row = store._finish(task_id, "a", {"status": "pass"})
    if ack:
        store.acknowledge(task_id, "a", row["summary_version"])
    return store


def check_missing_unreadable_or_live_shard_blocks_handoff(tmp_path):
    root, bundle = tmp_path / "root", tmp_path / "bundle"
    store = RecordStore(root)
    store.create("r", "a", {}, "d")
    result = relay.records_pack_delta(root, out_dir=bundle)
    assert (result["ok"], result["skipped_active"]) == (False, ["r"])
    with sqlite3.connect(root / "r" / "records.sqlite3") as db:
        db.execute("DROP TABLE outbox")
    assert not relay.records_manifest(root)["ok"]
    assert not relay.records_pack_delta(root, out_dir=bundle)["ok"]
    assert not relay.records_prune(root, max_bytes=0)["ok"]
    assert not (bundle / "bundle_manifest.json").exists()


def check_outbox_never_skipped_and_empty_admission_fence_survives(tmp_path):
    root, bundle = tmp_path / "root", tmp_path / "bundle"
    store = terminal(root)
    store.preaccept_cancel("reserved", "a", "s", "test")
    peer = tmp_path / "peer"
    peer.write_text(json.dumps(relay.records_manifest(root)))
    pack = relay.records_pack_delta(root, out_dir=bundle, exclude_manifest_path=peer)
    assert pack["ok"] and len(pack["chunks"]) == 2
    assert all(re.fullmatch(r"[a-f0-9]{64}\.tar\.gz", x["file"]) for x in pack["chunks"])
    dst = tmp_path / "dest"
    imp = relay.records_import_verify(dst, in_dir=bundle)
    assert imp["manifest_sha256"] == pack["manifest_sha256"]
    assert imp["migration_id"] == pack["migration_id"]
    assert RecordStore(dst).preaccept_cancelled("reserved", "a", "s", "test")


def check_skip_needs_unchanged_target_evidence_even_when_no_chunks(tmp_path):
    src, dest, bundle = tmp_path / "src", tmp_path / "dest", tmp_path / "bundle"
    terminal(src, ack=True)
    shutil.copytree(src, dest)
    peer = tmp_path / "peer"
    peer.write_text(json.dumps(relay.records_manifest(dest)))
    pack = relay.records_pack_delta(src, out_dir=bundle, exclude_manifest_path=peer)
    assert pack["ok"] and pack["chunks"] == []
    assert relay.records_import_verify(dest, in_dir=bundle)["ok"]
    with sqlite3.connect(dest / "r%3A1" / "records.sqlite3") as db:
        db.execute("UPDATE attempts SET summary='another summary'")
    with TestCase().assertRaisesRegex(ValueError, "bundle_unchanged_task_conflict"):
        relay.records_import_verify(dest, in_dir=bundle)


def check_undeclared_missing_image_and_cross_profile_bundle_rejected(tmp_path):
    src, dst, bundle = tmp_path / "src", tmp_path / "dst", tmp_path / "bundle"
    terminal(src, ack=True)
    pack = relay.records_pack_delta(src, out_dir=bundle, retention_days=0, account_profile="a"*64)
    assert pack["ok"]
    with TestCase().assertRaisesRegex(ValueError, "bundle_account_profile_mismatch"):
        relay.records_import_verify(dst, in_dir=bundle, account_profile="b"*64)
    path = bundle / "bundle_manifest.json"
    m = json.loads(path.read_text())
    m["chunks"][0]["pruned_artifacts"] = []
    path.write_text(json.dumps(m))
    with TestCase().assertRaisesRegex(ValueError, "imported_artifact_missing"):
        relay.records_import_verify(dst, in_dir=bundle, account_profile="a"*64)


def check_import_cannot_shadow_legacy_task(tmp_path):
    src, bundle = tmp_path / "source", tmp_path / "bundle"
    terminal(src, task_id="r", ack=True)
    assert relay.records_pack_delta(src, out_dir=bundle)["ok"]
    dst = tmp_path / "account" / "workspaces" / "execution"
    legacy = tmp_path / "account" / "records"
    RecordStore(legacy).create("r", "newer", {}, "d")
    with TestCase().assertRaisesRegex(ValueError, "import_conflict_active_task"):
        relay.records_import_verify(dst, in_dir=bundle)
    assert not (dst / "r").exists()
    assert RecordStore(legacy).status("r", "newer")["state"] == "accepted"


def check_dead_letter_is_not_an_ack(tmp_path):
    from mino_scout.runtime.record_dead_letters import quarantine, requeue
    root, bundle = tmp_path / "src", tmp_path / "bundle"
    store = terminal(root)
    summary, = store.pending()
    assert quarantine(store, summary, "record_terminal_conflict")
    assert store.pending() == []
    assert store.handoff_blockers() == (1, 0), "quarantine was counted as synced"
    assert relay.records_manifest(root)["tasks"][0]["pending_sync_count"] == 1
    assert relay.records_pack_delta(root, out_dir=bundle, max_bytes=1)["error"] == "protected_records_exceed_budget"
    result = relay.records_prune(root, max_bytes=1, retention_days=0)
    assert result["budget_exceeded_protected"] and not result["pruned_tasks"]
    pack = relay.records_pack_delta(root, out_dir=bundle, retention_days=0)
    assert pack["ok"] and not pack["chunks"][0]["pruned_artifacts"]
    dest = tmp_path / "dst"
    receipt = relay.records_import_verify(dest, in_dir=bundle)
    assert receipt["seeded_pending_attempts"] == 0
    imported = RecordStore(dest)
    assert imported.handoff_blockers() == (1, 0) and not imported.pending()
    requeue(imported, "r:1", "a", summary["summary_version"])
    assert imported.pending() == [summary]
    imported.acknowledge("r:1", "a", summary["summary_version"])
    assert imported.handoff_blockers() == (0, 0)


def check_ack_progress_after_import_is_idempotent(tmp_path):
    src, dest, bundle = tmp_path / "src", tmp_path / "dest", tmp_path / "bundle"
    store = terminal(src)
    version = store.pending()[0]["summary_version"]
    assert relay.records_pack_delta(src, out_dir=bundle)["ok"]
    relay.records_import_verify(dest, in_dir=bundle)
    imported = RecordStore(dest)
    imported.acknowledge("r:1", "a", version)
    replay = relay.records_import_verify(dest, in_dir=bundle)
    assert replay["seeded_pending_attempts"] == 0 and replay["skipped_identical"] == ["r:1"]
    assert imported._pending_index.candidates(16, None) == [] and store.pending()
    with sqlite3.connect(dest / "r%3A1" / "records.sqlite3") as db:
        db.execute("UPDATE attempts SET summary='different'")
    with TestCase().assertRaisesRegex(ValueError, "import_conflict_existing_task"):
        relay.records_import_verify(dest, in_dir=bundle)


def check_duplicate_roots_cannot_hide_unconfirmed_shard(tmp_path):
    primary, legacy = tmp_path / "account" / "workspaces" / "execution", tmp_path / "account" / "records"
    terminal(primary, ack=True)
    terminal(legacy)
    active = RecordStore(primary, legacy_root=legacy)
    with TestCase().assertRaisesRegex(ValueError, "record_task_root_conflict"):
        active.handoff_blockers()
    assert not relay.records_manifest(primary)["ok"]
    assert not relay.records_pack_delta(primary, out_dir=tmp_path / "bundle")["ok"]
    assert not relay.records_prune(primary, max_bytes=1)["ok"]
    assert RecordStore(legacy).pending()


def check_export_budget_does_not_charge_git_workspace(tmp_path):
    src, bundle = tmp_path / "src", tmp_path / "bundle"
    terminal(src)
    workspace = src / "r%3A1" / "attempts" / "a" / "checkout"
    workspace.mkdir(parents=True)
    with (workspace / "cache").open("wb") as stream:
        stream.truncate(2 * 1024 * 1024)
    pack = relay.records_pack_delta(src, out_dir=bundle, max_bytes=1024*1024)
    assert pack["ok"], pack.get("error")
    assert relay.records_import_verify(tmp_path / "dest", in_dir=bundle)["imported_tasks"] == ["r:1"]
    assert workspace.is_dir() and not (tmp_path / "dest" / "r%3A1" / "attempts").exists()


def check_durability_error_does_not_issue_import_receipt(tmp_path):
    src, dest, bundle = tmp_path / "src", tmp_path / "dest", tmp_path / "bundle"
    terminal(src, ack=True)
    assert relay.records_pack_delta(src, out_dir=bundle)["ok"]
    dest.mkdir()
    with patch("os.fsync", side_effect=OSError("flush unavailable")), TestCase().assertRaisesRegex(OSError, "flush unavailable"):
        relay.records_import_verify(dest, in_dir=bundle)
    assert not (dest / "r%3A1").exists()
    real_sync = relay._sync_directory
    def lose_directory_flush(path):
        if path == dest:
            raise OSError("rename not durable")
        real_sync(path)
    with patch.object(relay, "_sync_directory", lose_directory_flush), TestCase().assertRaisesRegex(OSError, "rename not durable"):
        relay.records_import_verify(dest, in_dir=bundle)
    assert (dest / "r%3A1").is_dir()
    assert relay.records_import_verify(dest, in_dir=bundle)["skipped_identical"] == ["r:1"]


if __name__ == "__main__":
    checks = [check for name, check in globals().copy().items() if name.startswith("check_")]
    for check in checks:
        with TemporaryDirectory() as temp, patch.dict("os.environ", {"HOME": temp, "MINO_SLOT_NODE_ID": ""}):
            check(Path(temp))
    print(f"{len(checks)} record handoff checks passed")
