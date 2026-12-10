"""Strict Web contract backed by the node's single shared lane pool.

Every Web execution claims one lane from the same pool, regardless of whether it
is a formal run, a debug session, v5, headed or headless. The execution label is
not part of admission. One worker owns one browser/context while it holds a lane.

No legacy resolver or executor fallback is reachable from this module.
"""
from __future__ import annotations

import base64
import multiprocessing as mp
import os
import threading
import time
import uuid
from dataclasses import asdict

from mino_scout.runtime.request_guard import RECEIPT_TTL_SEC
from mino_scout.runtime.secret_redaction import register_inputs, remember, sanitize
from mino_scout.platform.web.viewports import DEFAULT_WEB_RESOLUTION, normalize_web_resolution, web_viewport

CONTRACTS = {"web_v5": 1, "locator_contract": "web.locator.v1", "predicate_facts_contract": "web.atomic.v1"}
DEFAULT_WEB_LANES = 8
MIN_WEB_LANES = 1
MAX_WEB_LANES = 64
_GIB = 1024 ** 3
_HOST_MEMORY_RESERVE = _GIB
_LANE_MEMORY_BUDGET = _GIB
_MEMORY_RECHECK_SEC = 1.0
_CLOSED_RUN_TTL_SEC = max(900.0, RECEIPT_TTL_SEC)
_MAX_TRACKED_RUNS = 4096
_MAX_RUN_ID_CHARS = 256


def configured_lanes() -> int:
    """Return the configured upper bound, not the current admission capacity."""
    raw = str(os.environ.get("MINO_WEB_PLAYWRIGHT_LANES", "") or "").strip()
    try:
        value = int(raw) if raw else DEFAULT_WEB_LANES
    except ValueError:
        value = DEFAULT_WEB_LANES
    return max(MIN_WEB_LANES, min(MAX_WEB_LANES, value))


def _available_memory() -> int | None:
    try:
        import psutil
        sample = psutil.virtual_memory()
        available, total = sample.available, sample.total
    except Exception:
        return None
    if type(available) is int and type(total) is int and total > 0 and 0 <= available <= total:
        return available
    return None


def _memory_lane_limit(maximum: int) -> int:
    available = _available_memory()
    if available is None:
        return MIN_WEB_LANES
    budgeted = (available - _HOST_MEMORY_RESERVE) // _LANE_MEMORY_BUDGET
    return min(maximum, max(0, budgeted))


READS = frozenset({"probe", "read_web_target_facts", "screenshot"})
CLEANUP = frozenset({"cancel_run", "close_web_v5"})
WRITES = frozenset({"open_web_v5", "tap_target", "input_target"})


def response(started="no", phase="resolve", reason="", **data):
    return {"execution": {"execution_started": started, "phase": phase, "reason_code": reason}, **data}


def validate_locator(spec: dict) -> None:
    if not isinstance(spec, dict) or set(spec) != {"playwright"}:
        raise ValueError("invalid_locator")
    config = spec["playwright"]
    if config.get("scope") != {"kind": "page", "page_id": "main"}:
        raise ValueError("unsupported_scope")
    if config.get("contract") != "web.locator.v1" or config.get("cardinality") not in {"one", "set"}:
        raise ValueError("invalid_locator")
    spec = config.get("selector") or {}
    kind = spec.get("kind")
    allowed = {"kind", "scope", "value", "name", "exact"}
    if kind not in {"test_id", "role", "label", "css"} or set(spec) - allowed:
        raise ValueError("invalid_locator")
    if not isinstance(spec.get("value"), str) or not spec["value"].strip():
        raise ValueError("invalid_locator")
    if kind in {"role", "label"} and spec.get("exact") is not True:
        raise ValueError("invalid_locator")
    if kind == "role" and not isinstance(spec.get("name"), str):
        raise ValueError("invalid_locator")
    if kind == "css" and any(x in spec["value"].lower() for x in
                             ("xpath=", "text=", ">>", "nth", ":first", ":last", "javascript:", ":has")):
        raise ValueError("invalid_locator")


def _locator(page, spec):
    validate_locator(spec)
    spec = spec["playwright"]["selector"]
    kind, value = spec["kind"], spec["value"]
    if kind == "test_id":
        return page.get_by_test_id(value)
    if kind == "role":
        return page.get_by_role(value, name=spec["name"], exact=True)
    if kind == "label":
        return page.get_by_label(value, exact=True)
    return page.locator(value)


