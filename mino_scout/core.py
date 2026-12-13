"""ScoutCore：纯本地、零网络、可单测。

`transport/` 负责收发协议消息，把载荷交给这里；`core` 只认
`Execute → EventResult`，**内部不出现任何连接形态的分支**
（CLAUDE.md §2.2）。

统一入口：`execute(Execute)` 是能力调用与框架指令的唯一 dispatch。
截图 / 探活 / 节点 stop·restart·update / 取消 run 都走这里。
`observe()` 是给本地测试用的薄包装，内部仍构造 Execute。

幂等（协议 §4.4 / CONVENTIONS.md §5）也在这一层：`(run_id, step_idx)` 是唯一键，
重复的已编号 EXECUTE 不重新操作设备。遗留的未编号读取独立隔离。
"""
from __future__ import annotations

import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from dataclasses import replace
from typing import Any, Optional

from mino_scout.server_comm import protocol as P
from mino_scout import screen as SCREEN
from mino_scout.executors.base import DeviceRef, Executor, make_event_result, now_iso
from mino_scout.platform.android.device_activity import activity as android_device_activity, native_activity, native_key
from mino_scout.platform.android.ime_activity import activity as android_ime_activity
from mino_scout.tools.keep_alive.log import SLog, current_run_id, current_step_idx
from mino_scout.router import Router
from mino_scout.runtime.execution_boundary import FRAMEWORK_CONFIGS, PACKAGE_WRITES, ui_write, started as execution_started
from mino_scout.schemas import CapturedScreen, EventResult, EventStatus, PlanEvent

TAG = "ScoutCore"

SCOUT_VERSION = Path(__file__).with_name("VERSION").read_text(encoding="utf-8").strip()


def _configured_playwright_lanes() -> int:
    from mino_scout.platform.web.web_v5 import configured_lanes
    return configured_lanes()


# Compatibility export of the configured ceiling, before memory admission.
PLAYWRIGHT_PARALLEL_LANES = _configured_playwright_lanes()

# 活动运行和取消提示的保留窗口；回执过期由 RequestGuard 独立维护。
_IDEMPOTENT_TTL_SEC = 600.0
_IDLE_RUN_SEC = 90.0

# adb 已连接但默认输入法被改回系统键盘时，心跳里复检（手机重启后常见）。
_ADB_IME_DRIFT_CHECK_SEC = 300.0

# `adb devices` 瞬时失败（daemon 重启、USB 抖动）不能把整张 Android 设备表清空，
# 否则 Nexus 会把正在跑任务的手机标成 disconnected。保留上一轮结果一小段时间。
_ADB_LIST_STALE_TTL_SEC = 30.0
_ADB_LIST_LOCK = threading.Lock()
_ADB_LIST_SNAPSHOT: list[P.DeviceManifest] = []
_ADB_LIST_SNAPSHOT_AT: float | None = None
_ADB_LIST_REQUEST = 0
_ADB_LIST_COMMITTED = 0
_ADB_LIST_STATES = {
    "device": "connected", "unauthorized": "unauthorized", "offline": "disconnected",
    **dict.fromkeys(("authorizing", "bootloader", "connecting", "detached", "host", "recovery",
                      "rescue", "sideload", "unknown", "no permissions"), "disconnected"),
}

_NODE_COMMANDS = {
    "node.stop": "stop",
    "node.restart": "restart",
    "node.log_tail": "log_tail",
    "node.sleep": "sleep",
    "node.wake": "wake",
    "node.plugin_install": "plugin_install",
    "node.plugin_remove": "plugin_remove",
    "node.plugin_config": "plugin_config",
    "node.config_export": "config_export",
    "node.config_import": "config_import",
    "node.tools": "tools",
    "node.tool_task_submit": "tool_task_submit",
    "node.tool_task_get": "tool_task_get",
}


def register_node_command(capability_id: str, action: str) -> None:
    """新增节点指令从这里登记，不必改 `_dispatch` 的判定链。

    Nexus 侧不再维护指令白名单：它转发什么这里查什么，查不到就回 FAIL。
    """
    cap = str(capability_id or "").strip()
    name = str(action or "").strip()
    if not cap.startswith("node.") or not name:
        raise ValueError("节点指令必须是 node.<name>")
    _NODE_COMMANDS[cap] = name


def known_node_commands() -> tuple[str, ...]:
    return tuple(sorted(_NODE_COMMANDS))



def _adb_channel_state(dev: P.DeviceManifest) -> str:
    return str(dict(dev.channels or {}).get("adb") or "").strip().lower()


def connected_android_adb_serials(devices: list[P.DeviceManifest]) -> list[str]:
    from mino_scout.runtime.slot import resolve_adb_serial
    out: list[str] = []
    for dev in devices:
        if str(dev.platform or "").lower() != "android":
            continue
        if _adb_channel_state(dev) != "connected":
            continue
        sn = resolve_adb_serial(str(dev.sn or "").strip())
        if sn:
            out.append(sn)
    return out


def serials_adb_just_connected(
    prev: dict[str, P.DeviceManifest],
    now: list[P.DeviceManifest],
) -> list[str]:
    """adb 从非 connected → connected（含重连后出现的新 serial）。"""
    current = {d.sn: d for d in now if str(d.sn or "").strip()}
    serials: list[str] = []
    for sn, dev in current.items():
        if str(dev.platform or "").lower() != "android":
            continue
        if _adb_channel_state(dev) != "connected":
            continue
        old = prev.get(sn)
        if old is None or _adb_channel_state(old) != "connected":
            serials.append(sn)
    return serials


