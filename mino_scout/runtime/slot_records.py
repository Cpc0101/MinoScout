"""Incremental evidence relay (manifest / pack-delta / import-verify / prune).

Designed for Make-Before-Break edge node handoff without cloud object storage:
  - Uses SQLite online backup (record_export.export_database) so active WAL commits are included.
  - Streams per-task tar.gz archives directly to/from disk (never buffers full archives in RAM).
  - `pack-delta` is strictly READ-ONLY on source disk: retention/budget rules are applied via
    export-time filtering while always protecting tasks with unsynced outbox entries.
  - `import-verify` refuses to overwrite active/conflicting tasks, enforces artifact completeness
    for non-PASS tasks (while allowing declared PASS image pruning), and seeds PendingIndex.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tarfile
import tempfile
import time
from typing import Any
from urllib.parse import quote, unquote
import uuid

from mino_scout.runtime.record_export import export_database
from mino_scout.runtime.record_pending import PendingIndex
from mino_scout.runtime.records import TERMINAL, UNCONFIRMED_RECORDS, handoff_folders, identifier

_HEX64 = re.compile(r"^[0-9a-f]{64}$")
DEFAULT_RETENTION_DAYS = 7.0
DEFAULT_MAX_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB
BUNDLE_VERSION = 2
_CHUNK_SIZE = 1024 * 1024


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(_CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _dir_bytes(folder: Path) -> int:
    total = 0
    if not folder.is_dir():
        return 0
    for root, _dirs, files in os.walk(folder):
        for name in files:
            p = Path(root) / name
            try:
                if not p.is_symlink():
                    total += p.stat().st_size
            except OSError:
                pass
    return total


def resolve_records_root(
    *,
    records_root: str = "",
    account_profile: str = "",
    allow_missing: bool = False,
) -> tuple[Path | None, str]:
    """Resolve the active execution records root from explicit args or Scout config."""
    from mino_scout.config import config_dir, load_config
    from mino_scout.runtime.storage_scope import namespace

    if records_root:
        raw_root = Path(records_root).expanduser()
        if raw_root.is_symlink():
            raise ValueError("record_path_invalid")
        root = raw_root.resolve()
        if not allow_missing and not root.is_dir():
            raise ValueError("record_path_missing")
        return root, account_profile

    base = config_dir().resolve()
    profile = str(account_profile or "").strip()
    if profile:
        if not _HEX64.fullmatch(profile):
            raise ValueError("account_profile_invalid")
    else:
        cfg = load_config()
        owner = str(cfg.get("authenticated_owner_user_id") or "").strip()
        origin = str(cfg.get("authenticated_nexus_origin") or "").strip()
        if owner and origin:
            from mino_scout.config import nexus_ws_url
            # Match script_records.bind() exact profile hash first; fall back to storage_scope.namespace().
            ws_profile = hashlib.sha256(json.dumps([nexus_ws_url(origin), owner]).encode()).hexdigest()
            origin_profile = namespace(owner, origin)
            if (base / "accounts" / ws_profile).is_dir():
                profile = ws_profile
            elif (base / "accounts" / origin_profile).is_dir():
                profile = origin_profile
            else:
                profile = ws_profile
        else:
            accounts_dir = base / "accounts"
            if accounts_dir.is_dir() and not accounts_dir.is_symlink():
                candidates = sorted(
                    p.name for p in accounts_dir.iterdir()
                    if p.is_dir() and not p.is_symlink() and _HEX64.fullmatch(p.name)
                )
                if len(candidates) > 1:
                    raise ValueError("account_profile_ambiguous")
                if len(candidates) == 1:
                    profile = candidates[0]

    if not profile:
        if allow_missing:
            return None, ""
        raise ValueError("account_profile_unresolved")

    account = base / "accounts" / profile
    if any(p.is_symlink() for p in (base / "accounts", account, account / "workspaces")):
        raise ValueError("record_path_invalid")
    root = account / "workspaces" / "execution"
    if root.is_symlink() or not root.resolve().is_relative_to(base):
        raise ValueError("record_path_invalid")
    return root, profile


def _legacy_sibling_root(root: Path | None) -> Path | None:
    """Return legacy `<account>/records` when `root` is `<account>/workspaces/execution`, mirroring RecordStore."""
    if root is None:
        return None
    if root.name == "execution" and root.parent.name == "workspaces":
        legacy = root.parent.parent / "records"
        if legacy.is_dir() and not legacy.is_symlink():
            return legacy
    return None


def _compute_fingerprint(
    db_digest: bytes,
    artifacts: list[dict[str, Any]],
    *,
    omit_pass_images: bool = False,
) -> str:
    fp = hashlib.sha256(db_digest)
    for a in artifacts:
        present = bool(a["present"])
        if omit_pass_images and a["is_image"]:
            present = False
        fp.update(f"f:{a['artifact_id']}|{a['sha256']}|{1 if present else 0}\n".encode("utf-8"))
    return fp.hexdigest()


def _database_digest(db):
    digest = hashlib.sha256()
    for statement in db.iterdump():
        digest.update(statement.encode("utf-8") + b"\0")
    return digest.digest()


def _inspect_task_folder(folder: Path, *, source_root: Path | None = None, metadata_only: bool = False, db_path: Path | None = None, task_id: str | None = None, measure_disk: bool = False) -> dict[str, Any]:
    """Read summary metadata, outbox sync state, artifact inventory, and content digest for one task folder."""
    db_path = db_path or folder / "records.sqlite3"
    if folder.is_symlink() or db_path.is_symlink() or not db_path.is_file():
        raise ValueError("record_shard_missing_or_invalid")
    task_id = identifier(task_id or unquote(folder.name))
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        attempts = db.execute(
            "SELECT attempt_id, state, seq, summary_version, acked_version, created_at, started_at, finished_at "
            "FROM attempts ORDER BY created_at, attempt_id"
        ).fetchall()
        artifacts_rows = db.execute(
            "SELECT artifact_id, attempt_id, mime, size, sha256, filename "
            "FROM artifacts ORDER BY artifact_id"
        ).fetchall()
        pending_attempts = [str(r[0]) for r in db.execute("SELECT attempt_id FROM outbox ORDER BY attempt_id")]
        unconfirmed = {r[0] for r in db.execute(UNCONFIRMED_RECORDS)}
        has_cancels_table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='preaccept_cancels'").fetchone()
        has_cancel_fence = bool(has_cancels_table and db.execute("SELECT 1 FROM preaccept_cancels LIMIT 1").fetchone())
        db_digest = b"" if metadata_only else _database_digest(db)
        sqlite_bytes = db.execute("PRAGMA page_count").fetchone()[0] * db.execute("PRAGMA page_size").fetchone()[0]

    states = [str(r["state"] or "") for r in attempts]
    all_terminal = all(s in TERMINAL for s in states)
    if not states:
        agg_status = "empty"
    elif not all_terminal:
        agg_status = "running"
    elif all(s == "pass" for s in states):
        agg_status = "pass"
    elif any(s in {"fail", "blocked", "interrupted"} for s in states):
        agg_status = "fail"
    else:
        agg_status = states[-1]

    timestamps = [
        float(v)
        for r in attempts
        for v in (r["finished_at"], r["started_at"], r["created_at"])
        if v is not None
    ]
    updated_ts = max(timestamps) if timestamps else db_path.stat().st_mtime
    updated_at = datetime.fromtimestamp(updated_ts, timezone.utc).isoformat(timespec="seconds")

    folder_resolved = folder.resolve()
    artifacts: list[dict[str, Any]] = []
    pass_image_bytes = 0
    for a in artifacts_rows:
        rel = str(a["filename"] or "")
        mime = str(a["mime"] or "").lower()
        is_image = mime.startswith("image/")
        relpath = Path(rel)
        if relpath.is_absolute() or relpath.parts[:1] != ("artifacts",) or ".." in relpath.parts:
            raise ValueError("record_artifact_path_invalid")
        art_path = folder_resolved / relpath
        if art_path.resolve() != art_path:
            raise ValueError("record_artifact_path_invalid")
        present = art_path.is_file()
        size_on_disk = art_path.stat().st_size if present else 0
        if not metadata_only:
            if not _HEX64.fullmatch(a["sha256"] or ""):
                raise ValueError("record_artifact_digest_invalid")
            if present and (size_on_disk != a["size"] or _sha256_file(art_path) != a["sha256"]):
                raise ValueError(f"record_artifact_corrupt:{rel}")
            if not present and not (agg_status == "pass" and is_image and not unconfirmed):
                raise ValueError(f"record_artifact_missing:{rel}")
        if present and is_image and agg_status == "pass":
            pass_image_bytes += size_on_disk
        artifacts.append({
            "artifact_id": str(a["artifact_id"] or ""),
            "filename": rel,
            "mime": mime,
            "is_image": is_image,
            "sha256": str(a["sha256"] or ""),
            "present": present,
            "size": size_on_disk,
        })

    digest = _compute_fingerprint(db_digest, artifacts, omit_pass_images=False)
    pruned_digest = _compute_fingerprint(db_digest, artifacts, omit_pass_images=True)

    return {
        "task_id": task_id,
        "folder": folder,
        "source_root": source_root or folder.parent,
        "attempts": len(attempts),
        "protected": bool(unconfirmed or has_cancel_fence or not states),
        "acked_versions": {r["attempt_id"]: r["acked_version"] for r in attempts},
        "artifacts": artifacts,
        "status": agg_status,
        "all_terminal": all_terminal,
        "pending_sync_attempts": pending_attempts,
        "pending_sync_count": len(unconfirmed),
        "has_pending_sync": bool(unconfirmed),
        "updated_ts": updated_ts,
        "updated_at": updated_at,
        **({"bytes": _dir_bytes(folder)} if measure_disk else {}),
        "export_bytes": sqlite_bytes + sum(a["size"] for a in artifacts),
        "pass_image_bytes": pass_image_bytes,
        "sha256": digest,
        "pruned_sha256": pruned_digest,
    }


def _scan_tasks(root: Path | None, *, include_legacy: bool = True, metadata_only: bool = False, measure_disk: bool = True) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Scan task folders across primary root (and legacy `records/` if present), reporting scan errors."""
    roots: list[Path] = []
    if include_legacy:
        legacy = _legacy_sibling_root(root)
        if legacy is not None:
            roots.append(legacy)
    if root is not None:
        roots.append(root)
    out: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    try:
        folders = sorted(handoff_folders(*roots))
    except (OSError, ValueError) as exc:
        return [], [{"folder": str(root or ""), "error": f"{type(exc).__name__}: {exc}"}]
    for _, entry in folders:
        try:
            info = _inspect_task_folder(entry, metadata_only=metadata_only, measure_disk=measure_disk)
        except (ValueError, sqlite3.Error, OSError) as exc:
            errors.append({"folder": entry.name, "error": f"{type(exc).__name__}: {exc}"})
            continue
        out.append(info)
    return out, errors