def _worker(conn):
    # This worker owns every Playwright object on one thread for its entire life.
    from mino_scout.platform.web.playwright_hub import apply_browsers_path
    apply_browsers_path()
    from playwright.sync_api import sync_playwright
    generation = uuid.uuid4().hex
    browser = context = page = None
    after_step = 0
    with sync_playwright() as pw:
        while True:
            try:
                req = conn.recv()
            except EOFError:
                break
            cap, params = req["capability_id"], req["params"]
            started, phase = "no", "resolve"
            register_inputs(params)
            ms = max(1, int(req["timeout_sec"] * 1000))
            source = {"run_id": req["run_id"], "session_generation": generation, "after_step_idx": after_step}
            try:
                if cap == "open_web_v5":
                    if page is not None:
                        raise ValueError("context_already_open")
                    url = str(params.get("url") or "")
                    if not url.startswith(("http://", "https://")):
                        raise ValueError("invalid_url")
                    resolution = normalize_web_resolution(
                        (req.get("device_hint") or {}).get("web_resolution") or params.get("web_resolution")
                    )
                    viewport = web_viewport(resolution)
                    browser = pw.chromium.launch(headless=True, timeout=ms)
                    context = browser.new_context(
                        viewport=viewport,
                        screen=viewport,
                        device_scale_factor=1,
                    )
                    page = context.new_page()
                    started, phase = "yes", "action"
                    conn.send({"boundary": True})
                    page.goto(url, timeout=ms, wait_until="domcontentloaded")
                    after_step = req["step_idx"]
                    data = response(started, "completed", observation={**source, "after_step_idx": after_step})
                elif cap == "screenshot":
                    if page is None:
                        raise ValueError("context_missing")
                    # Mask both configured sensitive controls and actual password fields.
                    masks = [page.locator('input[type="password"]')]
                    for control in params.get("sensitive_controls", []):
                        masks.append(_locator(page, control["locator_spec"]))
                    full_page = bool(params["full_page"] if "full_page" in params else params.get("fullPage", True))
                    shot = page.screenshot(timeout=ms, mask=masks, full_page=full_page)
                    viewport = page.viewport_size or web_viewport(DEFAULT_WEB_RESOLUTION)
                    data = response(phase="completed", observation=source,
                                    image_base64=base64.b64encode(shot).decode(), image_mime="image/png",
                                    width=int(viewport["width"]), height=int(viewport["height"]))
                elif cap in {"tap_target", "input_target", "read_web_target_facts"}:
                    if page is None:
                        raise ValueError("context_missing")
                    control = params.get("control") or {}
                    if not control.get("control_id") or int(control.get("revision", 0)) < 1:
                        raise ValueError("invalid_control")
                    loc = _locator(page, control.get("locator_spec"))
                    if cap in WRITES and control["locator_spec"]["playwright"]["cardinality"] != "one":
                        raise ValueError("invalid_cardinality")
                    if cap in WRITES:
                        resolve_ms = min(ms, int(params.get("timeout_profile", {}).get("resolve_ms", 1000)))
                        try:
                            loc.wait_for(state="visible", timeout=resolve_ms)
                        except Exception:
                            count = loc.count()
                            raise ValueError("target_not_found" if count == 0 else "target_ambiguous" if count > 1 else "target_not_visible")
                    observation_contract = params.get("observation_contract", "")
                    page_ready = False
                    if cap == "read_web_target_facts" and observation_contract:
                        if observation_contract != "single_observation.v1":
                            raise ValueError("observation_contract_unsupported")
                        page_ready = page.evaluate("document.readyState") == "complete"
                        if not page_ready:
                            raise ValueError("page_not_ready")
                    count = loc.count()
                    facts = {"control_id": control["control_id"], "control_revision": control["revision"],
                             "scope_resolved": True, "collection_complete": True, "count": count,
                             "fact_complete": {"count": True}}
                    if observation_contract:
                        facts.update(observation_contract=observation_contract, page_ready=page_ready)
                    if count == 1:
                        # Reject shadow traversal even when Playwright's locator supports it.
                        meta = loc.evaluate("e => ({shadow:e.getRootNode()!==document,password:e.type==='password',tag:e.tagName})", timeout=ms)
                        if meta["shadow"]:
                            raise ValueError("unsupported_scope")
                        sensitive = bool(control.get("sensitive") or meta["password"])
                        facts.update(visible=loc.is_visible(), sensitive=sensitive)
                        facts["fact_complete"]["visible"] = True
                        requested = params.get("requested_facts") or []
                        if "text" in requested:
                            text = "" if sensitive else (loc.text_content(timeout=ms) or "")
                            limit = max(0, min(4096, int(params.get("read_limit", 4096))))
                            facts["text"] = text[:limit]
                            facts["fact_complete"]["text"] = not sensitive and len(text) <= limit
                        if "value" in requested or "secret_value" in requested:
                            if meta["tag"] not in {"INPUT", "TEXTAREA", "SELECT"}:
                                facts["fact_complete"]["value"] = False
                            else:
                                value = loc.input_value(timeout=ms)
                                if sensitive:
                                    remember(value)
                                    facts.update(value="", text="", secret_value={"nonempty": bool(value), "length": len(value)})
                                    facts["fact_complete"].update(value=False, secret_value=True)
                                else:
                                    limit = max(0, min(4096, int(params.get("read_limit", 4096))))
                                    facts["value"] = value[:limit]
                                    facts["fact_complete"]["value"] = len(value) <= limit
                    if cap in WRITES:
                        if count != 1:
                            raise ValueError("target_ambiguous" if count else "target_not_found")
                        if not facts["visible"]:
                            raise ValueError("target_not_visible")
                        payload = params.get("payload") or {}
                        if cap == "input_target" and facts["sensitive"]:
                            remember(payload.get("text"))
                        started, phase = "yes", "action"
                        conn.send({"boundary": True})
                        if cap == "tap_target":
                            loc.click(timeout=min(ms, int(params.get("timeout_profile", {}).get("action_ms", 5000))))
                        else:
                            loc.fill(str(payload.get("text", "")), timeout=min(ms, int(params.get("timeout_profile", {}).get("action_ms", 5000))))
                        after_step = req["step_idx"]
                    data = response(started, "completed", target_facts=facts,
                                    observation={**source, "after_step_idx": after_step})
                else:
                    raise ValueError("unsupported_v5_capability")
                conn.send({"status": "pass", "data": sanitize(data)})
            except Exception as exc:
                reason = "effect_unknown" if started == "yes" else (
                    str(exc) if isinstance(exc, ValueError) else "target_unavailable")
                conn.send({"status": "fail", "data": response(started, phase, reason),
                           "error": sanitize(reason)})
    if context:
        context.close()
    if browser:
        browser.close()