class ScoutCore:
    def __init__(self, executors: dict[str, Executor], *, node_id: str = ""):
        from mino_scout.config import resolve_scout_id

        # scout_id == Register.node_id. One alphanumeric id; do not add a second.
        self.node_id = resolve_scout_id(override=node_id)
        self.scout_id = self.node_id
        self.executors = executors
        self._plugins_ready = False
        self._plugin_warning = ""
        self.router = Router(executors)
        self._started = time.time()
        self._lock = threading.Lock()
        self._active_runs: set[str] = set()
        from mino_scout.tools.update.fixed_update import loaded_build
        self._loaded_build = loaded_build()
        self._update_busy = False
        self._update_io = 0
        self._run_seen: dict[str, float] = {}
        self._asleep = False
        self._sleep_transition = False
        self._shutting_down = False
        self._pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="scout-exec")
        # 已取消的 run。随后到的截图不能再把它写回在途名单，否则休眠会误判还有任务。
        self._cancelled_runs: dict[str, float] = {}
        # Playwright sync API binds to its thread. One shared Web lane maps to
        # exactly one single-worker shard; run/debug/script/v5 never get extra pools.
        from mino_scout.platform.web.web_v5 import WebV5Runtime
        self._web_v5 = WebV5Runtime(terminal_fence=lambda run: self._requests.stopped(run).get("state") == "terminal",
                                    retain_terminal=lambda run, reason: self._requests.stop(run, reason, {}, terminal=True))
        self._pw_shard_count = len(self._web_v5.lanes)
        self._pw_shards = [
            ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"scout-pw-{i}")
            for i in range(self._pw_shard_count)
        ]
        # lane index -> the external claim currently dispatched on that shard.
        # This prevents a timed-out worker and a replacement dispatch from
        # sharing one Playwright thread-local browser.
        self._legacy_lane_busy: dict[int, str] = {}
        self._legacy_cleanup: set[int] = set()
        self._pw_lock = threading.Lock()
        self._pw_worker = threading.local()
        self._adb_ime_last_check: dict[str, float] = {}
        self._adb_ime_facts: dict[str, dict] = {}
        self._device_workload: dict[str, P.DeviceWorkload] = {}
        from mino_scout.runtime.request_guard import RequestGuard
        self._requests = RequestGuard()
        from mino_scout.runtime.execution_binding import BindingGuard
        self.binding_guard = BindingGuard()

    # ---------------- EXECUTE（唯一 dispatch） ----------------

    def execute(self, req: P.Execute) -> EventResult:
        if req.capability_id == "script.submit" or req.capability_id.startswith(("record.", "debug.", "report.", "testing.", "defect.")):
            from mino_scout.server_comm.script_records import dispatch
            return dispatch(self, req)
        # Management messages have no product mode. Bound device execution does.
        if req.execution_contract_version or "execution_mode" in req.device_hint:
            try:
                P.execution_mode(req.device_hint.get("execution_mode"))
            except ValueError:
                return make_event_result(_event_from_execute(req), status=EventStatus.BLOCKED,
                    executor_used="core", started_at=now_iso(), elapsed_ms=0,
                    summary="execution_mode_unsupported", raw_response={"execution": {
                        "execution_started": "no", "phase": "admission",
                        "reason_code": "execution_mode_unsupported"}})
        if req.capability_id in {"script.list", "script.resolve"}:
            return self._list_scripts(req)
        if req.capability_id == "node.source_read":
            from mino_scout.case_sources import dispatch
            return dispatch(self, req)
        if req.capability_id in {"node.update", "update"}:
            return self._fixed_update(req)
        cap = _canonical_cap(req.capability_id)
        with self._lock:
            if self._shutting_down:
                return make_event_result(_event_from_execute(req), status=EventStatus.BLOCKED,
                    executor_used="core", started_at=now_iso(), elapsed_ms=0, summary="节点正在退出",
                    raw_response={"execution": {"execution_started": "no", "reason_code": "scout_shutting_down"}})
            if self._update_busy:
                return make_event_result(_event_from_execute(req), status=EventStatus.BLOCKED,
                    executor_used="core", started_at=now_iso(), elapsed_ms=0,
                    summary="更新安装已开始，节点不再接受设备或 IDE 操作",
                    raw_response={"execution": {"execution_started": "no", "reason_code": "blocked_by_update"}})
            if self._asleep and not (cap.startswith("node.") or cap in {"cancel_run", "write_stop_status", "probe"}):
                return make_event_result(_event_from_execute(req), status=EventStatus.BLOCKED,
                    executor_used="core", started_at=now_iso(), elapsed_ms=0,
                    summary="节点正在休眠",
                    raw_response={"execution": {"execution_started": "no", "reason_code": "scout_asleep"}})
            self._update_io += 1
        try:
            if cap == "script_run":
                return self._run_script(req)
            return self._execute_guarded(req)
        finally:
            with self._lock:
                self._update_io -= 1


    def _update_busy_detail(self, tool_tasks) -> dict[str, Any] | None:
        """Return structured busy reason when Scout cannot accept a fixed update."""
        blockers: list[dict[str, Any]] = []
        if tool_tasks.has_active():
            blockers.append({"reason_code": "tool_task_active", "reason": "插件或工具后台任务正在运行"})
        with self._lock:
            runs = tuple(self._active_runs)
        active_runs = [str(r) for r in runs if self._requests.active(r)]
        if active_runs:
            blockers.append({
                "reason_code": "active_run_in_progress",
                "reason": f"有 {len(active_runs)} 个在途设备请求尚未结束",
                "count": len(active_runs),
                "run_ids": active_runs[:5],
            })
        records = getattr(self, "_script_records", None)
        active_jobs = records.active() if records is not None else []
        if active_jobs:
            debug_ids = sorted(records.active_run_ids(execution_kind="debug")) if hasattr(records, "active_run_ids") else []
            formal_count = max(0, len(active_jobs) - len(debug_ids))
            if debug_ids and formal_count == 0:
                blockers.append({
                    "reason_code": "debug_session_active",
                    "reason": f"有 {len(debug_ids)} 个活跃调试会话尚未关闭",
                    "count": len(debug_ids),
                    "run_ids": debug_ids[:5],
                })
            else:
                blockers.append({
                    "reason_code": "script_record_active",
                    "reason": f"有 {len(active_jobs)} 个脚本执行进程正在运行（调试 {len(debug_ids)}，正式 {formal_count}）",
                    "count": len(active_jobs),
                    "debug_count": len(debug_ids),
                    "formal_count": formal_count,
                    "run_ids": [str(job.get("run_id") or "") for job in active_jobs[:5] if job.get("run_id")],
                })
        capacity = self._web_v5.capacity()
        quarantined = int(capacity.get("lanes_quarantined") or 0)
        lanes_free = int(capacity.get("lanes_free") or 0)
        lanes_total = int(capacity.get("lanes_total") or 0)
        if quarantined:
            blockers.append({
                "reason_code": "web_lane_quarantined",
                "reason": f"有 {quarantined} 条 Web lane 处于安全隔离状态",
                "lanes_quarantined": quarantined,
                "lanes_free": lanes_free,
                "lanes_total": lanes_total,
            })
        elif lanes_free != lanes_total:
            in_use = max(0, lanes_total - lanes_free)
            blockers.append({
                "reason_code": "web_lane_in_use",
                "reason": f"有 {in_use}/{lanes_total} 条 Web lane 仍被占用",
                "lanes_free": lanes_free,
                "lanes_total": lanes_total,
            })
        if not blockers:
            return None
        primary = blockers[0]
        summary = "；".join(str(item["reason"]) for item in blockers)
        return {
            "reason_code": str(primary["reason_code"]),
            "reason": summary,
            "blockers": blockers,
        }

    def _fixed_update(self, req):
        from mino_scout.tools.update import fixed_update as updates
        from mino_scout.plugins import tool_tasks
        params = req.params or {}
        opid = str(params.get("operation_id") or "")
        shutdown = False
        try:
            if params.get("action") == "status":
                data = updates.status(opid, self._loaded_build)
            elif params.get("action") == "fence_unstarted":
                expected = params.get("baseline_process_generation")
                if expected is not None and expected != self.binding_guard.process_generation:
                    raise ValueError("未开始围栏的进程代次不符")
                with self._lock:
                    busy_detail = None
                    if self._update_busy:
                        busy_detail = {"reason_code": "scout_updating", "reason": "已有更新正在准备或等待退出"}
                    elif self._update_io or self._sleep_transition or self._shutting_down:
                        busy_detail = {"reason_code": "update_io_active", "reason": "节点正在执行升级或维护 I/O"}
                if busy_detail is not None:
                    data = {"operation_id": opid, "state": "busy", **busy_detail}
                else:
                    data = updates.fence_unstarted(opid, str(params.get("build_id", "")), running=self._loaded_build,
                                                   original_params=params.get("original_params"))
            else:
                old = updates.read(opid)
                if old:
                    wanted = {"build_id": params.get("build_id", ""), "release_tag": params.get("release_tag", ""), "action": params.get("action", "update"),
                              "rollback_of": params.get("rollback_of", "")}
                    if not updates.matches_submit(old, wanted):
                        raise ValueError("operation_id 参数冲突")
                    data = updates.status(opid, self._loaded_build)
                else:
                    with self._lock:
                        busy_detail = None
                        if self._update_busy:
                            busy_detail = {"reason_code": "scout_updating", "reason": "已有更新正在准备或等待退出"}
                        elif self._update_io or self._sleep_transition or self._shutting_down:
                            busy_detail = {"reason_code": "update_io_active", "reason": "节点正在执行升级或维护 I/O"}
                        if busy_detail is None:
                            self._update_busy = True
                    if busy_detail is not None:
                        data = {"operation_id": opid, "state": "busy", **busy_detail}
                    else:
                        try:
                            # Publish the admission flag before inspecting existing
                            # jobs. Script admission checks it under the same record
                            # lock used to enumerate active workers.
                            busy_detail = self._update_busy_detail(tool_tasks)
                            if busy_detail is not None:
                                data = {"operation_id": opid, "state": "busy", **busy_detail}
                            else:
                                data = updates.submit(opid, str(params.get("build_id", "")),
                                    release_tag=str(params.get("release_tag", "")), action=params.get("action", "update"), rollback_of=params.get("rollback_of", ""), parent_pid=os.getpid())
                                shutdown = data.get("state") == "installing"
                        finally:
                            if not shutdown:
                                with self._lock:
                                    self._update_busy = False
            extra = {"update": data}
            if shutdown:
                extra["_scout_shutdown"] = True
            return make_event_result(_event_from_execute(req), status=EventStatus.PASS, executor_used="core",
                started_at=now_iso(), elapsed_ms=0, summary=data["state"], raw_response=extra)
        except Exception as exc:
            try:
                uncertain = bool(updates.read(opid)) or params.get("action") == "status"
            except Exception:
                uncertain = True
            return make_event_result(_event_from_execute(req), status=EventStatus.FAIL, executor_used="core",
                started_at=now_iso(), elapsed_ms=0, summary="固定版本更新未受理",
                raw_response={"update": {"operation_id": opid, "state": "needs_operator" if uncertain else "failed", "reason": str(exc)[:500]}})


    def _execute_guarded(self, req: P.Execute) -> EventResult:
        if (req.platform == "api" or req.sn == f"api{self.node_id}") and not req.capability_id.startswith(("node.", "plugin.")) and req.capability_id not in {"cancel_run", "write_stop_status", "probe"}:
            return make_event_result(_event_from_execute(req), status=EventStatus.BLOCKED,
                executor_used="api", started_at=now_iso(), elapsed_ms=0, summary="api_ui_forbidden",
                raw_response={"execution": {"execution_started": "no", "phase": "admission",
                    "reason_code": "api_ui_forbidden"}})
        from mino_scout.runtime.secret_redaction import register_inputs, sanitize
        from mino_scout.runtime.request_guard import device_write
        from mino_scout.platform.web.web_v5 import CLEANUP, READS, WRITES
        register_inputs(req.params)
        register_inputs(req.device_hint)
        if req.capability_id == "write_stop_status" and type(req.step_idx) is int and req.step_idx not in {-1, 0}:
            # Administrative recheck: no device I/O, no business result replacement.
            ref = req.params.get("action_ref") or {}
            generation = self.binding_guard.process_generation
            claimed = req.params.get("scout_process_generation")
            shaped = ref.get("run_id") == req.run_id and type(ref.get("step_idx")) is int and ref["step_idx"] > 0
            if shaped and claimed == generation:
                evidence = {**self._requests.stop_evidence(req.run_id, ref["step_idx"], req.sn), "mode": "same_process"}
                if req.params.get("execution_mode") == "v5" and evidence.get("action_present"):
                    # A strict write ran inside a lane worker; stop means that process tree is gone.
                    terminated = evidence.get("worker_active") is False and self._web_v5.close(req.run_id, time.monotonic() + 2)
                    evidence.update(lane_terminated=terminated, stop_confirmed=terminated,
                                    reason_code="lane_process_terminated" if terminated else "lane_quarantined")
            elif shaped and req.params.get("mode") == "retired_generation":
                from mino_scout.runtime.process_retirement import retired_evidence
                evidence = retired_evidence(self._requests, req.run_id, ref["step_idx"], req.sn)
            else:
                evidence = {"stop_confirmed": False, "reason_code": "process_or_action_mismatch"}
            return make_event_result(_event_from_execute(req), status=EventStatus.PASS,
                executor_used="core", started_at=now_iso(), elapsed_ms=0, summary=evidence["reason_code"],
                raw_response={"stop_evidence": {**evidence, "contract": "write_stop.v1",
                    "action_ref": ref, "sn": req.sn, "scout_process_generation": generation}})
        numbered_auxiliary = type(req.step_idx) is int and req.step_idx < -1
        state, ticket = self._requests.begin(req, numbered_auxiliary=numbered_auxiliary)
        if state == "cached":
            return ticket

        def finish(result, **kwargs):
            if req.capability_id == "plugin.gmail.fetch_otp" and "code" in result.raw_response:
                result = result.model_copy(update={"status": EventStatus.BLOCKED,
                    "summary": "otp_result_consumed", "error": "otp_result_consumed",
                    "raw_response": {"reason_code": "otp_result_consumed"}})
            self._requests.finish(req, result, ticket=ticket, numbered_auxiliary=numbered_auxiliary, **kwargs)

        if state != "new":
            # Same-key retry can refer to a write already running. It is not proof
            # that the original action never started; seal uncertainty monotonically.
            duplicate_write = state == "request_inflight" and self._requests.same_write_active(req, ticket)
            raw = {"execution": {"execution_started": "unknown" if duplicate_write or state == "request_receipt_expired" else "no",
                                  "phase": "admission", "reason_code": state},
                   "admission": {"active_requests": self._requests.active_requests(req.run_id)}}
            if duplicate_write:
                stopped = self._requests.stop(req.run_id, "write_inflight_unknown", {"run_id": req.run_id, "step_idx": req.step_idx})
                raw["execution_control"] = {"stop_run": True, "resource_isolated": True,
                                            "stop_confirmed": False, **stopped}
            result = make_event_result(_event_from_execute(req), status=EventStatus.FAIL if req.device_hint.get("execution_mode") == "v5" else EventStatus.BLOCKED,
                executor_used="core", started_at=now_iso(), elapsed_ms=0, summary=state,
                raw_response=raw)
            if duplicate_write:
                finish(result, seal=True, worker_done=False)
            return result
        key = (req.run_id, req.step_idx)
        rejected = self._binding_rejection(req)
        if rejected is not None:
            finish(rejected)
            return rejected
        if req.device_hint.get("execution_mode") == "v5":
            stopped = self._requests.stopped(req.run_id)
            if (stopped and req.capability_id not in CLEANUP | {"probe"}
                    and (req.capability_id not in READS or stopped.get("state") == "terminal")):
                output = {"status": "fail", "data": {"execution": {"execution_started": "no",
                    "phase": "admission", "reason_code": "run_write_stopped"}, "execution_control": stopped}}
            elif req.sn != f"web{self.node_id}" or req.platform != "web":
                output = {"status": "fail", "data": {"execution": {"execution_started": "no",
                    "phase": "admission", "reason_code": "node_pin_mismatch"}}}
            else:
                if req.capability_id in CLEANUP:
                    self._requests.stop(req.run_id, "run_closed", {}, terminal=True)
                output = self._web_v5.execute(req, admit=lambda: self.binding_guard.validate(req))
            raw = output["data"]
            reason = raw.get("execution", {}).get("reason_code", "")
            with self._requests.lock:
                late_stop = self._requests.stopped(req.run_id)
                if late_stop and req.capability_id in WRITES:
                    output["status"] = "fail"
                    reason = late_stop.get("reason_code", "run_write_stopped")
                    raw["execution_control"] = {"stop_run": True, **late_stop}
                if reason and req.capability_id in WRITES:
                    stop = self._requests.stop(req.run_id, reason, {"run_id": req.run_id, "step_idx": req.step_idx})
                    raw["execution_control"] = {"stop_run": True, **stop}
                elif req.capability_id in CLEANUP:
                    self._requests.stop(req.run_id, "run_closed", {}, terminal=True)
                result = make_event_result(_event_from_execute(req), status=EventStatus(output["status"]),
                    executor_used="playwright_v5", started_at=now_iso(), elapsed_ms=0,
                    summary=reason or req.capability_id, error=output.get("error", reason), raw_response=raw)
                finish(result)
            return result

        stopped = self._requests.stopped(req.run_id)
        if stopped and device_write(req.capability_id):
            result = make_event_result(_event_from_execute(req), status=EventStatus.BLOCKED,
                executor_used="core", started_at=now_iso(), elapsed_ms=0,
                summary="当前运行写入已停止，原动作结果未核验",
                raw_response={"execution": {"execution_started": "no", "phase": "admission", "reason_code": "run_write_stopped"},
                              "execution_control": {"stop_run": True, **stopped}})
            finish(result)
            return result
        timeout = float(req.timeout_sec or 0) or 30.0
        on_playwright = _use_playwright_thread(req)
        lane_key = ""
        lane_index: int | None = None
        claim_state = ""
        android_claim = None
        if on_playwright:
            lane_key, lane_index, claim_state, reason = self._claim_legacy_lane(req)
            if reason:
                result = make_event_result(_event_from_execute(req), status=EventStatus.BLOCKED,
                    executor_used="core", started_at=now_iso(), elapsed_ms=0, summary=reason,
                    raw_response={"execution": {"execution_started": "no", "phase": "admission",
                                                "reason_code": reason},
                                  "resource": self._web_v5.capacity()})
                finish(result)
                return result
        pool = self._playwright_executor(lane_index) if on_playwright else self._pool
        retired = threading.Event() if on_playwright else None
        holder: dict[str, int] = {}
        if on_playwright:
            try:
                fut = pool.submit(self._execute_playwright, req, retired, holder,
                                  lane_key, lane_index)
            except Exception:
                if claim_state == "created" and lane_key:
                    self._web_v5.release_external(lane_key)
                raise
        else:
            serial = _android_execute_serial(req, node_id=self.node_id)
            canonical_cap = _canonical_cap(req.capability_id)
            native = (req.platform in {"ios", "mac", "win"}
                      and not canonical_cap.startswith(("node.", "plugin."))
                      and canonical_cap not in {"probe", "cancel_run", "write_stop_status"})
            if serial or native:
                registry = native_activity if native else android_device_activity
                key_sn = native_key(req.platform, req.device_id or req.sn, req.device_hint) if native else serial
                observation_caps = {"screenshot", "hierarchy", "probe_device_state", "get_foreground_app"}
                android_claim = registry.claim(key_sn, observation=canonical_cap in observation_caps)
                if android_claim is None:
                    result = make_event_result(_event_from_execute(req), status=EventStatus.BLOCKED,
                        executor_used="core", started_at=now_iso(), elapsed_ms=0, summary="设备正在使用或已隔离",
                        raw_response={"execution": {"execution_started": "no", "phase": "admission",
                                                     "reason_code": "resource_busy"}})
                    finish(result)
                    return result
                if serial and not native and android_claim.previous is None:
                    from mino_scout.platform.android.u2_broker import BROKER
                    android_claim.backend_state = lambda: BROKER.attempt_state(serial, "")
            try:
                fut = pool.submit(self._execute_body, req)
            except BaseException:
                if android_claim is not None:
                    # ThreadPoolExecutor may have enqueued work before a thread start failed.
                    android_claim.settle(isolated=True)
                raise
        android_write = android_claim is not None and device_write(req.capability_id)
        known_package_outcome = _canonical_cap(req.capability_id) in PACKAGE_WRITES if android_write else False
        # Only actual worker completion releases the in-flight identity. A caller
        # timing out does not prove that the action stopped.
        def completed(future):
            observed = False
            isolate_device = android_write and not future.cancelled()
            try:
                value = future.result()
                if android_claim is not None:
                    canonical = _canonical_cap(req.capability_id)
                    observed = value.status is EventStatus.PASS and bool(
                        value.raw_response.get("image_base64") if canonical == "screenshot" else
                        value.raw_response.get("hierarchy_text") if canonical == "hierarchy" else
                        (isinstance(value.raw_response, dict) and (
                            "apps" in value.raw_response or "foreground_package" in value.raw_response
                            or "package" in value.raw_response or "foreground_source" in value.raw_response
                        )) if canonical == "get_foreground_app" else False)
                    control = value.raw_response.get("execution_control")
                    started = execution_started(value.raw_response)
                    isolate_device = ((isinstance(control, dict) and control.get("resource_isolated") is True)
                                      or (android_write and (started == "unknown" or (started == "yes"
                                          and value.status is not EventStatus.PASS and not known_package_outcome))))
                if ui_write(req.capability_id) and value.status is not EventStatus.PASS and execution_started(value.raw_response) != "no":
                    self._requests.stop(req.run_id, "write_outcome_unknown", {"run_id": req.run_id, "step_idx": req.step_idx})
                finish(value)
                if (on_playwright and value.status is not EventStatus.PASS
                        and ui_write(req.capability_id) and execution_started(value.raw_response) != "no"):
                    self._close_legacy_lane(lane_key, lane_index, settle_claim=True)
            except Exception:
                if on_playwright and lane_key:
                    self._web_v5.quarantine_external(lane_key)
            finally:
                if android_claim is not None:
                    android_claim.worker_finished(isolated=isolate_device, observed=observed)
        fut.add_done_callback(completed)
        caller_isolation = android_write or bool(android_claim and android_claim.previous)
        try:
            result = fut.result(timeout=timeout)
            caller_isolation = False
        except TimeoutError:
            if android_claim is not None and fut.cancel():
                caller_isolation = False  # The queued action did not enter the executor.
            if retired is not None:
                retired.set()
                self._retire_playwright_shard(req, holder.get("ident"), lane_index)
            result = _timeout_result(req, timeout, lane_reset=retired is not None)
            if ui_write(req.capability_id):
                stop = self._requests.stop(req.run_id, "write_timeout_unknown", {"run_id": req.run_id, "step_idx": req.step_idx})
                result.raw_response["execution_control"] = {"stop_run": True, **stop,
                    "stop_confirmed": False, "resource_isolated": True}
            finish(result, seal=True, worker_done=fut.done())
            SLog.w(TAG, f"execute timeout {timeout}s cap={req.capability_id} key={key}")
            return result
        finally:
            if android_claim is not None:
                android_claim.caller_finished(isolated=caller_isolation)
        # Future.result may wake the caller before its completion callback finishes.
        # Publish the same stop/cache state before acknowledging completion.
        if ui_write(req.capability_id) and result.status is not EventStatus.PASS and execution_started(result.raw_response) != "no":
            self._requests.stop(req.run_id, "write_outcome_unknown", {"run_id": req.run_id, "step_idx": req.step_idx})
        finish(result)
        return result

    def _execute_playwright(
        self, req: P.Execute, retired: threading.Event, holder: dict[str, int],
        lane_key: str = "", lane_index: int | None = None,
    ) -> EventResult:
        """Playwright 同步 API 绑在这条线程上。超时后调用方会换一条线程，这里只关自己的浏览器。"""
        from mino_scout.platform.web.playwright_hub import get_hub

        holder["ident"] = threading.get_ident()
        get_hub().note_lane(str(req.run_id or ""))
        previous_run = getattr(self._pw_worker, "run_id", None)
        previous_lane = getattr(self._pw_worker, "lane_index", None)
        self._pw_worker.run_id = str(req.run_id or "")
        self._pw_worker.lane_index = lane_index
        if lane_index is not None:
            with self._pw_lock:
                self._legacy_lane_busy[lane_index] = lane_key
        try:
            return self._execute_body(req)
        finally:
            close_lane = bool(
                retired.is_set()
                or not str(req.run_id or "").strip()
                or self._requests.stopped(req.run_id).get("state") == "terminal"
            )
            if close_lane:
                self._close_legacy_lane(lane_key, lane_index, settle_claim=True)
            self._pw_worker.run_id = previous_run
            self._pw_worker.lane_index = previous_lane
            if lane_index is not None:
                with self._pw_lock:
                    if self._legacy_lane_busy.get(lane_index) == lane_key:
                        self._legacy_lane_busy.pop(lane_index, None)

    def _retire_playwright_shard(self, req: P.Execute, owner: int | None,
                                 lane_index: int | None) -> None:
        """Invalidate the page generation without creating a second capacity lane."""
        from mino_scout.platform.web.playwright_hub import get_hub

        rid = str(req.run_id or "").strip()
        if owner:
            get_hub().retire_owner(int(owner))
        else:
            get_hub().retire_lane(rid)
        SLog.w(
            TAG,
            f"playwright lane {lane_index} 超时后作废旧页面 run={rid or '-'} cap={req.capability_id}",
        )

    def _playwright_executor(self, lane_index: int | None) -> ThreadPoolExecutor:
        with self._pw_lock:
            n = len(self._pw_shards) or 1
            idx = int(lane_index) if lane_index is not None else 0
            if idx < 0 or idx >= n:
                raise ValueError("lane_index_invalid")
            return self._pw_shards[idx]

    def _claim_legacy_lane(self, req: P.Execute) -> tuple[str, int | None, str, str]:
        """Claim the shared Web lane used by legacy run/debug/script execution."""
        lane_key = str(req.run_id or "").strip() or f"adhoc:{uuid.uuid4().hex}"
        claim_state = self._web_v5.claim_external_state(
            lane_key, run_id=req.run_id, kind="legacy")
        if claim_state == "quarantined":
            return lane_key, None, claim_state, "lane_quarantined"
        if claim_state != "created" and claim_state != "reused":
            return lane_key, None, claim_state, "resource_busy"
        lane_index = self._web_v5.lane_index(lane_key)
        if lane_index is None:
            if claim_state == "created":
                self._web_v5.release_external(lane_key)
            return lane_key, None, claim_state, "lane_index_unavailable"
        return lane_key, lane_index, claim_state, ""

    def _close_legacy_lane(self, lane_key: str, lane_index: int | None, *,
                           settle_claim: bool) -> None:
        """Close a legacy lane on its owning Playwright thread, then settle claim."""
        if not lane_key or lane_index is None:
            return
        with self._pw_lock:
            if lane_index in self._legacy_cleanup:
                return
            self._legacy_cleanup.add(lane_index)
            shard = self._pw_shards[lane_index]
        closed = False
        try:
            if getattr(self._pw_worker, "lane_index", None) == lane_index:
                closed = _stop_playwright_hub()
            else:
                closed = bool(shard.submit(_stop_playwright_hub).result(timeout=12.0))
        except Exception as exc:
            SLog.w(TAG, f"playwright lane {lane_index} 关闭失败: {exc}")
            closed = False
        finally:
            with self._pw_lock:
                self._legacy_cleanup.discard(lane_index)
        if not settle_claim:
            return
        if closed:
            self._web_v5.release_external(lane_key)
        else:
            self._web_v5.quarantine_external(lane_key)

    def _execute_body(self, req: P.Execute) -> EventResult:
        token_run = current_run_id.set(req.run_id)
        token_step = current_step_idx.set(req.step_idx)
        if req.run_id:
            self._remember_run(req.run_id)
        wl_sn = ""
        if req.run_id and req.step_idx >= 0:
            cap_preview = _canonical_cap(req.capability_id)
            if cap_preview not in _NODE_COMMANDS and not cap_preview.startswith("node."):
                wl_sn = str(req.sn or req.device_id or "").strip()
                if wl_sn:
                    with self._lock:
                        self._device_workload[wl_sn] = P.DeviceWorkload(
                            sn=wl_sn,
                            run_id=req.run_id,
                            step_idx=req.step_idx,
                            capability_id=cap_preview,
                        )
        try:
            serial = _android_execute_serial(req, node_id=self.node_id)
            with android_ime_activity.use(serial) as admitted:
                if not admitted:
                    return make_event_result(_event_from_execute(req), status=EventStatus.BLOCKED,
                        executor_used="core", started_at=now_iso(), elapsed_ms=0,
                        summary="Android 输入法维护进行中",
                        raw_response={"execution": {"execution_started": "no", "phase": "admission",
                                                     "reason_code": "resource_busy"}})
                return self._dispatch(req)
        except Exception as exc:
            SLog.e(TAG, f"execute 内部异常 cap={req.capability_id}: {type(exc).__name__}")
            return make_event_result(
                _event_from_execute(req),
                status=EventStatus.FAIL,
                executor_used="core",
                started_at=now_iso(),
                elapsed_ms=0,
                summary=f"scout 内部错误：{type(exc).__name__}",
                error=f"{type(exc).__name__}: {exc}",
            )
        finally:
            if wl_sn:
                with self._lock:
                    cur = self._device_workload.get(wl_sn)
                    if (
                        cur is not None
                        and cur.run_id == req.run_id
                        and cur.step_idx == req.step_idx
                    ):
                        self._device_workload.pop(wl_sn, None)
            current_run_id.reset(token_run)
            current_step_idx.reset(token_step)

    def _binding_rejection(self, req: P.Execute):
        reason = self.binding_guard.validate(req)
        if not reason:
            return None
        return make_event_result(_event_from_execute(req), status=EventStatus.BLOCKED,
            executor_used="core", started_at=now_iso(), elapsed_ms=0, summary=reason,
            raw_response={"execution": {"execution_started": "no", "phase": "binding", "reason_code": reason},
                "execution_binding": {"binding_id": req.binding_id, "binding_revision": req.binding_revision,
                    "operation_ref": req.operation_ref}})

    def _run_script(self, req: P.Execute) -> EventResult:
        if getattr(self, "_script_records", None) is not None:
            from mino_scout.server_comm.script_records import run_legacy
            return run_legacy(self, req)
        from mino_scout.server_comm import script_dispatch

        stop = threading.Event()
        try:
            web_script = script_dispatch._payload(req).platform == "web"
        except ValueError:
            return script_dispatch.accept(self, req, stop)
        if web_script:
            timeout = float(req.timeout_sec or 0) or 30.0
            lane_key, lane_index, claim_state, reason = self._claim_legacy_lane(req)
            if reason:
                from mino_scout.executors.base import make_event_result, now_iso
                from mino_scout.schemas import EventStatus
                return make_event_result(_event_from_execute(req), status=EventStatus.BLOCKED,
                    executor_used="core", started_at=now_iso(), elapsed_ms=0, summary=reason,
                    raw_response={"execution": {"execution_started": "no", "phase": "admission",
                                                "reason_code": reason}})
            try:
                future = self._playwright_executor(lane_index).submit(
                    self._execute_script_lane, req, stop, lane_key, lane_index
                )
            except Exception:
                if claim_state == "created":
                    self._web_v5.release_external(lane_key)
                raise
            try:
                return future.result(timeout=timeout)
            except TimeoutError:
                stop.set()
                return script_dispatch.timeout_result(req)
        return script_dispatch.accept(self, req, stop)

    def _execute_script_lane(self, req: P.Execute, stop: threading.Event, lane_key: str,
                             lane_index: int):
        from mino_scout.server_comm import script_dispatch
        previous_lane = getattr(self._pw_worker, "lane_index", None)
        self._pw_worker.lane_index = lane_index
        with self._pw_lock:
            self._legacy_lane_busy[lane_index] = lane_key
        try:
            return script_dispatch.accept(self, req, stop)
        finally:
            self._close_legacy_lane(lane_key, lane_index, settle_claim=True)
            self._pw_worker.lane_index = previous_lane
            with self._pw_lock:
                if self._legacy_lane_busy.get(lane_index) == lane_key:
                    self._legacy_lane_busy.pop(lane_index, None)

    def _list_scripts(self, req: P.Execute):
        import shutil
        from mino_scout.executors.base import make_event_result, now_iso
        from mino_scout.runtime import script_repo
        from mino_scout.schemas import EventStatus, PlanEvent

        params = dict(req.params or {})
        root = None
        try:
            rid = str(params.get("requirement_id") or "").strip()
            if req.capability_id == 'script.resolve':
                sha = script_repo.resolve_revision(str(params.get('repo_url') or ''), str(params.get('branch') or ''), str(params.get('revision') or ''))
                event = PlanEvent(seq=0, capability_id='script.resolve', params={})
                return make_event_result(event, status=EventStatus.PASS, executor_used='script', started_at=now_iso(),
                    elapsed_ms=0, summary='脚本提交已解析', raw_response={'script_revision': sha})
            root, sha = script_repo.checkout(str(params.get('repo_url') or ''), str(params.get('branch') or ''), str(params.get('revision') or ''))
            cases = script_repo.list_requirement(root, rid)
            event = PlanEvent(seq=0, capability_id="script.list", params={})
            return make_event_result(
                event, status=EventStatus.PASS, executor_used="script", started_at=now_iso(), elapsed_ms=0,
                summary=f"{len(cases)} 个脚本",
                raw_response={"script_list": {"requirement_id": rid, "revision": sha, "cases": cases}},
            )
        except ValueError as exc:
            event = PlanEvent(seq=0, capability_id="script.list", params={})
            return make_event_result(
                event, status=EventStatus.DECLINED, executor_used="script", started_at=now_iso(), elapsed_ms=0,
                summary=str(exc)[:300], error=str(exc)[:300],
            )
        except Exception as exc:
            event = PlanEvent(seq=0, capability_id="script.list", params={})
            return make_event_result(
                event, status=EventStatus.FAIL, executor_used="script", started_at=now_iso(), elapsed_ms=0,
                summary=f"列出脚本失败：{type(exc).__name__}", error=f"{type(exc).__name__}: {exc}"[:400],
            )
        finally:
            if root is not None:
                shutil.rmtree(root, ignore_errors=True)

    def _dispatch(self, req: P.Execute) -> EventResult:
        # Recheck after the executor queue, immediately before native dispatch.
        rejected = self._binding_rejection(req)
        if rejected is not None:
            return rejected
        cap = _canonical_cap(req.capability_id)
        req = replace(req, capability_id=cap)
        if cap in FRAMEWORK_CONFIGS and (stopped := self._requests.stopped(req.run_id)):
            return make_event_result(_event_from_execute(req), status=EventStatus.BLOCKED,
                executor_used="core", started_at=now_iso(), elapsed_ms=0, summary="run_write_stopped",
                raw_response={"execution": {"execution_started": "no", "phase": "admission",
                                             "reason_code": "run_write_stopped"},
                              "execution_control": {"stop_run": True, **stopped}})

        if cap == "cancel_run":
            return self._dispatch_cancel(req)
        if cap.startswith("plugin."):
            from mino_scout.plugins.service import handle_plugin_cap

            return handle_plugin_cap(self, req, cap)
        if cap.startswith("node."):
            if cap in _NODE_COMMANDS:
                return self._dispatch_node(req, cap)
            cmd = cap.split(".", 1)[-1] or cap
            msg = f"不支持的节点指令 {cmd}"
            return make_event_result(
                _event_from_execute(req),
                status=EventStatus.FAIL,
                executor_used="core",
                started_at=now_iso(),
                elapsed_ms=0,
                summary=msg,
                error=msg,
                raw_response={"command": cmd},
            )
        if req.platform in {"mac", "win"} or req.sn.startswith(("mac:", "win:")):
            import platform
            from mino_scout.runtime.platform_contract import native_request_platform
            try:
                native_request_platform({"platform": req.platform, "sn": req.sn, "device_hint": req.device_hint},
                                        node_id=self.node_id, host_system=platform.system())
            except ValueError as exc:
                return make_event_result(_event_from_execute(req), status=EventStatus.BLOCKED, executor_used="core",
                    started_at=now_iso(), elapsed_ms=0, error=str(exc), summary="原生平台或设备身份不匹配",
                    raw_response={"execution": {"execution_started": "no", "phase": "resolve", "reason_code": "native_identity_conflict"}})
        if cap == "probe":
            return self._dispatch_probe(req)
        if cap == "screenshot":
            return self._dispatch_screenshot(req)
        if cap == "hierarchy":
            return self._dispatch_hierarchy(req)

        try:
            device = _device_from_execute(req, node_id=self.node_id)
        except ValueError as exc:
            return make_event_result(_event_from_execute(req), status=EventStatus.BLOCKED, executor_used="core",
                started_at=now_iso(), elapsed_ms=0, error=str(exc), summary="执行平台合同无效",
                raw_response={"execution":{"execution_started":"no","phase":"admission","reason_code":"platform_contract_invalid"}})
        event = _event_from_execute(req)
        return self.router.dispatch(
            event,
            device,
            run_id=req.run_id,
            step_idx=req.step_idx,
            shared={"write_stopped": lambda: self._requests.stopped(req.run_id)},
        )

    def _dispatch_cancel(self, req: P.Execute) -> EventResult:
        self.cancel_run(req.run_id)
        return make_event_result(
            _event_from_execute(req),
            status=EventStatus.PASS,
            executor_used="core",
            started_at=now_iso(),
            elapsed_ms=0,
            summary="已阻止 run 的后续写动作；底层停止需独立确认",
            raw_response={"execution": {"execution_started": "no", "phase": "cancel", "reason_code": "task_cancelled"},
                          "executor_stopped": False, "stop_confirmation_required": True},
        )

    def _dispatch_node(self, req: P.Execute, cap: str) -> EventResult:
        cmd = _NODE_COMMANDS[cap]
        event = _event_from_execute(req)
        started = now_iso()
        if cmd == "sleep":
            ok, summary = self.enter_sleep()
            return make_event_result(
                event,
                status=EventStatus.PASS if ok else EventStatus.FAIL,
                executor_used="core",
                started_at=started,
                elapsed_ms=0,
                summary=summary,
                error="" if ok else summary,
                raw_response={"command": cmd, "mode": "asleep" if ok else "running"},
            )
        if cmd == "wake":
            ok, summary = self.enter_wake()
            return make_event_result(
                event,
                status=EventStatus.PASS if ok else EventStatus.FAIL,
                executor_used="core",
                started_at=started,
                elapsed_ms=0,
                summary=summary,
                error="" if ok else summary,
                raw_response={"command": cmd, "mode": self.host_mode()},
            )
        if cmd in ("tools", "tool_task_submit", "tool_task_get"):
            from mino_scout.plugins.tools import handle
            return handle(self, req, cmd, event, started)
        if cmd in ("config_export", "config_import"):
            from mino_scout.plugins.transfer import handle
            return handle(self, req, cmd, event, started)
        if cmd in ("plugin_install", "plugin_remove", "plugin_config"):
            from mino_scout.plugins.service import handle_node_plugin

            return handle_node_plugin(self, req, cmd, event, started)
        if cmd == "log_tail":
            from mino_scout.tools.keep_alive.local_logs import tail_logs

            lines = int((req.params or {}).get("lines") or 200)
            body = tail_logs(lines=lines)
            summary = f"日志 tail（stdout {len(body.get('files', {}).get('stdout', {}).get('tail') or [])} 行）"
            return make_event_result(
                event,
                status=EventStatus.PASS,
                executor_used="core",
                started_at=started,
                elapsed_ms=0,
                summary=summary,
                raw_response={"command": cmd, "logs": body},
            )
        extra: dict[str, Any] = {"command": cmd, "_scout_shutdown": True}
        if cmd == "restart":
            extra["_scout_reexec"] = True
        return make_event_result(
            event, status=EventStatus.PASS, executor_used="core",
            started_at=started, elapsed_ms=0, summary=f"已接受 {cmd}",
            raw_response=extra,
        )

    def _dispatch_probe(self, req: P.Execute) -> EventResult:
        t0 = time.time()
        execs, devices = self.manifest()
        sn = str(req.sn or req.device_id or "").strip()
        channels: dict[str, str] = {}
        for d in devices:
            if d.sn == sn:
                channels = dict(d.channels)
                break
        elapsed = int((time.time() - t0) * 1000)
        summary = f"probe {sn}: {channels or '未发现该设备'}"
        payload = {
            "channels": channels,
            "contracts": __import__("mino_scout.platform.web.web_v5", fromlist=["CONTRACTS"]).CONTRACTS,
            "executors": {e.id: e.available for e in execs},
            "extra": {"channels": channels, "executors": {e.id: e.available for e in execs}},
        }
        return make_event_result(
            _event_from_execute(req),
            status=EventStatus.PASS,
            executor_used="core",
            started_at=now_iso(),
            elapsed_ms=elapsed,
            summary=summary,
            raw_response=payload,
        )

    def _dispatch_screenshot(self, req: P.Execute) -> EventResult:
        device = _device_from_execute(req, node_id=self.node_id)
        params = dict(req.params or {})
        ratio = params.get("compress_ratio")
        compress = float(ratio if ratio is not None else (1.0 if device.platform in {"mac", "win"} else 2.0))
        shot = SCREEN.capture(
            device,
            timeout_sec=float(req.timeout_sec or 15.0),
            compress_ratio=compress,
            screenshot_params=params,
        )
        try:
            status, fields = _screen_to_result(shot)
            return make_event_result(
                _event_from_execute(req),
                status=status,
                executor_used=str(fields.get("source") or "screen"),
                started_at=now_iso(),
                elapsed_ms=int(fields.get("elapsed_ms") or 0),
                summary=str(fields.get("summary") or ""),
                error=str(fields.get("error") or ""),
                raw_response=fields,
            )
        finally:
            SCREEN.cleanup(shot)

    def _dispatch_hierarchy(self, req: P.Execute) -> EventResult:
        device = _device_from_execute(req, node_id=self.node_id)
        status, fields = self._hierarchy_fields(
            device,
            run_id=str(req.run_id or ""),
            hierarchy_params=dict(req.params or {}),
        )
        extra = dict(fields.get("extra") or {})
        raw = dict(fields)
        if extra:
            raw.update(extra)
        return make_event_result(
            _event_from_execute(req),
            status=status,
            executor_used=str(fields.get("source") or "core"),
            started_at=now_iso(),
            elapsed_ms=int(fields.get("elapsed_ms") or 0),
            summary=str(fields.get("summary") or ""),
            error=str(fields.get("error") or ""),
            raw_response=raw,
        )

    def observe(
        self,
        *,
        run_id: str,
        sn: str,
        kind: str = "screenshot",
        prefer: Optional[list[str]] = None,
        force_fresh: bool = True,
        timeout_sec: float = 15.0,
        compress_ratio: float = 2.0,
        device_id: str = "",
        platform: str = "",
    ) -> tuple[EventStatus, dict[str, Any]]:
        """本地薄包装。内部转 Execute，未编号只读按能力和设备隔离。

        `prefer` 只接受一个 executor；留空时按 sn 的平台取唯一通道。
        """
        cap = P.OBSERVE_CAPS.get(kind, kind)
        from mino_scout.platform.web.playwright_hub import is_web_slot
        if platform:
            dev_platform = _normalize_platform(platform)
        elif is_web_slot(sn):
            dev_platform = "web"
        elif str(sn).startswith("mac:"):
            dev_platform = "mac"
        elif str(sn).startswith("win:"):
            dev_platform = "win"
        else:
            dev_platform = "android"
        device = DeviceRef(sn=sn, platform=dev_platform, adb_serial=_adb_serial_guess(sn))
        order = list(prefer or []) or sorted(device.compatible_executors)[:1]
        ev = self.execute(
            P.Execute(
                run_id=run_id,
                step_idx=-1,
                sn=sn,
                capability_id=cap,
                params={"force_fresh": force_fresh, "compress_ratio": compress_ratio},
                executor_order=order,
                timeout_sec=float(timeout_sec or 15.0),
                device_id=device_id or sn,
                platform=platform,
            )
        )
        return ev.status, _event_result_to_observe_fields(ev)

    def _hierarchy_fields(
        self,
        device: DeviceRef,
        *,
        run_id: str = "",
        hierarchy_params: dict[str, Any] | None = None,
    ) -> tuple[EventStatus, dict[str, Any]]:
        from mino_scout.platform.android import hierarchy as H

        if device.is_web:
            from mino_scout.platform.web.dom_hierarchy import dump_dom_nodes

            extra_identity = dict(getattr(device, "extra", {}) or {})
            dump = dump_dom_nodes(
                sn=str(device.sn or ""),
                run_id=str(run_id or ""),
                params=dict(hierarchy_params or {}),
                actor=str(extra_identity.get("actor") or ""),
                context_id=str(extra_identity.get("context_id") or ""),
                page_id=str(extra_identity.get("page_id") or ""),
            )
            if not dump.ok:
                return EventStatus.FAIL, {
                    "error": dump.error or "web DOM 采集失败",
                    "source": "playwright",
                }
            nodes = list(dump.nodes or [])
            extra: dict[str, Any] = {"nodes": nodes, "observation": dict(dump.observation or {})}
            if isinstance(dump.web_focus, dict) and dump.web_focus:
                extra["web_focus"] = dump.web_focus
            if dump.aria_snapshot:
                extra["aria_snapshot"] = dump.aria_snapshot
            if dump.tabs:
                extra["tabs"] = dump.tabs
            return EventStatus.PASS, {
                "source": "playwright",
                "hierarchy_format": "accessibility_json",
                "summary": f"DOM 层级 {len(nodes)} 节点",
                "extra": extra,
                "nodes": nodes,
                "web_focus": dump.web_focus or {},
                "aria_snapshot": dump.aria_snapshot or "",
                "observation": dict(dump.observation or {}),
                "tabs": dump.tabs or [],
                "elapsed_ms": int(dump.elapsed_ms or 0),
            }
        if str(device.platform or "") == "ios":
            from mino_scout.platform.ios.wda_session import WdaError, client_for

            try:
                xml = client_for(device.udid or device.sn).source()
            except WdaError as exc:
                return EventStatus.FAIL, {"error": str(exc), "source": "ios_wda"}
            return EventStatus.PASS, {
                "source": "ios_wda",
                "hierarchy_text": xml,
                "summary": "已读取 iOS 界面结构",
                "extra": {"hierarchy_text": xml, "text": xml[:4000]},
            }
        if str(device.platform or "") in {"mac", "win"}:
            from mino_scout.executors.desktop import DesktopUnavailable, get_desktop_runtime

            mac_host = str(device.platform or "") == "mac"
            if mac_host:
                from mino_scout.platform.mac.actions import hierarchy as read_tree
            else:
                from mino_scout.platform.win.actions import hierarchy as read_tree
            try:
                return EventStatus.PASS, read_tree(get_desktop_runtime(), dict(device.extra or {}), str((device.extra or {}).get("run_id") or ""))
            except DesktopUnavailable as exc:
                return EventStatus.FAIL, {"error": str(exc), "source": "mac" if mac_host else "win"}
        if not device.adb_serial:
            return EventStatus.FAIL, {
                "error": "hierarchy 需要 adb 通道（iOS 走 WDA，Web 走 DOM，桌面走 AX/UIA）",
                "source": "adb",
            }
        dump = H.dump_ui_nodes(device.adb_serial, force_fresh=True)
        if not dump.ok:
            reason = dump.failure_code or "android_uiautomation_invalid_dump"
            return EventStatus.FAIL, {"error": dump.error, "source": "adb", "reason_code": reason,
                                      "execution": {"execution_started": "no", "phase": "executor",
                                                    "reason_code": reason, "source": "android.uiautomation"}}
        import uuid
        semantic = [n for n in dump.nodes if n.visible and n.area > 0 and
                    (n.text or n.content_desc or n.resource_id or n.hint or n.clickable or n.editable or n.checkable)]
        nodes = [n.to_brief() for n in semantic[:320]]
        observation = {"version": 1, "snapshot_id": "native:" + uuid.uuid4().hex,
                       "source": "adb", "scope": "visible_tree", "node_count": len(nodes),
                       "node_limit": 320, "truncated": len(semantic) > 320,
                       "missing": ["node_limit"] if len(semantic) > 320 else []}
        return EventStatus.PASS, {
            "source": "adb",
            "summary": f"UI 层级 {len(dump)} 节点",
            "extra": {"nodes": nodes, "observation": observation},
            "nodes": nodes,
            "observation": observation,
            "elapsed_ms": getattr(dump, "elapsed_ms", 0),
        }

    # ---------------- PROBE / manifest ----------------

    def manifest(self) -> tuple[list[P.ExecutorManifest], list[P.DeviceManifest]]:
        """探一遍本机，产出 REGISTER 要上报的东西。

        **provides 由各 executor 自报**，core 不硬编码能力表 —— 加一个 executor
        不该回来改这里（docs/EXECUTORS.md §4）。
        """
        return self.executor_manifest(), self.discover_devices()

    def executor_manifest(self) -> list[P.ExecutorManifest]:
        """Full current executor snapshot; no duplicate device discovery."""
        execs: list[P.ExecutorManifest] = []
        for ex_id, ex in sorted(self.executors.items()):
            try:
                available, provides, reason = _probe_executor(ex_id, ex)
            except Exception as exc:
                available, provides, reason = False, [], f"probe 抛异常: {exc!r}"
            execs.append(
                P.ExecutorManifest(
                    id=ex_id, available=available,
                    provides=list(provides) if available else [],
                    reason="" if available else reason,
                )
            )
        from mino_scout.plugins.service import executor_manifest as plugin_executor_manifest
        execs.append(plugin_executor_manifest(ready=self._plugins_ready))
        return execs

    def discover_devices(self) -> list[P.DeviceManifest]:
        """只重探设备，不重跑 executor probe。心跳热插拔走这里。"""
        return _discover_devices(self.executors, scout_id=self.node_id)

    def ensure_android_adb_keyboard_on_startup(self) -> list[dict[str, Any]]:
        """启动时只读检查已连接 Android 设备的默认输入法。"""
        if "adb" not in self.executors:
            return []
        serials = connected_android_adb_serials(self.discover_devices())
        return self.ensure_adb_keyboard_for_serials(serials, reason="startup")

    def ensure_adb_keyboard_for_serials(
        self,
        serials: list[str],
        *,
        reason: str = "",
        repair_idle: bool = False,
        min_interval_sec: float = 0.0,
    ) -> list[dict[str, Any]]:
        from mino_scout.platform.android.adb_ime import (
            ADB_KEYBOARD_IME_ID, ADB_KEYBOARD_PACKAGE, current_default_ime, ensure_adb_keyboard, package_installed,
        )

        if "adb" not in self.executors:
            return []
        outcomes: list[dict[str, Any]] = []
        tag = f"{reason} " if reason else ""
        for serial in serials:
            sid = str(serial or "").strip()
            if not sid:
                continue
            # A read-only probe may race admission; the repair path may not.
            with (android_ime_activity.maintain(sid) if repair_idle
                  else nullcontext(android_ime_activity.idle(sid))) as admitted:
                if not admitted:
                    continue
                now = time.monotonic()
                with self._lock:
                    last = self._adb_ime_last_check.get(sid)
                    if last is not None and now - last < min_interval_sec:
                        continue
                    self._adb_ime_last_check[sid] = now
                try:
                    current = current_default_ime(sid)
                    if current == ADB_KEYBOARD_IME_ID:
                        outcome = {"ok": True, "serial": sid, "state": "installed", "drift_detected": False}
                    elif repair_idle:
                        outcome = ensure_adb_keyboard(sid)
                    else:
                        installed = package_installed(sid, ADB_KEYBOARD_PACKAGE)
                        outcome = {"ok": bool(current), "serial": sid, "read_only": True,
                                   "state": "installed" if installed else "missing" if current else "unknown",
                                   "drift_detected": bool(current), "error": "" if current else "无法确认设备默认输入法"}
                except Exception as exc:
                    outcome = {"ok": False, "serial": sid, "state": "unknown", "error": type(exc).__name__}
                state = outcome.get("state") or (
                    "installed" if outcome.get("ok") else
                    "missing" if outcome.get("step") in ("download", "verify_install")
                    or str(outcome.get("error") or "").startswith("设备未安装") else "unknown"
                )
                with self._lock:
                    self._adb_ime_facts[sid] = {"state": state, "checked_at": time.time()}
                outcomes.append(outcome)
                if not outcome.get("ok"):
                    SLog.w(TAG, f"{tag}输入法检查 {sid}: {outcome.get('error')}")
                elif outcome.get("drift_detected"):
                    SLog.i(TAG, f"{tag}检测到 {sid} 默认输入法漂移（未修改）")
        return outcomes

    def ensure_adb_keyboard_drift_check(
        self, devices: list[P.DeviceManifest], *, repair_idle: bool = False,
    ) -> list[dict[str, Any]]:
        """有节流的检查；启用修复的调用者必须拥有本地设备调度。"""
        return self.ensure_adb_keyboard_for_serials(
            connected_android_adb_serials(devices), reason="drift", repair_idle=repair_idle,
            min_interval_sec=_ADB_IME_DRIFT_CHECK_SEC,
        )

    # ---------------- CANCEL ----------------

    def cancel_run(self, run_id: str) -> None:
        """标记该 run 不再继续，并释放它占的资源。

        协议 §4.8：语义是"不再继续"，**不是回滚** —— 已经发给设备的动作撤不回来。
        幂等记录由 RequestGuard 持有；这里只做停止闩 + 资源释放，不替它清缓存。
        """
        records = getattr(self, "_script_records", None)
        if records:
            records.cancel_run(run_id)
        self._requests.stop(run_id, "task_cancelled", {}, terminal=True)
        rid = str(run_id or "").strip()
        lane_index = self._web_v5.lane_index(rid) if rid else None
        lane_kind = self._web_v5.external_kind(rid) if rid else ""
        if self._requests.active(run_id):
            # 2026-10-23：Nexus 已宣告该 run 结束，但底层请求可能仍挂在旧 future 上。
            # 以前这里直接 return，run 会一直留在 _active_runs，节点永久 busy，
            # 之后所有 restart/execute 都被「有活动测试」挡住（实测卡了 20 分钟以上）。
            # 停止语义是「不再继续」，不是回滚；因此这里照旧保留资源告警，但必须摘掉在途标记。
            SLog.w(TAG, f"cancel run={run_id}：仍有底层动作运行，停止未确认，保留资源")
            with self._lock:
                self._active_runs.discard(run_id)
                self._run_seen.pop(run_id, None)
            from mino_scout.executors.desktop import get_desktop_runtime
            get_desktop_runtime().cancel(run_id)
            return
        if lane_kind == "legacy":
            self._close_legacy_lane(rid, lane_index, settle_claim=True)
        elif lane_kind != "script":
            # v5 owns its process and can provide a stop receipt directly.
            self._web_v5.close(run_id, time.monotonic() + 2)
        with self._lock:
            self._active_runs.discard(run_id)
            self._run_seen.pop(run_id, None)
            if run_id:
                self._cancelled_runs[str(run_id)] = time.time()
        SLog.i(TAG, f"cancel run={run_id}")
        from mino_scout.executors.desktop import get_desktop_runtime
        get_desktop_runtime().cancel(run_id)
        return

    def shutdown(self) -> None:
        """进程退出：必须在 playwright 那条线程上停 Chromium。

        Hub 用 thread-local，主线程调 shutdown_thread 关不到浏览器，
        进程一死就会刷 TargetClosedError。
        """
        with self._lock:
            if self._shutting_down:
                return
            self._shutting_down = True
        records = getattr(self, "_script_records", None)
        if records:
            records.close()
        for lane in list(self._web_v5.lanes):
            if lane["run"] and not lane["external"]:
                self._web_v5.close(lane["run"], time.monotonic() + 2)
        lane_results: dict[int, bool] = {}
        try:
            with self._pw_lock:
                futures = [shard.submit(_stop_playwright_hub) for shard in self._pw_shards]
            deadline = time.monotonic() + 8
            for idx, future in enumerate(futures):
                try:
                    lane_results[idx] = bool(future.result(timeout=max(0, deadline - time.monotonic())))
                except Exception as exc:
                    lane_results[idx] = False
                    SLog.w(TAG, f"playwright lane {idx} 退出清理: {exc}")
        except Exception as exc:
            SLog.w(TAG, f"playwright 退出清理: {exc}")
        for idx, lane in enumerate(list(self._web_v5.lanes)):
            key = str(lane.get("run") or "")
            if not key or not lane.get("external"):
                continue
            if lane.get("external_kind") == "legacy":
                if lane_results.get(idx) is True:
                    self._web_v5.release_external(key)
                else:
                    self._web_v5.quarantine_external(key)
            # script lanes are settled by ScriptRecords after its worker receipt.
        with self._pw_lock:
            for shard in self._pw_shards:
                shard.shutdown(wait=False, cancel_futures=True)
        self._pool.shutdown(wait=False, cancel_futures=True)
        if "ios_wda" in self.executors:
            from mino_scout.platform.ios.wda_reach import stop_iproxy
            stop_iproxy()
        from mino_scout.executors.desktop import get_desktop_runtime
        get_desktop_runtime().shutdown()

    # ---------------- 状态 ----------------

    def host_mode(self) -> str:
        with self._lock:
            return "asleep" if self._asleep else "running"

    def enter_sleep(self) -> tuple[bool, str]:
        """放开睡眠抑制并关掉 Chromium。进程和心跳留着，网页才能再唤醒。"""
        records = getattr(self, "_script_records", None)
        with records.lock if records is not None else nullcontext(), self._lock:
            if self._asleep:
                return True, "已休眠"
            if (self._update_busy or self._shutting_down or self._update_io > 1 or self._active_runs
                    or (records is not None and (records.active() or records._admitting))
                    or self._web_v5.has_active_claim()):
                return False, "有任务在跑，先停任务再休眠"
            self._asleep = True
            self._sleep_transition = True
        try:
            from mino_scout.tools.keep_alive.power import HOLDER_NEXUS, get_guard
            get_guard().release(HOLDER_NEXUS)
            threading.Thread(
                target=self._close_browsers_for_sleep,
                name="scout-sleep-browser",
                daemon=True,
            ).start()
        except Exception:
            with self._lock:
                self._asleep = False
                self._sleep_transition = False
            raise
        return True, "已休眠"

    def _close_browsers_for_sleep(self) -> None:
        """关浏览器不堵住这条指令。堵住的话网页要等关完才改状态，心跳也会显得断了。"""
        try:
            with self._pw_lock:
                futures = [shard.submit(_stop_playwright_hub) for shard in self._pw_shards]
            deadline = time.monotonic() + 8
            for future in futures:
                future.result(timeout=max(0, deadline - time.monotonic()))
        except Exception as exc:
            SLog.w(TAG, f"休眠时关闭浏览器: {exc}")
        finally:
            with self._lock:
                self._sleep_transition = False

    def enter_wake(self) -> tuple[bool, str]:
        """重新抑制睡眠。浏览器等下一次任务再开。"""
        with self._lock:
            if self._sleep_transition:
                return False, "正在清理浏览器，请稍后唤醒"
            self._sleep_transition = True
        from mino_scout.tools.keep_alive.power import HOLDER_NEXUS, get_guard

        try:
            get_guard().acquire(HOLDER_NEXUS)
            with self._lock:
                self._asleep = False
        finally:
            with self._lock:
                self._sleep_transition = False
        return True, "已启动"

    def heartbeat(self) -> P.Heartbeat:
        from mino_scout.tools.update.app_version import report_scout_version

        self._evict_idle_runs()
        with self._lock:
            active = sorted(self._active_runs)
            workload = sorted(
                self._device_workload.values(),
                key=lambda w: (w.sn, w.run_id, w.step_idx),
            )
        records = getattr(self, "_script_records", None)
        if records:
            running = records.active()
            active = sorted(set(active) | {job["run_id"] for job in running})
            workload.extend(P.DeviceWorkload(sn=job["sn"], run_id=job["run_id"], capability_id="script.submit") for job in running)
        web_sn = f"web{self.node_id}"
        workload.extend(
            P.DeviceWorkload(sn=web_sn, run_id=claim["run_id"],
                             capability_id=f"web.lane.{claim['kind']}")
            for claim in self._web_v5.active_claims() if claim["run_id"]
        )
        capacity = self._web_v5.capacity()
        workload.append(P.DeviceWorkload(sn=web_sn, capability_id="web.lane.capacity", **capacity))
        from mino_scout.runtime.input_contract import runtime_input_capabilities
        from mino_scout.plugins.state import status_list
        from mino_scout.config import development

        runtime_caps = runtime_input_capabilities()
        executors = self.executor_manifest()
        epoch = self.binding_guard.announce(executors, runtime_caps)
        from mino_scout.runtime.slot import host_instance_id, is_draining, slot_generation, slot_managed, vm_image_digest
        managed = slot_managed()
        draining = is_draining()
        node_state = "draining" if draining else ("online" if managed else "")
        return P.Heartbeat(
            node_id=self.node_id,
            node_connection_generation=self.binding_guard.connection_generation,
            **epoch,
            platform_contract_version=1,
            executor_snapshot_version=1,
            executors=executors,
            uptime_sec=int(time.time() - self._started),
            busy=bool(active),
            active_runs=active,
            device_workload=workload,
            scout_version=report_scout_version(),
            plugins=status_list(self.node_id) if self._plugins_ready else [],
            plugins_ready=self._plugins_ready,
            tool_tasks_version=2,
            plugin_warning=self._plugin_warning,
            runtime_environment="development" if development() else "production",
            runtime_capabilities=runtime_caps,
            record_api_version=1,
            node_state=node_state,
            slot_managed=managed,
            slot_generation=slot_generation(),
            host_instance_id=host_instance_id(),
            image_digest=vm_image_digest(),
        )

    def _remember_run(self, run_id: str) -> None:
        """记入在途。取消之后的指令不再记，避免休眠一直看到旧任务。"""
        rid = str(run_id or "").strip()
        if not rid:
            return
        now = time.time()
        with self._lock:
            self._evict_cancelled(now)
            if rid in self._cancelled_runs:
                return
            self._active_runs.add(rid)
            self._run_seen[rid] = now

    def _evict_cancelled(self, now: float | None = None) -> None:
        """调用方已持有 self._lock。"""
        cutoff = (now if now is not None else time.time()) - _IDEMPOTENT_TTL_SEC
        for rid, ts in list(self._cancelled_runs.items()):
            if ts < cutoff:
                self._cancelled_runs.pop(rid, None)

    def _evict_idle_runs(self) -> None:
        """Nexus 不会发 RUN_DONE。超过幂等 TTL 没再来 EXECUTE 的 run 视为结束。

        另外：一个 run 只要没有在途请求，安静超过 _IDLE_RUN_SEC 就不再算「活动测试」。
        否则 UI 的截图轮询（同样带 run_id）会把已结束的 run 一直刷新成在途，
        节点永久 busy，后续 restart/execute 全被挡。
        """
        self._requests.expire()
        now = time.time()
        cutoff = now - _IDEMPOTENT_TTL_SEC
        idle_cutoff = now - _IDLE_RUN_SEC
        legacy_to_close: list[tuple[str, int]] = []
        records = getattr(self, "_script_records", None)
        # Snapshot before taking the core lock. ScriptRecords.cancel_run() takes
        # its own lock while core call paths may already hold this one, so never
        # call back into ScriptRecords under self._lock.
        persistent_debug_runs = (
            records.active_run_ids(execution_kind="debug") if records else set()
        )
        with self._lock:
            self._evict_cancelled()
            for rid, ts in list(self._run_seen.items()):
                if rid in persistent_debug_runs:
                    continue
                if ts < cutoff or (ts < idle_cutoff and not self._requests.active(rid)):
                    self._active_runs.discard(rid)
                    self._run_seen.pop(rid, None)
                    if self._web_v5.external_kind(rid) == "legacy":
                        idx = self._web_v5.lane_index(rid)
                        if idx is not None:
                            legacy_to_close.append((rid, idx))
        for rid, idx in legacy_to_close:
            self._requests.stop(rid, "idle_run_closed", {}, terminal=True)
            threading.Thread(target=self._close_legacy_lane,
                             args=(rid, idx), kwargs={"settle_claim": True},
                             daemon=True, name=f"scout-pw-close-{idx}").start()

    # ---------------- 幂等 ----------------

    # 幂等记录由 runtime/request_guard.py 持有：键 (run_id, step_idx)、内容比较、
    # 在途拒绝与缓存结果都在那里。这里不再维护第二份缓存。


