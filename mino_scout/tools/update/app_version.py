from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any

_SCOUT_VERSION_LINE = re.compile(r'^SCOUT_VERSION\s*=\s*"([^"]+)"', re.M)
_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+([\-+].*)?$")


def stamp_scout_version_in_core(text: str, semver: str) -> str:
    ver = str(semver or "").strip().lstrip("v")
    if not ver:
        return text
    if _SCOUT_VERSION_LINE.search(text):
        return _SCOUT_VERSION_LINE.sub(f'SCOUT_VERSION = "{ver}"', text, count=1)
    return text


def layer_app_semver(layers: dict[str, str] | None) -> str:
    key = str((layers or {}).get("app") or "").strip()
    if key and _SEMVER_RE.match(key):
        return key
    return ""


def package_version_from_pyproject() -> str:
    try:
        root = Path(__file__).resolve().parents[3]
        return (root / "mino_scout" / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _core_py_candidates() -> list[Path]:
    mod = sys.modules.get("mino_scout.core")
    file_path = getattr(mod, "__file__", None) if mod else None
    package = Path(__file__).resolve().parents[2]
    out = [Path(file_path).resolve() if file_path else (package / "core.py").resolve()]
    if getattr(sys, "frozen", False):
        base = Path(sys.executable).resolve().parent
        out.append(base / "app" / "mino_scout" / "core.py")
    return out


def _read_version_file(path: Path) -> str:
    if not path.is_file():
        return ""
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def read_app_semver() -> str:
    for path in _core_py_candidates():
        found = _read_version_file(path.with_name("VERSION"))
        if found:
            return found
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        m = _SCOUT_VERSION_LINE.search(text)
        if m:
            return m.group(1).strip()
    from mino_scout.core import SCOUT_VERSION

    return SCOUT_VERSION


def imported_scout_version() -> str:
    from mino_scout.core import SCOUT_VERSION

    return SCOUT_VERSION


def report_scout_version() -> str:
    return imported_scout_version()


def runtime_version_facts() -> dict[str, Any]:
    from mino_scout.config import development

    source = development()
    running = report_scout_version()
    disk = read_app_semver() if source else ""
    changed = source and process_build_identity().get("source_unchanged") is False
    return {"runtime_environment": "development" if source else "production",
            "running_version": running, "source_version": disk or None,
            "source_changed": bool(changed),
            "restart_required": bool(source and (changed or disk and disk != running))}


def resolve_status_versions(
    *,
    config_version: str = "",
    layers: dict[str, str] | None = None,
    sidecar: dict[str, Any] | None = None,
    running: bool = False,
) -> dict[str, Any]:
    from mino_scout.tools.update.stale_process import read_disk_app_semver

    disk = read_disk_app_semver() or read_app_semver()
    layer_sem = layer_app_semver(layers)
    cfg = str(config_version or "").strip()
    version = disk or layer_sem or cfg

    running_ver = ""
    if running and isinstance(sidecar, dict):
        running_ver = str(sidecar.get("imported_version") or "").strip()

    install_skew = bool(layer_sem and disk and layer_sem != disk)
    process_stale = bool(running_ver and disk and running_ver != disk)
    if install_skew and not disk:
        install_skew = False

    out: dict[str, Any] = {
        "version": version,
        "process_stale": process_stale if running else None,
    }
    if running and isinstance(sidecar, dict):
        out["running_build"] = dict(sidecar.get("process_build") or {})
    if install_skew:
        out["install_skew"] = True
        out["layer_app"] = layer_sem
        if disk:
            out["disk_app"] = disk
    if running and running_ver and running_ver != version:
        out["running_version"] = running_ver
        out["process_stale"] = True
    elif running and process_stale:
        out["running_version"] = running_ver
    return out


def needs_process_reload(*, app_layer_key: str = "") -> bool:
    imp = imported_scout_version()
    disk = read_app_semver()
    key = str(app_layer_key or "").strip()
    if key and key != imp:
        return True
    if disk and disk != imp:
        return True
    return False


from mino_scout.tools.update.source_build import ProcessBuild

_PROCESS_BUILD = ProcessBuild(Path(__file__).resolve().parents[2])

def process_build_identity() -> dict[str, Any]:
    return _PROCESS_BUILD.identity()
