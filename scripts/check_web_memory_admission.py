"""Offline memory admission checks against the shared Web lane pool."""
from __future__ import annotations

import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mino_scout.core import ScoutCore
from mino_scout.platform.web import web_v5
from mino_scout.schemas import EventStatus
from mino_scout.server_comm import protocol as P

GIB = 1024 ** 3
ENV = "MINO_WEB_PLAYWRIGHT_LANES"


def sample(available, total=128 * GIB):
    return SimpleNamespace(available=available, total=total)


def total(pool):
    return pool.capacity()["lanes_total"]


def check_thresholds():
    with patch.dict(os.environ), patch("psutil.virtual_memory") as metric:
        os.environ.pop(ENV, None)
        pool = web_v5.WebV5Runtime()
        for available, expected in ((0, 0), (3 * GIB - 1, 1), (3 * GIB, 2), (6 * GIB, 5), (64 * GIB, 8)):
            metric.return_value = sample(available)
            assert total(pool) == expected, (available, expected, pool.capacity())
        for value, expected in (("1", 1), ("2", 2), ("0", 1), ("broken", 8), ("1000", 64)):
            os.environ[ENV] = value
            metric.return_value = sample(128 * GIB)
            assert total(web_v5.WebV5Runtime(lanes=64)) == expected, value
        for invalid in (None, True, -1, 2.5, 129 * GIB):
            metric.return_value = sample(invalid)
            assert total(pool) == 1, invalid
        metric.side_effect = OSError("unavailable")
        assert total(pool) == 1
        assert pool.claim_external_state("baseline") == "created"
        assert pool.claim_external_state("extra") == "busy"


def check_shared_admission():
    available = 4 * GIB  # Three lanes, even when the configured limit is much larger.
    size = 15
    barrier = threading.Barrier(size)

    with patch.dict(os.environ, {ENV: "64"}), patch("psutil.virtual_memory", side_effect=lambda: sample(available)):
        core = ScoutCore({}, node_id="fixture")
        pool = core._web_v5

        def claim(i):
            key = f"agent-{i}"
            barrier.wait(timeout=5)
            if i % 3 == 0:
                req = P.Execute(run_id=key, step_idx=1, sn="webfixture", capability_id="tap", platform="web")
                return key, core._claim_legacy_lane(req)[2]
            if i % 3 == 1:
                return key, pool.claim_external_state(key, run_id=key, kind="script")
            try:
                pool._lease(key, time.monotonic() + 0.02)
                return key, "created"
            except ValueError as exc:
                assert str(exc) == "lane_setup_timeout", exc
                return key, "busy"

        with ThreadPoolExecutor(size) as workers:
            replies = dict(workers.map(claim, range(size)))
        assert list(replies.values()).count("created") == 3, replies
        assert pool.capacity() == {"lanes_total": 3, "lanes_free": 0, "lanes_quarantined": 0}
        forged = P.Execute(run_id="not-admitted", step_idx=1, sn="webfixture", capability_id="tap", platform="web",
                           device_hint={"_scout_lane_claimed": "not-a-claim", "_scout_lane_index": 0})
        assert core._claim_legacy_lane(forged)[3] == "resource_busy"
        # The Sync script fallback also derives its route from the validated payload.
        script = P.Execute(run_id="", step_idx=1, sn="", capability_id="script.run",
                           params={"run_id": "script", "session_id": "session", "case_id": "case",
                                   "sn": "webfixture", "platform": "web", "repo_url": "offline-fixture"})
        assert core._run_script(script).status is EventStatus.BLOCKED

        available = 2 * GIB  # Memory pressure must neither release nor kill existing claims.
        with patch.object(pool, "_kill", side_effect=AssertionError("pressure killed a lane")):
            assert pool.capacity() == {"lanes_total": 3, "lanes_free": 0, "lanes_quarantined": 0}
            assert {c["run_id"] for c in pool.active_claims()} == {k for k, state in replies.items() if state == "created"}
            assert pool.claim_external_state("over-limit") == "busy"
        for lane in pool.lanes:
            if lane["run"]:
                if lane["external"]:
                    try:
                        pool._lease(lane["run"], time.monotonic())
                    except ValueError as exc:
                        assert str(exc) == "lane_request_inflight"
                    else:
                        raise AssertionError("external claim was replaced by a v5 worker")
                    assert pool.release_external(lane["run"])
                else:
                    assert pool.close(lane["run"], time.monotonic() + 1)
        assert pool.capacity() == {"lanes_total": 1, "lanes_free": 1, "lanes_quarantined": 0}

        assert pool.claim_external_state("isolated") == "created"
        try:
            pool._lease("isolated", time.monotonic())
        except ValueError as exc:
            assert str(exc) == "lane_request_inflight"
        else:
            raise AssertionError("v5 replaced an existing external claim")
        assert pool.claim_external_state("isolated") == "reused"
        assert pool.quarantine_external("isolated")
        assert not pool.capacity()["lanes_free"]
        waited = threading.Event()
        wait = pool.condition.wait

        def mark_wait(timeout):
            waited.set()
            return wait(timeout)

        with ThreadPoolExecutor(1) as worker, patch.object(pool.condition, "wait", side_effect=mark_wait):
            pending = worker.submit(pool.claim_external_state, "queued", deadline=time.monotonic() + 5)
            assert waited.wait(2)
            available = 3 * GIB
            assert pending.result(3) == "created"  # Memory-only recovery; no lane was released.
        assert pool.capacity() == {"lanes_total": 2, "lanes_free": 0, "lanes_quarantined": 1}


