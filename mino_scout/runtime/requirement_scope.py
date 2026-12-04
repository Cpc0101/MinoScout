"""Requirement-level source identity and environment-reuse checks.

CASE_SOURCE identifies one requirement row. A requirement may have many rows
(spread across modules), but every implementation of that requirement must read
the same sheet, the same full-table content hash, and the same requirement ID.
Environment differences belong in config.yaml (envs/fixtures), never in a forked
copy of the scripts.
"""
from __future__ import annotations

import ast
from collections import defaultdict
from pathlib import Path
from typing import Iterable

Finding = tuple[str, int, str, str, str]

_ENV_WORDS = {"test", "pre", "prod", "production", "qa", "staging", "stage", "uat", "dev", "sandbox", "beta"}


def _rel(root: Path, path: Path) -> str:
    return str(path.relative_to(root))


def _env_compare(tree: ast.Module) -> list[int]:
    """Return lines comparing an environment expression with a literal env name."""
    lines: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Compare):
            continue
        operands = [node.left, *node.comparators]
        literal_env = any(isinstance(item, ast.Constant) and isinstance(item.value, str)
                          and item.value.strip().lower() in _ENV_WORDS for item in operands)
        mention_env = any(
            isinstance(item, ast.Attribute) and item.attr == "env"
            or isinstance(item, ast.Call) and isinstance(item.func, ast.Attribute)
            and item.func.attr in {"get", "getenv"} and item.args
            and isinstance(item.args[0], ast.Constant) and str(item.args[0].value).upper() in {"ENV", "ENVIRONMENT", "MINO_ENV"}
            for item in operands)
        if literal_env and mention_env:
            lines.append(int(node.lineno or 0))
    return lines


def validate_requirement_scope(root: Path, trees: dict[Path, ast.Module], *,
                               requirement: str | None = None) -> list[Finding]:
    """Check one requirement directory, or the whole repo when ``requirement`` is None.

    Cross-directory problems (``requirement_env_fork``, ``case_duplicate_implementation``)
    are reported only when this requirement is one of the parties involved, so an
    unrelated historical fork elsewhere cannot block a clean requirement.
    """
    from mino_scout.runtime.script_source import source_binding

    findings: list[Finding] = []

    def in_target(path: Path) -> bool:
        if requirement is None:
            return True
        parts = path.relative_to(root).parts
        return len(parts) >= 2 and parts[0] == "tests" and parts[1] == requirement

    def add(path: str, line: int, code: str, message: str, severity: str = "error") -> None:
        findings.append((path, line, code, message, severity))

    cases: list[tuple[Path, str, dict]] = []
    for path, tree in sorted(trees.items()):
        rel = path.relative_to(root)
        if "tests" not in rel.parts or path.name == "__init__.py" or len(rel.parts) < 2:
            continue
        report_env_branch = in_target(path)
        for line in _env_compare(tree):
            if not report_env_branch:
                continue
            add(_rel(root, path), line, "env_branch",
                "A case script must not branch on the environment name. Move environment-specific data to "
                "config.yaml apps.<key>.envs.<env>.fixtures and read it with case.config.<key>.fixture(...)")
        try:
            binding = source_binding(tree)
        except ValueError:
            continue  # reported by the per-file source check
        if binding is None:
            continue
        cases.append((path, rel.parts[1], binding))

    by_requirement_dir: dict[str, list[tuple[Path, dict]]] = defaultdict(list)
    by_requirement_id: dict[str, set[str]] = defaultdict(set)
    by_case: dict[str, list[Path]] = defaultdict(list)
    for path, requirement_dir, binding in cases:
        by_requirement_dir[requirement_dir].append((path, binding))
        if binding.get("requirement_id"):
            by_requirement_id[binding["requirement_id"]].add(requirement_dir)
        by_case[binding["case_id"]].append(path)

    for requirement_dir, items in sorted(by_requirement_dir.items()):
        if requirement is not None and requirement_dir != requirement:
            continue
        identities = {(item[1]["url"], item[1].get("sheet_id"), item[1].get("range"), item[1].get("source_read_id")) for item in items}
        if len(identities) > 1:
            add(_rel(root, items[0][0]), 1, "source_identity_diverged",
                f"{requirement_dir} declares {len(identities)} different CASE_SOURCE url/sheet_id/range combinations; "
                "one requirement must read exactly one full source range")
        hashes = {(item[1].get("content_sha256"), item[1].get("requirement_id")) for item in items}
        if len(hashes) > 1:
            add(_rel(root, items[0][0]), 1, "source_identity_diverged",
                f"{requirement_dir} scripts disagree on content_sha256 or requirement_id; "
                "they must describe the same source revision")
        missing = [item[0] for item in items if not item[1].get("content_sha256")]
        if missing and any(item[1].get("content_sha256") for item in items):
            for path in missing:
                add(_rel(root, path), 1, "source_hash_missing",
                    "Every script in this requirement must declare the same CASE_SOURCE.content_sha256; "
                    "a partial hash lets a truncated range or another sheet slip through")

    for requirement_id, dirs in sorted(by_requirement_id.items()):
        if len(dirs) > 1 and (requirement is None or requirement in dirs):
            add(f"tests/{requirement}" if requirement else "tests", 1, "requirement_env_fork",
                f"requirement_id {requirement_id} is implemented under {len(dirs)} test directories "
                f"({', '.join(sorted(dirs))}); reuse the same scripts across environments and change config.yaml instead")

    for case_id, paths in sorted(by_case.items()):
        if len(paths) > 1 and (requirement is None or any(in_target(path) for path in paths)):
            anchor = next((path for path in paths if in_target(path)), paths[0])
            add(_rel(root, anchor), 1, "case_duplicate_implementation",
                f"case_id {case_id} is implemented {len(paths)} times: "
                + ", ".join(_rel(root, path) for path in paths)
                + "; keep one implementation and switch environments through config")
    return findings


def sources_by_requirement(root: Path, trees: dict[Path, ast.Module]) -> dict[str, list[tuple[Path, dict]]]:
    from mino_scout.runtime.script_source import source_binding
    result: dict[str, list[tuple[Path, dict]]] = defaultdict(list)
    for path, tree in sorted(trees.items()):
        rel = path.relative_to(root)
        if "tests" not in rel.parts or path.name == "__init__.py" or len(rel.parts) < 2:
            continue
        try:
            binding = source_binding(tree)
        except ValueError:
            continue
        if binding is not None:
            result[rel.parts[1]].append((path, binding))
    return result
