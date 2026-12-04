"""Pre-dispatch reuse plan for one requirement directory and one environment.

The same requirement scripts run in every environment; only config.yaml changes.
This command answers, before a node is leased or a device action happens:

* whether the requirement source is locked to the authoritative
  ``case_source_read`` receipt (hash + full expected unit list);
* which CASE_SOURCE identity/hash every script in the requirement declares;
* whether every fixture the scripts need resolves for the target env, including
  fixture names that come through repo helper functions;
* whether scripts fork the requirement into another directory or branch on env;
* whether every expected source unit has exactly one case implementation.

It reads configuration, a receipt file and ASTs only. It never reads Feishu,
never touches a device, and never claims a case passed.
"""
from __future__ import annotations

import ast
import argparse
import json
import re
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Any

from mino_scout.runtime.fixture_trace import trace_repository

_SOURCE_ATTRS = {"kind", "source_read_id", "requirement_id", "content_sha256", "case_id", "range", "url", "sheet_id"}
_HASH = re.compile(r"[0-9a-f]{64}")


def _load_apps(root: Path) -> tuple[dict[str, Any], str]:
    from mino_scout.runtime.script_exec import _load_apps as load
    apps, problem = load(root)
    return (apps or {}), problem


def _scripts(root: Path, requirement: str | None) -> dict[str, list[Path]]:
    result: dict[str, list[Path]] = {}
    tests = root / "tests"
    if not tests.is_dir():
        return result
    for path in sorted(tests.rglob("*.py")):
        rel = path.relative_to(root)
        if path.name == "__init__.py" or len(rel.parts) < 3:
            continue
        key = rel.parts[1]
        if requirement and key != requirement:
            continue
        result.setdefault(key, []).append(path)
    return result


def _resolve_env(apps: dict[str, Any], app_key: str, env: str) -> tuple[dict | None, dict]:
    """应用级配置为默认值，envs.<env> 只覆盖差异；缺 env 块直接继承。"""
    from mino_scout.runtime.script_exec import resolve_app_env

    row = apps.get(app_key)
    if not isinstance(row, dict):
        return None, {}
    merged, meta = resolve_app_env(row, env)
    return merged, meta


def _range_rows(cell_range: str) -> int | None:
    match = re.fullmatch(r"[A-Za-z]+(\d+):[A-Za-z]+(\d+)", str(cell_range or "").strip())
    if not match:
        return None
    start, end = int(match.group(1)), int(match.group(2))
    return max(0, end - start)


def normalize_receipt(value: Any) -> dict[str, Any]:
    """Normalize a ``case_source_read`` receipt or workflow source snapshot.

    Accepted shapes:
    * the receipt itself: ``{"read_id", "content_hash", "units", ...}``
    * a tool envelope: ``{"data": {...}}``
    * ``agent_workflow_get`` source state: ``{"read_id", "content_hash", "units"}``
      or ``{"source": {"content_hash": ...}}``.

    The hash is the authoritative identity Nexus compares against
    ``workflow_reuse_plan.source.content_sha256``. It is a different domain from
    ``CASE_SOURCE.content_sha256`` (that one hashes the raw Feishu table), so
    this plan never substitutes one for the other.
    """
    if not isinstance(value, dict):
        raise ValueError("source_receipt must be a JSON object")
    data = value
    for key in ("data", "result", "receipt"):
        if isinstance(data.get(key), dict):
            data = data[key]
            break
    source = data.get("source") if isinstance(data.get("source"), dict) else {}
    content_hash = str(data.get("content_hash") or source.get("content_hash") or "")
    if not _HASH.fullmatch(content_hash):
        raise ValueError("source_receipt.content_hash must be a lowercase sha256 from case_source_read")
    units = data.get("units") if data.get("units") is not None else data.get("expected_units")
    if not isinstance(units, list) or not units or any(not isinstance(item, str) or not item.strip() for item in units):
        raise ValueError("source_receipt.units must be the complete non-empty case list from case_source_read")
    if len(set(units)) != len(units):
        raise ValueError("source_receipt.units contains duplicate case IDs")
    read_id = str(data.get("read_id") or "")
    requirement = str(data.get("requirement_id") or source.get("requirement_id") or "")
    sheet_id = str(data.get("sheet_id") or source.get("sheet_id") or "")
    return {
        "read_id": read_id,
        "content_hash": content_hash,
        "units": sorted(units),
        "requirement_id": requirement,
        "sheet_id": sheet_id,
        "generation": data.get("generation"),
    }