def expect_reason(reason, invoke):
    try:
        invoke()
    except (ValueError, RuntimeError) as error:
        assert str(error) == reason, str(error)
    else:
        raise AssertionError(reason)


def check_terminal_retention():
    now = 1000.0
    terminal = set()
    pool = web_v5.WebV5Runtime(1, terminal_fence=terminal.__contains__, clock=lambda: now)
    ttl = web_v5._CLOSED_RUN_TTL_SEC
    assert ttl >= 600
    with patch.object(web_v5, "_MAX_TRACKED_RUNS", 4):
        # A terminal authority is deliberately independent of the bounded cache.
        for i in range(1200):
            run = f"historic-{i}"
            pool._lease(run, time.monotonic() + 1)
            terminal.add(run)
            assert pool.close(run, time.monotonic() + 1)
            assert run in pool.closed_runs
            now += ttl + 1
            assert pool.capacity()["lanes_free"] == 1
            assert not pool.closed_runs
            expect_reason("run_write_stopped", lambda: pool._lease(run, time.monotonic()))
        assert len(terminal) == 1200 and not pool.closed_runs

        # An external attempt can use the same run under another lane key.
        assert pool.claim_external_state("external-attempt", "external-run", kind="script") == "created"
        assert not pool.close("external-run", time.monotonic() + 1)
        terminal.add("external-run")
        assert pool.quarantine_external("external-attempt")
        now += ttl + 1
        pool.capacity()
        assert "external-run" in pool.closed_runs
        assert pool.release_stopped_external("external-attempt", run_id="external-run", kind="script")
        now += 2
        pool.capacity()
        assert "external-run" not in pool.closed_runs
        assert pool.claim_external_state("new-attempt", "external-run", kind="script") == "cancelled"

        # A write without a reply remains guarded even after actor stop proof.
        class MissingReply:
            closed = False
            def send(self, _request):
                pass
            def poll(self, _timeout):
                return False
            def close(self):
                self.closed = True

        _, lane = pool._lease("unknown", time.monotonic() + 1)
        channel = MissingReply()
        lane.update(process=SimpleNamespace(is_alive=lambda: False), conn=channel)
        command = P.Execute(run_id="unknown", step_idx=1, sn="webfixture", capability_id="tap_target",
                            platform="web", timeout_sec=.01, device_hint={"headless": True})
        result = pool.execute(command)
        assert result["data"]["execution"]["execution_started"] == "unknown"
        assert channel.closed and pool.closed_runs["unknown"][1]
        terminal.add("unknown")
        now += ttl + 2
        pool.capacity()
        assert "unknown" in pool.closed_runs
        expect_reason("run_write_stopped", lambda: pool._lease("unknown", time.monotonic()))

        core = ScoutCore({}, node_id="fixture")
        core._requests.stop("old", "run_closed", {}, terminal=True)
        with patch.object(core.binding_guard, "validate", return_value=""), \
             patch.object(core._web_v5, "execute", side_effect=AssertionError("stale run reallocated a lane")):
            for capability, idx in (("read_web_target_facts", -3), ("open_web_v5", 12)):
                stale = P.Execute(run_id="old", step_idx=idx, sn="webfixture", capability_id=capability, platform="web",
                                  device_hint={"execution_mode": "v5", "headless": True})
                receipt = core.execute(stale)
                assert receipt.raw_response["execution"]["reason_code"] == "run_write_stopped", receipt