# ---------------- 载荷 ↔ 内部模型 ----------------


_CAP_ALIASES = {
    "script.run": "script_run",
    # 协议 §4.5 的短别名（docs/PROTOCOL.md 节点指令表）
    "stop": "node.stop",
    "restart": "node.restart",
}


def _canonical_cap(capability_id: str) -> str:
    """能力名归一。Nexus 按协议 docs/PROTOCOL.md 发 script.run，Scout 内部分支叫 script_run。"""
    text = str(capability_id or "").strip()
    return _CAP_ALIASES.get(text, text)


def _normalize_platform(raw: str) -> str:
    from mino_scout.runtime.platform_contract import target_platform
    return target_platform(raw)


def _event_from_execute(req: P.Execute) -> PlanEvent:
    return PlanEvent(
        seq=req.step_idx,
        capability_id=req.capability_id,
        params=dict(req.params or {}),
        executor_order=list(req.executor_order or []),
        low_level=dict(req.low_level or {}),
        selected_impl=dict(req.selected_impl or {}),
        device_hint=dict(req.device_hint or {}),
    )


def _android_execute_serial(req: P.Execute, *, node_id: str) -> str:
    cap = _canonical_cap(req.capability_id)
    if (req.platform != "android" or cap.startswith(("node.", "plugin."))
            or cap in {"cancel_run", "write_stop_status", "probe"}):
        return ""
    try:
        return _device_from_execute(req, node_id=node_id).adb_serial.strip()
    except ValueError:
        # The dispatcher returns the original platform/identity rejection.
        return ""