def records_statistics(root: Path | None, *, account_profile: str = "") -> dict[str, Any]:
    rows, errors = _scan_tasks(root, metadata_only=True)
    return {"ok": not errors, "records_count": len(rows), "total_bytes": sum(r["bytes"] for r in rows),
            "scan_errors": errors}


def records_manifest(root: Path | None, *, account_profile: str = "") -> dict[str, Any]:
    rows, scan_errors = _scan_tasks(root)
    tasks = [
        {
            "task_id": r["task_id"],
            "attempts": r["attempts"],
            "status": r["status"],
            "pending_sync_count": r["pending_sync_count"],
            "updated_at": r["updated_at"],
            "bytes": r["bytes"],
            "sha256": r["sha256"],
        }
        for r in rows
    ]
    total_bytes = sum(t["bytes"] for t in tasks)
    return {
        "ok": not bool(scan_errors),
        "account_profile": account_profile,
        "records_root": str(root) if root else "",
        "records_count": len(tasks),
        "total_bytes": total_bytes,
        "tasks": tasks,
        **({"scan_errors": scan_errors} if scan_errors else {}),
    }


def _prune_pass_images(folder: Path) -> tuple[int, int]:
    """Delete on-disk image artifacts for a terminal synced PASS task; keep SQLite intact."""
    db_path = folder / "records.sqlite3"
    if not db_path.is_file():
        return 0, 0
    removed_bytes = 0
    removed_count = 0
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute("SELECT filename, mime FROM artifacts").fetchall()
    root_resolved = folder.resolve()
    for row in rows:
        mime = str(row["mime"] or "").lower()
        if not mime.startswith("image/"):
            continue
        rel = str(row["filename"] or "")
        if not rel:
            continue
        target = (folder / rel).resolve()
        if not target.is_relative_to(root_resolved) or target.is_symlink() or not target.is_file():
            continue
        try:
            size = target.stat().st_size
            target.unlink()
            removed_bytes += size
            removed_count += 1
        except OSError:
            pass
    return removed_bytes, removed_count


