"""Offline OTP broker proof: eight real spawn workers and fake IMAP."""
from __future__ import annotations

import contextlib
import io
import json
import multiprocessing as mp
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from email.message import EmailMessage
from email.utils import formatdate
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mino_scout.platform.android import hierarchy as H, u2_broker as u2
from mino_scout.plugins import mail_broker as M, mail_otp
from mino_scout.runtime.script_exec import ScriptHalt
from mino_scout.server_comm import callbacks, mail_ipc, protocol as P

OWNER = "offline-owner"
ORIGIN = "https://fixture.invalid"
INBOX = "inbox@fixture.invalid"
SENDER = "sender@fixture.invalid"
SECRET = "offline-fixture-secret-never-print"
POLICY = {"otp_mode": "gmail", "otp_from_allowlist": [SENDER], "otp_subject_contains": "Login",
          "otp_poll_interval_ms": 200, "otp_max_wait_ms": 8000}


class FakeMailbox:
    sock = None

    def __init__(self):
        self._lock = threading.Lock()
        self.messages = {}
        self.epoch, self.next_uid = 7, 501
        self.searches, self.fetches = [], []
        self.connects, self.open, self.max_open = 0, 0, 0
        self.body_entered, self.body_release = threading.Event(), threading.Event()
        self.slow_uid = None

    def add(self, uid, recipient, code, *, sender=SENDER, subject="Login", update=True, reply_uid=None):
        with self._lock:
            msg = EmailMessage()
            msg["To"], msg["From"], msg["Date"], msg["Subject"] = recipient, sender, formatdate(usegmt=True), subject
            msg.set_content("Verification code: " + code)
            self.messages[uid] = (msg.as_bytes(), reply_uid)
            if update:
                self.next_uid = max(self.next_uid, uid + 1)

    def connect(self, host, port, inbox, pwd, *, guard, io_timeout, stats):
        assert (host, port, inbox, pwd) == ("imap.fixture.invalid", 993, INBOX, SECRET)
        with self._lock:
            self.connects += 1
            self.open += 1
            self.max_open = max(self.open, self.max_open)
        return self

    def noop(self):
        return "OK", []

    def status(self, mailbox, fields):
        assert mailbox == "INBOX" and fields == "(UIDVALIDITY UIDNEXT)"
        return "OK", [f"INBOX (UIDVALIDITY {self.epoch} UIDNEXT {self.next_uid})".encode()]

    def uid(self, method, *args):
        if method == "SEARCH":
            with self._lock:
                self.searches.append((time.monotonic(), args[0]))
                # Include out-of-range UIDs to emulate n:* oddities.
                return "OK", [b" ".join(str(n).encode() for n in self.messages)]
        assert method == "FETCH"
        rows = []
        for uid in map(int, args[0].split(",")):
            with self._lock:
                self.fetches.append((uid, args[1]))
                blob, reply_uid = self.messages[uid]
            if "HEADER.FIELDS" in args[1]:
                payload = blob.split(b"\n\n", 1)[0] + b"\r\n\r\n"
                actual_uid = uid
            else:
                if uid == self.slow_uid:
                    self.body_entered.set()
                    assert self.body_release.wait(9)
                payload = blob
                actual_uid = uid if reply_uid is None else reply_uid
            rows.append((f"1 (UID {actual_uid} RFC822.SIZE {len(blob)} BODY[] {{{len(payload)}}}".encode(), payload))
        return "OK", rows

    def logout(self):
        with self._lock:
            self.open -= 1
        return "BYE", []


def fixtures(inbox, broker):
    ctx = contextlib.ExitStack()
    ctx.enter_context(patch.object(M, "BROKER", broker))
    ctx.enter_context(patch.object(mail_ipc, "BROKER", broker))
    ctx.enter_context(patch.object(mail_otp, "_open_inbox", side_effect=inbox.connect))
    ctx.enter_context(patch("mino_scout.config.load_config", return_value={"plugin_owner_user_id": OWNER,
                    "plugin_owner_nexus": ORIGIN, "plugin_storage_version": 2}))
    ctx.enter_context(patch("mino_scout.plugins.paths.load_config", return_value={"plugin_owner_user_id": OWNER,
                    "plugin_owner_nexus": ORIGIN, "plugin_storage_version": 2}))
    ctx.enter_context(patch("mino_scout.plugins.state.plain_value",
                    side_effect=lambda _c, _p, key: INBOX if key == "inbox_address" else "imap.fixture.invalid"))
    ctx.enter_context(patch("mino_scout.plugins.state.secret_value", return_value=SECRET))
    return ctx