def _device_from_execute(req: P.Execute, *, node_id: str = "") -> DeviceRef:
    hint = dict(req.device_hint or {})
    if req.platform in {"mac", "win"} or str(req.sn).startswith(("mac:", "win:")):
        import platform as host_platform
        from mino_scout.runtime.platform_contract import native_request_platform
        native_request_platform({"platform": req.platform, "sn": req.sn, "device_hint": hint},
                                node_id=node_id, host_system=host_platform.system())
    from mino_scout.runtime.platform_contract import execute_platform
    platform = execute_platform({"platform":req.platform,"device_hint":hint})
    sn = str(req.sn or req.device_id or hint.get("sn") or hint.get("device_id") or "").strip()
    device_id = str(req.device_id or sn).strip()

    if platform == "web" and sn != f"web{node_id}":
        raise ValueError("web_identity_conflict")

    adb_serial = str(hint.get("adb_serial") or "").strip()
    if platform == "android":
        from mino_scout.runtime.slot import resolve_adb_serial
        adb_serial = resolve_adb_serial(adb_serial) if adb_serial else _adb_serial_guess(device_id or sn)

    extra = {k: v for k, v in hint.items()
             if not k.startswith("_scout_") and k not in {
                 "platform", "adb_serial", "udid", "password", "model", "sn", "device_id"
             }}
    if req.run_id:
        extra["run_id"] = str(req.run_id)

    return DeviceRef(
        sn=sn or device_id,
        platform=platform,
        adb_serial=adb_serial,
        udid=str(hint.get("udid") or (device_id if platform == "ios" else "")),
        password=str(hint.get("password") or ""),
        model=str(hint.get("model") or ""),
        extra=extra,
    )