def records_prune(
    root: Path | None,
    *,
    retention_days: float = DEFAULT_RETENTION_DAYS,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> dict[str, Any]:
    """Enforce retention_days & max_bytes caps on synced terminal records only.

    Priority order (NEVER touches non-terminal/active tasks OR tasks with unsynced outbox entries):
      1. Remove on-disk image artifacts of synced terminal PASS tasks (expired or over budget),
         preserving PASS SQLite step/assertion summaries.
      2. Evict oldest synced terminal PASS task directories ONLY if still over max_bytes.
      3. Last resort: evict oldest synced terminal non-PASS task directories ONLY if still > max_bytes.
    """
    rows, scan_errors = _scan_tasks(root)
    before_bytes = sum(r["bytes"] for r in rows)
    if scan_errors:
        return {"ok": False, "error": "scan_errors_present", "scan_errors": scan_errors}
    if root is None or not rows:
        return {
            "ok": True,
            "before_bytes": before_bytes,
            "after_bytes": before_bytes,
            "pruned_bytes": 0,
            "pruned_artifacts": 0,
            "pruned_tasks": [],
            "budget_exceeded_protected": False,
            **({"scan_errors": scan_errors} if scan_errors else {}),
        }

    cutoff = time.time() - max(0.0, float(retention_days)) * 86400.0
    budget = max(0, int(max_bytes))
    current_bytes = before_bytes
    pruned_artifacts = 0
    pruned_tasks: list[str] = []

    ordered = sorted(rows, key=lambda r: (r["updated_ts"], r["task_id"]))

    # Tier 1: prune PASS image artifacts on expired synced tasks or while over budget (preserves SQLite summary).
    for r in ordered:
        if not r["all_terminal"] or r["protected"] or r["status"] != "pass":
            continue
        expired = r["updated_ts"] < cutoff
        if not expired and current_bytes <= budget:
            continue
        freed, count = _prune_pass_images(r["folder"])
        if freed > 0:
            current_bytes = max(0, current_bytes - freed)
            r["bytes"] = max(0, r["bytes"] - freed)
            pruned_artifacts += count

    # Tier 2: evict oldest synced terminal PASS folders ONLY if still over budget.
    remaining: list[dict[str, Any]] = []
    for r in ordered:
        if r["all_terminal"] and not r["protected"] and r["status"] == "pass" and current_bytes > budget:
            shutil.rmtree(r["folder"], ignore_errors=True)
            current_bytes = max(0, current_bytes - r["bytes"])
            pruned_tasks.append(r["task_id"])
            continue
        remaining.append(r)

    # Tier 3: last resort - evict oldest synced terminal non-pass tasks ONLY if still over max_bytes.
    if current_bytes > budget:
        for r in remaining:
            if current_bytes <= budget:
                break
            if not r["all_terminal"] or r["protected"]:
                continue
            shutil.rmtree(r["folder"], ignore_errors=True)
            current_bytes = max(0, current_bytes - r["bytes"])
            pruned_tasks.append(r["task_id"])

    after_rows, _ = _scan_tasks(root)
    after_bytes = sum(r["bytes"] for r in after_rows)
    return {
        "ok": True,
        "before_bytes": before_bytes,
        "after_bytes": after_bytes,
        "pruned_bytes": max(0, before_bytes - after_bytes),
        "pruned_artifacts": pruned_artifacts,
        "pruned_tasks": pruned_tasks,
        "budget_exceeded_protected": after_bytes > budget,
        **({"scan_errors": scan_errors} if scan_errors else {}),
    }


def _pack_single_task(
    task_info: dict[str, Any],
    out_dir: Path,
    *,
    omit_pass_images: bool = False,
) -> dict[str, Any]:
    task_id = task_info["task_id"]
    source_root: Path = task_info["source_root"]
    archive_name = hashlib.sha256(task_id.encode()).hexdigest() + ".tar.gz"
    archive_path = out_dir / archive_name
    folder: Path = task_info["folder"]

    omitted_rels: set[str] = set()
    if omit_pass_images and task_info["status"] == "pass":
        for a in task_info["artifacts"]:
            if a["is_image"] and a["filename"]:
                omitted_rels.add(Path(a["filename"]).as_posix())

    # Track already-missing PASS images (from an earlier prune) as pruned as well.
    pruned_artifacts: list[str] = []
    expected_artifacts: list[str] = []
    for a in task_info["artifacts"]:
        rel = Path(a["filename"]).as_posix() if a["filename"] else ""
        if not rel:
            continue
        if rel in omitted_rels or (task_info["status"] == "pass" and a["is_image"] and not a["present"]):
            pruned_artifacts.append(rel)
        elif a["present"]:
            expected_artifacts.append(rel)

    with tempfile.TemporaryDirectory(prefix="scout-pack-") as tmp:
        sqlite_snapshot = Path(tmp) / "records.sqlite3"
        export_database(source_root, task_id, sqlite_snapshot)

        snapshot = _inspect_task_folder(folder, db_path=sqlite_snapshot)
        if snapshot["sha256"] != task_info["sha256"]:
            raise ValueError(f"record_changed_during_pack:{task_id}")

        # Stream sqlite snapshot + selected artifact files into tar.gz directly on disk.
        tmp_archive = out_dir / f".{archive_name}.{uuid.uuid4().hex}.tmp"
        try:
            with tarfile.open(tmp_archive, mode="w:gz", compresslevel=3) as tar:
                tar.add(sqlite_snapshot, arcname="records.sqlite3", recursive=False)
                for rel in expected_artifacts:
                    tar.add(folder / rel, arcname=rel, recursive=False)
            os.chmod(tmp_archive, 0o600)
            tmp_archive.replace(archive_path)
        except BaseException:
            tmp_archive.unlink(missing_ok=True)
            raise

    size = archive_path.stat().st_size
    digest = _sha256_file(archive_path)
    content_sha = task_info["pruned_sha256"] if omit_pass_images else task_info["sha256"]
    return {
        "task_id": task_id,
        "file": archive_name,
        "bytes": size,
        "sha256": digest,
        "attempts": task_info["attempts"],
        "status": task_info["status"],
        "has_pending_sync": bool(task_info["has_pending_sync"]),
        "updated_at": task_info["updated_at"],
        "content_sha256": content_sha,
        "pass_images_pruned": bool(pruned_artifacts) and task_info["status"] == "pass",
        "pruned_artifacts": sorted(set(pruned_artifacts)),
        "expected_artifacts": sorted(set(expected_artifacts)),
    }


def _plan_readonly_export(
    rows: list[dict[str, Any]],
    *,
    retention_days: float,
    max_bytes: int,
) -> tuple[list[tuple[dict[str, Any], bool]], dict[str, Any]]:
    """Compute a read-only export plan without mutating source files.

    Returns (selected_items_with_omit_pass_images_flag, plan_summary).
    Tasks with `has_pending_sync` are strictly protected and never dropped or stripped.
    """
    cutoff = time.time() - max(0.0, float(retention_days)) * 86400.0
    budget = max(0, int(max_bytes))

    terminal_rows = sorted(
        (r for r in rows if r["all_terminal"]),
        key=lambda r: (r["updated_ts"], r["task_id"]),
    )
    omit_images: dict[str, bool] = {r["task_id"]: False for r in terminal_rows}
    excluded: set[str] = set()
    # Only the SQLite backup and referenced artifacts reach the VM, never Git worktrees or WAL sidecars.
    est_bytes: dict[str, int] = {r["task_id"]: r["export_bytes"] for r in terminal_rows}
    current_bytes = sum(est_bytes.values())
    filtered_bytes = 0

    # Tier 1 (export-time): omit PASS image artifacts for expired or over-budget synced PASS tasks.
    for r in terminal_rows:
        if r["protected"] or r["status"] != "pass":
            continue
        expired = r["updated_ts"] < cutoff
        if not expired and current_bytes <= budget:
            continue
        img_bytes = int(r["pass_image_bytes"] or 0)
        if img_bytes > 0:
            omit_images[r["task_id"]] = True
            est_bytes[r["task_id"]] = max(0, est_bytes[r["task_id"]] - img_bytes)
            current_bytes = max(0, current_bytes - img_bytes)
            filtered_bytes += img_bytes

    # Tier 2 (export-time): exclude oldest synced PASS tasks only if still over budget.
    for r in terminal_rows:
        if current_bytes <= budget:
            break
        if r["protected"] or r["status"] != "pass":
            continue
        excluded.add(r["task_id"])
        saved = est_bytes[r["task_id"]]
        current_bytes = max(0, current_bytes - saved)
        filtered_bytes += saved

    # Tier 3 (export-time): exclude oldest synced non-PASS tasks only if still over budget.
    for r in terminal_rows:
        if current_bytes <= budget:
            break
        if r["protected"] or r["task_id"] in excluded:
            continue
        excluded.add(r["task_id"])
        saved = est_bytes[r["task_id"]]
        current_bytes = max(0, current_bytes - saved)
        filtered_bytes += saved

    protected_bytes = sum(est_bytes[r["task_id"]] for r in terminal_rows if r["protected"])
    selected = [
        (r, omit_images[r["task_id"]])
        for r in terminal_rows
        if r["task_id"] not in excluded
    ]
    return selected, {
        "filtered_bytes": filtered_bytes,
        "excluded_tasks": sorted(excluded),
        "protected_bytes": protected_bytes,
        "budget_exceeded_protected": current_bytes > budget and protected_bytes > budget,
    }


def records_pack_delta(
    root: Path | None,
    *,
    out_dir: Path,
    exclude_manifest_path: Path | None = None,
    retention_days: float = DEFAULT_RETENTION_DAYS,
    max_bytes: int = DEFAULT_MAX_BYTES,
    account_profile: str = "",
) -> dict[str, Any]:
    """Read-only export-time filtered delta pack (never deletes or mutates source records)."""
    from mino_scout.runtime.slot import host_instance_id, slot_node_id

    out_dir = out_dir.expanduser().resolve()
    if any(directory is not None and out_dir.is_relative_to(directory.resolve())
           for directory in (root, _legacy_sibling_root(root))):
        raise ValueError("pack_out_dir_inside_records_root")
    out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    peer_digests: dict[str, str] = {}
    if exclude_manifest_path is not None:
        raw = json.loads(exclude_manifest_path.read_text(encoding="utf-8"))
        if (not isinstance(raw, dict) or raw.get("ok") is False or raw.get("scan_errors")
                or "tasks" not in raw or raw["tasks"] is not None and not isinstance(raw["tasks"], list)):
            raise ValueError("exclude_manifest_invalid")
        for item in raw["tasks"] or []:
            if isinstance(item, dict) and item.get("task_id") and item.get("sha256"):
                peer_digests[str(item["task_id"])] = str(item["sha256"])

    rows, scan_errors = _scan_tasks(root, measure_disk=False)
    skipped_active = [r["task_id"] for r in rows if not r["all_terminal"]]
    if scan_errors or skipped_active:
        return {"ok": False, "error": "scan_errors_present" if scan_errors else "nonterminal_records_present",
                "skipped_active": skipped_active, "scan_errors": scan_errors, "chunks": []}
    selected, plan = _plan_readonly_export(rows, retention_days=retention_days, max_bytes=max_bytes)

    if plan["budget_exceeded_protected"]:
        return {
            "ok": False,
            "error": "protected_records_exceed_budget",
            "out_dir": str(out_dir),
            "account_profile": account_profile,
            "protected_bytes": plan["protected_bytes"],
            "max_bytes": int(max_bytes),
            "chunks": [],
            "total_bytes": 0,
            "pruned_bytes": 0,
            "filtered_bytes": plan["filtered_bytes"],
            "skipped_active": skipped_active,
            **({"scan_errors": scan_errors} if scan_errors else {}),
        }

    chunks: list[dict[str, Any]] = []
    unchanged_tasks: dict[str, str] = {}
    for info, omit_imgs in selected:
        effective_sha = info["pruned_sha256"] if omit_imgs else info["sha256"]
        peer_sha = peer_digests.get(info["task_id"])
        if not info["protected"] and peer_sha in (info["sha256"], effective_sha):
            unchanged_tasks[info["task_id"]] = peer_sha
            continue
        chunks.append(_pack_single_task(info, out_dir, omit_pass_images=omit_imgs))

    migration_id = uuid.uuid4().hex
    manifest = {
        "version": BUNDLE_VERSION,
        "migration_id": migration_id,
        "created_at": _now_iso(),
        "slot_node_id": slot_node_id(),
        "host_instance_id": host_instance_id(),
        "account_profile": account_profile,
        "chunks": chunks,
        "unchanged_tasks": unchanged_tasks,
        "excluded_tasks": plan["excluded_tasks"],
        "scan_errors": scan_errors,
    }
    manifest_path = out_dir / "bundle_manifest.json"
    tmp_manifest = out_dir / f".bundle_manifest.{uuid.uuid4().hex}.tmp"
    tmp_manifest.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp_manifest, 0o600)
    tmp_manifest.replace(manifest_path)

    total_bytes = sum(c["bytes"] for c in chunks)
    return {
        "ok": True,
        "migration_id": migration_id,
        "out_dir": str(out_dir),
        "manifest_path": str(manifest_path),
        "manifest_sha256": _sha256_file(manifest_path),
        "account_profile": account_profile,
        "chunks": chunks,
        "total_bytes": total_bytes,
        "pruned_bytes": 0,
        "filtered_bytes": plan["filtered_bytes"],
        "excluded_tasks": plan["excluded_tasks"],
        "skipped_active": skipped_active,
        **({"scan_errors": scan_errors} if scan_errors else {}),
    }