def bind_account(job, account, recipient, policy=POLICY):
    query = P.Execute(run_id=job.run_id, step_idx=-1, sn="offline", capability_id="script.callback",
                      params={"op": "account", "task_id": job.task_id, "attempt_id": job.attempt_id})
    reply = P.Result(run_id=job.run_id, step_idx=-1, status=P.EventStatus.PASS,
                     data={"id": account, "email": recipient, "login_policy": policy})
    job.note_account(query, reply)


def wait_until(predicate, timeout=10):
    end = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < end, "offline condition did not complete"
        time.sleep(.02)


def read_one(pipe):
    assert pipe.poll(15), "worker did not report offline status"
    return pipe.recv()


def worker(pipe, report, index, ready, cancelled):
    H.bind_worker(None, "", f"run-{index}", f"attempt-{index}", mail_pipe=pipe)
    rpc = mail_ipc.client(H.worker_mail_call)
    telemetry = []
    recipient = f"worker{index}@fixture.invalid"
    ident = f"account-{index}"

    def check():
        if cancelled.is_set():
            raise ScriptHalt("offline cancellation", reason_code="cancelled")

    case = SimpleNamespace(core=SimpleNamespace(node_id="offline", _mail_rpc=rpc), _guard=check, deadline=0,
                           _otp_requests={}, _mail_to=recipient, _report=lambda *args: telemetry.append(args[-2].data))
    account = SimpleNamespace(id=ident, email=recipient, otp="", otp_policy=POLICY)
    request = callbacks.otp_request(case, account)
    report.send(("prepared", request))
    assert ready.wait(12)
    try:
        code = callbacks.otp(case, account, request=request)
        success = code == f"4720{index:02d}"
        assert all(secret not in json.dumps(telemetry) for secret in (SECRET, code, recipient, request, "UIDNEXT"))
        report.send(("result", success))
    except ScriptHalt as exc:
        report.send(("stopped", exc.reason_code))
    finally:
        pipe.close()
        report.close()


def spawn_many(inbox, broker, pool):
    ctx = mp.get_context("spawn")
    ready = ctx.Event()
    rows = []
    core = SimpleNamespace(node_id="offline", _plugins_ready=True)
    inbox.add(500, "worker0@fixture.invalid", "123456")
    try:
        for i in range(8):
            parent, child = ctx.Pipe()
            read, write = ctx.Pipe(False)
            stopped = threading.Event()
            cancelled = ctx.Event()
            proc = ctx.Process(target=worker, args=(child, write, i, ready, cancelled))
            proc.start()
            child.close()
            write.close()
            life = lambda stopped=stopped, proc=proc: not stopped.is_set() and proc.exitcode is None
            job = mail_ipc.JobMail(core, owner=OWNER, origin=ORIGIN, run_id=f"run-{i}",
                                  task_id=f"task-{i}", attempt_id=f"attempt-{i}", live=life)
            bind_account(job, f"account-{i}", f"worker{i}@fixture.invalid")
            thread = threading.Thread(target=u2.serve_worker, kwargs={"pipe": parent, "serial": "",
                "run_id": job.run_id, "attempt_id": job.attempt_id, "stopped": lambda life=life: not life(),
                "write_allowed": lambda: False, "mail": job}, daemon=True)
            rows.append((proc, job, read, stopped, cancelled, thread))
            thread.start()
        tokens = []
        for _, _, read, *_ in rows:
            label, token = read_one(read)
            assert label == "prepared"
            tokens.append(token)
        assert len(set(tokens)) == 8 and inbox.connects == inbox.max_open == 1
        try:
            rows[0][1].dispatch("mail.status", {"request": tokens[1]}, time.monotonic() + 1)
        except mail_otp.MailOtpError as error:
            assert str(error) == "otp_request_invalid"
        else:
            raise AssertionError("cross-worker request was accepted")
        ready.set()
        wait_until(lambda: bool(inbox.searches))
        rows[6][4].set()
        rows[7][0].kill()
        rows[7][0].join(5)
        inbox.add(510, "worker0@fixture.invalid", "114411", sender=f"spoof-{SENDER}")
        inbox.add(511, "worker0@fixture.invalid", "114412", subject="other")
        inbox.add(512, "worker1@fixture.invalid", "114413", reply_uid=501)
        inbox.add(513, "worker1extra@fixture.invalid", "114414")
        since = time.time() - 2
        direct = pool.submit(M.request_direct, core, {"to_address": "direct@fixture.invalid", "since_ts": since,
                              "from_allowlist": [SENDER], "max_wait_ms": 6000},
                             end=time.monotonic() + 7, stopped=lambda: False, diagnostics={})
        for i in range(8):
            inbox.add(520 + i, f"worker{i}@fixture.invalid", f"4720{i:02d}")
        inbox.add(550, "direct@fixture.invalid", "481599")
        for i, (_, _, read, *_) in enumerate(rows[:-1]):
            assert read_one(read) == (("stopped", "cancelled") if i == 6 else ("result", True))
        assert direct.result(8) == "481599"
        wait_until(lambda: inbox.open == 0)
        assert inbox.connects == inbox.max_open == 1
        assert all(b[0] - a[0] >= 1.98 for a, b in zip(inbox.searches, inbox.searches[1:]))
        assert 2 <= len(inbox.searches) <= 5, len(inbox.searches)
        assert any("UID 501:*" in query for _, query in inbox.searches)
        assert not any(uid in {500, 510, 511, 513, 526, 527} and "HEADER" not in fields
                       for uid, fields in inbox.fetches)
    finally:
        for proc, job, read, stopped, _, thread in rows:
            stopped.set()
            job.close()
            proc.join(1)
            if proc.is_alive():
                proc.kill()
                proc.join(4)
            read.close()
            thread.join(2)
            assert not thread.is_alive()


