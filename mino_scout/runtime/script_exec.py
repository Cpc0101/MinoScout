"""跑 def run(case)。设备动词走本机渠道。账号和视觉判断回调 Nexus。

验证码用本节点 Gmail，文本模型用本节点保存的密钥。不安装渠道程序，不读能力目录。YAML 只解析。
"""
from __future__ import annotations

import hashlib
import json
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Optional

from mino_scout.platform.web.viewports import DEFAULT_WEB_RESOLUTION, normalize_web_resolution
from mino_scout.platform.web.web_keyboard import normalize_key, normalize_key_value

# Keep the script_exec import surface for existing SDK and tooling consumers.
from mino_scout.runtime import script_actions, script_assertions, script_device, script_evidence, script_lifecycle
from mino_scout.runtime.script_actions import _HIDDEN, _WEB_DEVICE_CAPABILITIES, _public, guard_record_write
from mino_scout.runtime.script_config import (
    AppRef, _Config, _IDENTITY_FIELDS, _fixtures_of, _load_apps, _otp_code_of,
    app_identity_missing, resolve_app_env,
)
from mino_scout.runtime.script_contract import (
    ActionResult, ScriptAbort, ScriptHalt, _BANNED, _EXECUTOR, _build_matches, _frame_chain,
)
from mino_scout.runtime.script_device import DeviceRef, ExecutorContext, PlanEvent, _ITEM
from mino_scout.runtime.script_hooks import (
    _BlockImports, _execute_hooks, _has_function, _is_hook, _issued_by_script, _load,
    _load_hook, _outside_import_machinery,
)
from mino_scout.runtime.script_lifecycle import _RUN_LOCK, _enforce_build, _failure, _report_outcome, _validate_case
from mino_scout.runtime.script_pages import (
    _LOCATOR_KEYS, _anchors_match, _hierarchy_evidence, _load_pages, _locator_nodes,
    _visible_nodes, _visible_text,
)
from mino_scout.runtime.script_sdk import _Nexus, _Scope, _Scout, _public_names, _unknown
from mino_scout.runtime.script_yaml import (
    _flow, _flow_list, _flow_map, _flow_value, _quoted, _read_block, _read_list,
    _read_map, _scalar, _skip, _split_key, parse_yaml,
)

_CELLS = {"android": "uiautomator", "ios": "xcuitest", "web": "playwright", "mac": "ax", "win": "uia"}
_WEB_PERMISSIONS = {"geolocation", "notifications", "clipboard-read", "clipboard-write"}


