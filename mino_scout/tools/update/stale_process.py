from __future__ import annotations

import re
import sys
from pathlib import Path

from mino_scout.config import config_dir

_SCOUT_VERSION_LINE = re.compile(r'^SCOUT_VERSION\s*=\s*"([^"]+)"', re.M)


def disk_app_core_path() -> Path:
    return config_dir() / "bin" / "app" / "mino_scout" / "core.py"


def read_disk_app_semver() -> str:
    from mino_scout.config import development

    if development():
        return ""
    root = config_dir() / "bin" / "app" / "mino_scout"
    version_file = root / "VERSION"
    if version_file.is_file():
        try:
            text = version_file.read_text(encoding="utf-8").strip()
        except OSError:
            text = ""
        if text:
            return text
    path = disk_app_core_path()
    if not path.is_file():
        return ""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return ""
    m = _SCOUT_VERSION_LINE.search(text)
    return m.group(1).strip() if m else ""


def imported_app_semver() -> str:
    try:
        from mino_scout.tools.update.app_version import imported_scout_version

        return imported_scout_version()
    except Exception:
        mod = sys.modules.get("mino_scout.core")
        if mod is not None:
            return str(getattr(mod, "SCOUT_VERSION", "") or "").strip()
        return ""


def process_stale_vs_disk() -> bool:
    disk = read_disk_app_semver()
    if not disk:
        return False
    imp = imported_app_semver()
    if not imp:
        return False
    return disk != imp


def ensure_process_matches_app_layer(*, log_tag: str = "StaleProcess") -> bool:
    if not process_stale_vs_disk():
        return False
    from importlib import import_module

    from mino_scout.tools.keep_alive.log import SLog

    disk = read_disk_app_semver()
    imp = imported_app_semver()
    SLog.w(
        log_tag,
        f"app 层已更新（磁盘 v{disk}，进程 v{imp}），正在 reexec 以加载新版本",
    )
    import_module("mino_scout.tools.update.reexec_spawn").schedule_reexec()
    return True
