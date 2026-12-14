from __future__ import annotations

import re
from typing import Callable

_PACKAGE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+")


def clear_app_cache(package: str, shell: Callable[..., tuple[int, str, str]]) -> dict:

    def result(ok, reason, message, *, boundary="no", stdout="", stderr=""):
        return {"status": "success" if ok else "error", "message": message,
                "stdout": stdout, "stderr": stderr or ("" if ok else message),
                "execution": {"execution_started": boundary,
                              "phase": "completed" if ok else "resolve" if boundary == "no" else "action",
                              "reason_code": reason, "source": "adb.pm_clear.v1"}}

    if not _PACKAGE.fullmatch(str(package or "")):
        return result(False, "clear_package_invalid", "清数据需要准确的应用包名")
    rc, stdout, stderr = shell("pm", "clear", "--user", "current", package)
    out = stdout.strip()
    if rc == 0 and out.lower().startswith("success"):
        return result(True, "", "已清除应用数据与缓存；应用回到未登录初态，登录态须重新观察",
                      boundary="yes", stdout=stdout)
    boundary = "no" if rc == -2 else "unknown"
    return result(False, "clear_failed", "清除应用数据未确认成功；未回退为其他清理方式",
                  boundary=boundary, stdout=stdout, stderr=stderr or stdout)