def _safe_extract_tar(archive_path: Path, dest_dir: Path) -> None:
    dest_resolved = dest_dir.resolve()
    with tarfile.open(archive_path, mode="r|gz") as tar:
        for member in tar:
            if member.issym() or member.islnk() or member.isdev():
                raise ValueError(f"unsafe_tar_member:{member.name}")
            if not (member.isfile() or member.isdir()):
                raise ValueError(f"unsupported_tar_member:{member.name}")
            parts = Path(member.name).parts
            if member.name != "records.sqlite3" and parts[:1] != ("artifacts",):
                raise ValueError("unexpected_tar_member")
            if member.name.startswith("/") or ".." in parts:
                raise ValueError(f"unsafe_tar_path:{member.name}")
            target = (dest_resolved / member.name).resolve()
            if not target.is_relative_to(dest_resolved):
                raise ValueError(f"unsafe_tar_escape:{member.name}")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True, mode=0o700)
                continue
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            src = tar.extractfile(member)
            if src is None:
                raise ValueError(f"tar_member_unreadable:{member.name}")
            with src, target.open("xb") as out:
                shutil.copyfileobj(src, out, length=_CHUNK_SIZE)
            os.chmod(target, 0o600)


def _verify_extracted_task(stage_dir: Path, chunk: dict[str, Any] | None = None) -> list[str]:
    """Verify SQLite integrity, artifact completeness & SHA256s; return pending outbox attempt_ids."""
    db_path = stage_dir / "records.sqlite3"
    if not db_path.is_file() or db_path.is_symlink():
        raise ValueError("imported_sqlite_missing")
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        check = db.execute("PRAGMA quick_check").fetchone()
        if not check or check[0] != "ok":
            raise ValueError("imported_sqlite_integrity_failed")
        attempts = db.execute("SELECT state FROM attempts").fetchall()
        artifacts = db.execute("SELECT filename, sha256, mime FROM artifacts").fetchall()
        pending_attempts = [str(r[0]) for r in db.execute("SELECT attempt_id FROM outbox")]

    states = [str(r["state"] or "") for r in attempts]
    all_pass = bool(states) and all(s == "pass" for s in states)
    pruned_set = {Path(str(p)).as_posix() for p in ((chunk or {}).get("pruned_artifacts") or []) if str(p or "").strip()}
    if any(state not in TERMINAL for state in states):
        raise ValueError("imported_task_not_terminal")
    expected_set = {Path(str(p)).as_posix() for p in ((chunk or {}).get("expected_artifacts") or []) if str(p or "").strip()}

    stage_resolved = stage_dir.resolve()
    present_rels: set[str] = set()
    for row in artifacts:
        rel = str(row["filename"] or "")
        expected = str(row["sha256"] or "")
        mime = str(row["mime"] or "").lower()
        if not rel:
            continue
        rel_posix = Path(rel).as_posix()
        fpath = (stage_resolved / rel).resolve()
        if not fpath.is_relative_to(stage_resolved):
            raise ValueError("imported_artifact_path_invalid")
        if fpath.is_file():
            present_rels.add(rel_posix)
            if expected:
                actual = _sha256_file(fpath)
                if actual != expected:
                    raise ValueError(f"imported_artifact_sha256_mismatch:{rel}")
        else:
            allowed_pruned = all_pass and not pending_attempts and mime.startswith("image/") and rel_posix in pruned_set
            if not allowed_pruned:
                raise ValueError(f"imported_artifact_missing:{rel}")

    all_rels = {str(row["filename"]) for row in artifacts}
    if present_rels != expected_set or all_rels - present_rels != pruned_set:
        raise ValueError("imported_inventory_mismatch")

    return pending_attempts