class WebV5Runtime:
    """One capacity pool for every Web execution on this Scout node.

    A lane occupied by ``claim_external`` has no child process of its own; the
    script worker (or another in-process executor) owns that process externally.
    Keeping external claims in the same lane table is what prevents run/debug or
    legacy/v5 from oversubscribing one SN with independent pools.
    """

    def __init__(self, lanes=None, *, terminal_fence=None, retain_terminal=None, clock=time.monotonic):
        maximum = configured_lanes()
        count = maximum if lanes is None else int(lanes)
        if not MIN_WEB_LANES <= count <= MAX_WEB_LANES:
            raise ValueError("web_lane_count_invalid")
        count = min(maximum, count)
        self.condition = threading.Condition()
        self.lanes = [{"run": "", "quarantined": False, "external": False,
                       "external_run": "", "external_kind": "", "lock": threading.Lock(),
                       "kill_lock": threading.Lock(), "children": [],
                       "process": None, "conn": None} for _ in range(count)]
        self._clock = clock
        self._terminal_fence = terminal_fence
        self._retain_terminal = retain_terminal
        self._waiters: set[str] = set()
        self._dispatching: set[str] = set()
        self._memory_ceiling = 0
        self._overflow = False
        self._prune_at = 0.0
        self.closed_runs: dict[str, tuple[float, bool]] = {}

    def capacity(self):
        self._reap()
        with self.condition:
            self._prune_closed_locked()
            limit = self._memory_limit_locked()
            occupied = self._occupied_locked()
            return {"lanes_total": max(limit, occupied),
                    "lanes_free": 0 if self._new_run_forbidden_locked() else max(0, limit - occupied),
                    "lanes_quarantined": sum(x["quarantined"] for x in self.lanes)}

    def _terminal(self, run) -> bool:
        return bool(run and self._terminal_fence is not None and self._terminal_fence(run))

    def _live_runs_locked(self) -> set[str]:
        return (
            self._waiters | self._dispatching
            | {lane["run"] for lane in self.lanes if lane["run"]}
            | {lane["external_run"] for lane in self.lanes if lane["external_run"]}
        )

    def _prune_closed_locked(self) -> None:
        now = self._clock()
        if now < self._prune_at:
            return
        self._prune_at = now + 1.0
        live = self._live_runs_locked()
        for run, (expires, unknown) in list(self.closed_runs.items()):
            if expires <= now and run not in live and self._terminal(run):
                if not unknown or self._retain_terminal is not None:
                    self.closed_runs.pop(run)

    def _new_run_forbidden_locked(self) -> bool:
        # Active/queued v5 runs reserve a future closed-run entry.
        live = self._waiters | {lane["run"] for lane in self.lanes if lane["run"] and not lane["external"]}
        return self._overflow or len(self.closed_runs) + len(live.difference(self.closed_runs)) >= _MAX_TRACKED_RUNS

    def _close_fence_locked(self, run, *, unknown=False) -> bool:
        old = self.closed_runs.get(run)
        if old is not None:
            self.closed_runs[run] = (old[0], old[1] or unknown)
        else:
            self._prune_closed_locked()
            if len(self.closed_runs) >= _MAX_TRACKED_RUNS or (
                    self._new_run_forbidden_locked()
                    and run not in self._waiters
                    and not any(lane["run"] == run and not lane["external"] for lane in self.lanes)):
                # If this runtime has no authoritative terminal latch, it cannot
                # forget a refused close and later let that stale ID obtain a lane.
                if self._retain_terminal is not None:
                    self._retain_terminal(run, "write_outcome_unknown" if unknown else "run_closed")
                    if self._terminal(run):
                        return True
                if self._terminal(run) and not unknown:
                    return True
                self._overflow = True
                self.condition.notify_all()
                return False
            self.closed_runs[run] = (self._clock() + _CLOSED_RUN_TTL_SEC, unknown)
        self.condition.notify_all()
        return True

    def _occupied_locked(self) -> int:
        return sum(bool(lane["run"] or lane["quarantined"]) for lane in self.lanes)

    def _memory_limit_locked(self):
        occupied = self._occupied_locked()
        free_budget = _memory_lane_limit(len(self.lanes))
        # New claims reserve memory before starting a process. Retain that
        # ceiling until the pool empties; don't charge an allocated lane twice.
        self._memory_ceiling = max(self._memory_ceiling if occupied else 0, free_budget)
        return min(self._memory_ceiling, occupied + free_budget)

    def _free_lane_locked(self):
        free = next(((i, lane) for i, lane in enumerate(self.lanes)
                     if not lane["run"] and not lane["quarantined"]), None)
        # Charge claims before their browser processes have allocated memory.
        if free is not None and self._occupied_locked() < self._memory_limit_locked():
            return free
        return None

    def lane_index(self, key) -> int | None:
        """Return the stable lane index for an active run/attempt key."""
        key = str(key or "").strip()
        if not key:
            return None
        with self.condition:
            return next((i for i, lane in enumerate(self.lanes) if lane["run"] == key), None)

    def active_claims(self) -> list[dict[str, str]]:
        """Return run IDs currently named by the shared lane table.

        The heartbeat already carries aggregate free/total counts. These rows
        let Nexus distinguish a formal reservation from a debug/script claim
        without inventing a second pool or blindly adding both counts.
        """
        self._reap()
        with self.condition:
            claims = []
            for lane in self.lanes:
                key = str(lane.get("run") or "")
                if not key or lane.get("quarantined"):
                    # Quarantine is already excluded from usable capacity by the
                    # capacity row; reporting it as an active claim would
                    # double-count it at the full-pool boundary.
                    continue
                run_id = str(lane.get("external_run") or key) if lane.get("external") else key
                claims.append({"run_id": run_id,
                               "kind": str(lane.get("external_kind") or "v5")})
            return claims

    def has_active_claim(self) -> bool:
        with self.condition:
            return any(lane["run"] and not lane["quarantined"] for lane in self.lanes)

    def external_kind(self, key) -> str:
        """Return the execution label stored with an external claim, if any."""
        key = str(key or "").strip()
        if not key:
            return ""
        with self.condition:
            lane = next((x for x in self.lanes if x["run"] == key and x["external"]), None)
            return str(lane.get("external_kind") or "") if lane else ""

    def claim_external_state(self, key, run_id="", deadline=None, *, kind="external", cancel_event=None):
        """Reserve or reuse one shared lane, returning the ownership outcome.

        ``created`` means this call reserved a previously-free lane. ``reused``
        means the same execution already owns the lane and must not settle it just
        because the current step finished. ``busy`` and ``quarantined`` are
        admission refusals. ``cancelled`` is a signalled cancellation.
        ``key`` identifies an attempt/session, never an
        execution kind.
        """
        key = str(key or "").strip()
        if not key:
            raise ValueError("lane_claim_key_required")
        expected_run = str(run_id or "")
        expected_kind = str(kind or "external")
        self._reap()
        with self.condition:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    return "cancelled"
                self._prune_closed_locked()
                if (key in self.closed_runs or expected_run in self.closed_runs
                        or self._terminal(key) or self._terminal(expected_run)):
                    return "cancelled"
                existing = next((x for x in self.lanes if x["run"] == key), None)
                if existing is not None:
                    if existing["quarantined"]:
                        return "quarantined"
                    if (not existing["external"]
                            or str(existing.get("external_run") or "") != expected_run
                            or str(existing.get("external_kind") or "") != expected_kind):
                        return "busy"
                    return "reused"
                if self._new_run_forbidden_locked():
                    return "busy"
                free = self._free_lane_locked()
                if free is not None:
                    _, lane = free
                    lane.update(run=key, external=True, external_run=str(run_id or ""),
                                external_kind=expected_kind)
                    self.condition.notify_all()
                    return "created"
                if deadline is None:
                    return "busy"
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return "busy"
                self.condition.wait(min(remaining, _MEMORY_RECHECK_SEC))

    def claim_external(self, key, run_id="", deadline=None, *, kind="external"):
        """Compatibility wrapper returning whether the lane is available."""
        state = self.claim_external_state(key, run_id, deadline, kind=kind)
        return state in {"created", "reused"}

    def wake_claim_waiters(self):
        with self.condition:
            self.condition.notify_all()

    def release_external(self, key):
        """Release a non-quarantined external claim. Unknown keys are idempotent."""
        key = str(key or "").strip()
        with self.condition:
            lane = next((x for x in self.lanes if x["run"] == key and x["external"]), None)
            if lane is None:
                return False
            if lane["quarantined"]:
                return False
            lane.update(run="", external=False, external_run="", external_kind="")
            self.condition.notify_all()
            return True

    def release_stopped_external(self, key, *, run_id=None, kind=None):
        """Clear the exact external claim after the record manager verifies stop."""
        key = str(key or "").strip()
        with self.condition:
            lane = next((x for x in self.lanes if x["run"] == key and x["external"]), None)
            if (lane is None
                    or (run_id is not None and lane.get("external_run") != str(run_id))
                    or (kind is not None and lane.get("external_kind") != str(kind))):
                return False
            lane.update(run="", external=False, external_run="", external_kind="", quarantined=False)
            self.condition.notify_all()
            return True

    def quarantine_external(self, key):
        """Keep the lane occupied when worker/browser termination is unconfirmed."""
        key = str(key or "").strip()
        with self.condition:
            lane = next((x for x in self.lanes if x["run"] == key and x["external"]), None)
            if lane is None:
                return False
            lane["quarantined"] = True
            self.condition.notify_all()
            return True

    def _lease(self, run, deadline):
        if not isinstance(run, str) or not run or len(run) > _MAX_RUN_ID_CHARS:
            raise ValueError("web_run_identity_invalid")
        self._reap()
        with self.condition:
            self._prune_closed_locked()
            if run in self._waiters:
                raise ValueError("lane_request_inflight")
            waiting = False
            try:
                while True:
                    if run in self.closed_runs or self._terminal(run):
                        raise ValueError("run_write_stopped")
                    for i, lane in enumerate(self.lanes):
                        if lane["run"] == run:
                            if lane["quarantined"]:
                                raise ValueError("lane_quarantined")
                            if lane["external"]:
                                raise ValueError("lane_request_inflight")
                            return i, lane
                    if not waiting and self._new_run_forbidden_locked():
                        raise ValueError("web_run_fence_capacity")
                    free = self._free_lane_locked()
                    if free is not None:
                        i, lane = free
                        lane.update(run=run, external=False, external_run="", external_kind="")
                        return i, lane
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise ValueError("lane_setup_timeout")
                    if not waiting:
                        self._waiters.add(run)
                        waiting = True
                    self.condition.wait(min(remaining, _MEMORY_RECHECK_SEC))
            finally:
                if waiting:
                    self._waiters.discard(run)

    def close(self, run, deadline):
        if not isinstance(run, str) or len(run) > _MAX_RUN_ID_CHARS:
            return False
        if not run:
            return True
        with self.condition:
            lane = next((x for x in self.lanes if x["run"] == run), None)
            # Core already retains the terminal authorization fence for IDs
            # that never acquired or queued for a native Web lane.
            if (lane is None and run not in self._waiters and run not in self.closed_runs
                    and self._terminal(run)):
                return not any(x["external_run"] == run for x in self.lanes)
            if not self._close_fence_locked(run):
                return False
            if lane is None:
                return not any(x["external_run"] == run for x in self.lanes)
            if lane["external"]:
                return False
        if lane["lock"].acquire(timeout=max(0, deadline - time.monotonic())):
            try:
                return self._kill(lane, deadline, expected_run=run)
            finally:
                lane["lock"].release()
        # Do not advertise the lane as free until its owner dispatch exits.
        return self._kill(lane, deadline, release=False, expected_run=run)

    def _kill(self, lane, deadline, *, release=True, expected_run=None):
        if not lane["kill_lock"].acquire(timeout=max(0, deadline - time.monotonic())):
            return False
        try:
            with self.condition:
                if expected_run is not None and lane["run"] != expected_run:
                    return True  # A racing cleanup already settled this owner.
            return self._kill_owned(lane, deadline, release=release)
        finally:
            lane["kill_lock"].release()

    def _kill_owned(self, lane, deadline, *, release):
        import psutil
        process = lane["process"]
        children = list(lane["children"])
        if process and process.is_alive():
            try:
                children = list({p.pid: p for p in children + psutil.Process(process.pid).children(recursive=True)}.values())
            except psutil.NoSuchProcess:
                pass
        for child in reversed(children):
            try:
                child.kill()
            except psutil.NoSuchProcess:
                pass
        if process and process.is_alive():
            process.kill()
            process.join(timeout=max(0, deadline - time.monotonic()))
        _, alive = psutil.wait_procs(children, timeout=max(0, deadline - time.monotonic()))
        stopped = not alive and (not process or not process.is_alive())
        with self.condition:
            lane["children"] = alive
            lane["quarantined"] = not stopped or not release
            if stopped and release:
                if lane["conn"]:
                    lane["conn"].close()
                lane.update(run="", process=None, conn=None, external=False,
                            external_run="", external_kind="")
            self.condition.notify_all()
        return stopped

    def _reap(self):
        # A close racing a dispatch cannot advertise the lane as free until
        # its dispatch lock and entire process tree have both been released.
        for lane in self.lanes:
            # External claims are owned by a process outside this runtime. With no
            # process handle here, absence of a tracked child is not stop proof;
            # only an explicit lifecycle receipt may release that quarantine.
            if (lane["quarantined"] and not lane["external"]
                    and lane["lock"].acquire(blocking=False)):
                try:
                    self._kill(lane, time.monotonic() + .05)
                finally:
                    lane["lock"].release()

    def execute(self, req, *, admit=None):
        deadline = time.monotonic() + max(.001, req.timeout_sec)
        cap = req.capability_id
        if cap in CLEANUP:
            stopped = self.close(req.run_id, deadline)
            return {"status": "pass" if stopped else "blocked", "data": response(phase="cleanup",
                    reason="" if stopped else "lane_quarantined", executor_stopped=stopped)}
        if cap == "probe":
            return {"status": "pass", "data": response(phase="completed", contracts=CONTRACTS, **self.capacity())}
        if cap not in READS | WRITES:
            return {"status": "fail", "data": response(reason="unsupported_v5_capability")}
        if (cap in WRITES and req.step_idx <= 0) or (cap in READS and req.step_idx >= 0):
            return {"status": "fail", "data": response(reason="invalid_wire_index")}
        if req.device_hint.get("headless") is not True:
            return {"status": "fail", "data": response(reason="headless_required")}
        boundary = False
        ipc_sent = False
        lane = None
        dispatching = False
        try:
            i, lane = self._lease(req.run_id, deadline)
            if not lane["lock"].acquire(blocking=False):
                raise ValueError("lane_request_inflight")
            try:
                with self.condition:
                    if (req.run_id in self.closed_runs or self._terminal(req.run_id)
                            or lane["run"] != req.run_id or lane["quarantined"]):
                        raise ValueError("run_write_stopped")
                    self._dispatching.add(req.run_id)
                    dispatching = True
                # Queue/lane waiting must not let an expired binding reach a worker.
                reason = admit() if callable(admit) else ""
                if reason:
                    # A fresh, unused lane has no process or possible side effect.
                    # Existing/quarantined workers keep their reservation for cleanup.
                    with self.condition:
                        if (lane["process"] is None and lane["conn"] is None and not lane["children"]
                                and not lane["quarantined"] and lane["run"] == req.run_id):
                            lane["run"] = ""
                            self.condition.notify_all()
                    return {"status": "blocked", "data": response(reason=reason)}
                if lane["process"] is None:
                    ctx = mp.get_context("spawn")
                    parent, child = ctx.Pipe()
                    proc = ctx.Process(target=_worker, args=(child,), daemon=True, name=f"web-v5-{i}")
                    proc.start()
                    child.close()
                    lane.update(process=proc, conn=parent)
                # Process startup can outlive a registration change. Recheck at
                # the final IPC boundary; no request has reached this worker yet.
                reason = admit() if callable(admit) else ""
                if reason:
                    return {"status": "blocked", "data": response(reason=reason)}
                with self.condition:
                    # Linearize cancellation against IPC. Cancellation can arrive
                    # while the process starts or the admission callback runs.
                    if (req.run_id in self.closed_runs or self._terminal(req.run_id)
                            or lane["run"] != req.run_id or lane["quarantined"]):
                        raise ValueError("run_write_stopped")
                    # A failed send may have delivered bytes; never classify it
                    # as a known pre-write refusal or permit the run to reopen.
                    ipc_sent = True
                    lane["conn"].send(asdict(req))
                while True:
                    if not lane["conn"].poll(max(0, deadline - time.monotonic())):
                        reason = "effect_unknown"
                        with self.condition:
                            self._close_fence_locked(req.run_id, unknown=cap in WRITES)
                        self._kill(lane, time.monotonic() + 2, expected_run=req.run_id)
                        return {"status": "fail", "data": response("yes" if boundary else "unknown",
                                "action" if boundary else "resolve", reason, lane_id=i)}
                    result = lane["conn"].recv()
                    if result.get("boundary"):
                        boundary = True
                        continue
                    with self.condition:
                        unknown = (cap in WRITES and result.get("status") != "pass"
                                   and result["data"].get("execution", {}).get("execution_started") != "no")
                        if req.run_id in self.closed_runs or self._terminal(req.run_id):
                            if unknown or (cap in WRITES and boundary and result.get("status") != "pass"):
                                self._close_fence_locked(req.run_id, unknown=True)
                            return {"status": "blocked", "data": response("yes" if boundary else "unknown",
                                    "transport", "run_write_stopped", lane_id=i)}
                        if unknown:
                            self._close_fence_locked(req.run_id, unknown=True)
                    result["data"]["lane_id"] = i
                    return result
            except Exception:
                if ipc_sent:
                    with self.condition:
                        self._close_fence_locked(req.run_id, unknown=cap in WRITES)
                    self._kill(lane, deadline, expected_run=req.run_id)
                raise
            finally:
                if dispatching:
                    with self.condition:
                        self._dispatching.discard(req.run_id)
                lane["lock"].release()
        except Exception as exc:
            reason = str(exc) if isinstance(exc, ValueError) else "effect_unknown"
            return {"status": "fail", "data": response("yes" if boundary else "unknown" if ipc_sent else "no", "transport", reason)}