def load_receipt_file(path: str) -> dict[str, Any]:
    text = sys.stdin.read() if path == "-" else Path(path).expanduser().read_text(encoding="utf-8")
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"source receipt is not valid JSON: {exc}") from None
    return normalize_receipt(value)


def _parse_selected(values: list[str] | None) -> list[str]:
    out: list[str] = []
    for value in values or []:
        out.extend(item.strip() for item in str(value).split(",") if item.strip())
    if len(set(out)) != len(out):
        raise ValueError("--select contains duplicate case IDs")
    return out


def build_plan(root: Path, env: str, *, requirement: str | None = None, scope: str = "full",
               source_receipt: dict | None = None, selected: list[str] | None = None) -> dict[str, Any]:
    from mino_scout.runtime.requirement_scope import validate_requirement_scope
    from mino_scout.runtime.script_exec import app_identity_missing
    from mino_scout.runtime.script_source import source_binding

    if scope not in {"full", "smoke", "environment", "batch"}:
        raise ValueError("scope must be full, smoke, environment or batch")
    receipt = normalize_receipt(source_receipt) if source_receipt is not None else None
    selected_units = sorted(set(selected or []))

    apps, problem = _load_apps(root)
    blockers: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    def add(code: str, detail: str, *, action: str = "fix_script", app: str = "",
            config: str = "", question: str = "") -> None:
        key = (code, detail)
        if key in seen:
            return
        seen.add(key)
        item: dict[str, Any] = {"code": code, "detail": detail, "action": action}
        if app:
            item["app"] = app
        if config:
            item["config"] = config
        if question:
            item["question"] = question
        blockers.append(item)

    if problem:
        add("config_invalid", problem, action="fix_config")

    trees: dict[Path, ast.Module] = {}
    for path in sorted((root / "tests").rglob("*.py")) if (root / "tests").is_dir() else []:
        if path.name == "__init__.py":
            continue
        try:
            trees[path] = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (SyntaxError, UnicodeError) as exc:
            add("script_unreadable", f"{path.relative_to(root)}: {exc}")

    groups = _scripts(root, requirement)
    if not groups:
        add("cases_missing", "tests/<requirement>/ contains no case scripts")

    cases: dict[str, str] = {}
    declared: dict[str, dict] = {}
    requirement_trees = {path: tree for paths in groups.values() for path in paths
                         if (tree := trees.get(path)) is not None}
    fixture_users: dict[tuple[str, str], list[str]] = {}
    referenced_apps: set[str] = set()
    dynamic_items: set[str] = set()
    for req, paths in sorted(groups.items()):
        for path in paths:
            rel = str(path.relative_to(root))
            tree = trees.get(path)
            if tree is None:
                continue
            try:
                binding = source_binding(tree)
            except ValueError as exc:
                add("source_invalid", f"{rel}: {exc}")
                continue
            if binding is None:
                add("source_missing",
                    f"{rel} has no CASE_SOURCE; cross-environment reuse cannot be verified")
                continue
            case_id = str(binding.get("case_id") or "")
            if case_id in cases and cases[case_id] != rel:
                add("case_duplicate_implementation", f"{case_id}: {cases[case_id]} and {rel}")
            cases[case_id] = rel
            for attr in _SOURCE_ATTRS:
                declared.setdefault(attr, set()).add(str(binding.get(attr) or ""))

    if scope in {"environment", "batch"}:
        # Source metadata remains a full-requirement identity; only executable
        # roots are filtered. Referenced helpers are still traced recursively.
        cases = {cid: path for cid, path in cases.items() if cid in selected_units}
        selected_paths = {root / path for path in cases.values()}
        requirement_trees = {path: tree for path, tree in requirement_trees.items() if path in selected_paths}

    # Helper functions resolve fixtures through config.fixture(name); trace the
    # whole repo so a script that names only "product_fdm" as an argument is
    # still checked against the target environment. ``trace.users`` keeps the
    # exact scripts per fixture so a blocker points at real call sites.
    trace = trace_repository(root, requirement_trees)
    referenced_apps |= trace.apps
    for (app_key, name), paths in trace.users.items():
        fixture_users[(app_key, name)] = sorted(str(Path(p).relative_to(root)) for p in paths)
    for app_key, names in trace.fixtures.items():
        for name in names:
            fixture_users.setdefault((app_key, name), [])
    dynamic_items |= trace.dynamic

    identity: dict[str, dict[str, Any]] = {}
    for app_key in sorted(referenced_apps):
        if problem:
            continue
        row, meta = _resolve_env(apps, app_key, env)
        if row is None:
            add("app_missing", f"config.yaml apps.{app_key} is not defined",
                action="fix_config", app=app_key, config=f"apps.{app_key}")
            continue
        platform = str(row.get("platform") or "")
        identity[app_key] = {
            "app": app_key,
            "platform": platform,
            "package": str(row.get("package") or ""),
            "bundle_id": str(row.get("bundle_id") or row.get("bundle") or ""),
            "url": str(row.get("url") or ""),
            "layers": list(meta.get("layers") or ["app"]),
            "env_block": bool(meta.get("env_block")),
        }
        missing = app_identity_missing(platform, row)
        if missing:
            target = f"apps.{app_key}.envs.{env}.{missing}"
            add("identity_missing",
                f"{app_key}: no {missing} for env={env}; app-level identity is inherited, "
                f"so only add {target} when this environment really differs",
                action="ask_user", app=app_key, config=target,
                question=(f"{env} 环境应用 {app_key} 的真实 {missing} 是什么？"
                          f"应用级配置没有该字段，脚本不会猜，也不会回落到其他环境"))
        available = row.get("fixtures") or {}
        for (fixture_app, name), users in sorted(fixture_users.items()):
            if fixture_app != app_key or name in available:
                continue
            target = f"apps.{app_key}.envs.{env}.fixtures.{name}"
            add("fixture_missing",
                f"{app_key}.fixture({name!r}) has no value for env={env}; used by "
                f"{', '.join(users[:5])}{' …' if len(users) > 5 else ''}. Set {target} "
                "(or an app-level default)",
                action="ask_user", app=app_key, config=target,
                question=(f"{env} 环境应用 {app_key} 的 fixture {name!r} 真实值是什么？"
                          "该值不会被猜测，也不会回落到其它环境"))
    for item in sorted(dynamic_items):
        add("fixture_dynamic", f"{item} cannot be resolved statically; "
            "pass a literal fixture name or register the resolved value")

    findings = validate_requirement_scope(root, requirement_trees if scope in {"environment", "batch"} else trees, requirement=requirement)
    for path, line, code, text, severity in findings:
        if severity == "info":
            continue
        add(code, f"{path}:{line}: {text}")

    range_rows = None
    if groups and len(declared.get("range", set())) == 1:
        range_rows = _range_rows(next(iter(declared["range"])))
    script_hash = (next(iter(declared["content_sha256"]))
                   if len(declared.get("content_sha256", set())) == 1 else "")

    if receipt is None:
        add("source_scope_unverified",
            "no case_source_read receipt was supplied; script counts and row ranges cannot "
            "prove the requirement scope. Re-run with "
            "`mino-scout reuse-plan --env <env> --requirement <REQ> --source-receipt <read.json>`",
            action="provide_source")
        authoritative_hash = script_hash
        expected_units: list[str] = []
    else:
        authoritative_hash = receipt["content_hash"]
        if 'native_snapshot' in declared.get('kind', set()):
            if declared.get('source_read_id') != {receipt['read_id']} or declared.get('content_sha256') != {authoritative_hash}:
                add('source_native_receipt_mismatch', 'Native script snapshots must match the locked source receipt and content hash')
        expected_units = list(receipt["units"])
        if receipt.get("requirement_id") and requirement and receipt["requirement_id"] != requirement:
            add("source_receipt_requirement_mismatch",
                f"receipt belongs to requirement {receipt['requirement_id']!r}, not {requirement!r}",
                action="fix_config")
        if receipt.get("sheet_id") and declared.get("sheet_id") and receipt["sheet_id"] not in declared["sheet_id"]:
            add("source_receipt_sheet_mismatch",
                f"receipt sheet {receipt['sheet_id']!r} differs from CASE_SOURCE sheet "
                f"{sorted(declared['sheet_id'])}", action="fix_config")
        implemented = set(cases)
        missing = sorted(set(expected_units) - implemented)
        extra = sorted(implemented - set(expected_units))
        if scope == "full" and missing:
            add("source_cases_unimplemented",
                f"{len(cases)} case implementations cover {len(expected_units)} source units; "
                f"missing {len(missing)}: {', '.join(missing[:10])}{' …' if len(missing) > 10 else ''}. "
                "Full scope is locked to the receipt units; smoke cannot replace them")
        if extra:
            add("source_cases_not_in_source",
                f"scripts declare case IDs that the locked source does not contain: "
                f"{', '.join(extra[:10])}{' …' if len(extra) > 10 else ''}")
        if selected_units:
            outside = sorted(set(selected_units) - set(expected_units))
            if outside:
                add("source_selection_outside_source",
                    f"--select contains IDs outside the locked source: {', '.join(outside[:10])}",
                    action="fix_config")
            unimplemented = sorted(set(selected_units) - implemented)
            if unimplemented:
                add("source_selection_unimplemented",
                    f"selected cases have no script yet: {', '.join(unimplemented[:10])}")
        if range_rows is not None and range_rows < len(expected_units):
            add("source_range_too_small",
                f"CASE_SOURCE range {next(iter(declared.get('range', {''})))} holds {range_rows} rows "
                f"but the locked source has {len(expected_units)} units; widen the range instead "
                "of trimming the scope", action="fix_config")
    if scope in {"smoke", "environment", "batch"} and not selected_units:
        add("source_selection_required",
            "--scope smoke/environment/batch needs --select <case-id,...> so the smaller run is explicit, "
            "not an implicit 31-of-80 plan", action="fix_config")

    questions: list[dict[str, str]] = []
    asked: set[tuple[str, str, str]] = set()
    for item in blockers:
        if not item.get("question"):
            continue
        ask = {"code": item["code"], "app": item.get("app", ""), "config": item.get("config", ""),
               "question": item["question"]}
        key = (ask["code"], ask["app"], ask["config"])
        if key in asked:
            continue
        asked.add(key)
        questions.append(ask)
    actions = {item.get("action") for item in blockers}
    if questions:
        next_action = "ask_user"
    elif "provide_source" in actions:
        next_action = "provide_source"
    elif "fix_config" in actions:
        next_action = "fix_config"
    elif blockers:
        next_action = "fix_script"
    else:
        next_action = "run"

    resolved_fixtures: list[dict[str, Any]] = []
    for app_key in sorted(trace.fixtures):
        merged_row, _ = _resolve_env(apps, app_key, env)
        available = (merged_row or {}).get("fixtures") or {}
        env_block = ((apps.get(app_key) or {}).get("envs") or {}).get(env) or {}
        env_fixtures = env_block.get("fixtures") if isinstance(env_block, dict) else {}
        for name in sorted(trace.fixtures[app_key]):
            if name not in available:
                continue
            resolved_fixtures.append({
                "app": app_key,
                "fixture": name,
                "resolved": True,
                "layers": ["env"] if name in (env_fixtures or {}) else ["app"],
                "scripts": fixture_users.get((app_key, name), []),
            })

    return {
        "ok": not blockers,
        "env": env,
        "requirement": requirement or (next(iter(groups)) if len(groups) == 1 else ""),
        "scope": scope,
        "selected": selected_units,
        "case_count": len(cases),
        "cases": cases,
        "source": {
            "url": next(iter(declared.get("url", {""}))),
            "sheet_id": (receipt or {}).get("sheet_id") or next(iter(declared.get("sheet_id", {""}))),
            "range": next(iter(declared.get("range", {""}))),
            "requirement_id": ((receipt or {}).get("requirement_id")
                               or next(iter(declared.get("requirement_id", {""})))),
            "content_sha256": authoritative_hash,
            "content_sha256_source": "receipt" if receipt else ("case_source" if script_hash else ""),
            "script_content_sha256": script_hash,
            "read_id": (receipt or {}).get("read_id", ""),
            "expected_units": expected_units,
            "expected_unit_count": len(expected_units),
            "range_rows": range_rows,
        },
        "identity": [identity[key] for key in sorted(identity)],
        "fixtures": resolved_fixtures,
        "blockers": blockers,
        "questions": questions,
        "next_action": next_action,
    }