def _destination_folder(root: Path, task_id: str) -> Path:
    primary = root / quote(identifier(task_id), safe="-_.")
    legacy = _legacy_sibling_root(root)
    if legacy is not None and (legacy / primary.name).exists():
        if primary.exists():
            raise ValueError(f"record_task_root_conflict:{task_id}")
        return legacy / primary.name
    return primary


def _sync_directory(path: Path):
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _make_record_root(root: Path):
    if not root.is_dir():
        _make_record_root(root.parent)
        root.mkdir(mode=0o700, exist_ok=True)
        try:
            _sync_directory(root.parent)
        except OSError:
            try:
                root.rmdir()
            except OSError:
                pass
            raise


def _sync_staged_task(stage: Path, info: dict):
    directories = {stage}
    files = [stage / "records.sqlite3", *(stage / a["filename"] for a in info["artifacts"] if a["present"])]
    for path in files:
        with path.open("r+b") as stream:
            os.fsync(stream.fileno())
        parent = path.parent
        while parent != stage:
            directories.add(parent)
            parent = parent.parent
    for path in sorted(directories, key=lambda p: len(p.parts), reverse=True):
        _sync_directory(path)


def _matches_after_ack(stage_dir, staged, existing):
    """Compare the whole shard after simulating only normal, monotone ACKs on the disposable copy."""
    if staged["acked_versions"].keys() != existing["acked_versions"].keys():
        return False
    advanced = []
    for attempt, previous in staged["acked_versions"].items():
        version = existing["acked_versions"][attempt]
        if type(version) is not int or version < previous:
            return False
        if version > previous:
            advanced.append((version, attempt))
    if not advanced:
        return False
    with closing(sqlite3.connect((stage_dir / "records.sqlite3").as_uri() + "?mode=rw", uri=True)) as db:
        db.execute("BEGIN")
        for version, attempt in advanced:
            if db.execute("UPDATE attempts SET acked_version=? WHERE attempt_id=? AND summary_version>=?",
                          (version, attempt, version)).rowcount != 1:
                return False
            db.execute("DELETE FROM outbox WHERE attempt_id=? AND version<=?", (attempt, version))
        # Closing without committing rolls back the simulation. No writes reach the installed shard.
        return _compute_fingerprint(_database_digest(db), staged["artifacts"]) == existing["sha256"]


