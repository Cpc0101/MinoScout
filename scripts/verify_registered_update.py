#!/usr/bin/env python3
"""Bind a native staging update before dispatch; join the original MCP and live process receipts."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import psutil

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mino_scout.tools.keep_alive.supervisor import find_supervisor
from mino_scout.tools.update.fixed_update import BUILD


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def manifest_digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                    separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def scope(path):
    home = path.resolve(strict=True)
    marker = home / ".wave2-test-node.json"
    require(not marker.is_symlink() and marker.is_file(), "isolated stage marker required")
    require(not any(p.name in {".mino", ".mino-dev"} for p in (home, *home.parents)), "reserved installation")
    target = json.loads(marker.read_text())
    origin = urlsplit(target["nexus_origin"])
    host = (origin.hostname or "").lower()
    require(re.fullmatch(r"[a-z0-9]+(?:[a-z0-9.-]*[a-z0-9])?", host)
            and "staging" in host.split(".") and not host.endswith(".minocc.top"),
            "dedicated non-production staging DNS label required")
    require(origin.scheme == "wss" and origin.username is None and origin.password is None
            and not origin.query and not origin.fragment and not origin.path,
            "dedicated TLS staging Nexus required")
    require(re.fullmatch(r"[a-z0-9]+", target["node_id"]), "invalid staging node")
    return home, target


def cli(home, *args):
    exe = home / "bin/mino-scout"
    completed = subprocess.run([str(exe), *args], env={**os.environ, "MINO_SCOUT_HOME": str(home)},
                               capture_output=True, timeout=40, check=True)
    return json.loads(completed.stdout)


def live(home, target):
    status = cli(home, "status")
    ident = status.get("running_identity") or {}
    build = ident.get("process_build") or {}
    conn = status.get("connection") or {}
    require(status.get("running") is True and status.get("scout_id") == target["node_id"]
            and ident.get("scout_id") == target["node_id"] and ident.get("nexus_origin") == target["nexus_origin"]
            and ident.get("runtime_kind") == "frozen" and Path(ident["config_dir"]).resolve() == home,
            "running frozen staging identity mismatch")
    require(conn.get("connected") is True and conn.get("registered") is True and build.get("dirty") is False
            and re.fullmatch("[0-9a-f]{40}", str(build.get("source_commit"))) and BUILD.fullmatch(build["build_id"]),
            "missing registered clean build")
    pid = status["pid"]
    proc = psutil.Process(pid)
    require(Path(proc.exe()).resolve() == (home / "bin/mino-scout").resolve(), "running binary outside selected home")
    owner = find_supervisor(pid)
    require(owner is not None and owner.owns(pid), "not managed by launchd/systemd")
    created = proc.create_time()
    require(created <= conn["last_registered_at"] <= time.time(), "registration predates the live process")
    return dict(build_id=build["build_id"], commit=build["source_commit"], pid=pid, created=created,
                registered_at=conn["last_registered_at"], service=owner.kind, config_sha256=digest(home / "config.json"))


def mcp(path):
    result = json.loads(path.read_text())
    if result.get("jsonrpc") == "2.0":
        result = result["result"]
    if "content" in result:
        require(not result.get("isError") and len(result["content"]) == 1
                and result["content"][0].get("type") == "text", "invalid native MCP result")
        result = json.loads(result["content"][0]["text"])
    require(result.get("ok") is True and isinstance(result.get("data"), dict), "expected original successful Nexus tools/call body")
    return result["data"]


def begin(args):
    home, target = scope(args.stage_home)
    require(BUILD.fullmatch(args.target_build) and BUILD.fullmatch(args.tag)
            and "latest" not in {args.target_build.lower(), args.tag.lower()}, "fixed build and release tag required")
    require(re.fullmatch("[0-9a-f]{40}", args.target_commit), "fixed source commit required")
    release = json.loads(args.release_manifest.read_text())
    require(release.get("component") == "scout" and release.get("manifest_schema_version") == 1
            and release.get("build_id") == args.target_build and release.get("source_commit") == args.target_commit
            and isinstance(release.get("items"), list) and release["items"], "pinned release manifest identity mismatch")
    before = live(home, target)
    require(before["build_id"] != args.target_build and before["commit"] != args.target_commit, "candidate is baseline")
    opid = "wave2-" + uuid4().hex
    require(cli(home, "update-status", opid).get("state") == "not_found", "operation already exists")
    record = dict(home=str(home), target=target, platform=platform.system(), arch=platform.machine(),
                  before=before, started=time.time(), build_id=args.target_build, commit=args.target_commit,
                  release_tag=args.tag, expected=args.expect, manifest_sha256=manifest_digest(release), operation_id=opid)
    with args.binding.open("x") as out:
        json.dump(record, out)
    return {"next_tool": "scout_update", "arguments": {"operation_id": opid, "node_id": target["node_id"],
            "build_id": args.target_build, "release_tag": args.tag, "wait_seconds": 1800,
            "reason": "Wave 2 isolated fixed-build acceptance"}}


def finish(args):
    binding = json.loads(args.binding.read_text())
    home, target = scope(Path(binding["home"]))
    require(target == binding["target"], "stage marker changed")
    old, opid = binding["before"], binding["operation_id"]
    require(re.fullmatch("wave2-[0-9a-f]{32}", opid) and binding["expected"] in {"succeeded", "rolled_back"}
            and platform.system() == binding["platform"] and platform.machine() == binding["arch"],
            "invalid or foreign binding")
    current = live(home, target)
    local = cli(home, "update-status", opid)
    original = mcp(args.mcp_receipt)
    require(original.get("online") is True and original.get("node_id") == target["node_id"], "staging Nexus not online")
    remote = original["operation"]
    expected = binding["expected"]
    build = binding["build_id"] if expected == "succeeded" else old["build_id"]
    commit = binding["commit"] if expected == "succeeded" else old["commit"]
    require(remote.get("state") == expected and remote.get("update_hold") is False and remote.get("operation_id") == opid
            and remote.get("node_id") == target["node_id"] and remote.get("dispatched_at") is not None
            and remote["params"].get("action") == "update" and not remote["params"].get("rollback_of")
            and remote["params"].get("release_tag") == binding["release_tag"]
            and remote["params"].get("build_id") == binding["build_id"], "original gate not verifiably closed")
    for receipt in (local, remote["result"]):
        require(receipt.get("state") == expected and receipt.get("operation_id") == opid
                and receipt.get("build_id") == binding["build_id"] and receipt.get("previous_build_id") == old["build_id"]
                and receipt.get("running_build_id") == build and receipt.get("running_version_verified") is True,
                "terminal build receipt mismatch")
    require(current["build_id"] == build and current["commit"] == commit and current["created"] > old["created"]
            and current["registered_at"] > binding["started"] and current["config_sha256"] == old["config_sha256"]
            and current["service"] == old["service"], "fresh registered build/config/service mismatch")
    directory = home / "updates" / opid
    stored = json.loads((directory / "operation.json").read_text())
    manifest = json.loads((directory / "manifest.json").read_text())
    require(stored.get("operation_id") == opid and stored.get("params", {}).get("release_tag") == binding["release_tag"]
            and stored.get("source_commit") == binding["commit"] and stored.get("service_owner") == current["service"]
            and manifest_digest(manifest) == binding["manifest_sha256"], "pinned manifest or operation mismatch")
    from mino_scout.tools.update.self_update import pick_manifest_item
    platform_item = pick_manifest_item(manifest)
    steps = stored["plan"]["steps"]
    require(bool(steps), "no installed release layers")
    for i, step in enumerate(steps):
        archive = directory / f"layer-{i}.zip"
        asset = platform_item["layers"][step["layer"]] if step["layer"] else platform_item
        require(all(step[field] == asset[field] for field in ("bytes", "url", "sha256")),
                "install plan does not match pinned release asset")
        require(type(step["bytes"]) is int and step["bytes"] == archive.stat().st_size > 0
                and digest(archive) == step["sha256"].lower(), "retained layer size/hash mismatch")
    if expected == "rolled_back":
        crash = local.get("candidate_exit") or {}
        require(stored.get("automatic_rollback") is True and local.get("phase") == "rolling_back" and local.get("startup_error") and not local.get("preparation_error")
                and crash.get("service_owner") == old["service"] and type(crash.get("pid")) is int
                and crash["pid"] > 1 and binding["started"] - 1.1 <= crash.get("created_at", 0) <= crash.get("observed_at", 0)
                <= current["registered_at"], "no confirmed candidate process exit before automatic rollback")
        # The operation-owned replaced tree is the candidate which actually failed.
        failed = list((home / "updates" / opid).glob("recovery-bin-*/app/mino_scout/BUILD.json"))
        require(len(failed) == 1, "replaced candidate tree unavailable/ambiguous")
        identity = json.loads(failed[0].read_text())
        require(identity.get("build_id") == binding["build_id"] and identity.get("source_commit") == binding["commit"]
                and identity.get("dirty") is False, "wrong failed candidate")
    return {"verified": True, "operation_id": opid, "node_id": target["node_id"], "state": expected,
            "previous_build_id": old["build_id"], "target_build_id": binding["build_id"], "running": current,
            "platform": binding["platform"], "arch": binding["arch"], "manifest_sha256": binding["manifest_sha256"],
            "layer_sha256": [step["sha256"] for step in steps], "mcp_sha256": digest(args.mcp_receipt)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    a = sub.add_parser("begin")
    a.add_argument("--stage-home", type=Path, required=True)
    a.add_argument("--binding", type=Path, required=True)
    a.add_argument("--release-manifest", type=Path, required=True)
    a.add_argument("--target-build", required=True)
    a.add_argument("--target-commit", required=True)
    a.add_argument("--tag", required=True)
    a.add_argument("--expect", choices=["succeeded", "rolled_back"], required=True)
    b = sub.add_parser("finish")
    b.add_argument("--binding", type=Path, required=True)
    b.add_argument("--mcp-receipt", type=Path, required=True)
    args = parser.parse_args()
    try:
        print(json.dumps((begin if args.command == "begin" else finish)(args), ensure_ascii=False))
    except (ValueError, OSError, KeyError, TypeError, RuntimeError, psutil.Error, subprocess.SubprocessError) as exc:
        raise SystemExit(f"NOT VERIFIED: {exc}")
