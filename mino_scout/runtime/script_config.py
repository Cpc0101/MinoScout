from __future__ import annotations

from pathlib import Path
from types import MappingProxyType
from typing import Any

from mino_scout.runtime.script_contract import ScriptAbort
from mino_scout.runtime.script_yaml import parse_yaml


class AppRef:

    __slots__ = ("key", "app_id", "platform", "package", "url", "otp_code", "fixtures")

    def __init__(self, key: str, platform: str, package: str, url: str, app_id: str = "",
                 otp_code: str = "", fixtures: dict | None = None):
        self.key = key
        self.app_id = app_id
        self.platform = platform
        self.package = package
        self.url = url
        self.otp_code = otp_code
        self.fixtures = MappingProxyType(dict(fixtures or {}))

    def fixture(self, name: str):
        key = str(name)
        try:
            return self.fixtures[key]
        except KeyError:
            raise ScriptAbort(
                f"config.yaml 的 {self.key}.fixtures 缺少 {key}：环境相关数据必须显式配置，"
                f"脚本不会回退到其他环境的值",
                reason_code="fixture_missing",
            ) from None


def _otp_code_of(row: dict) -> str:
    otp = row.get("otp")
    if not isinstance(otp, dict):
        return ""
    return str(otp.get("code") or "").strip()


def _fixtures_of(*rows: dict) -> dict:
    merged: dict = {}
    for row in rows:
        fixtures = row.get("fixtures")
        if isinstance(fixtures, dict):
            merged.update({str(k): v for k, v in fixtures.items()})
    return merged


_IDENTITY_FIELDS = ("package", "bundle_id", "bundle", "url")


def app_identity_missing(platform: str, row: dict) -> str:
    plat = str(platform or "").strip().lower()
    def has(name: str) -> bool:
        return bool(str(row.get(name) or "").strip())
    if plat == "web" and not has("url"):
        return "url"
    if plat == "android" and not (has("package") or has("bundle_id") or has("bundle")):
        return "package"
    if plat == "ios" and not (has("bundle_id") or has("package") or has("bundle")):
        return "bundle_id"
    return ""


def resolve_app_env(row: dict, env: str) -> tuple[dict, dict]:
    base = {k: v for k, v in row.items() if k != "envs"} if isinstance(row, dict) else {}
    picked: dict = {}
    envs = row.get("envs") if isinstance(row, dict) else None
    if isinstance(envs, dict) and isinstance(envs.get(env), dict):
        picked = envs[env]
    merged = {**base, **picked}
    merged["fixtures"] = _fixtures_of(base, picked)
    layers = ["app"]
    if any(field in picked for field in _IDENTITY_FIELDS + ("platform",)):
        layers.append("env")
    return merged, {"layers": layers, "env_block": bool(picked)}


def _load_apps(root: Path) -> tuple[dict | None, str]:
    path = root / "config.yaml"
    if not path.is_file():
        return None, "仓库根目录没有 config.yaml"
    try:
        doc = parse_yaml(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return None, f"config.yaml 解析失败：{exc}"
    apps = doc.get("apps") if isinstance(doc, dict) else None
    if not isinstance(apps, dict):
        return None, "config.yaml 顶层要有 apps"
    return apps, ""


class _Config:

    def __init__(self, apps: Any, env: str, problem: str = ""):
        self._apps: dict[str, AppRef] = {}
        self._problem = problem
        if not isinstance(apps, dict):
            return
        for key, row in apps.items():
            if not isinstance(row, dict):
                continue
            merged, _meta = resolve_app_env(row, env)
            package = str(merged.get("package") or merged.get("bundle_id") or merged.get("bundle") or "")
            self._apps[str(key)] = AppRef(
                str(key),
                str(merged.get("platform") or ""),
                package,
                str(merged.get("url") or ""),
                str(merged.get("app_id") or ""),
                _otp_code_of(merged),
                merged.get("fixtures") or {},
            )

    def __getattr__(self, name: str) -> AppRef:
        if name.startswith("_"):
            raise AttributeError(name)
        if self._problem:
            raise ScriptAbort(self._problem, reason_code="config_missing")
        ref = self._apps.get(name)
        if ref is None:
            raise ScriptAbort(f"config.yaml 的 apps 里没有 {name}", reason_code="config_missing")
        return ref