def _clean_git_revision(root: Path) -> str:
    def git(*args):
        return subprocess.check_output(["git", "-C", str(root), *args], text=True,
                                       stderr=subprocess.DEVNULL, timeout=10).strip()
    if (Path(git("rev-parse", "--show-toplevel")).resolve() != root
            or git("status", "--porcelain=v1", "--untracked-files=all")):
        raise ValueError("reuse_plan_requires_clean_git_root")
    revision = git("rev-parse", "--verify", "HEAD^{commit}")
    if not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", revision):
        raise ValueError("reuse_plan_revision_invalid")
    return revision


def command(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="mino-scout reuse-plan")
    parser.add_argument("path", nargs="?", default=".")
    parser.add_argument("--env", required=True, help="target environment key, e.g. test, pre, prod")
    parser.add_argument("--requirement", default="", help="tests/<requirement> directory; defaults to every requirement")
    parser.add_argument("--scope", choices=("full", "smoke", "environment", "batch"), default="full")
    parser.add_argument("--select", action="append", default=[], metavar="CASE_ID[,CASE_ID]",
                        help="explicit selection; required for smoke/environment/batch scope")
    parser.add_argument("--source-receipt", default="", metavar="FILE",
                        help="JSON from case_source_read (or - for stdin); locks hash and expected_units")
    parser.add_argument("--pin-revision", action="store_true",
                        help="bind the plan to the clean repository HEAD; required for a first legacy execute-only run")
    parser.add_argument("--json", action="store_true", help="print the machine-readable plan only")
    ns = parser.parse_args(argv)
    root = Path(ns.path).expanduser()
    if not root.is_dir():
        print(f"Not a directory: {root}", file=sys.stderr)
        return 2
    try:
        receipt = load_receipt_file(ns.source_receipt) if ns.source_receipt else None
        selected = _parse_selected(ns.select)
    except (OSError, ValueError) as exc:
        print(f"SOURCE RECEIPT INVALID: {exc}", file=sys.stderr)
        return 2
    root = root.resolve()
    try:
        if ns.scope == 'batch' and not ns.pin_revision:
            raise ValueError('reuse_plan_batch_requires_pinned_revision')
        options = dict(requirement=ns.requirement or None, scope=ns.scope, source_receipt=receipt, selected=selected)
        if ns.pin_revision:
            revision = _clean_git_revision(root)
            with tempfile.TemporaryDirectory(prefix="mino-reuse-revision-") as folder, tempfile.TemporaryFile() as archive:
                subprocess.run(["git", "-C", str(root), "archive", "--format=tar", revision],
                               stdout=archive, stderr=subprocess.DEVNULL, check=True, timeout=30)
                archive.seek(0)
                with tarfile.open(fileobj=archive, mode="r:") as bundle:
                    bundle.extractall(folder, filter="data")
                plan = build_plan(Path(folder), ns.env, **options)
            if _clean_git_revision(root) != revision:
                raise ValueError("reuse_plan_revision_changed")
            plan["script_revision"] = revision
        else:
            plan = build_plan(root, ns.env, **options)
    except (OSError, ValueError, subprocess.SubprocessError, tarfile.TarError) as exc:
        print(f"REUSE PLAN INVALID: {exc}", file=sys.stderr)
        return 2
    if ns.json:
        print(json.dumps(plan, ensure_ascii=False, indent=2))
    else:
        print(f"env={plan['env']} requirement={plan['requirement'] or '(all)'} scope={plan['scope']} "
              f"cases={plan['case_count']} expected={plan['source']['expected_unit_count'] or '-'} "
              f"hash_source={plan['source']['content_sha256_source'] or '-'}")
        for item in plan["identity"]:
            print(f"  identity {item['app']} ({item['platform']}) layers={','.join(item['layers'])} "
                  f"package={item['package'] or '-'} url={item['url'] or '-'}")
        for item in plan["fixtures"]:
            print(f"  fixture {item['app']}.{item['fixture']} -> {','.join(item['layers'])}")
        for item in plan["blockers"]:
            print(f"  BLOCKER {item['code']}: {item['detail']}")
        for item in plan["questions"]:
            print(f"  ASK {item['app'] or '-'} {item['config'] or '-'}: {item['question']}")
        print(f"next_action={plan['next_action']} :: "
              + ("reuse plan passed: no blockers; runtime behavior still needs real execution and assertions"
                 if plan["ok"] else f"reuse plan blocked: {len(plan['blockers'])} blocker(s); no device action should start"))
    return 0 if plan["ok"] else 1
