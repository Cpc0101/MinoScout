"""Exercise retired generations, redaction spill and archive limits in an isolated process."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dataclasses import replace
from mino_scout.platform.web.playwright_hub import PlaywrightHub
from mino_scout.runtime import secret_redaction as redaction
from mino_scout.runtime.request_guard import RequestGuard
from mino_scout.server_comm.protocol import Execute
from types import SimpleNamespace


def check():
    generation = PlaywrightHub()
    for i in range(3000):
        generation.note_lane(str(i))
    assert len(generation._run_tokens) <= 1
    generation.retire_lane("2999")
    assert not generation._lane_open("2999")
    old = generation._local.lane_token
    generation.note_lane("2999")
    assert old != generation._local.lane_token and generation._lane_open("2999")

    terms = [f"{i:08x}secret{i}" for i in range(600)]
    for term in terms:
        redaction.remember(term)
    assert len(redaction._values) <= 256
    assert all(term not in redaction.sanitize("wrapped:" + term) for term in terms)
    long = "S" * 10000
    redaction.remember(long)
    assert long not in redaction._values and long not in redaction.sanitize("prefix" + long)
    for i in range(500000, 500300):
        redaction.remember_otp(str(i))
    assert all(str(i) not in redaction.sanitize(f"code: {i}") for i in range(500000, 500300))

    guard = RequestGuard(ttl=0)
    req = Execute(run_id="run", sn="phone", capability_id="tap_xy", step_idx=1)
    result = SimpleNamespace(raw_response={"execution": {"execution_started": "yes"}}, status="pass")
    for i in range(1, 3001):
        row = replace(req, step_idx=i)
        state, ticket = guard.begin(row)
        assert state == "new"
        guard.finish(row, result, ticket=ticket)
    guard.expire()
    assert not guard.requests
    assert guard.begin(req)[0] == "request_receipt_expired" and guard.owns("run", 1)
    assert guard.stop_evidence("run", 1, "phone")["stop_confirmed"]
    for i in range(3000):
        guard.stop(str(i), "cancelled", {"run_id": str(i), "step_idx": 3}, terminal=True)
    assert len(guard.runs) <= 512
    assert guard.stopped("0") == dict(state="terminal", reason_code="cancelled", action_ref={"run_id": "0", "step_idx": 3})
    assert not guard.stopped("other")
    print("PASS: 3,000 live/retired lanes and exact TTL replay fences, original stop proof, bounded hot redaction and old secret/OTP masking")


if __name__ == "__main__":
    check()