def _normalize_web_options(value: dict[str, Any] | None) -> dict[str, Any]:
    """Validate the stable browser environment contract shared with Nexus."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ScriptAbort("web_options 必须是映射", reason_code="web_options_invalid")
    allowed = {"locale", "timezone_id", "region", "permissions", "geolocation", "page_clock"}
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise ScriptAbort(f"web_options 不支持 {unknown[0]}", reason_code="web_options_invalid")
    out: dict[str, Any] = {}
    locale = str(value.get("locale") or "").strip()
    if locale:
        if len(locale) > 35 or not __import__("re").fullmatch(r"[A-Za-z]{2,8}(?:-[A-Za-z0-9]{2,8})*", locale):
            raise ScriptAbort("locale 格式无效", reason_code="web_options_invalid")
        out["locale"] = locale
    timezone_id = str(value.get("timezone_id") or "").strip()
    if timezone_id:
        if len(timezone_id) > 64 or not __import__("re").fullmatch(r"[A-Za-z][A-Za-z0-9_+.-]*(?:/[A-Za-z0-9_+.-]+)*", timezone_id):
            raise ScriptAbort("timezone_id 格式无效", reason_code="web_options_invalid")
        out["timezone_id"] = timezone_id
    region = str(value.get("region") or "").strip().upper()
    if region:
        if len(region) > 8 or not __import__("re").fullmatch(r"[A-Z0-9-]+", region):
            raise ScriptAbort("region 格式无效", reason_code="web_options_invalid")
        out["region"] = region
    permissions = value.get("permissions")
    if permissions is not None:
        if not isinstance(permissions, dict):
            raise ScriptAbort("permissions 必须是映射", reason_code="web_options_invalid")
        bad = sorted(set(permissions) - _WEB_PERMISSIONS)
        if bad:
            raise ScriptAbort(f"permissions 不支持 {bad[0]}", reason_code="web_options_invalid")
        normalized: dict[str, str] = {}
        for name, state in permissions.items():
            state_v = str(state or "").strip().lower()
            if state_v not in {"granted", "denied", "prompt"}:
                raise ScriptAbort(f"permission {name} 必须是 granted/denied/prompt", reason_code="web_options_invalid")
            if state_v == "denied":
                raise ScriptAbort(
                    "当前 Chromium 渠道无法可靠模拟 denied，拒绝在设备动作前继续",
                    reason_code="web_permission_denied_unsupported",
                    status="blocked",
                )
            normalized[str(name)] = state_v
        out["permissions"] = normalized
    geolocation = value.get("geolocation")
    if geolocation is not None:
        if not isinstance(geolocation, dict):
            raise ScriptAbort("geolocation 必须是映射", reason_code="web_options_invalid")
        try:
            lat = float(geolocation.get("latitude"))
            lon = float(geolocation.get("longitude"))
            accuracy = float(geolocation.get("accuracy", 0))
        except (TypeError, ValueError):
            raise ScriptAbort("geolocation 经纬度必须是数字", reason_code="web_options_invalid") from None
        if not -90 <= lat <= 90 or not -180 <= lon <= 180 or accuracy < 0:
            raise ScriptAbort("geolocation 超出有效范围", reason_code="web_options_invalid")
        out["geolocation"] = {"latitude": lat, "longitude": lon, "accuracy": accuracy}
    page_clock = value.get("page_clock")
    if page_clock is not None:
        if not isinstance(page_clock, dict):
            raise ScriptAbort("page_clock 必须是映射", reason_code="web_options_invalid")
        fixed = page_clock.get("fixed_time")
        if fixed is not None and type(fixed) is not int and not isinstance(fixed, str):
            raise ScriptAbort("page_clock.fixed_time 必须是毫秒整数或日期字符串", reason_code="web_options_invalid")
        pause = page_clock.get("pause", True)
        if type(pause) is not bool:
            raise ScriptAbort("page_clock.pause 必须是布尔值", reason_code="web_options_invalid")
        try:
            from mino_scout.platform.web.playwright_observability import _fixed_time_ms
            _fixed_time_ms(fixed)
        except ValueError:
            raise ScriptAbort("page_clock.fixed_time 超出有效范围", reason_code="web_options_invalid") from None
        out["page_clock"] = {"fixed_time": fixed, "pause": pause}
    return out


def _apply_frame(params: dict[str, Any], frame: Any) -> None:
    chain = _frame_chain(frame)
    if chain:
        params["frame_path"] = chain


def _reject_frame(frame: Any) -> None:
    if _frame_chain(frame):
        raise ScriptAbort("frame 层级仅支持 Web", reason_code="web_capability_platform_invalid", status="blocked")


class _FrameScope:
    """iframe 内部的操作域。选择器只在目标 frame 的文档里解析。"""

    def __init__(self, app: "Case", chain: list[str]):
        self._app = app
        self._chain = list(chain)

    def __repr__(self) -> str:
        return f"<FrameScope {' > '.join(self._chain)}>"

    def _params(self, **extra: Any) -> dict[str, Any]:
        return {**extra, "point_policy": "node", "frame_path": list(self._chain)}

    def tap(self, css: str, timeout_ms: int = 5000) -> ActionResult:
        params = self._params(css=str(css or ""), timeout_ms=int(timeout_ms))
        return self._app._web("tap", params)

    def input(self, css: str, text: str, timeout_ms: int = 5000) -> ActionResult:
        params = self._params(css=str(css or ""), text=str(text or ""), timeout_ms=int(timeout_ms))
        return self._app._web("input", params, text=str(text or ""))

    def fill(self, label: str, text: str, timeout_ms: int = 5000) -> ActionResult:
        """按字段文案填空，不要求先拿到 css。aria-label/placeholder/label 任一命中即可。"""
        params = self._params(selector_text=str(label or ""), text=str(text or ""), timeout_ms=int(timeout_ms))
        return self._app._web("input", params, text=str(text or ""))

    def tap_text(self, label: str, timeout_ms: int = 5000) -> ActionResult:
        params = self._params(selector_text=str(label or ""), timeout_ms=int(timeout_ms))
        return self._app._web("tap", params)

    def wait(self, css: str, timeout_ms: int = 20000) -> ActionResult:
        params = {"wait_selector": str(css or ""), "frame_path": list(self._chain),
                  "timeout_ms": max(1000, int(timeout_ms))}
        return self._app._device("wait_screen_ready", params)

    def hierarchy(self, **scope: Any) -> ActionResult:
        return self._app.hierarchy(frame=list(self._chain), **scope)

    def text(self, css: str) -> str:
        from mino_scout.platform.web.script import observe_control
        selector = {"kind": "css", "value": str(css or ""), "frame_path": list(self._chain)}
        data = observe_control(self._app, selector)
        nodes = (data or {}).get("nodes") or []
        if len(nodes) != 1:
            raise ScriptAbort(f"frame 内 {css} 命中 {len(nodes)} 个节点", reason_code="locator_ambiguous", status="blocked")
        node = nodes[0]
        return str(node.get("value") or node.get("text") or "")


def run(core, payload, root: Path, *, deadline: float, stop) -> dict[str, Any]:
    """执行一份已经落盘的脚本包。异常留在返回值里。"""
    return script_lifecycle.run(core, payload, root, deadline=deadline, stop=stop, case_factory=Case)


def _run_locked(core, payload, root: Path, *, deadline: float, stop) -> dict[str, Any]:
    return script_lifecycle._run_locked(core, payload, root, deadline=deadline, stop=stop, case_factory=Case)


class Case:
    """一次运行的共享上下文。设备动作在 case.init(...) 返回的 App 上。"""

    def __init__(self, core, payload, root: Path, *, deadline: float, stop, debug_source: str | None = None):
        self.core = core
        self._driver = script_device.ScriptDevice(core)
        self.workspace = root
        self.output_dir = Path.cwd()
        self._debug = debug_source is not None
        self._debug_write_error = None
        self._investigation_progress_blocks = {}
        self._flow_version = str(getattr(payload, "revision", "") or "")
        self._case_body_started = False
        self._script_path = payload.script_path
        self._case_id = str(payload.case_id)
        self.run_id = str(payload.run_id)
        self.session_id = str(payload.session_id)
        self._task_id = str(payload.task_id)
        self._recipe_owner = str(payload.owner_user_id)
        self._recipe_inspecting = False
        self._recipe_results = {}
        self._source_context = dict(getattr(payload, "source_context", {}) or {})
        self._web_capabilities = frozenset(getattr(payload, "web_capabilities", ()) or ())
        self._sn = str(payload.sn)
        self._platform = str(payload.platform)
        self._hint = dict(getattr(payload, "device_hint", None) or {})
        self._execution_contract, self._contract_hash, self._admission = {}, '', {}
        self._event_serial = 0
        self._observations, self._result_observations = {}, {}
        self._successful_actions = []
        self._obligations, self._obligations_covered, self._obligation = {}, set(), ''
        self._knowledge_mapping, self._knowledge_used, self._action_mapping = {}, set(), {}
        self._tested_build = ''
        self._expected_build = str(getattr(payload, "expected_build", "") or "").strip()
        self._all_pages = _load_pages(root)
        self.env = str(self._hint.get("env") or "")
        self.app_id = str(self._hint.get("app_id") or "")
        self.app_key = str(self._hint.get("app_key") or "")
        if not self._debug:
            from mino_scout.runtime.execution_contract import bind
            bind(self, payload)
        apps, problem = _load_apps(root)
        self.config = _Config(apps, self.env, problem)
        self.scout = _Scout(self)
        self.nexus = _Nexus(self)
        from mino_scout.runtime.preparation import Preparation
        self.preparation = Preparation(self)
        self.deadline = float(deadline or 0)
        self.stop = stop
        self.touched = False
        self._seq = 0
        self._step: int | None = None
        self._role = ""
        self._started = time.time()
        self._mail_to = ""
        self._accounts_by_slot: dict[str, SimpleNamespace] = {}
        self._otp_messages: dict[tuple[str, str, str], set[str]] = {}
        self._otp_requests: dict[str, dict] = {}
        self._apps: dict[str, App] = {}
        self._active_identity: dict[str, str] = {}
        self._recorder = getattr(core, "_recording", None)
        self._source_ref = ""
        self._step_id = ""
        self._assertions: list[dict] = []
        self._accepted_differences: list[dict] = []
        self._inconclusive_steps: list[dict] = []
        self._latched_error: ScriptAbort | None = None
        self._failure_role = ""
        self._failure_ref = ""
        self._failure_title = ""
        self._covered: set[str] = set()
        from mino_scout.runtime.case_data import CaseData
        self.data = CaseData(self, getattr(payload, "inputs", {}))
        from mino_scout.runtime.flow_progress import CaseFlow
        self.flow = CaseFlow(self, payload)
        from mino_scout.runtime.api_testing import CaseApi
        self.api = CaseApi(self)
        from mino_scout.runtime.case_assets import CaseAssets
        self.assets = CaseAssets(self, str(getattr(payload, "owner_user_id", "") or ""))
        self._source_snapshot, self._source_clauses, self._source_roles = {}, {}, {}
        self._source_hash = ""
        if not self._debug:
            sidecar = (root / payload.script_path).with_suffix(".yaml")
            self._bind_source(root / payload.script_path,
                              sidecar=sidecar.read_bytes() if sidecar.is_file() else None)
        from mino_scout.runtime.model_policy import ModelGate
        try:
            self._model_gate = ModelGate(self, root / payload.script_path, source=debug_source)
        except ValueError as exc:
            raise ScriptAbort(str(exc), reason_code="model_policy_invalid", status="blocked") from None
        if not self._debug and self._model_gate.run_purpose == "authoring":
            raise ScriptAbort("编写探针必须通过 debug 执行，不能作为正式用例运行",
                              reason_code="authoring_requires_debug", status="blocked",
                              details={"phase": "admission", "execution_started": "no"})
        if not self._debug:
            from mino_scout.runtime.execution_contract import bind_knowledge
            bind_knowledge(self, (root / payload.script_path).read_text(encoding='utf-8'))
        if self._recorder:
            from mino_scout.runtime.records import scrub
            config_doc = parse_yaml((root / "config.yaml").read_text(encoding="utf-8")) if (root / "config.yaml").is_file() else {}
            # Register OTP/password values before any free text is persisted.
            config_snapshot = scrub(config_doc)
            from mino_scout.runtime.workspaces import source_snapshot
            _, files, _ = source_snapshot(root)
            self._recorder.store.update_metadata(self._recorder.task_id, self._recorder.attempt_id,
                {"source_snapshot": self._source_snapshot, "source_hash": self._source_hash, "config_snapshot": config_snapshot,
                 "contract_hash": self._contract_hash, "source_text_hash": (self._execution_contract or {}).get('source_text_hash', ''),
                 "file_hashes": files, "revision": str(getattr(payload, "revision", "")), "script_path": payload.script_path,
                 "run_purpose": self._model_gate.run_purpose, "model_policy": self._model_gate.policy})

    @property
    def authoring(self) -> bool:
        """Exploration requires a debug lane, not a script-declared purpose alone."""
        return self._debug and not self._execution_contract and self._model_gate.run_purpose == "authoring"

    def _bind_source(self, path: Path, *, source=None, sidecar=None):
        self._covered = set()
        from mino_scout.runtime.script_source import load_source
        self._guard()
        try:
            external = load_source(path, self.core.node_id, source=source, sidecar=sidecar, execution_contract=self._execution_contract)
        except ValueError as exc:
            raise ScriptAbort(str(exc), reason_code=str(exc) if str(exc).startswith("source_") else "source_read_failed", status="blocked") from None
        except Exception:
            raise ScriptAbort("用例固定原文加载失败，请检查原生交付快照及来源绑定", reason_code="source_read_failed", status="blocked") from None
        self._guard()
        self._source_snapshot = external if external is not None else parse_yaml(sidecar.decode("utf-8")) if sidecar is not None else {}
        if not isinstance(self._source_snapshot, dict):
            raise ScriptAbort("用例原文快照不是对象", reason_code="source_invalid", status="blocked")
        if self._source_snapshot:
            source = self._source_snapshot.get("source")
            if str(self._source_snapshot.get("case_id") or "") != path.stem:
                raise ScriptAbort("原文快照 case_id 与脚本不一致", reason_code="source_case_mismatch", status="blocked")
            if not isinstance(source, dict) or not str(source.get("revision") or "").strip():
                raise ScriptAbort("原文快照缺固定版本", reason_code="source_revision_missing", status="blocked")
            seen_ids = set()
            for group in ("preconditions", "steps", "expectations"):
                rows = self._source_snapshot.get(group, [])
                if not isinstance(rows, list) or group == "expectations" and not rows:
                    raise ScriptAbort(f"原文快照 {group} 无效", reason_code="source_invalid", status="blocked")
                for row in rows:
                    if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"].strip() or not str(row.get("text") or "").strip():
                        raise ScriptAbort("原文快照条目缺 id/text", reason_code="source_invalid", status="blocked")
                    if row["id"] in seen_ids:
                        raise ScriptAbort("原文快照条目编号重复", reason_code="source_duplicate", status="blocked")
                    seen_ids.add(row["id"])
        from mino_scout.runtime.execution_contract import bind_source
        bind_source(self)
        self._source_clauses = {str(row["id"]): row for key in ("preconditions", "steps", "expectations")
            for row in (self._source_snapshot.get(key) or []) if isinstance(row, dict) and row.get("id")}
        self._source_roles = {str(row["id"]): role for key, role in (("preconditions", "prep"), ("steps", "do"), ("expectations", "check"))
            for row in (self._source_snapshot.get(key) or []) if isinstance(row, dict) and row.get("id")}
        immutable = {key: self._source_snapshot.get(key, {} if key == "source" else [])
            for key in ("source", "preconditions", "steps", "expectations")}
        if external is not None:
            immutable["source"] = {key: value for key, value in immutable["source"].items() if key != "fetched_at"}
        self._source_hash = hashlib.sha256(json.dumps(immutable, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest() if self._source_snapshot else ""

    def _coverage(self):
        return {"expected": len(self._source_clauses), "covered": sorted(self._covered),
                "missing": sorted(set(self._source_clauses) - self._covered)}

    def _observed_result(self, result, path):
        return script_assertions.observed_result(self, result, path)

    def _signal(self, signal):
        return script_assertions.resolve_signal(self, signal)

    def _assert(self, checker: str, status: str, **evidence):
        return script_assertions.record_assertion(self, checker, status, evidence)

    def repo_otp_code(self) -> str:
        """本次运行应用在 config.yaml 里的固定验证码；没有则空串。"""
        key = self.app_key
        if key and key in self.config._apps:
            return str(self.config._apps[key].otp_code or "")
        if self.app_id:
            for ref in self.config._apps.values():
                if ref.app_id and ref.app_id == self.app_id:
                    return str(ref.otp_code or "")
        return ""

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)
        raise _unknown("case", name, ["config", "env", "app_id", "app_key", "authoring", "init", "scout", "nexus", "data", "assets", "api", "flow", "preparation", "workspace", "output_dir"],
                       "。设备动作写在 app = case.init(case.config.<KEY>) 返回的 app 上")

    def init(
        self,
        ref: AppRef,
        *,
        web_resolution: str = "",
        actor: str = "",
        context_id: str = "",
        page_id: str = "",
        web_options: dict[str, Any] | None = None,
    ) -> "App":
        self._guard()
        if self._platform == "api":
            raise ScriptAbort("API 目标没有 UI；使用 case.api", reason_code="api_ui_forbidden", status="blocked")
        if not isinstance(ref, AppRef):
            raise ScriptAbort("case.init 只接受 case.config.<KEY>", reason_code="config_invalid")
        if ref.platform != self._platform:
            raise ScriptAbort(f"应用 {ref.key} 是 {ref.platform}，本次运行是 {self._platform}", reason_code="platform_mismatch")
        missing = app_identity_missing(ref.platform, {"package": ref.package, "url": ref.url})
        if missing:
            env = self.env or "(未指定)"
            raise ScriptAbort(
                f"config.yaml 的应用 {ref.key}（platform={ref.platform}）在 env={env} 下没有 {missing}；"
                f"应用级身份默认继承，只有该环境确实不同时才在 apps.{ref.key}.envs.{env} 覆盖。"
                "请在改变配置前向用户确认这个环境的真实值，不要猜",
                reason_code="config_missing", status="blocked",
            )
        if self._execution_contract and ref.key == self.app_key and ref.package != self._execution_contract['target']['package']:
            raise ScriptAbort('脚本配置与冻结目标包不一致', reason_code='execution_contract_mismatch', status='blocked')
        resolution = ""
        actor_v = context_v = page_v = ""
        options: dict[str, Any] = {}
        if ref.platform == "web":
            if any(str(value or "").strip() for value in (actor, context_id, page_id)):
                self._require_web_capability("multi_actor")
            if isinstance(web_options, dict):
                if web_options.get("permissions") not in (None, {}):
                    self._require_web_capability("permissions")
                if web_options.get("geolocation") is not None:
                    self._require_web_capability("geolocation")
                if any(str(web_options.get(key) or "").strip() for key in ("locale", "timezone_id", "region")):
                    self._require_web_capability("locale_timezone")
                if web_options.get("page_clock") is not None:
                    self._require_web_capability("page_clock")
            try:
                resolution = normalize_web_resolution(web_resolution)
            except ValueError as exc:
                raise ScriptAbort(str(exc), reason_code="config_invalid") from None
            options = _normalize_web_options(web_options)
            from mino_scout.platform.web.playwright_hub import normalize_web_identity
            try:
                actor_v, context_v, page_v = normalize_web_identity(actor, context_id, page_id)
            except ValueError as exc:
                raise ScriptAbort(str(exc), reason_code="config_invalid") from None
            if options and not actor_v:
                actor_v, context_v, page_v = normalize_web_identity("default")
        elif str(web_resolution or "").strip():
            raise ScriptAbort("web_resolution 只适用于 Web 应用", reason_code="config_invalid")
        elif actor or context_id or page_id or web_options is not None:
            raise ScriptAbort("actor/context/page/web_options 只适用于 Web 应用", reason_code="config_invalid")
        cache_key = json.dumps(
            [ref.key, ref.app_id, self.env, resolution, actor_v, context_v, page_v, options],
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        app = self._apps.get(cache_key)
        if app is None:
            app = self._apps[cache_key] = App(
                self,
                ref,
                web_resolution=resolution,
                actor=actor_v,
                context_id=context_v,
                page_id=page_v,
                web_options=options,
            )
        elif app._web_resolution != resolution:
            raise ScriptAbort(
                f"应用 {ref.key} 已按 {app.web_resolution_label or DEFAULT_WEB_RESOLUTION} 初始化，不能在同一用例内切换分辨率",
                reason_code="config_invalid",
            )
        return app

    def _report(self, capability: str, result: ActionResult, executor: str, elapsed: int, image=None,
                app: str = "", extra: dict[str, Any] | None = None) -> None:
        return script_evidence.record_result(self, capability, result, executor, elapsed, image, app, extra)

    def _callback(self, capability: str, params: dict[str, Any], timeout: float) -> dict[str, Any]:
        if self._recorder and capability == "script.callback" and params.get("op") in {"step", "note", "fail"}:
            op = params["op"]
            event_type = ("node/enter" if params.get("action") == "enter" else "node/leave") if op == "step" else "script/note"
            self._recorder.append(event_type, {**params, "source_ref": self._source_ref, "source_hash": self._source_hash, "step_id": self._step_id})
            return {}
        from mino_scout.server_comm.nexus_link import call

        return call(self, capability, params, timeout)

    def _guard(self) -> None:
        flow = vars(self).get("flow")
        if flow and flow.deadline and time.monotonic() >= flow.deadline:
            latched = getattr(self, '_debug_write_error', None) or getattr(self, '_latched_error', None)
            if latched and (getattr(latched, 'reason_code', '') in {'write_outcome_unknown', 'api_write_outcome_unknown'}
                            or (getattr(latched, 'details', {}) or {}).get('resource_isolated')):
                raise latched
            raise ScriptAbort("阶段预算耗尽: " + flow.active, reason_code="phase_timeout", status="blocked")
        if self._recorder and self._recorder.cancelled():
            raise ScriptHalt("运行已取消", reason_code="cancelled")
        if self.stop is not None and self.stop.is_set():
            raise ScriptHalt("脚本运行超时", reason_code="script_timeout")
        if self.deadline and time.monotonic() >= self.deadline:
            raise ScriptHalt("脚本运行超时", reason_code="script_timeout")
        requests = getattr(self.core, "_requests", None)
        if requests is not None and self.run_id and requests.stopped(self.run_id):
            raise ScriptHalt("运行已取消", reason_code="cancelled")

    def _require_web_capability(self, capability: str) -> None:
        """Enforce the frozen per-run Web capability grant before any effect."""
        if self._platform != "web" or capability in self._web_capabilities:
            return
        self._guard()
        error = ScriptAbort(
            f"当前用例未授权 Web 能力 {capability}",
            reason_code="web_capability_not_granted",
            status="blocked",
            details={
                "capability": capability,
                "granted": sorted(self._web_capabilities),
                "phase": "admission",
                "execution_started": "no",
            },
        )
        self._latched_error = self._latched_error or error
        raise error


def _shared(name: str) -> property:
    return property(lambda self: getattr(self._case, name), lambda self, value: setattr(self._case, name, value))


class App:
    """被测应用。所有会碰设备的动作都在这里。由 case.init(case.config.<KEY>) 得到。"""

    core = _shared("core")
    run_id = _shared("run_id")
    session_id = _shared("session_id")
    deadline = _shared("deadline")
    stop = _shared("stop")
    touched = _shared("touched")
    _sn = _shared("_sn")
    _platform = _shared("_platform")
    _hint = _shared("_hint")
    _seq = _shared("_seq")
    _started = _shared("_started")
    _mail_to = _shared("_mail_to")

    def __init__(
        self,
        case: Case,
        ref: AppRef,
        *,
        web_resolution: str = "",
        actor: str = "",
        context_id: str = "",
        page_id: str = "",
        web_options: dict[str, Any] | None = None,
    ):
        self._case = case
        self.key = ref.key
        self._app_id = ref.app_id
        self._package = ref.package
        self._url = ref.url
        self._web_resolution = str(web_resolution or "")
        self._actor = str(actor or "")
        self._context_id = str(context_id or "")
        self._page_id = str(page_id or "")
        self._web_options = dict(web_options or {})
        self._pages = case._all_pages.get(ref.key, {})
        self._page_key = ""
        self._shot = None
        self._frames: list[Any] = []
        self._frame_refs: list[dict] = []
        self._observation_id = ""
        self._artifact_id = ""
        self._bound_controls: dict[str, dict] = {}

    @property
    def case(self) -> "Case":
        """这个 app 所属的运行上下文；app.expect 用它写证据。"""
        return self._case

    @property
    def web_resolution(self) -> str:
        """本用例固定的 Web canonical 分辨率；非 Web 应用为空串。"""
        return self._web_resolution

    @property
    def web_resolution_label(self) -> str:
        """运行时证据使用的展示名，例如 1080P、2K、3K/4K。"""
        if not self._web_resolution:
            return ""
        from mino_scout.platform.web.viewports import WEB_VIEWPORTS

        return str(WEB_VIEWPORTS[self._web_resolution]["label"])

    @property
    def identity(self) -> dict[str, str]:
        """Stable actor/context/page attribution for this browser session."""
        return self._web_identity()

    @property
    def network(self):
        """Web request/response observation API; one expectation is one bounded window."""
        from mino_scout.runtime.web_api import _Network

        if self._platform in {'android', 'ios'}:
            from mino_scout.runtime.mobile_network import NativeNetwork
            if not hasattr(self, '_native_network'):
                self._native_network = NativeNetwork(self)
            return self._native_network
        return _Network(self)

    @property
    def clipboard(self):
        """Web clipboard read/write/assert API without persisting clipboard contents."""
        from mino_scout.runtime.web_api import _Clipboard

        return _Clipboard(self)

    @property
    def expect(self):
        """Callable page/business expectation plus deterministic Web expect.* helpers."""
        from mino_scout.runtime.web_api import _Expectation

        return _Expectation(self)

    # ---- 启停
    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)
        raise _unknown("app", name, _public_names(App))

    def launch(self, uri: str = "", *, account=None, auth: str = "none", identity_control: str = "",
               identity_field: str = "username", ready_control: str = "", timeout_ms: int = 20000) -> ActionResult:
        if not isinstance(uri, str):
            raise ScriptAbort("uri 必须是字符串", reason_code="web_uri_invalid", status="blocked")
        if uri or account is not None or auth != "none":
            if self._platform != "web":
                raise ScriptAbort("URI 与认证预置仅支持 Web", reason_code="web_auth_platform_invalid", status="blocked")
            if uri:
                self._case._require_web_capability("uri_direct")
            if auth != "none":
                self._case._require_web_capability("auth_snapshot")
            from mino_scout.platform.web.auth import launch
            try:
                return launch(self, uri, account, auth, identity_control, identity_field, ready_control, timeout_ms)
            except ScriptAbort as exc:
                if auth != "none":
                    self._case._latched_error = self._case._latched_error or exc
                raise
        params = {"package": self._package, "bundle": self._package, "bundle_id": self._package, "url": self._url}
        if self._web_resolution:
            params["web_resolution"] = self._web_resolution
        return self._device("launch_app", params)

    def save_auth(self, account, *, identity_control: str, identity_field: str = "username",
                  ttl_seconds: int = 3600, timeout_ms: int = 20000) -> ActionResult:
        """Explicit preparation only: verify the leased identity, then save its snapshot."""
        self._case._require_web_capability("auth_snapshot")
        from mino_scout.platform.web.auth import save
        return save(self, account, identity_control, identity_field, ttl_seconds, timeout_ms)

    def close(self) -> ActionResult:
        return self._device("close_app", {"package": self._package, "bundle": self._package, "bundle_id": self._package})

    def reset_context(self) -> ActionResult:
        """Web: close the current browser context and launch a fresh unauthenticated one.

        Clears client-side cookies/storage without injecting saved auth snapshots.
        Does not revoke server-side sessions or replace explicit product logout assertions.
        """
        if self._platform != "web":
            raise ScriptAbort("reset_context 仅支持 Web", reason_code="web_capability_platform_invalid", status="blocked")
        closed = self.close()
        if not closed.ok:
            return closed
        launched = self.launch()
        if isinstance(launched.data, dict):
            launched.data = {**launched.data, "context_reset": True}
        return launched

    def inspect_interactive(self, *, offset: int = 0, limit: int = 15, selector: str = "") -> ActionResult:
        """Web: read-only, privacy-redacted paginated interactive DOM candidate inspector.

        Includes roleless <a>, <button>, <input>, <textarea>, <select>, ARIA buttons/links/tabs
        and tabindex/onclick elements, without reading input values or raw href query strings.
        """
        if self._platform != "web":
            raise ScriptAbort("inspect_interactive 仅支持 Web", reason_code="web_capability_platform_invalid", status="blocked")
        if type(offset) is not int or offset < 0:
            raise ScriptAbort("offset 必须是非负整数", reason_code="invalid_argument", status="blocked")
        if type(limit) is not int or not 1 <= limit <= 30:
            raise ScriptAbort("limit 必须在 1..30 之间", reason_code="invalid_argument", status="blocked")
        root_selector = str(selector or "").strip()[:256]
        js = (
            "(function(off, lim, rootSel){"
            "const root = rootSel ? document.querySelector(rootSel) : document;"
            "if (!root) return JSON.stringify({total:0,offset:off,limit:lim,next_offset:off,has_more:false,items:[],root_found:false});"
            "const sel = 'a,button,input,textarea,select,[role=\"button\"],[role=\"link\"],[role=\"tab\"],[role=\"menuitem\"],[tabindex]:not([tabindex=\"-1\"]),[onclick]';"
            "const visible = (el) => { const r = el.getBoundingClientRect(); if (r.width <= 0 || r.height <= 0) return false; const st = getComputedStyle(el); return st.display !== 'none' && st.visibility !== 'hidden'; };"
            "const all = Array.from(root.querySelectorAll(sel)).filter(visible);"
            "const tagId = (el) => { let s = el.tagName.toLowerCase(); if (el.id) s += '#' + el.id.slice(0,32); const r = el.getAttribute('role'); if (r) s += '[role=' + r.slice(0,20) + ']'; return s; };"
            "const items = [];"
            "let budget = 1750;"
            "for (let i = off; i < all.length && items.length < lim; i++) {"
            "  const el = all[i];"
            "  const anc = []; let p = el.parentElement; for (let d = 0; p && d < 4; d++, p = p.parentElement) anc.push(tagId(p));"
            "  const txt = (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA') ? '' : String(el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 60);"
            "  const row = {idx:i, tag:el.tagName.toLowerCase(), role:el.getAttribute('role')||'', type:el.getAttribute('type')||'', id:(el.id||'').slice(0,48), name:(el.getAttribute('name')||'').slice(0,48), testid:(el.getAttribute('data-testid')||'').slice(0,48), aria:(el.getAttribute('aria-label')||'').slice(0,60), text:txt, disabled:Boolean(el.disabled || el.getAttribute('aria-disabled')==='true'), ancestors:anc};"
            "  const est = JSON.stringify(row).length + 2;"
            "  if (items.length > 0 && budget - est < 0) break;"
            "  budget -= est; items.push(row);"
            "}"
            "const next = off + items.length;"
            "return JSON.stringify({total:all.length,offset:off,limit:lim,next_offset:next,has_more:next<all.length,items:items,root_found:true});"
            f"}})({offset}, {limit}, {json.dumps(root_selector)})"
        )
        res = self.exec(js)
        if res.ok and isinstance(res.data, dict):
            stdout = res.data.get("stdout")
            if isinstance(stdout, str) and stdout.strip():
                try:
                    parsed = json.loads(stdout)
                    if isinstance(parsed, dict):
                        res.data = {**res.data, "interactive": parsed}
                except ValueError:
                    pass
        return res

    def kill(self) -> ActionResult:
        return self._device("kill_app", {"package": self._package, "bundle": self._package, "bundle_id": self._package})

    def install(self, path: str) -> ActionResult:
        return self._device("install", {"path": str(path or "")})

    def uninstall(self) -> ActionResult:
        return self._device("uninstall_app", {"package": self._package, "bundle": self._package, "bundle_id": self._package})

    def clear_cache(self) -> ActionResult:
        return self._device("clear_app_cache", {"package": self._package, "bundle": self._package, "bundle_id": self._package})

    def version(self) -> ActionResult:
        params = {"package": self._package, "bundle": self._package, "bundle_id": self._package}
        result = self._device("get_app_version", params)
        expected = self._case._expected_build
        raw = result.data if isinstance(result.data, dict) else {}
        actual = str(raw.get("version_name") or raw.get("version") or "")
        code = raw.get("version_code")
        if actual and code is not None and str(code).strip():
            actual = f"{actual} ({code})"
        package_path = ""
        package_url = ""
        inputs = self._case.data.inputs if hasattr(self._case, "data") else {}
        if isinstance(inputs, dict):
            package_path = str(inputs.get("package_path") or "")
            package_url = str(inputs.get("package_url") or "")
        if expected and not _build_matches(actual, expected) and (package_path or package_url):
            self.install(package_path or self._download_package(package_url))
            result = self._device("get_app_version", params)
        return result

    def _download_package(self, url: str) -> str:
        from pathlib import Path
        if not str(url).startswith("https://") or any(part in url for part in (" ", "\n", "\r")):
            raise ScriptAbort("安装包地址必须是 https", reason_code="tested_build_unverified", status="blocked")
        name = url.rsplit("/", 1)[-1].split("?", 1)[0] or "package.bin"
        if not name or "/" in name or "\\" in name or name in {".", ".."}:
            name = "package.bin"
        dest = Path(self._case.output_dir) / ".packages" / name
        from mino_scout.tools.update.http_fetch import download_file
        try:
            download_file(url, dest, timeout=600)
        except Exception as exc:
            raise ScriptAbort(f"指定安装包无法下载: {type(exc).__name__}", reason_code="tested_build_unverified", status="blocked") from exc
        if dest.stat().st_size > 512 * 1024 * 1024:
            dest.unlink(missing_ok=True)
            raise ScriptAbort("指定安装包超过 512MiB", reason_code="tested_build_unverified", status="blocked")
        return str(dest)

    def foreground(self) -> ActionResult:
        return self._device("get_foreground_app", {})

    # ---- 操作
    def bind(self, control: str, **values: Any) -> str:
        """Resolve selector placeholders from explicit business values."""
        self._guard()
        from mino_scout.runtime.locator_binding import bind_cell
        try:
            cell = bind_cell(self._control_cell(control), values)
        except ValueError as exc:
            raise ScriptAbort(str(exc), reason_code="data_binding_invalid", status="blocked") from None
        cell["require_unique"] = True
        key = "@bound:" + uuid.uuid4().hex
        self._bound_controls[key] = cell
        return key

    def tap(self, control: str, index: Optional[int] = None, frame: Any = None) -> ActionResult:
        params = self._locate(str(control or ""), "tap", index=index)
        if self._platform == "web":
            _apply_frame(params, frame)
            return self._web("tap", params)
        _reject_frame(frame)
        return self._device("tap_element", params)

    def tap_xy(self, x: int, y: int) -> ActionResult:
        return self._device("tap_xy", {"x": int(x), "y": int(y)})

    def long_press(self, control: str, duration_ms: int = 1000, index: Optional[int] = None) -> ActionResult:
        params = self._locate(str(control or ""), "long_press", index=index)
        params["duration_ms"] = int(duration_ms)
        return self._device("long_press_element", params)

    def input(self, control: str, text: str, index: Optional[int] = None, frame: Any = None) -> ActionResult:
        params = self._locate(str(control or ""), "input", index=index)
        if self._platform in {"mac", "win"} and params.get("ocr_observation_id"):
            focus_ref = f"focus:{self.run_id}:{self._seq + 1}"
            self._device("tap_element", {**params, "focus_ref": focus_ref})
            self.screenshot(full_page=False, screenshot_params={"compress_ratio": 1.0})
            params = {"target_mode": "current_focus", "focus_ref": focus_ref, "mode": "replace"}
        params["text"] = str(text or "")
        if self._platform == "web":
            _apply_frame(params, frame)
            return self._web("input", params, text=str(text or ""))
        _reject_frame(frame)
        return self._device("input_text", params)

    def swipe(self, direction: str) -> ActionResult:
        name = str(direction or "").strip().lower()
        if name not in {"up", "down", "left", "right"}:
            raise ScriptAbort("滑动方向必须是 up、down、left 或 right", reason_code="script_failed")
        return self._device("swipe_direction", {"direction": name})

    def drag(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 400) -> ActionResult:
        return self._device("swipe_element_to_element", {
            "from_x": int(x1), "from_y": int(y1), "to_x": int(x2), "to_y": int(y2),
            "duration_ms": int(duration_ms), "point_policy": "coordinate"})

    def press(self, key: str) -> ActionResult:
        raw = str(key or "")
        if self._platform == "web":
            try:
                raw = normalize_key_value(raw, allow_combo=True)
            except ValueError:
                raise ScriptAbort("按键无效", reason_code="web_key_invalid", status="blocked") from None
        return self._device("press_key", {"key": raw})

    def key_down(self, key: str) -> ActionResult:
        """Hold one Web key until key_up or the execution cleanup runs."""
        if self._platform != "web":
            raise ScriptAbort("长按按键仅支持 Web", reason_code="web_capability_platform_invalid", status="blocked")
        try:
            normalized = normalize_key(key)
        except ValueError:
            raise ScriptAbort("按键无效", reason_code="web_key_invalid", status="blocked") from None
        return self._device("key_down", {"key": normalized})

    def key_up(self, key: str) -> ActionResult:
        """Release a Web key held through key_down or hold_key."""
        if self._platform != "web":
            raise ScriptAbort("长按按键仅支持 Web", reason_code="web_capability_platform_invalid", status="blocked")
        try:
            normalized = normalize_key(key)
        except ValueError:
            raise ScriptAbort("按键无效", reason_code="web_key_invalid", status="blocked") from None
        return self._device("key_up", {"key": normalized})

    def hold_key(self, key: str, function: Optional[Callable[[], Any]] = None) -> Any:
        """Run a callback while one Web key is held, releasing it on every exit path."""
        if self._platform != "web":
            raise ScriptAbort("长按按键仅支持 Web", reason_code="web_capability_platform_invalid", status="blocked")
        if not callable(function):
            raise ScriptAbort("hold_key 需要可调用函数", reason_code="web_key_callback_invalid", status="blocked")
        self.key_down(key)
        callback_error: BaseException | None = None
        try:
            return function()
        except BaseException as exc:
            callback_error = exc
            raise
        finally:
            try:
                self.key_up(key)
            except BaseException:
                if callback_error is None:
                    raise

    def back(self) -> ActionResult:
        return self.press("back")

    def set_clipboard(self, text: str) -> ActionResult:
        return self._device("set_clipboard", {"text": str(text or "")})

    def set_ime(self, ime: str = "adbkeyboard") -> ActionResult:
        return self._device("set_input_method", {"ime": str(ime or "adbkeyboard")})

    def read_data(self, key: str = "sim") -> ActionResult:
        return self._device("read_device_data", {"key": str(key or "sim")})

    def exec(self, script: str, timeout_ms: int = 30000, language: str = "") -> ActionResult:
        """在该渠道上执行一段命令。设备层兜底的唯一出口。"""
        import hashlib

        body = str(script or "")
        params: dict[str, Any] = {"script": body, "timeout_ms": int(timeout_ms)}
        if language:
            params["language"] = str(language)
        digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
        return self._device("exec_script", params, extra={"script_sha256": digest, "script_length": len(body)})

    # ---- Web 专有
    def reload(self) -> ActionResult:
        return self._device("reload_page", {})

    def focus(self, control: str) -> ActionResult:
        """Focus one Web control through its published locator contract."""
        if self._platform != "web":
            raise ScriptAbort("焦点控件操作仅支持 Web", reason_code="web_capability_platform_invalid", status="blocked")
        self._case._require_web_capability("keyboard_focus")
        return self._device("focus_element", self._locate(str(control or ""), "focus_element"))

    def hover(self, control: str, *, timeout_ms: int = 5000) -> ActionResult:
        """Move the real Web pointer over one uniquely resolved control."""
        if self._platform != "web":
            raise ScriptAbort("鼠标悬浮仅支持 Web", reason_code="web_capability_platform_invalid", status="blocked")
        if type(timeout_ms) is not int or not 1 <= timeout_ms <= 60000:
            raise ScriptAbort("timeout_ms 必须是 1..60000 的整数", reason_code="hover_invalid", status="blocked")
        params = self._locate(str(control or ""), "hover_element")
        params.update(require_unique=True, timeout_ms=timeout_ms)
        return self._device("hover_element", params)

    def drag_control(self, source: str, target: str, *, mode: str = "mouse",
                     duration_ms: int = 500, steps: int = 0) -> ActionResult:
        """Drag between two independently resolved Web controls."""
        if self._platform != "web":
            raise ScriptAbort("控件拖拽仅支持 Web", reason_code="web_capability_platform_invalid", status="blocked")
        mode_v = str(mode or "mouse").strip().lower()
        if mode_v not in {"mouse", "html5"}:
            raise ScriptAbort("拖拽 mode 必须是 mouse 或 html5", reason_code="drag_invalid", status="blocked")
        if type(duration_ms) is not int or not 0 <= duration_ms <= 120_000:
            raise ScriptAbort("duration_ms 必须是 0..120000 的整数", reason_code="drag_invalid", status="blocked")
        if type(steps) is not int or not 0 <= steps <= 500:
            raise ScriptAbort("steps 必须是 0..500 的整数", reason_code="drag_invalid", status="blocked")
        self._case._require_web_capability("drag")
        source_params = self._locate(str(source or ""), "drag_control")
        target_params = self._locate(str(target or ""), "drag_control")
        params: dict[str, Any] = {
            "source_target": source_params,
            "target_target": target_params,
            "mode": mode_v,
            "duration_ms": duration_ms,
        }
        if steps:
            params["steps"] = steps
        return self._device("drag_control", params)

    def forward(self, *, timeout_ms: int = 15000) -> ActionResult:
        """Move the current page forward without inventing a target URL."""
        if self._platform != "web":
            raise ScriptAbort("页面前进仅支持 Web", reason_code="web_capability_platform_invalid", status="blocked")
        if type(timeout_ms) is not int or not 1000 <= timeout_ms <= 120000:
            raise ScriptAbort("timeout_ms 必须是 1000..120000 的整数", reason_code="navigation_invalid", status="blocked")
        return self._device("forward_page", {"timeout_ms": timeout_ms})

    def navigate(self, uri: str, *, timeout_ms: int = 15000) -> ActionResult:
        """Navigate within the current origin through the public Web contract."""
        if self._platform != "web":
            raise ScriptAbort("页面导航仅支持 Web", reason_code="web_capability_platform_invalid", status="blocked")
        if not isinstance(uri, str) or not uri.strip():
            raise ScriptAbort("navigate 需要非空 uri", reason_code="navigation_invalid", status="blocked")
        if type(timeout_ms) is not int or not 1000 <= timeout_ms <= 120000:
            raise ScriptAbort("timeout_ms 必须是 1000..120000 的整数", reason_code="navigation_invalid", status="blocked")
        return self._device("navigate_page", {"uri": uri, "timeout_ms": timeout_ms})

    def current_url(self) -> str:
        """Read the committed current URL as evidence, without asserting it."""
        if self._platform != "web":
            raise ScriptAbort("URL 读取仅支持 Web", reason_code="web_capability_platform_invalid", status="blocked")
        result = self._device("read_url", {})
        return str((result.data or {}).get("page_url") or "")

    def browser_errors(self, *, clear: bool = False) -> dict[str, Any]:
        return self.network.errors(clear=clear)

    def environment(self) -> dict[str, Any]:
        return self.network.environment()

    def set_permission(self, permission: str, state: str, *, origin: str = "") -> ActionResult:
        """Set one supported browser permission; denied must be configured at context creation."""
        if self._platform != "web":
            raise ScriptAbort("浏览器权限仅支持 Web", reason_code="web_capability_platform_invalid", status="blocked")
        name = str(permission or "").strip()
        state_v = str(state or "").strip().lower()
        if name not in _WEB_PERMISSIONS:
            raise ScriptAbort("不支持的浏览器权限", reason_code="web_permission_invalid", status="blocked")
        if state_v not in {"granted", "denied", "prompt"}:
            raise ScriptAbort("权限状态必须是 granted/denied/prompt", reason_code="web_permission_invalid", status="blocked")
        if state_v == "denied":
            raise ScriptAbort(
                "当前 Chromium 渠道无法可靠模拟 denied",
                reason_code="web_permission_denied_unsupported",
                status="blocked",
            )
        params: dict[str, Any] = {"permission": name, "state": state_v}
        if origin:
            params["origin"] = str(origin)
        return self._device("set_web_permission", params)

    def set_geolocation(self, latitude: float, longitude: float, *, accuracy: float = 0) -> ActionResult:
        """Apply a deterministic browser geolocation to the current context."""
        if self._platform != "web":
            raise ScriptAbort("地理位置仅支持 Web", reason_code="web_capability_platform_invalid", status="blocked")
        return self._device("set_geolocation", {
            "latitude": float(latitude), "longitude": float(longitude), "accuracy": float(accuracy),
        })

    def set_page_time(self, *, fixed_time=None, fast_forward_ms: int | None = None,
                      run_for_ms: int | None = None, pause_at=None,
                      resume: bool = False) -> ActionResult:
        """Set/fast-forward/run/pause/resume Playwright's page clock."""
        if self._platform != "web":
            raise ScriptAbort("页面时间控制仅支持 Web", reason_code="web_capability_platform_invalid", status="blocked")
        selected = sum((fixed_time is not None, fast_forward_ms is not None, run_for_ms is not None,
                        pause_at is not None, bool(resume)))
        if selected != 1:
            raise ScriptAbort("页面时间操作必须且只能选择一种", reason_code="page_clock_invalid", status="blocked")
        params: dict[str, Any]
        if fixed_time is not None:
            from mino_scout.platform.web.playwright_observability import _fixed_time_ms
            try:
                epoch_ms = _fixed_time_ms(fixed_time)
            except (TypeError, ValueError) as exc:
                raise ScriptAbort(f"fixed_time 无效: {exc}", reason_code="page_clock_invalid", status="blocked") from None
            params = {"action": "set_fixed", "epoch_ms": int(epoch_ms)}
        elif fast_forward_ms is not None:
            if type(fast_forward_ms) is not int or not 0 <= fast_forward_ms <= 86_400_000:
                raise ScriptAbort("fast_forward_ms 必须是 0..86400000 的整数", reason_code="page_clock_invalid", status="blocked")
            params = {"action": "fast_forward", "milliseconds": fast_forward_ms}
        elif run_for_ms is not None:
            if type(run_for_ms) is not int or not 0 <= run_for_ms <= 86_400_000:
                raise ScriptAbort("run_for_ms 必须是 0..86400000 的整数", reason_code="page_clock_invalid", status="blocked")
            params = {"action": "run_for", "milliseconds": run_for_ms}
        elif pause_at is not None:
            from mino_scout.platform.web.playwright_observability import _fixed_time_ms
            try:
                epoch_ms = _fixed_time_ms(pause_at)
            except (TypeError, ValueError) as exc:
                raise ScriptAbort(f"pause_at 无效: {exc}", reason_code="page_clock_invalid", status="blocked") from None
            params = {"action": "pause", "epoch_ms": int(epoch_ms)}
        else:
            params = {"action": "resume"}
        return self._device("set_page_time", params)

    def open_tab(self, url: str = "") -> ActionResult:
        return self._device("open_tab", {"url": str(url or self._url)})

    def switch_tab(self, index: int) -> ActionResult:
        return self._device("switch_tab", {"tab_index": int(index)})

    def upload(self, path: str, control: str = "") -> ActionResult:
        if self._platform == "web":
            self._case._require_web_capability("file_upload")
        params = self._locate(str(control), "upload") if control else {}
        params["file_path"] = str(path or "")
        return self._device("upload_file", params)

    def wait_ready(self, timeout_ms: int = 20000, control: str = "", frame: Any = None) -> ActionResult:
        params = self._locate(str(control), "wait_ready") if control else {}
        params["timeout_ms"] = int(timeout_ms)
        if self._platform == "web":
            _apply_frame(params, frame)
        else:
            _reject_frame(frame)
        return self._device("wait_screen_ready", params)

    # ---- 观察
    def screenshot(self, *, full_page: bool = True,
                   screenshot_params: Optional[dict[str, Any]] = None) -> ActionResult:
        self._guard()
        self._require_channel()
        params = dict(screenshot_params or {})
        if self._platform == "web":
            # Web 默认截取完整文档；调用方仍可用 full_page=False 只截当前视口。
            if "full_page" not in params and "fullPage" in params:
                params["full_page"] = bool(params.pop("fullPage"))
            params.setdefault("full_page", bool(full_page))
        ratio = float(params.pop("compress_ratio", 2.0))
        self._begin_action("screenshot", params)
        self.touched = True
        with script_device.capture(self._device_ref(), ratio, params) as shot:
            self._shot = shot
            self._observation_id = "obs_" + uuid.uuid4().hex
            ok = bool(shot.has_image())
            result = ActionResult(ok=ok, summary="已截图" if ok else (shot.error or "没有截到图"), status="pass" if ok else "fail",
                                   data={"width": int(shot.width or 0), "height": int(shot.height or 0)})
            body = self._report("screenshot", result, str(shot.source or _EXECUTOR.get(self._platform) or "screen"), int(shot.elapsed_ms or 0), image=shot if ok else None,
                                extra={"observation_id": self._observation_id, "full_page": bool(params.get("full_page"))})
            self._artifact_id = str(body.get("artifact_id") or "")
            result.data["artifact_id"] = self._artifact_id
            if not ok:
                raise ScriptAbort(result.summary or "没有截到图", reason_code="script_failed")
            return result

    def sample(self, duration_ms: int, interval_ms: int = 300) -> dict[str, Any]:
        from mino_scout.platform.scout.run import sample

        return sample(self, duration_ms, interval_ms)

    def hierarchy(self, frame: Any = None, *, scope_css: str = "", related_to_css: str = "",
                  relation: str = "aria-controls") -> ActionResult:
        self._guard()
        self._require_channel()
        chain = _frame_chain(frame)
        if chain and self._platform != "web":
            raise ScriptAbort("frame 层级仅支持 Web", reason_code="web_capability_platform_invalid", status="blocked")
        if (scope_css or related_to_css) and self._platform != "web":
            raise ScriptAbort("组件作用域仅支持 Web", reason_code="web_capability_platform_invalid", status="blocked")
        hierarchy_params: dict[str, Any] = {"frame_path": chain} if chain else {}
        if scope_css:
            hierarchy_params["scope_css"] = str(scope_css)
        if related_to_css:
            hierarchy_params.update(related_to_css=str(related_to_css), relation=str(relation))
        self._begin_action("hierarchy", {})
        self.touched = True
        status, fields = self._case._driver.hierarchy(
            self._device_ref(),
            run_id=self.run_id,
            hierarchy_params=hierarchy_params or None,
        )
        from mino_scout.runtime.native_nodes import native_nodes
        normalized = native_nodes(fields, self._platform)
        if normalized is not None:
            fields = {**fields, "nodes": normalized}
        text = _visible_text({"nodes": normalized}) if normalized is not None else _visible_text(fields)
        ok = str(getattr(status, "value", status)) == "pass"
        nodes = _locator_nodes(fields)
        raw_nodes = normalized or []
        contract = fields.get("observation") or (fields.get("extra") or {}).get("observation") or {}
        data: dict[str, Any] = {"text": text[:4000], "truncated": bool(contract.get("truncated")) or
                               len(raw_nodes) > 160 or normalized is None and len(text) > 4000 or any(
                                   len(str(node.get(k) or "")) > 160 for node in raw_nodes if isinstance(node, dict)
                                   for k in ("text", "content_desc", "value")),
                               "structured": normalized is not None}
        if self._platform == "web":
            data["observation"] = contract
            data["complete"] = bool(contract.get("complete")) and not data["truncated"]
        if nodes:
            data["nodes"] = nodes
        result = ActionResult(ok=ok, summary="已读取界面结构" if ok else str(fields.get("error") or "没有读到界面结构"),
                               status="pass" if ok else "fail", data=data)
        extra = _hierarchy_evidence(fields, nodes)
        self._observation_id = "obs_" + uuid.uuid4().hex
        extra["observation_id"] = self._observation_id
        self._report("hierarchy", result, str(fields.get("source") or "core"), int(fields.get("elapsed_ms") or 0), extra=extra or None)
        if not ok:
            raise ScriptAbort(result.summary or "没有读到界面结构", reason_code="script_failed")
        return result

    def frame(self, selectors: Any) -> "_FrameScope":
        """把跨源 iframe 当成普通作用域用：frame(...).input(css, text)。"""
        if self._platform != "web":
            raise ScriptAbort("frame 层级仅支持 Web", reason_code="web_capability_platform_invalid", status="blocked")
        chain = _frame_chain(selectors)
        if not chain:
            raise ScriptAbort("frame 需要至少一个 iframe 选择器", reason_code="locator_invalid", status="blocked")
        return _FrameScope(self, chain)

    def _node_params(self, node: Any) -> dict[str, Any]:
        if self._platform != "web":
            raise ScriptAbort("观察节点操作仅支持 Web", reason_code="web_capability_platform_invalid", status="blocked")
        if not isinstance(node, dict) or not str(node.get("node_ref") or "").strip():
            raise ScriptAbort("节点缺少 node_ref", reason_code="locator_invalid", status="blocked")
        params: dict[str, Any] = {"point_policy": "node", "node_ref": str(node["node_ref"]),
                                  "snapshot_id": str(node.get("snapshot_id") or "")}
        selectors = node.get("frame_selectors")
        if isinstance(selectors, (list, tuple)) and selectors:
            params["frame_path"] = [str(item) for item in selectors if str(item)]
        return params

    def tap_node(self, node: Any) -> ActionResult:
        """点 hierarchy 观察到的节点。跨源 iframe 内节点带 frame_path，按 frame 作用域点击。"""
        return self._web("tap", self._node_params(node))

    def handle_native_dialog(self, *, owner_package: str, window_title: str,
                             expected_texts: list[str], button_label: str, button_role: str,
                             window_id: int | None = None, timeout_ms: int = 5000) -> ActionResult:
        if self._platform not in {"mac", "win"}:
            raise ScriptAbort("原生弹窗必须显式选择 mac/win 应用，不从 Web 自动换路",
                              reason_code="native_dialog_platform_invalid", status="blocked")
        from mino_scout.runtime.secret_redaction import remember
        contract = {"owner_package": owner_package, "window_title": window_title,
                    "expected_texts": expected_texts, "button_label": button_label,
                    "button_role": button_role, "window_id": window_id, "timeout_ms": timeout_ms}
        script_device.validate_dialog(contract)
        for text in expected_texts:
            remember(text)
        return self._device("tap_element", {"native_dialog": contract})

    def tap_dialog(self, *, css: str, expected_message: str, dialog_type: str = "confirm",
                   accept: bool = True, prompt_text: str = "", frame: Any = None,
                   timeout_ms: int = 10000) -> ActionResult:
        from mino_scout.platform.web.native_components import tap_dialog
        return tap_dialog(self, css=css, expected_message=expected_message, dialog_type=dialog_type,
                          accept=accept, prompt_text=prompt_text, frame=frame, timeout_ms=timeout_ms)

    def open_popup(self, *, css: str, expected_url: str = "", activate: bool = True,
                   frame: Any = None, timeout_ms: int = 10000) -> ActionResult:
        from mino_scout.platform.web.native_components import open_popup
        return open_popup(self, css=css, expected_url=expected_url, activate=activate,
                          frame=frame, timeout_ms=timeout_ms)

    def drop_files(self, *, css: str, paths: list[str], frame: Any = None,
                   timeout_ms: int = 10000) -> ActionResult:
        from mino_scout.platform.web.native_components import drop_files
        return drop_files(self, css=css, paths=paths, frame=frame, timeout_ms=timeout_ms)

    def observe_media(self, *, css: str, frame: Any = None) -> ActionResult:
        from mino_scout.platform.web.native_components import observe_media
        return observe_media(self, css=css, frame=frame)

    def control_media(self, *, css: str, action: str, position: float | None = None,
                      frame: Any = None, timeout_ms: int = 10000) -> ActionResult:
        from mino_scout.platform.web.native_components import control_media
        return control_media(self, css=css, action=action, position=position,frame=frame,timeout_ms=timeout_ms)

    def select_component(self, *, trigger_css: str, popup_css: str, option_css: str,
                         value_css: str, expected_value: str, value_attribute: str = "",
                         frame: Any = None, timeout_ms: int = 10000) -> ActionResult:
        from mino_scout.platform.web.component_contracts import select_component
        return select_component(self, trigger_css=trigger_css, popup_css=popup_css, option_css=option_css,
                                value_css=value_css, expected_value=expected_value,
                                value_attribute=value_attribute, frame=frame, timeout_ms=timeout_ms)

    def expand_tree(self, *, css: str, expanded: bool, toggle_css: str = "",
                    frame: Any = None, timeout_ms: int = 10000) -> ActionResult:
        from mino_scout.platform.web.component_contracts import expand_tree
        return expand_tree(self, css=css, expanded=expanded, toggle_css=toggle_css,
                           frame=frame, timeout_ms=timeout_ms)

    def fill_date(self, *, css: str, value: str, frame: Any = None, timeout_ms: int = 10000) -> ActionResult:
        from mino_scout.platform.web.component_contracts import fill_date
        return fill_date(self, css=css, value=value, frame=frame, timeout_ms=timeout_ms)

    def capture_component(self, *, css: str, baseline_path: str = "", frame: Any = None,
                          timeout_ms: int = 10000) -> ActionResult:
        from mino_scout.platform.web.component_contracts import capture_component
        return capture_component(self, css=css, baseline_path=baseline_path, frame=frame, timeout_ms=timeout_ms)

    def observe_canvas(self, *, css: str, objects_attribute: str, expected_objects: list[dict[str, Any]],
                       frame: Any = None) -> ActionResult:
        from mino_scout.platform.web.component_contracts import observe_canvas
        return observe_canvas(self, css=css, objects_attribute=objects_attribute,
                              expected_objects=expected_objects, frame=frame)

    def observe_pdf(self, *, pdf_ref: str, expected_pages: dict[int, str], frame: Any = None,
                    timeout_ms: int = 30000) -> ActionResult:
        from mino_scout.platform.web.component_contracts import observe_pdf
        return observe_pdf(self, pdf_ref=pdf_ref, expected_pages=expected_pages, frame=frame, timeout_ms=timeout_ms)

    def choose_files(self, *, css: str, paths: list[str], frame: Any = None,
                     timeout_ms: int = 10000) -> ActionResult:
        from mino_scout.platform.web.component_contracts import choose_files
        return choose_files(self, css=css, paths=paths, frame=frame, timeout_ms=timeout_ms)

    def save_editor(self, *, save_css: str, response_url: str, request_json: dict[str, Any],
                    expected_response: dict[str, Any], scope_css: str, adapter: str, expected_text: str,
                    editor_ref: str = "", frame: Any = None, timeout_ms: int = 30000, request_method: str = "POST") -> ActionResult:
        from mino_scout.platform.web.component_contracts import save_editor
        return save_editor(self, save_css=save_css, response_url=response_url, request_json=request_json,
                           expected_response=expected_response, scope_css=scope_css, adapter=adapter,
                           expected_text=expected_text, editor_ref=editor_ref, frame=frame, timeout_ms=timeout_ms,
                           request_method=request_method)

    def edit_editor(self, *, scope_css: str, text: str, adapter: str,
                    frame: Any = None, timeout_ms: int = 10000, editor_ref: str = "") -> ActionResult:
        from mino_scout.platform.web.editor_adapter import edit_editor
        return edit_editor(self, scope_css=scope_css, text=text, adapter=adapter,
                           frame=frame, timeout_ms=timeout_ms, editor_ref=editor_ref)

    def scan_collection(self, *, scope_css: str, row_css: str, expected_keys: list[str],
                        key_attribute: str = "data-row-key", scroll_css: str = "",
                        next_page_css: str = "", busy_css: str = "", revision_attribute: str = "",
                        frame: Any = None, timeout_ms: int = 60000, settle_ms: int = 200,
                        max_steps: int = 500, max_pages: int = 100) -> ActionResult:
        from mino_scout.platform.web.collection_scan import scan_collection
        return scan_collection(self, scope_css=scope_css, row_css=row_css, expected_keys=expected_keys,
                               key_attribute=key_attribute, scroll_css=scroll_css, next_page_css=next_page_css,
                               busy_css=busy_css, revision_attribute=revision_attribute, frame=frame,
                               timeout_ms=timeout_ms, settle_ms=settle_ms, max_steps=max_steps, max_pages=max_pages)

    def scroll_node(self, node: Any, delta_y: int, *, delta_x: int = 0) -> ActionResult:
        params = self._node_params(node)
        for value in (delta_y, delta_x):
            if type(value) is not int or abs(value) > 100000:
                raise ScriptAbort("滚动距离必须为 -100000..100000 的整数", reason_code="locator_invalid", status="blocked")
        params.update(delta_y=delta_y, delta_x=delta_x)
        return self._web("scroll", params)

    def fill_node(self, node: Any, text: str, *, press_enter: bool = False) -> ActionResult:
        """把 hierarchy 观察到的节点当输入框写入；<select> 走 select_option。"""
        params = self._node_params(node)
        params["text"] = str(text or "")
        if press_enter:
            params["press_enter"] = True
        return self._web("input", params, text=str(text or ""))

    def observe(self, control: str = "", *, field: str = "visible", text: str = "") -> ActionResult:
        """Read an exact UI signal for a flow; unknown facts remain unknown, without assertions."""
        from mino_scout.runtime.deterministic import observe
        return observe(self, control, field, text)

    def on_page(self, page_key: str) -> ActionResult:
        from mino_scout.platform.scout.run import on_page

        return on_page(self, page_key)

    def expect_text(self, text: str, *, control: str = "", present: bool = True, timeout_ms: int = 0,
                    ocr: bool = False, region=None, strict: bool = False):
        from mino_scout.runtime.deterministic import verify
        return verify(self, "text", text, control=control, wanted=present, timeout_ms=timeout_ms, ocr=ocr, region=region, strict=strict)

    def expect_state(self, control: str, state: str, expected: bool = True, *, timeout_ms: int = 0):
        from mino_scout.runtime.deterministic import verify
        return verify(self, "state", state, control=control, wanted=expected, timeout_ms=timeout_ms)

    def expect_count(self, control: str, expected: int, *, timeout_ms: int = 0):
        from mino_scout.runtime.deterministic import verify
        return verify(self, "count", "", control=control, wanted=expected, timeout_ms=timeout_ms)

    def expect_value(self, control: str, expected, *, timeout_ms: int = 0):
        from mino_scout.runtime.deterministic import verify
        return verify(self, "value", "", control=control, wanted=expected, timeout_ms=timeout_ms)

    def expect_observation(self, observation: ActionResult, expected, *, operator: str = "equal"):
        from mino_scout.runtime.deterministic import verify_observation
        return verify_observation(self, observation, expected, operator=operator)

    def wait_for(self, *, control: str = "", text: str = "", state: str = "", expected: bool = True,
                 timeout_ms: int = 5000, ocr: bool = False, region=None):
        from mino_scout.runtime.deterministic import verify
        return verify(self, "state" if state else "text", state or text, control=control, wanted=expected,
                      timeout_ms=timeout_ms, ocr=ocr, region=region)

    def ocr(self, *, region=None, language: str = "", timeout_ms: int = 10000):
        from mino_scout.platform.ocr import observe
        return observe(self, region=region, language=language, timeout_ms=timeout_ms)

    def vlm(self, prompt: str, verdict: str = "") -> str:
        from mino_scout.server_comm.callbacks import vlm

        return vlm(self, prompt, verdict=verdict)

    def vlm_frame(self, index: int, prompt: str, verdict: str = "") -> str:
        from mino_scout.server_comm.callbacks import vlm_frame

        return vlm_frame(self, index, prompt, verdict=verdict)

    # ---- 内部
    def _web_identity(self) -> dict[str, str]:
        actor = str(getattr(self, "_actor", "") or "")
        if self._platform != "web" or not actor:
            return {}
        return {
            "actor": actor,
            "context_id": str(getattr(self, "_context_id", "") or ""),
            "page_id": str(getattr(self, "_page_id", "") or ""),
        }

    def _locate(self, control: str, kind: str, index: Optional[int] = None) -> dict[str, Any]:
        try:
            params = self._locator_params(control, index=index)
            if params.get("require_unique") and self._platform != "web" and not params.get("ocr_observation_id"):
                from mino_scout.runtime.deterministic import control_nodes
                observation = self.hierarchy().data
                if not observation.get("structured") or observation.get("truncated", True):
                    raise ScriptAbort("当前结构不足以确定动态对象", reason_code="observation_insufficient", status="blocked")
                nodes = control_nodes(self, control, observation.get("nodes", []))
                if len(nodes) != 1:
                    raise ScriptAbort("动态对象有多个候选" if nodes else "动态对象未找到", reason_code="locator_ambiguous" if nodes else "locator_missing", status="blocked")
            params['_business_control'] = control
            return params
        except ScriptAbort as exc:
            exc.details.update(phase="locator", action_execution_started="no")
            if self._case._recorder:
                self._case._recorder.append("locator/result", {"status": "fail", "phase": "locator", "execution_started": "no",
                    "control": control, "capability_id": kind, "reason_code": exc.reason_code, "summary": str(exc),
                    "app": self.key, "action_seq": self._seq + 1, **self._web_identity(), "details": exc.details})
            raise

    def _device(self, capability: str, params: dict[str, Any], extra: dict[str, Any] | None = None, *,
                allow_latched: bool = False, allow_failed: bool = False) -> ActionResult:
        return script_actions.execute(self, capability, params, extra,
                                      allow_latched=allow_latched, allow_failed=allow_failed)

    def _network_guard(self):
        # Convert the runtime's cancellation halt to an executor-readable exception.
        try:
            self._guard()
        except ScriptHalt as exc:
            raise ScriptAbort(str(exc), reason_code=exc.reason_code, status="blocked") from None

    def _web_observer_sink(self, event_type: str, data: dict):
        return script_evidence.record_web_observation(self, event_type, data)

    def _guard_write_connection(self):
        return script_actions.guard_write_connection(self)

    def _ensure_build(self):
        case = self._case
        if not case._expected_build or case._tested_build or getattr(self, '_checking_build', False):
            return
        if case.app_key and self.key != case.app_key:
            return
        self._checking_build = True
        try:
            if self._platform == 'web':
                selector = case.data.inputs.get('build_control')
                if not isinstance(selector, str) or not selector:
                    raise ScriptAbort('指定 Web 构建缺真实 build_control 读取入口', reason_code='tested_build_unverified', status='blocked')
                result = self.observe(selector, field='text')
                actual, _ = case._signal(result)
                case._tested_build = str(actual or '')
            else:
                self.version()
            if not _build_matches(case._tested_build, case._expected_build):
                raise ScriptAbort('实际构建与要求不一致', reason_code='tested_build_mismatch' if case._tested_build else 'tested_build_unverified', status='blocked')
        finally:
            self._checking_build = False

    def _begin_action(self, capability: str, params: dict):
        return script_actions.begin_action(self, capability, params)

    def _web(self, kind: str, params: dict[str, Any], text: str = "") -> ActionResult:
        from mino_scout.platform.web.script import act

        return act(self, kind, params, text)

    def _locator_params(self, control: str, index: Optional[int] = None) -> dict[str, Any]:
        self._guard()
        cell = self._control_cell(control)
        selector = cell.get("selector") if isinstance(cell.get("selector"), dict) else {}
        return self._cell_params(cell, selector, index)

    def _control_cell(self, control: str) -> dict[str, Any]:
        from copy import deepcopy
        if control in self._bound_controls:
            return deepcopy(self._bound_controls[control])
        page_key, control_id = self._split_control(control)
        page = self._pages.get(page_key)
        if not isinstance(page, dict):
            raise ScriptAbort("control_unknown", reason_code="control_unknown")
        matches = [row for row in page.get("controls") or [] if isinstance(row, dict) and (str(row.get("id") or "") == control_id or str(row.get("label") or "") == control_id)]
        if len(matches) != 1:
            raise ScriptAbort("control_unknown", reason_code="control_unknown")
        spec = matches[0].get("locator_spec") if isinstance(matches[0].get("locator_spec"), dict) else {}
        cell = spec.get(_CELLS[self._platform])
        if not isinstance(cell, dict):
            raise ScriptAbort("locator_missing", reason_code="locator_missing")
        return deepcopy(cell)

    def _cell_params(self, cell, selector, index=None):
        kind = str(selector.get("kind") or "")
        if kind == "ocr_text":
            if index is not None:
                raise ScriptAbort("OCR 定位必须唯一，不支持 index", reason_code="locator_ambiguous", status="blocked")
            from mino_scout.platform.ocr import locate
            return locate(self, selector)
        value = str(selector.get("value") or "")
        name = str(selector.get("name") or "")
        # 一个控件可以同时带多把选择器：按顺序喂给解析器，命中哪把算哪把。
        extra = [s for s in (cell.get("selectors") or []) if isinstance(s, dict) and str(s.get("kind") or "")]
        if not self.case.authoring and (selector.get("name_regex") or extra):
            raise ScriptAbort("正式执行需要冻结的单一定位，不能探索正则／备用候选",
                              reason_code="locator_exploration_denied", status="blocked")
        if not kind or not (value or name):
            if extra:
                kind = str(extra[0].get("kind") or "")
                value = str(extra[0].get("value") or "")
                name = str(extra[0].get("name") or "")
                extra = extra[1:]
            else:
                raise ScriptAbort("locator_missing", reason_code="locator_missing")
        label = name or value
        params: dict[str, Any] = {}
        try:
            if self._platform == "android":
                from mino_scout.platform.android.script import locator_params
                params = locator_params(kind, value, name, label)
            elif self._platform == "ios":
                from mino_scout.platform.ios.script import locator_params
                params = locator_params(kind, value, name, label)
            elif self._platform == "web":
                from mino_scout.platform.web.script import locator_params
                params = locator_params(kind, value, name, label)
                if selector.get("name_regex"):
                    if kind != "role":
                        raise ValueError("name_regex_requires_role")
                    from mino_scout.platform.web.playwright_locators import role_pattern
                    role_pattern({"role_name_regex": selector["name_regex"]})
                    params.update(role_name_regex=selector["name_regex"], require_unique=True)
            elif self._platform == "mac":
                from mino_scout.platform.mac.script import locator_params
                params = locator_params(selector)
            elif self._platform == "win":
                from mino_scout.platform.win.script import locator_params
                params = locator_params(selector)
        except ValueError as exc:
            raise ScriptAbort("定位参数解析失败", reason_code="locator_invalid", details={"parser_error": str(exc)}) from None
        if not params:
            raise ScriptAbort("locator_missing", reason_code="locator_missing")
        if self._platform == "web" and not self.case.authoring:
            # Exact text resolves one node instead of trying different role/label chains.
            params["require_unique"] = True
        if cell.get("require_unique"):
            if index is not None:
                raise ScriptAbort("动态对象定位不能按首项或序号替代", reason_code="locator_ambiguous", status="blocked")
            if "x" in selector or "y" in selector or extra:
                raise ScriptAbort("动态对象需要明确的单一节点定位", reason_code="data_binding_invalid", status="blocked")
            params["require_unique"] = True
            params["bound_selector"] = dict(selector)
        for key in ("scope_css", "frame_selector", "frame_path", "frame_selectors", "shadow_host_css", "related_to_css", "relation"):
            if cell.get(key):
                params[key] = cell[key]
        if extra and isinstance(params.get("target"), dict):
            # 备用选择器挂在 target 上，解析器按 resource_id → text → content_desc 的顺序试。
            fallback = dict(params["target"])
            for row in extra:
                key = str(row.get("kind") or "")
                val = str(row.get("value") or row.get("name") or "")
                if key in ("text", "content_desc", "resource_id", "class") and val:
                    fallback.setdefault(key, val)
            params["target"] = fallback
        if index is not None:
            if self._platform != "android":
                # 其他渠道的执行器还不消费 index；静默忽略会让人以为点到了第 N 个。
                raise ScriptAbort(
                    f"{self._platform} 渠道暂不支持 index 选择第几个控件",
                    reason_code="declined",
                )
            params["index"] = int(index)
        return params

    def _split_control(self, control: str) -> tuple[str, str]:
        text = str(control or "").strip()
        if not text:
            raise ScriptAbort("control_unknown", reason_code="control_unknown")
        if "." in text:
            page_key, control_id = text.split(".", 1)
            if page_key in self._pages and control_id:
                return page_key, control_id
        if not self._page_key:
            raise ScriptAbort("control_unknown", reason_code="control_unknown")
        return self._page_key, text

    def _require_channel(self):
        return self._case._driver.require_channel(self._platform)

    def _device_ref(self) -> DeviceRef:
        return script_device.device_ref(
            sn=self._sn, platform=self._platform, hint=self._hint, run_id=self.run_id,
            package=self._package, url=self._url, web_resolution=self._web_resolution,
            identity=self._web_identity() if self._platform == "web" else {}, web_options=self._web_options,
        )

    def _report(self, capability: str, result: ActionResult, executor: str, elapsed: int, image=None,
                extra: dict[str, Any] | None = None) -> None:
        attribution = {**dict(extra or {}), 'action_control': getattr(self, '_current_control', '')}
        attribution.update(self._web_identity())
        if self._web_options:
            attribution["web_options"] = dict(self._web_options)
        return self._case._report(capability, result, executor, elapsed, image=image, app=self.key, extra=attribution)

    def _callback(self, capability: str, params: dict[str, Any], timeout: float) -> dict[str, Any]:
        return self._case._callback(capability, params, timeout)

    def _guard(self) -> None:
        self._case._active_identity = self._web_identity()
        self._case._guard()