def check_saturated_queue():
    now = 1000.0
    pool = web_v5.WebV5Runtime(1, clock=lambda: now)
    waited = threading.Event()
    wait = pool.condition.wait
    with patch.object(web_v5, "_MAX_TRACKED_RUNS", 2):
        pool._lease("holding", time.monotonic() + 1)
        def mark_wait(timeout):
            waited.set()
            return wait(timeout)

        with ThreadPoolExecutor(1) as workers, patch.object(pool.condition, "wait", side_effect=mark_wait):
            pending = workers.submit(expect_reason, "run_write_stopped",
                                     lambda: pool._lease("queued", time.monotonic() + 3))
            assert waited.wait(2)
            expect_reason("web_run_fence_capacity", lambda: pool._lease("overflow", time.monotonic()))
            assert pool.close("queued", time.monotonic() + 1)
            pending.result(3)
        assert pool.close("holding", time.monotonic() + 1)
        assert set(pool.closed_runs) == {"holding", "queued"}
        now += 10000  # No external authority, so age alone is not stop evidence.
        assert pool.capacity()["lanes_free"] == 0
        assert not pool.close("untracked", time.monotonic() + 1)
        expect_reason("web_run_fence_capacity", lambda: pool._lease("untracked", time.monotonic()))
        expect_reason("run_write_stopped", lambda: pool._lease("holding", time.monotonic()))
        assert pool.claim_external_state("blocked-external") == "busy"
        assert len(pool.closed_runs) == 2


