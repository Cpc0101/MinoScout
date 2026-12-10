"""Offline model retry and deadline checks; no provider configuration or network."""
from __future__ import annotations

import asyncio
import json
import multiprocessing as mp
import os
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from email.utils import formatdate
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mino_scout.runtime.model_policy import ModelGate
from mino_scout.runtime.script_exec import ScriptAbort, ScriptHalt
from mino_scout.server_comm import model_call
from mino_scout.server_comm import model_rate_limit as rate_limit
from mino_scout.server_comm.model_rate_limit import ModelRateLimiter


PROVIDER = {"base_url": "https://fixture.invalid/v1", "model": "offline", "api_key": "fixture"}
REAL_CLIENT = httpx.AsyncClient


def case(timeout_ms=2500, *, remaining_ms=None):
    records = []
    value = SimpleNamespace(
        _guard=lambda: None, _latched_error=None, _source_ref="S1", _step_id="step",
        _source_clauses={"S1": {}}, _source_hash="fixture", deadline=0,
        _recorder=SimpleNamespace(append=lambda kind, data: records.append((kind, data))),
        _shot=SimpleNamespace(has_image=lambda: True, image_mime="image/png", image_base64="ZmFrZQ=="),
    )
    rules = [{"kind": kind, "purpose": purpose, "source_ref": "S1", "reason": "fixture", "max_calls": 1}
             for kind, purpose in (("llm", "text_assertion"), ("vlm", "visual_assertion"))]
    policy = {"mode": "allow", "max_calls": 1, "timeout_ms": timeout_ms,
              "total_timeout_ms": remaining_ms if remaining_ms is not None else timeout_ms, "allow": rules}
    value._model_gate = ModelGate(value, None, source=f"MODEL_POLICY = {policy!r}")
    return value, records