def _timeout_result(req: P.Execute, timeout: float, *, lane_reset: bool = False) -> EventResult:
    if lane_reset:
        detail = "（原 Playwright 线程可能仍在运行，本 run 禁止后续写入）"
    else:
        detail = "（Python 线程无法强杀，底层 adb 可能仍在跑）"
    return make_event_result(
        _event_from_execute(req),
        status=EventStatus.FAIL,
        executor_used="core",
        started_at=now_iso(),
        elapsed_ms=int(timeout * 1000),
        summary=f"timeout after {timeout}s",
        error=f"动作超过 timeout_sec={timeout}s，已停止等待，底层停止未确认{detail}",
        raw_response={"timeout": True, "timeout_sec": timeout, "lane_reset": lane_reset,
            "execution": {"execution_started": "unknown", "phase": "wait", "reason_code": "write_timeout_unknown"},
            "stop_confirmed": False},
    )


def _screen_to_result(shot: CapturedScreen) -> tuple[EventStatus, dict[str, Any]]:
    if not shot.has_image():
        return EventStatus.FAIL, {"error": shot.error, "source": shot.source,
                                  "elapsed_ms": shot.elapsed_ms}
    return EventStatus.PASS, {
        "source": shot.source,
        "summary": f"{shot.source} {shot.width}x{shot.height}",
        "image_base64": shot.image_base64,
        "image_mime": shot.image_mime,
        "width": shot.width,
        "height": shot.height,
        "elapsed_ms": shot.elapsed_ms,
        "extra": dict(shot.remote_detail or {}),
    }