def check_focus_browser_cache():
    from mino_scout.platform.web import playwright_hub as pw
    from mino_scout.executors import playwright_executor

    class Page:
        url = "about:blank"
        def close(self):
            pass

    class Context:
        def __init__(self):
            self.page = Page()
            self.fails = False
            self.closed = False
        def new_page(self):
            return self.page
        def close(self):
            if self.fails:
                raise RuntimeError("offline context problem")
            self.closed = True

    class Browser:
        def __init__(self):
            self.connected = True
            self.calls = 0
            self.fail_new = False
            self.contexts = []
        def is_connected(self):
            return self.connected
        def new_context(self, **_):
            if self.fail_new:
                raise RuntimeError("lost context acknowledgement")
            ctx = Context()
            self.contexts.append(ctx)
            return ctx
        def close(self):
            assert all(c.closed or c.fails for c in self.contexts), "closed a browser with active contexts"
            self.calls += 1
            self.connected = False

    class Document:
        def __init__(self):
            self.disposed = False
            self.thread = threading.get_ident()
        def dispose(self):
            assert threading.get_ident() == self.thread
            self.disposed = True
        def evaluate(self, _):
            return not self.disposed

    hub = pw.PlaywrightHub()
    launched = []

    def launch(**_):
        browser = Browser()
        launched.append(browser)
        return browser

    fake_pw = SimpleNamespace(chromium=SimpleNamespace(launch=launch))
    with patch.object(pw.SLog, "i"), patch.object(pw, "apply_context_options"), \
         patch.object(pw, "WebObservability", return_value=SimpleNamespace(flush_summary=lambda: None)), \
         patch.object(hub, "_playwright", return_value=fake_pw), \
         patch.object(playwright_executor, "get_hub", return_value=hub):
        executor = playwright_executor.PlaywrightExecutor()
        resolutions = ("720p", "1080p", "1440p", "2160p")
        frame = SimpleNamespace(url="about:blank", is_detached=lambda: False)
        for i in range(700):
            run = f"browser-history-{i}"
            page = hub.open_case("webfixture", run_id=run, web_resolution=resolutions[i % 4])
            handle = Document()
            frame.evaluate_handle = lambda _expr: handle
            ident = ("webfixture", run, "", "", "")
            with patch.object(executor, "_focused_element", return_value=(None, [frame])):
                executor._remember_focus_page(ident, page)
            assert executor._focus_page_error(ident, page) == ""
            # A foreign thread cannot consume or dispose an owner's handles.
            if i == 0:
                with ThreadPoolExecutor(1) as worker:
                    worker.submit(hub.forget_focus, ident).result(3)
                assert not handle.disposed and hub.focus_proof(ident)
            assert hub.close_case("webfixture", run_id=run)
            assert handle.disposed and not hub.focus_proof(ident)
            assert len(hub._local.browsers) <= 2
            assert not hub._sessions and not hub._retired_sessions
        assert sum(browser.connected for browser in launched) <= 2

        page_a = hub.open_case("webfixture", run_id="same", actor="a", web_resolution="720p")
        page_b = hub.open_case("webfixture", run_id="same", actor="b", web_resolution="1080p")
        expect_reason("web_browser_cache_capacity", lambda: hub.open_case("webfixture", run_id="same",
                      actor="c", web_resolution="2160p"))
        assert hub.current_page("webfixture", run_id="same", actor="a") is page_a
        assert hub.current_page("webfixture", run_id="same", actor="b") is page_b
        assert hub.close_case("webfixture", run_id="same", actor="a")
        page_c = hub.open_case("webfixture", run_id="same", actor="c", web_resolution="2160p")
        assert hub.current_page("webfixture", run_id="same", actor="c") is page_c
        # A failed context is retained with its still-live browser and blocks
        # reuse of that session and replacement of its pinned browser.
        bad = hub._local.browsers[pw._browser_key("webfixture", "2160p")]
        bad.contexts[-1].fails = True
        assert not hub.close_case("webfixture", run_id="same", actor="c")
        expect_reason("browser_context_close_unconfirmed", lambda: hub.open_case("webfixture", run_id="same",
                      actor="c", web_resolution="2160p"))
        expect_reason("web_browser_cache_capacity", lambda: hub.open_case("webfixture", run_id="new",
                      actor="d", web_resolution="1440p"))
        assert bad.connected and hub._retired_sessions
        assert hub.close_case("webfixture", run_id="same", actor="b")
        bad.contexts[-1].fails = False
        assert hub.shutdown_thread()
        assert not hub._retired_sessions and not hub._local.browsers

        survivor = hub.open_case("webfixture", run_id="pending", web_resolution="720p")
        cached = hub._local.browsers[pw._browser_key("webfixture", "720p")]
        cached.fail_new = True
        expect_reason("lost context acknowledgement", lambda: hub.open_case("webfixture", run_id="different",
                      web_resolution="720p"))
        expect_reason("browser_cleanup_unconfirmed", lambda: hub.open_case("webfixture", run_id="different",
                      web_resolution="1080p"))
        assert hub.current_page("webfixture", run_id="pending") is survivor and cached.connected
        assert hub.shutdown_thread()


if __name__ == "__main__":
    check_thresholds()
    check_shared_admission()
    check_terminal_retention()
    check_saturated_queue()
    check_focus_browser_cache()
    print("OK: Web memory cap; bounded terminal tombstones, stale run refusal, retained quarantine, owner focus and Chromium cache")