def success(**content):
    return httpx.Response(200, json={
        "choices": [{"message": {"content": json.dumps(content)}}],
        "usage": {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
    })


class FixtureTransport(httpx.MockTransport):
    def __init__(self, responses):
        super().__init__(self.reply)
        self.responses = iter(responses)
        self.attempts = []
        self.closed = threading.Event()

    def reply(self, request):
        assert request.method == "POST" and str(request.url) == PROVIDER["base_url"] + "/chat/completions"
        assert request.headers["authorization"] == "Bearer fixture"
        self.attempts.append((time.monotonic(), threading.get_ident(), request))
        outcome = next(self.responses)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def aclose(self):
        self.closed.set()

    def client(self, **kwargs):
        return REAL_CLIENT(transport=self, **kwargs)


@contextmanager
def fixture_client(transport):
    with TemporaryDirectory(prefix="fixture-model-rate-") as root, \
         patch.object(model_call, "LIMITER", ModelRateLimiter(root, burst=3)), \
         patch.object(model_call.httpx, "AsyncClient", side_effect=transport.client):
        yield


def model_error(call, code, *, message=None):
    try:
        call()
    except ScriptAbort as exc:
        assert exc.reason_code == code, (str(exc), exc.reason_code)
        if message:
            assert message in str(exc), str(exc)
    else:
        raise AssertionError(f"Expected {code}")


def check_successes():
    owner, records = case()
    transport = FixtureTransport([httpx.Response(429, headers={"Retry-After": "1"}), success(text="retry worked")])
    with fixture_client(transport):
        assert model_call.complete(owner, "read") == "retry worked"
    first, second = transport.attempts
    assert first[1] == second[1] == threading.get_ident()
    assert second[0] - first[0] >= .99
    assert first[2].content == second[2].content
    assert second[2].extensions["timeout"]["read"] < first[2].extensions["timeout"]["read"] - .9
    assert transport.closed.is_set()
    assert owner._model_gate.calls == 1 and owner._latched_error is None
    assert [kind for kind, _ in records] == ["model/call", "model/result"]
    assert records[-1][1]["usage"] == {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5}

    owner, records = case()
    transport = FixtureTransport([httpx.Response(503, headers={"Retry-After": "bad-date"}), success(text="seen", passed=True)])

    async def in_running_loop():
        outer = asyncio.get_running_loop()
        assert model_call.see(owner, "verify", verdict="pass") == "seen"
        assert asyncio.get_running_loop() is outer

    with fixture_client(transport):
        asyncio.run(in_running_loop())
    assert len(transport.attempts) == 2 and transport.closed.is_set()
    assert all(tid != threading.get_ident() for _, tid, _ in transport.attempts)
    body = json.loads(transport.attempts[1][2].content)
    assert body["messages"][0]["content"][1]["image_url"]["url"] == "data:image/png;base64,ZmFrZQ=="
    assert transport.attempts[1][0] - transport.attempts[0][0] >= .24
    assert records[-1][1]["status"] == "pass"


def check_failure_cases():
    owner, records = case()
    transport = FixtureTransport([httpx.Response(429, headers={"Retry-After": "0"}) for _ in range(3)])
    with fixture_client(transport):
        model_error(lambda: model_call.complete(owner, "test"), "model_empty", message="HTTP 429")
    assert len(transport.attempts) == 3 and transport.closed.is_set()
    assert owner._model_gate.calls == 1 and records[-1][1]["status"] == "blocked"

    for failure in (httpx.Response(301, headers={"Location": "https://elsewhere.invalid"}), httpx.Response(401),
                    httpx.Response(404), httpx.Response(501), httpx.Response(505), httpx.ReadTimeout("fixture"),
                    httpx.ConnectError("fixture"), httpx.RemoteProtocolError("fixture"),
                    httpx.Response(200, content=b'{bad json'), httpx.Response(200, json={"choices": [
                        {"message": {"content": "not json"}},
                    ]})):
        owner, _ = case()
        transport = FixtureTransport([failure])
        with fixture_client(transport):
            model_error(lambda: model_call.complete(owner, "test"), "model_empty")
        assert len(transport.attempts) == 1 and transport.closed.is_set(), failure

    owner, records = case()
    transport = FixtureTransport([success(text="not shown", passed=False)])
    with fixture_client(transport):
        model_error(lambda: model_call.see(owner, "verify", verdict="pass"), "vlm_failed")
    assert len(transport.attempts) == 1 and records[-1][1]["status"] == "fail"


class SlowBody(httpx.AsyncByteStream):
    def __init__(self):
        self.reads = 0
        self.closed = threading.Event()

    async def __aiter__(self):
        for _ in range(40):
            await asyncio.sleep(.02)
            self.reads += 1
            yield b" "

    async def aclose(self):
        self.closed.set()


def check_deadlines():
    now = time.time()
    with patch.object(model_call, "time", SimpleNamespace(time=lambda: now, monotonic=time.monotonic)):
        assert model_call._retry_after(formatdate(now + 10, usegmt=True)) >= 9
        assert model_call._retry_after(formatdate(now - 10, usegmt=True)) == 0
    for header in ("100000000000000000000", formatdate(now + 30, usegmt=True)):
        owner, records = case(2000, remaining_ms=500)
        transport = FixtureTransport([httpx.Response(429, headers={"Retry-After": header})])
        with (
            fixture_client(transport),
            patch.object(model_call.asyncio, "sleep", side_effect=AssertionError("server delay cannot fit")),
        ):
            model_error(lambda: model_call.complete(owner, "test"), "model_budget_exceeded")
        assert len(transport.attempts) == 1 and transport.closed.is_set()
        assert records[-1][1]["elapsed_ms"] < records[0][1]["timeout_ms"]

    owner, _ = case()
    owner.deadline = time.monotonic() + .03
    with (
        patch.object(model_call, "_provider", side_effect=lambda: (time.sleep(.05), PROVIDER)[1]),
        patch.object(model_call.httpx, "AsyncClient", side_effect=AssertionError("request after case deadline")),
    ):
        model_error(lambda: model_call.complete(owner, "test"), "model_budget_exceeded")

    for caller_has_loop in (False, True):
        owner, records = case(1000, remaining_ms=530)
        slow = SlowBody()
        transport = FixtureTransport([httpx.Response(502), httpx.Response(200, stream=slow)])

        def call():
            model_error(lambda: model_call.complete(owner, "test"), "model_budget_exceeded")

        async def call_with_loop():
            call()

        with fixture_client(transport):
            started = time.monotonic()
            asyncio.run(call_with_loop()) if caller_has_loop else call()
            spent = time.monotonic() - started
            assert .51 <= spent < .77, spent
            assert transport.closed.wait(1) and slow.closed.is_set()
        assert len(transport.attempts) == 2 and 0 < slow.reads < 40
        assert transport.attempts[1][2].extensions["timeout"]["read"] < .29
        assert records[0][1]["timeout_ms"] == 530 and owner._model_gate.calls == 1


_SHARED_SECRET = "offline-distinctive-api-key-not-a-real-credential"
_SHARED_PROMPT = "offline-distinctive-text-not-saved-to-state"
_SHARED_IMAGE = "b2ZmbGluZS1kaXN0aW5jdGl2ZS1waXhlbA=="


def _shared_config(model):
    return {"base_url": "https://distinctive-model-provider.invalid/v1", "model": model, "api_key": _SHARED_SECRET}


def _shared_call(root, model, responses, timeout, stop, rate, *, visual=False):
    cfg = _shared_config(model)
    output = []
    traffic = iter(responses)
    closed = threading.Event()

    class FakeNetwork(httpx.MockTransport):
        def __init__(self):
            super().__init__(self.reply)

        def reply(self, request):
            assert request.headers["authorization"] == "Bearer " + _SHARED_SECRET
            assert str(request.url) == cfg["base_url"] + "/chat/completions"
            body = json.loads(request.content)
            assert body["model"] == model
            output.append(time.monotonic())
            status, header = next(traffic)
            if status == 200:
                return success(text="fixture", passed=True)
            return httpx.Response(status, headers={"Retry-After": header} if header is not None else {})

        async def aclose(self):
            closed.set()

    network = FakeNetwork()
    owner, _ = case(timeout)
    owner._shot.image_base64 = _SHARED_IMAGE

    def guard():
        if stop is not None and stop.is_set():
            raise ScriptHalt("offline cancel", reason_code="cancelled")

    owner._guard = guard
    start = time.monotonic()
    with patch.object(model_call, "_provider", return_value=cfg), \
         patch.object(model_call, "LIMITER", ModelRateLimiter(root, rate=rate)), \
         patch.object(model_call.httpx, "AsyncClient", side_effect=lambda **kw: REAL_CLIENT(transport=network, **kw)):
        try:
            if visual:
                model_call.see(owner, _SHARED_PROMPT, verdict="pass")
            else:
                model_call.complete(owner, _SHARED_PROMPT)
            reason = "pass"
        except (ScriptAbort, ScriptHalt) as exc:
            reason = exc.reason_code
    return os.getpid(), start, reason, output, closed.is_set()


def _spawn_call(root, model, responses, timeout, stop, rate, visual, ready, collect):
    collect.send(("ready", os.getpid()))
    assert ready.wait(15)
    collect.send(_shared_call(root, model, responses, timeout, stop, rate, visual=visual))
    collect.close()


def _child(ctx, root, model, responses=((200, None),), *, timeout=10000, rate=rate_limit._RATE, visual=False):
    result, output = ctx.Pipe(False)
    ready, stop = ctx.Event(), ctx.Event()
    proc = ctx.Process(target=_spawn_call, args=(root, model, responses, timeout, stop, rate, visual, ready, output))
    proc.start()
    output.close()
    assert result.poll(12)
    label, pid = result.recv()
    assert label == "ready" and pid != os.getpid()
    return SimpleNamespace(result=result, ready=ready, stop=stop, proc=proc)


def _collect(child):
    assert child.result.poll(15), "model worker did not report"
    result = child.result.recv()
    child.proc.join(4)
    assert child.proc.exitcode == 0, child.proc.exitcode
    child.result.close()
    return result


def _cleanup(children):
    for child in children:
        if child.proc.is_alive():
            child.proc.kill()
            child.proc.join(4)
        child.result.close()


def _scope(model):
    cfg = _shared_config(model)
    return rate_limit.fingerprint(cfg["base_url"] + "/chat/completions", model, cfg["api_key"])


def _pending(root, scope):
    con = sqlite3.connect(Path(root) / "quota.sqlite3", timeout=.2)
    try:
        return con.execute("SELECT count(*) FROM waiter WHERE scope=?", (scope,)).fetchone()[0]
    finally:
        con.close()


def _wait(predicate, timeout=4):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "model wait condition did not become true"
        time.sleep(.015)


def _pause(root, model, seconds, *, rate=rate_limit._RATE):
    limiter = ModelRateLimiter(root, rate=rate)
    asyncio.run(limiter.penalize(_scope(model), seconds, deadline=time.monotonic() + .5))


def _direct(root, model, responses=((200, None),), *, timeout=10000, rate=rate_limit._RATE):
    return _shared_call(root, model, responses, timeout, None, rate)


def check_shared_fifo(ctx, root):
    assert rate_limit._RATE == .5 and rate_limit._BURST == 2
    s = _scope("fixture-fair-model")
    model = "fixture-fair-model"
    children = [_child(ctx, root, model, visual=i % 2 == 0) for i in range(3)]
    other = _child(ctx, root, "fixture-independent-model")
    children.append(other)
    try:
        first, second = _direct(root, model), _direct(root, model)
        assert first[2] == second[2] == "pass"
        assert second[3][0] - first[3][0] < 1
        # Keep all three workers pending long enough to observe the FIFO order.
        _pause(root, model, 1)
        for index, child in enumerate(children[:3]):
            child.ready.set()
            _wait(lambda index=index: _pending(root, s) == index + 1)
        other.ready.set()
        independent = _collect(other)
        outcomes = [_collect(child) for child in children[:3]]
        assert independent[2] == "pass" and independent[3][0] < outcomes[0][3][0]
        assert all(row[2] == "pass" and len(row[3]) == 1 and row[4] for row in outcomes)
        times = [second[3][0]] + [row[3][0] for row in outcomes]
        assert all(b - a >= 1.9 for a, b in zip(times, times[1:])), times
        assert not _pending(root, s)
        assert len({row[0] for row in outcomes}) == 3
    finally:
        _cleanup(children)


def check_shared_penalty(ctx, root):
    rate = 4.0
    model = "fixture-throttled-model"
    peers = [_child(ctx, root, model, rate=rate),
             _child(ctx, root, "fixture-nonthrottled-model", rate=rate),
             _child(ctx, root, model, responses=((429, "2"),), timeout=650, rate=rate)]
    peer, independent, fail = peers
    try:
        fail.ready.set()
        limited = _collect(fail)
        assert limited[2] == "model_budget_exceeded" and len(limited[3]) == 1
        _pause(root, model, .02, rate=rate)  # A short later hint cannot shorten the saved penalty.
        peer.ready.set()
        independent.ready.set()
        parallel = _collect(independent)
        result = _collect(peer)
        assert parallel[2] == result[2] == "pass"
        assert parallel[3][0] - limited[3][0] < 1
        assert result[3][0] - limited[3][0] >= 1.98
    finally:
        _cleanup(peers)

    # Last response is still published to a later process, even though there will be no retry.
    third = "fixture-terminal-model"
    finished = _direct(root, third, ((500, "0"), (502, "0"), (503, "2")), rate=rate, timeout=2600)
    assert finished[2] == "model_empty" and len(finished[3]) == 3
    restart = _child(ctx, root, third, timeout=500, rate=rate)
    try:
        restart.ready.set()
        outcome = _collect(restart)
        assert outcome[2] == "model_budget_exceeded" and not outcome[3]
    finally:
        _cleanup([restart])


def check_cancel_restart_lock(ctx, root):
    rate = 4.0
    model = "fixture-cancel-model"
    first = _direct(root, model, rate=rate)
    assert first[2] == "pass"
    _pause(root, model, 2.0, rate=rate)
    children = [_child(ctx, root, model, rate=rate), _child(ctx, root, model, rate=rate),
                _child(ctx, root, model, rate=rate)]
    stopped, killed, later = children
    try:
        stopped.ready.set()
        _wait(lambda: _pending(root, _scope(model)) == 1)
        stopped.stop.set()
        outcome = _collect(stopped)
        assert outcome[2] == "cancelled" and not outcome[3] and outcome[4]
        assert not _pending(root, _scope(model))
        killed.ready.set()
        _wait(lambda: _pending(root, _scope(model)) == 1)
        killed.proc.kill()
        killed.proc.join(4)
        later.ready.set()
        successful = _collect(later)
        assert successful[2] == "pass" and len(successful[3]) == 1
        assert not _pending(root, _scope(model))
    finally:
        _cleanup(children)

    lock = sqlite3.connect(Path(root) / "quota.sqlite3", timeout=1)
    try:
        lock.execute("BEGIN IMMEDIATE")
        before = time.monotonic()
        refused = _direct(root, model, rate=rate, timeout=1400)
        assert refused[2] == "model_rate_state_unavailable" and not refused[3]
        assert time.monotonic() - before < 1, "blocked lock exceeded bounded retry window"
    finally:
        lock.rollback()
        lock.close()

    for file in Path(root).iterdir():
        state = file.read_bytes()
        for secret in (_SHARED_SECRET, _SHARED_PROMPT, _SHARED_IMAGE, model, _shared_config(model)["base_url"]):
            assert secret.encode() not in state, "limiter state leaked request content"
    (Path(root) / "quota.sqlite3").write_bytes(b"bad quota data")
    refused = _direct(root, model, rate=rate)
    assert refused[2] == "model_rate_state_unavailable" and not refused[3]


def check_epoch_and_capacity(ctx, root):
    rate = 4.0
    model = "fixture-epoch-model"
    assert _direct(root, model, rate=rate)[2] == "pass"
    _pause(root, model, 1.5, rate=rate)
    with sqlite3.connect(Path(root) / "quota.sqlite3") as con:
        con.execute("UPDATE clock SET wall=wall-60")
    first = _direct(root, model, rate=rate, timeout=400)
    assert first[2] == "model_budget_exceeded" and not first[3]
    with sqlite3.connect(Path(root) / "quota.sqlite3") as con:
        now, wall = con.execute("SELECT mono,wall FROM clock").fetchone()
        before = con.execute("SELECT penalty FROM bucket WHERE scope=?", (_scope(model),)).fetchone()[0]
        assert abs((time.time() - wall) - (time.monotonic() - now)) < 1
    continued = _direct(root, model, rate=rate, timeout=400)
    assert continued[2] == "model_budget_exceeded" and not continued[3]
    con = sqlite3.connect(Path(root) / "quota.sqlite3")
    try:
        assert con.execute("SELECT penalty FROM bucket WHERE scope=?", (_scope(model),)).fetchone()[0] == before
    finally:
        con.close()
    time.sleep(max(0, before - time.monotonic()) + .03)
    assert _direct(root, model, rate=rate)[2] == "pass"

    # Fill the bounded queue with fixture tickets while a connection is in cooldown.
    _pause(root, model, 2.0, rate=rate)
    with sqlite3.connect(Path(root) / "quota.sqlite3") as con:
        expiry = time.monotonic() + 1.3
        con.executemany("INSERT INTO waiter(token,scope,expires) VALUES(?,?,?)",
                        [(f"fixture-{i}", _scope(model), expiry) for i in range(rate_limit._MAX_QUEUE)])
    refused = _direct(root, model, rate=rate, timeout=3000)
    assert refused[2] == "model_rate_capacity" and not refused[3]


def check_active_stop():
    class HangingTransport(FixtureTransport):
        async def reply(self, request):
            cancelled.set()
            await asyncio.Event().wait()

    cancelled = threading.Event()
    transport = HangingTransport([])
    owner, _ = case(timeout_ms=2200)
    def stop_active():
        if cancelled.is_set():
            raise ScriptHalt("offline active cancel", reason_code="cancelled")
    owner._guard = stop_active
    with fixture_client(transport):
        started = time.monotonic()
        try:
            model_call.complete(owner, "offline cancellation")
        except ScriptHalt as exc:
            assert exc.reason_code == "cancelled"
        else:
            raise AssertionError("active model request was not stopped")
        assert time.monotonic() - started < .5 and transport.closed.is_set()


def check_cross_worker():
    ctx = mp.get_context("spawn")
    for check in (check_shared_fifo, check_shared_penalty, check_cancel_restart_lock, check_epoch_and_capacity):
        with TemporaryDirectory(prefix="fixture-model-cross-worker-") as root:
            check(ctx, root)
    original = rate_limit.fingerprint("https://EXAMPLE.invalid:443/v1/chat/completions", "model", _SHARED_SECRET)
    assert original == rate_limit.fingerprint("https://example.invalid/v1/chat/completions", "model", _SHARED_SECRET)
    assert original != rate_limit.fingerprint("https://example.invalid/v1/chat/completions", "other", _SHARED_SECRET)
    assert original != rate_limit.fingerprint("https://example.invalid/v1/chat/completions", "model", "other")
    print("OK: real spawn token rate/burst, FIFO across LLM/VLM and direct calls, shared terminal cooldown, cancel, dead queue, epoch recovery, capacity, lock/corruption and no plaintext state")


if __name__ == "__main__":
    mp.freeze_support()
    with patch.object(model_call, "_provider", return_value=PROVIDER):
        check_successes()
        check_failure_cases()
        check_deadlines()
        check_active_stop()
    print("OK: bounded HTTP model retries, deadline/cancelled stream, and closure with and without a caller loop")
    check_cross_worker()