def _event_result_to_observe_fields(ev: EventResult) -> dict[str, Any]:
    raw = dict(ev.raw_response or {})
    return {
        "summary": ev.summary or str(raw.get("summary") or ""),
        "error": ev.error or str(raw.get("error") or ""),
        "source": ev.executor_used or str(raw.get("source") or ""),
        "elapsed_ms": ev.elapsed_ms,
        "image_base64": str(raw.get("image_base64") or ""),
        "image_mime": str(raw.get("image_mime") or ""),
        "width": int(raw.get("width") or 0),
        "height": int(raw.get("height") or 0),
        "extra": dict(raw.get("extra") or {}),
    }


# ---------------- 小工具 ----------------


def _stop_playwright_hub() -> bool:
    from mino_scout.platform.web.playwright_hub import get_hub

    return get_hub().shutdown_thread()





def _adb_serial_guess(sn: str) -> str:
    """web 槽不是设备；其余 sn 在没带 device_hint.adb_serial 时按 serial 用。"""
    from mino_scout.platform.web.playwright_hub import is_web_slot
    from mino_scout.runtime.slot import resolve_adb_serial

    if not sn or is_web_slot(sn):
        return ""
    return resolve_adb_serial(sn)





def _use_playwright_thread(req: P.Execute) -> bool:
    plat = str(req.platform or "").strip().lower()
    hint = req.device_hint if isinstance(getattr(req, "device_hint", None), dict) else {}
    hint_plat = str(hint.get("platform") or "").strip().lower()
    if plat in ("web", "browser", "playwright") or hint_plat in ("web", "browser", "playwright"):
        return True
    from mino_scout.platform.web.playwright_hub import is_web_slot

    return is_web_slot(
        str(req.sn or req.device_id or hint.get("sn") or ""),
        plat or hint_plat,
    )