def records_import_verify(
    root: Path | None,
    *,
    in_dir: Path,
    account_profile: str = "",
) -> dict[str, Any]:
    """Verify every chunk's SHA256 + SQLite/artifact integrity, guard conflicts, install atomically, and seed PendingIndex."""
    in_dir = in_dir.expanduser().resolve(strict=True)
    manifest_path = in_dir / "bundle_manifest.json"
    if not manifest_path.is_file() or manifest_path.is_symlink():
        raise ValueError("bundle_manifest_missing")
    manifest_bytes = manifest_path.read_bytes()
    manifest = json.loads(manifest_bytes)
    if not isinstance(manifest, dict) or manifest.get("version") != BUNDLE_VERSION:
        raise ValueError("bundle_manifest_invalid")

    from mino_scout.runtime.slot import slot_node_id
    local_slot = slot_node_id()
    if local_slot and manifest.get("slot_node_id") != local_slot:
        raise ValueError("bundle_slot_mismatch")
    if not re.fullmatch(r"[0-9a-f]{32}", str(manifest.get("migration_id", ""))):
        raise ValueError("bundle_migration_id_invalid")
    source_profile = str(manifest.get("account_profile") or "").strip()
    if account_profile and source_profile != account_profile:
        raise ValueError("bundle_account_profile_mismatch")
    if manifest.get("scan_errors"):
        raise ValueError("bundle_scan_errors")
    effective_profile = account_profile or source_profile
    chunks = manifest.get("chunks")
    if not isinstance(chunks, list):
        raise ValueError("bundle_manifest_chunks_invalid")
    unchanged = manifest.get("unchanged_tasks", {})
    if not isinstance(unchanged, dict):
        raise ValueError("bundle_unchanged_tasks_invalid")
    receipt = {"migration_id": manifest.get("migration_id"), "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest()}
    if root is None and effective_profile:
        root, effective_profile = resolve_records_root(account_profile=effective_profile, allow_missing=True)
    for task_id, expected in unchanged.items():
        if root is None or not isinstance(expected, str) or not _HEX64.fullmatch(expected):
            raise ValueError("bundle_unchanged_task_unavailable")
        existing = _inspect_task_folder(_destination_folder(root, identifier(task_id)))
        if not existing["all_terminal"] or existing["sha256"] != expected:
            raise ValueError(f"bundle_unchanged_task_conflict:{task_id}")
    if not chunks:
        return {
            **receipt,
            "ok": True,
            "records_root": str(root) if root else "",
            "account_profile": effective_profile,
            "imported_tasks": [],
            "skipped_identical": [],
            "seeded_pending_attempts": 0,
            "verified_bytes": 0,
        }

    if root is None:
        root, effective_profile = resolve_records_root(account_profile=effective_profile, allow_missing=False)
    if root is None:
        raise ValueError("account_profile_unresolved")
    _make_record_root(root)

    pending_index = PendingIndex(root)
    imported_tasks: list[str] = []
    skipped_identical: list[str] = []
    seeded_pending = 0
    verified_bytes = 0
    in_resolved = in_dir.resolve()

    for chunk in chunks:
        if not isinstance(chunk, dict):
            raise ValueError("bundle_chunk_invalid")
        task_id = identifier(chunk.get("task_id"))
        filename = str(chunk.get("file") or "").strip()
        expected_sha = str(chunk.get("sha256") or "").strip()
        expected_bytes = int(chunk.get("bytes") or -1)
        if not filename or "/" in filename or "\\" in filename or not expected_sha or expected_bytes < 0:
            raise ValueError(f"bundle_chunk_metadata_invalid:{task_id}")
        candidate = in_resolved / filename
        if candidate.is_symlink():
            raise ValueError(f"bundle_chunk_path_invalid:{filename}")
        archive_path = candidate.resolve()
        if not archive_path.is_relative_to(in_resolved) or archive_path.is_symlink() or not archive_path.is_file():
            raise ValueError(f"bundle_chunk_missing:{filename}")
        actual_bytes = archive_path.stat().st_size
        if actual_bytes != expected_bytes:
            raise ValueError(f"bundle_chunk_size_mismatch:{task_id}")
        actual_sha = _sha256_file(archive_path)
        if actual_sha != expected_sha:
            raise ValueError(f"bundle_chunk_sha256_mismatch:{task_id}")

        dest_dir = _destination_folder(root, task_id)
        stage_dir = root / f".import-{uuid.uuid4().hex}"
        stage_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            _safe_extract_tar(archive_path, stage_dir)
            pending_attempts = _verify_extracted_task(stage_dir, chunk)
            info = _inspect_task_folder(stage_dir, source_root=root, db_path=stage_dir / "records.sqlite3",
                                        task_id=task_id)
            if info["sha256"] != chunk.get("content_sha256"):
                raise ValueError(f"imported_content_digest_mismatch:{task_id}")
            if dest_dir.exists():
                existing = _inspect_task_folder(dest_dir)
                if not existing["all_terminal"]:
                    raise ValueError(f"import_conflict_active_task:{task_id}")
                if existing["sha256"] != info["sha256"] and not _matches_after_ack(stage_dir, info, existing):
                    raise ValueError(f"import_conflict_existing_task:{task_id}")
                pending_attempts = existing["pending_sync_attempts"]
                skipped_identical.append(task_id)
            else:
                _sync_staged_task(stage_dir, info)
                stage_dir.rename(dest_dir)
                imported_tasks.append(task_id)
            # Repeat the parent flush on identical replay: the previous rename may
            # have succeeded while its directory flush (or the receipt) failed.
            _sync_directory(dest_dir.parent)
        finally:
            if stage_dir.exists():
                shutil.rmtree(stage_dir)

        if pending_attempts:
            pending_index.seed(task_id, pending_attempts)
            seeded_pending += len(pending_attempts)
            _sync_directory(root)

        verified_bytes += actual_bytes

    return {
        **receipt,
        "ok": True,
        "records_root": str(root),
        "account_profile": effective_profile,
        "imported_tasks": imported_tasks,
        "skipped_identical": skipped_identical,
        "seeded_pending_attempts": seeded_pending,
        "verified_bytes": verified_bytes,
    }