def late_receipt(inbox, broker):
    core = SimpleNamespace(node_id="offline", _plugins_ready=True)
    box = broker.configured(core)
    scope = object()
    inbox.slow_uid = 600
    inbox.add(600, "late@fixture.invalid", "821361")
    active = threading.Event()
    active.set()
    req = broker.submit(box, scope, filters=M._filters("late@fixture.invalid", [], "", 200),
                        deadline=time.monotonic() + 5, live=active.is_set, since=time.time() - 2)
    try:
        assert inbox.body_entered.wait(6)
        active.clear()
        broker.close_scope(scope)
    finally:
        inbox.body_release.set()
    wait_until(lambda: inbox.open == 0)
    try:
        broker.poll(scope, req)
    except mail_otp.MailOtpError as error:
        assert str(error) == "otp_request_invalid"
    else:
        raise AssertionError("cancelled OTP delivered late")


def classify():
    import imaplib
    for raw, expected in (("[AUTHENTICATIONFAILED] rejected", ("otp_imap_auth_failed", False)),
                          ("[ALERT] Too many simultaneous connections; vendor text", ("otp_imap_rate_limited", True)),
                          ("[ALERT] unknown vendor text", ("otp_imap_protocol_failed", False))):
        assert mail_otp._transport_error(imaplib.IMAP4.error(raw), "login") == expected


def no_plain_cache():
    from mino_scout.core import ScoutCore
    from mino_scout.plugins import service
    from mino_scout.runtime import secret_redaction as redaction

    core = ScoutCore({}, node_id="offline")
    core._plugins_ready = True
    req = P.Execute(run_id="otp-cache", step_idx=1, sn="offline", capability_id="plugin.gmail.fetch_otp",
                    params={"to_address": "cache@fixture.invalid"})
    with patch.object(service, "request_direct", return_value="961034") as direct:
        first, repeat = core.execute(req), core.execute(req)
    assert first.raw_response["code"] == "961034"
    assert repeat.status == P.EventStatus.BLOCKED and repeat.raw_response == {"reason_code": "otp_result_consumed"}
    assert direct.call_count == 1
    redaction.remember_otp("961034")
    redaction.remember("961034")  # Subsequent sensitive input cannot cache raw OTP again.
    assert "961034" not in redaction._values
    assert "961034" not in redaction.sanitize("code=961034 / adjacent=09610340")


def main():
    classify()
    no_plain_cache()
    inbox, broker = FakeMailbox(), M.MailBroker()
    silence = io.StringIO()
    with fixtures(inbox, broker), ThreadPoolExecutor(2) as pool, contextlib.redirect_stderr(silence):
        spawn_many(inbox, broker, pool)
        late_receipt(inbox, broker)
    assert all(value not in silence.getvalue() for value in [SECRET, INBOX, "821361", "481599"])
    print("PASS: eight spawn workers + direct OTP, one connection, coalesced polling, binding, stop and late-result drop")


if __name__ == "__main__":
    mp.freeze_support()
    main()