def _probe_executor(ex_id: str, ex: Executor) -> tuple[bool, list[str], str]:
    """连通性探测 + provides 上报。

    每个 executor 自己声明 `provides` 与 `probe()`；没声明的按"可用但不报能力"处理
    并记 warn。显式空 provides 合法：API 的脚本能力通过 runtime_capabilities 上报，
    不代表它支持 EXECUTE 动作。

    **先 probe 再读 provides**：provides 可以是随探测结果收窄的属性（例如 iOS 通道
    WDA 没起来时只报不依赖 WDA 的装包能力），先读常量会把收窄结果盖掉。
    """
    probe = getattr(ex, "probe", None)
    if callable(probe):
        ok, reason = probe()
    else:
        ok, reason = True, ""
        SLog.w(TAG, f"executor {ex_id} 没有 probe()，默认按可用上报")
    provides = list(getattr(ex, "provides", []) or [])
    if not hasattr(ex, "provides"):
        SLog.w(TAG, f"executor {ex_id} 没有声明 provides，Nexus 侧菜单会缺这一块")
    return bool(ok), provides, reason


def _discover_devices(executors: dict[str, Executor], *, scout_id: str) -> list[P.DeviceManifest]:
    """发现本机可执行的设备：桌面宿主、adb 设备、iOS 设备、Web 虚拟槽。"""
    from mino_scout.executors.desktop import get_desktop_runtime
    native = get_desktop_runtime().manifest(scout_id) if any(k in executors for k in ("mac", "win")) else None
    out: list[P.DeviceManifest] = [native] if native is not None else []
    if "adb" in executors:
        out.extend(_discover_adb_devices())
    if "ios_wda" in executors:
        from mino_scout.platform.ios.wda_session import list_attached_devices

        for row in list_attached_devices(enrich=False):
            # 只上报当前可控的 iOS；历史配对残留不进设备表，避免假在线被派单。
            if str(row.get("state") or "") != "connected":
                continue
            out.append(P.DeviceManifest(
                sn=row["udid"], platform="ios", model=row.get("name") or "",
                channels={"ios": "connected"},
            ))
        from mino_scout.runtime.native_appium import simulators
        out.extend(P.DeviceManifest(sn=sn, platform="ios", model=model, channels={"ios": "connected"})
                   for sn, model in simulators() if not any(d.sn == sn for d in out))
    if "playwright" in executors:
        from mino_scout.platform.web.playwright_hub import PROBE_OK_STATE, probe_playwright, web_slot_sn

        # probe_playwright() 的成功态是 "available"（见 playwright_hub），
        # 映射到协议的 channels 取值 connected/disconnected。
        state, _detail = probe_playwright()
        out.append(
            P.DeviceManifest(
                sn=web_slot_sn(scout_id), platform="web",
                channels={"playwright": "connected" if state == PROBE_OK_STATE else "disconnected"},
            )
        )
    for executor in executors.values():
        discover = getattr(executor, "discover_targets", None)
        if callable(discover):
            out.extend(discover(scout_id))
    from mino_scout.runtime.slot import apply_vdev_mappings
    return apply_vdev_mappings(out, scout_id=scout_id)


