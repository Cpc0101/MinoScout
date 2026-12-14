#!/usr/bin/env python3
from __future__ import annotations

import hashlib
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

LAYERS = ("runtime", "app", "browser")

BOOTSTRAP_LAYERS = ("runtime", "app")

PAYLOAD_DIRS = {
    "runtime": "",
    "app": "app",
    "browser": "ms-playwright",
}

_APP_DIR = "app"
_BROWSER_DIR = "ms-playwright"

RUNTIME_ABI = 7


def package_version() -> str:
    text = (ROOT / "mino_scout" / "VERSION").read_text(encoding="utf-8").strip()
    if not text:
        raise SystemExit("could not read mino_scout/VERSION")
    return text


def declared_dependencies() -> list[str]:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    deps = list(data.get("project", {}).get("dependencies", []))
    return sorted(str(d).replace(" ", "") for d in deps)


def locked_dependencies(frozen: Path | None = None) -> list[str]:
    candidates: list[Path] = []
    if frozen is not None:
        candidates.extend([frozen / "runtime.lock", frozen / "_internal" / "runtime.lock"])
    candidates.append(ROOT / "build" / "dist" / "mino-scout" / "runtime.lock")
    for path in candidates:
        if not path.is_file():
            continue
        lines: list[str] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            t = line.strip()
            if t and not t.startswith("#"):
                lines.append(t.replace(" ", ""))
        if lines:
            return sorted(lines)
    return declared_dependencies()


def chromium_revision_from_frozen(frozen: Path) -> str:
    candidates = [
        frozen / "_internal" / "playwright" / "driver" / "package" / "browsers.json",
        frozen / "playwright" / "driver" / "package" / "browsers.json",
    ]
    for path in candidates:
        if not path.is_file():
            continue
        try:
            import json

            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        for row in data.get("browsers") or []:
            if str(row.get("name") or "") == "chromium":
                return str(row.get("revision") or "")
    return ""


def runtime_key(
    os_name: str,
    arch: str,
    *,
    python_tag: str = "",
    chromium_revision: str = "",
    frozen: Path | None = None,
) -> str:
    tag = python_tag or f"{sys.version_info.major}.{sys.version_info.minor}"
    rev = str(chromium_revision or "").strip()
    if not rev and frozen is not None:
        rev = chromium_revision_from_frozen(frozen)
    material = "\n".join([
        f"abi={RUNTIME_ABI}",
        f"python={tag}",
        f"os={os_name}",
        f"arch={arch}",
        f"chromium_rev={rev or 'unknown'}",
        *locked_dependencies(frozen),
    ])
    return "rt-" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:10]


def browser_dir_names(browsers_root: Path) -> list[str]:
    if not browsers_root.is_dir():
        return []
    return sorted(
        p.name for p in browsers_root.iterdir()
        if p.is_dir() and not p.name.startswith(".")
    )


def browser_key(browsers_root: Path) -> str:
    names = browser_dir_names(browsers_root)
    if not names:
        return ""
    return "bw-" + hashlib.sha256("\n".join(names).encode("utf-8")).hexdigest()[:10]


def split_frozen(frozen: Path) -> dict[str, list[Path]]:
    buckets: dict[str, list[Path]] = {name: [] for name in LAYERS}
    if not frozen.is_dir():
        return buckets
    for path in sorted(frozen.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(frozen)
        top = rel.parts[0] if rel.parts else ""
        if top == _APP_DIR:
            buckets["app"].append(path)
        elif top == _BROWSER_DIR:
            buckets["browser"].append(path)
        else:
            buckets["runtime"].append(path)
    return buckets


def payload_relpath(layer: str, path: Path, frozen: Path) -> str:
    rel = path.relative_to(frozen)
    if layer == "runtime":
        return rel.as_posix()
    return Path(*rel.parts[1:]).as_posix()