def _parse_adb_device_list(stdout: str) -> list[P.DeviceManifest]:
    lines = stdout.splitlines()
    header = next((i for i, line in enumerate(lines) if line.strip() == "List of devices attached"), None)
    if header is None:
        raise ValueError("输出缺少设备表头")
    # ADB emits a blank line after a genuinely empty table; the header alone is insufficient.
    if not stdout.endswith("\n") or header + 1 == len(lines):
        raise ValueError("设备表输出未结束")
    out, serials = [], set()
    for line in lines[header + 1:]:
        parts = line.split()
        if not parts:
            continue
        if parts[-1].startswith("transport_id:") and lines[-1].strip():
            raise ValueError("设备表缺少结束空行")
        if parts[:3] == ["(no", "serial", "number)"] and len(parts) > 3:
            # ADB's display placeholder cannot be used with adb -s.
            continue
        if len(parts) < 2:
            raise ValueError("设备行缺少状态")
        serial, state = parts[:2]
        metadata = {}
        if parts[1:3] == ["no", "permissions"]:
            state = "no permissions"
        else:
            last_key = ""
            for value in parts[2:]:
                key, sep, field = value.partition(":")
                if not sep and last_key in {"product", "device"}:
                    continue
                if not key or not field:
                    raise ValueError("设备行元数据不完整")
                if key == "transport_id" and not (field.isascii() and field.isdecimal()):
                    raise ValueError("设备行 transport_id 无效")
                metadata[key] = field
                last_key = key
        if state not in _ADB_LIST_STATES or serial in serials:
            raise ValueError("设备行状态未知或序列号重复")
        serials.add(serial)
        out.append(P.DeviceManifest(sn=serial, platform="android", model=metadata.get("model", ""),
                                    channels={"adb": _ADB_LIST_STATES[state]}))
    return out


def _discover_adb_devices() -> list[P.DeviceManifest]:
    import subprocess

    global _ADB_LIST_SNAPSHOT, _ADB_LIST_SNAPSHOT_AT, _ADB_LIST_REQUEST, _ADB_LIST_COMMITTED
    with _ADB_LIST_LOCK:
        _ADB_LIST_REQUEST += 1
        generation, started = _ADB_LIST_REQUEST, time.monotonic()
    try:
        proc = subprocess.run(["adb", "devices", "-l"], capture_output=True, text=True, timeout=10)
        if proc.returncode != 0:
            raise ValueError(f"退出 {proc.returncode}")
        out = _parse_adb_device_list(proc.stdout or "")
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        failure = str(exc)
    else:
        failure = ""
        with _ADB_LIST_LOCK:
            if generation > _ADB_LIST_COMMITTED:
                _ADB_LIST_SNAPSHOT = out
                _ADB_LIST_SNAPSHOT_AT = started
                _ADB_LIST_COMMITTED = generation
    with _ADB_LIST_LOCK:
        usable = (_ADB_LIST_SNAPSHOT_AT is not None
                  and time.monotonic() - _ADB_LIST_SNAPSHOT_AT < _ADB_LIST_STALE_TTL_SEC)
        snapshot = [replace(row, channels=dict(row.channels)) for row in _ADB_LIST_SNAPSHOT] if usable else []
    if failure:
        note = "暂用上次确认的设备表" if usable else "无未过期设备表，暂不上报 Android"
        SLog.w(TAG, f"adb devices 失败: {failure}；{note}")
    return snapshot
