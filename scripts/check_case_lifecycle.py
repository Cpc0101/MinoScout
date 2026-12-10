#!/usr/bin/env python3
"""Offline runtime smoke in disposable workspaces; no device or network calls."""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
from email.message import EmailMessage
from email.utils import formatdate
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hardening_fixture import patch_source

from mino_scout.runtime import debug_commands, debug_session, script_exec
from mino_scout.runtime.records import RecordStore, Recorder
from mino_scout.runtime.workspaces import source_snapshot
from mino_scout.server_comm import protocol as P


def wait_for(read, ready):
    end = time.monotonic() + 10
    while time.monotonic() < end:
        value = read()
        if ready(value):
            return value
        time.sleep(0.02)
    raise AssertionError("Offline runtime did not complete within 10 seconds")


def source(root, body, expectations=("E1",)):
    path = root / "tests/REQ/C1.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.with_suffix(".yaml").write_text("case_id: C1\nsource:\n  revision: fixture\npreconditions: []\nsteps: []\nexpectations:\n" +
        "".join(f"  - id: {ref}\n    text: {ref}\n" for ref in expectations), encoding="utf-8")
    return "tests/REQ/C1.py"


def record(store, kind, path):
    ident = kind + str(time.time_ns())
    payload = P.ScriptRun(run_id=ident, task_id=ident, session_id=ident, attempt_id=ident,
        owner_user_id="fixture", case_id="C1", sn="offline-phone", platform="android",
        repo_url="https://example.invalid/repo", branch="", revision="", script_path=path,
        execution_kind=kind)
    payload.device_hint = {"env": "test", "app_key": "sample"}
    meta = {key: getattr(payload, key) for key in ("run_id", "session_id", "case_id", "sn", "platform", "owner_user_id", "execution_kind")}
    store.create(ident, ident, meta, ident)
    store.start(ident, ident)
    core = SimpleNamespace(node_id="offline", _recording=Recorder(store, ident, ident))
    return core, payload


def notes(store, payload):
    return [e["payload"]["text"] for e in store.events(payload.task_id, payload.attempt_id, limit=200)["items"]
            if e["type"] == "script/note" and "text" in e["payload"]]


SOURCE = {'case_id': 'C1', 'preconditions': 'P1: Application is ready',
          'steps': 'S1: Open the application', 'expectations': 'E1: READY is displayed'}
BINDING = {'kind': 'feishu_sheet', 'url': 'https://offline.feishu.cn/sheets/TOKEN', 'sheet_id': 'offline',
           'range': 'A2:D2', 'case_id': 'C1', 'columns': {'case_id': 'A', 'preconditions': 'B', 'steps': 'C', 'expectations': 'D'}}
HEADER = "CASE_SOURCE = " + repr(BINDING) + "\nRUN_PURPOSE = 'regression'\nMODEL_POLICY = {'mode': 'off'}\nCASE_ACTIONS = {'S1': ['launch_app']}\n"
PREFIX = '''def run(case):
    app = case.init(case.config.sample)
    with case.nexus.prep('Verify readiness', source_ref='P1'):
        case.nexus.assert_equal(app.observe(field='text_present', text='READY'), True)
    with case.nexus.do('Open the application', source_ref='S1'):
        app.launch()
'''
GOOD = PREFIX + '''    with case.nexus.check('Read readiness', source_ref='E1'):
        case.nexus.assert_equal(app.observe(field='text_present', text='READY'), True)
'''


def prepare(root):
    root.mkdir(parents=True, exist_ok=True)
    (root / 'config.yaml').write_text('apps:\n  sample:\n    platform: android\n    app_id: fixture-app\n    package: com.example.fixture\n')
    (root / 'tests/REQ').mkdir(parents=True, exist_ok=True)


def write_source(root, body=GOOD, *, header=HEADER):
    path = 'tests/REQ/C1.py'
    (root / path).write_text(header + body, encoding='utf-8')
    return path


class Channel:
    def __init__(self, actual_build='1.0'):
        self.actual_build, self.writes = actual_build, []
    def supports(self, capability):
        return True
    def execute(self, event, ctx):
        if event.capability_id != 'get_app_version':
            self.writes.append(event.capability_id)
        return SimpleNamespace(status=P.EventStatus.PASS, summary='Synthetic response', executor_used='adb',
            raw_response={'version_name': self.actual_build} if event.capability_id == 'get_app_version' else
                {'execution': {'execution_started': 'yes', 'phase': 'completed'}})


def execution_record(store, root, source=SOURCE, *, body=GOOD, header=HEADER, contract=True, build='', memories=None, sn='offline-phone'):
    import time
    path = write_source(root, body, header=header)
    ident = 'fixture' + str(time.time_ns())
    channel = Channel()
    payload = P.ScriptRun(run_id=ident, task_id=ident, session_id=ident, attempt_id=ident,
        owner_user_id='fixture', case_id='C1', sn=sn, platform='android', repo_url='https://example.invalid/repo',
        branch='', revision='a'*40, script_path=path, expected_build=build)
    payload.device_hint = {'env': 'test', 'app_id': 'fixture-app', 'app_key': 'sample', 'package': 'com.example.fixture', 'surface': ''}
    if contract:
        memories = memories or []
        payload.execution_contract = {'contract': 'case_execution.v1', 'workflow_id': 'fixture-workflow', 'source_read_id': 'fixture-read', 'source_content_hash': 'b'*64,
            'source_text': dict(source), 'source_text_hash': P.execution_digest(source), 'script_commit': payload.revision,
            'target': {'app_id':'fixture-app','platform':'android','environment':'test','surface':'','package':'com.example.fixture','build':build,'sn':payload.sn},
            'inputs_hash': P.execution_digest({}), 'environment_hash': 'e'*64,
            'knowledge': {'as_of':'2026-11-29T00:00:00+00:00','context_id':'','context_hash':P.execution_digest(memories),
                          'status':'checked','items':memories,'required_refs':[r['revision_id'] for r in memories if r['kind'] in {'correction','business_rule'}]}}
    meta = {key: getattr(payload,key) for key in ('task_id','attempt_id','run_id','session_id','case_id','sn','platform','owner_user_id','execution_kind','revision','script_path')}
    meta['node_id'] = 'offline'
    store.create(ident,ident,meta,ident)
    store.start(ident,ident)
    core = SimpleNamespace(node_id='offline',executors={'adb':channel},_recording=Recorder(store,ident,ident),
        _hierarchy_fields=lambda *args, **kwargs: (P.EventStatus.PASS, {'nodes':[{'text':'READY','visible':True,'enabled':True}], 'source':'synthetic', 'observation':{'truncated':False}}))
    return core,payload,channel


def runtime_smoke(base):
    fixture_record = execution_record
    from unittest.mock import patch
    from mino_scout.runtime import script_source
    root = base / 'authoring'
    prepare(root)
    (root / 'pretest.py').write_text("def pretest(case):\n    case.nexus.note('project_pre')\n")
    (root / 'posttest.py').write_text("def posttest(case):\n    case.nexus.note('project_post')\n")
    hooks = "def pretest(case):\n    case.nexus.note('case_pre')\ndef posttest(case):\n    case.nexus.note('case_post')\n"
    good = GOOD + hooks
    store = RecordStore(base / 'execution')
    raw = {'complete':True, 'table':[[SOURCE[k] for k in ('case_id','preconditions','steps','expectations')]]}
    with patch_source(return_value=raw):
        core, payload, channel = fixture_record(store, root, body=good)
        outcome = script_exec.run(core, payload, root, deadline=time.monotonic()+10, stop=threading.Event())
        assert outcome['status']=='pass', outcome
        assert notes(store,payload)==['project_pre','case_pre','case_post','project_post']
        for body, reason in [
            (PREFIX + "    with case.nexus.check('empty', source_ref='E1'):\n        pass\n", 'script_admission_failed'),
            (PREFIX + GOOD[len(PREFIX):].replace("text='READY'), True)", "text='READY'), False)"), 'assertion_failed'),
            (good.replace("case.nexus.note('case_post')", "raise ValueError('cleanup failed')"), 'script_failed')]:
            formal_core, formal_payload, _ = fixture_record(store,root,body=body)
            result=script_exec.run(formal_core,formal_payload,root,deadline=time.monotonic()+10,stop=threading.Event())
            assert result['reason_code']==reason and result['status']!='pass', result
        write_source(root,good)
        core,payload=record(store,'debug','debug.py')
        core.executors={'adb':channel}
        core._hierarchy_fields=lambda *args,**kw: (P.EventStatus.PASS, {'nodes':[{'text':'READY','visible':True}], 'observation':{'truncated':False}})
        payload.workspace=str(root)
        stop=threading.Event();errors=[]
        def worker():
            try: debug_session.run(core,payload,store,stop)
            except BaseException as exc: errors.append(exc)
        old_cwd=Path.cwd();thread=threading.Thread(target=worker,daemon=True);thread.start()
        try:
            wait_for(lambda:store.metadata(payload.task_id,payload.attempt_id),lambda m:m.get('debug_state')=='ready')
            def execute(body):
                write_source(root,body)
                request=str(time.time_ns())
                debug_commands.submit(store,payload.task_id,payload.attempt_id,{'client_request_id':request,'script_path':'tests/REQ/C1.py'})
                result=wait_for(lambda:debug_commands.current(store,payload.task_id,payload.attempt_id,request),lambda r:r and r['state']=='completed')['result']
                return request,result
            evidence_request,result=execute(good)
            assert result['status']=='completed' and result['case_lifecycle_completed'] is True, result
            request=str(time.time_ns())
            debug_commands.submit(store,payload.task_id,payload.attempt_id,{'client_request_id':request,'kind':'checkpoint','script_path':'tests/REQ/C1.py','stage':'path_validated','evidence_request_id':evidence_request})
            checkpoint=wait_for(lambda:debug_commands.current(store,payload.task_id,payload.attempt_id,request),lambda r:r and r['state']=='completed')['result']
            assert checkpoint['status']=='completed' and checkpoint['checkpoint']['dependency_hashes'],checkpoint
            _,result=execute(PREFIX + "    with case.nexus.check('empty', source_ref='E1'):\n        pass\n")
            assert result['status']=='blocked' and result['reason_code']=='script_admission_failed',result
            _,result=execute(good.replace("case.nexus.note('case_post')","raise ValueError('cleanup failed')"))
            assert result['status']=='failed' and notes(store,payload)[-1]=='project_post',result
            _,result=execute(good)
            assert result['status']=='completed',result
            # The production debug worker automatically budgets read-only fragments;
            # changing source bytes or request IDs is not fresh UI evidence.
            def fragment(index):
                request='probe-' + str(index)
                debug_commands.submit(store,payload.task_id,payload.attempt_id,{'client_request_id':request,
                    'code':"RUN_PURPOSE = 'authoring'\nMODEL_POLICY = {'mode': 'off'}\napp.hierarchy()\n# " + str(index)})
                return wait_for(lambda:debug_commands.current(store,payload.task_id,payload.attempt_id,request),
                    lambda r:r and r['state']=='completed')['result']
            for index in range(4):
                result=fragment(index)
                assert result['status']==('blocked' if index==3 else 'completed'),result
            assert result['reason_code']=='investigation_no_progress',result
            def write_fragment(request):
                before=len(channel.writes)
                debug_commands.submit(store,payload.task_id,payload.attempt_id,{'client_request_id':request,
                    'code':"RUN_PURPOSE = 'authoring'\nMODEL_POLICY = {'mode':'off'}\napp.launch()"})
                result=wait_for(lambda:debug_commands.current(store,payload.task_id,payload.attempt_id,request),
                    lambda r:r and r['state']=='completed')['result']
                return before,result
            before,result=write_fragment('blocked-write')
            assert result['reason_code']=='investigation_no_progress' and result['execution_started']=='no',result
            assert len(channel.writes)==before, 'No-progress cannot start another write on the same path'
            core._hierarchy_fields=lambda *args,**kw: (P.EventStatus.PASS,
                {'nodes':[{'text':'CHANGED','visible':True}], 'observation':{'truncated':False}})
            result=fragment(4)
            assert result['status']=='completed',result
            before,result=write_fragment('fresh-write')
            assert result['status']=='completed' and len(channel.writes)>before,result
        finally:
            stop.set();thread.join(timeout=10);os.chdir(old_cwd)
        assert not thread.is_alive() and not errors,errors
    for extension in ('json','csv'):
        data=root/('fixture.'+extension);data.write_text('first')
        before=source_snapshot(root)[2];data.write_text('second')
        assert before!=source_snapshot(root)[2]
    print('PASS: formal hooks, actual observations, static admission, failed assertions, real debug queue, full lifecycle checkpoint, cleanup preservation and automatic repeated-fragment stop/recovery')


def mail_smoke():
    from mino_scout.plugins.mail_otp import _poll_inbox, _collect_text_parts, extract_otp_from_text
    message = EmailMessage()
    message["To"], message["From"], message["Date"] = "fixture@example.invalid", "sender@example.invalid", formatdate(usegmt=True)
    message.set_content("Your code is 123456")
    class Inbox:
        def uid(self, command, *args):
            if command == "SEARCH":
                return "OK", [b"1"]
            raw = message.as_bytes()
            return "OK", [(b"1 (UID 1 BODY[] {" + str(len(raw)).encode() + b"}", raw), b")"]
    consumed = set()
    def poll():
        return _poll_inbox(Inbox(), to_address="fixture@example.invalid", since_ts=time.time() - 5,
            from_allowlist=[], subject_contains="", seen=set(), in_window=set(), matched=set(),
            refresh=False, guard=lambda mail: None, stats={}, consumed_messages=consumed)
    assert poll() == "123456"
    assert poll() == "", "A consumed message must not satisfy a second OTP request"
    message.set_content("Your code is 654321")
    assert poll() == "654321"
    message.set_content('<html><head><style>.code {color:#123456}</style></head>'
                        '<body><script>var x=987654;</script><p style="color:#123456">'
                        'Your code is <b>654321</b></p></body></html>', subtype="html")
    assert extract_otp_from_text(_collect_text_parts(message)) == "654321"
    assert extract_otp_from_text("Code 654321; repeat 654321") == "654321"
    assert extract_otp_from_text("Reference 123456; code 654321") == ""
    body_with_year = "Your code is 654321; repeat 654321. Copyright 2026"
    assert extract_otp_from_text(body_with_year, subject="654321 is your verification code") == "654321"
    assert extract_otp_from_text(body_with_year) == ""
    assert extract_otp_from_text("Copyright 2026") == ""
    assert extract_otp_from_text("Copyright 2026", subject="Your verification code") == ""
    assert extract_otp_from_text("Your code is 2026") == "2026", "Labeled four-digit OTPs remain supported"
    assert extract_otp_from_text("654321", subject="Your verification code") == "654321"
    assert extract_otp_from_text(body_with_year, subject="123456 is your verification code") == ""
    assert extract_otp_from_text(body_with_year, subject="Codes 123456 and 654321") == ""
    assert extract_otp_from_text("Reference 123456") == ""
    message["Subject"] = "654321 是你的验证码"
    message.set_content(body_with_year)
    assert poll() == "654321", "The IMAP path must decode the subject and pass it to the parser"
    assert poll() == "", "Subject disambiguation must retain consumed-message protection"
    del message["Subject"]
    message.set_content('<html><body><p>Your code is <b>654321</b></p></body></html>', subtype="html")
    message.add_attachment(b"reference 987654", maintype="text", subtype="plain", filename="reference.txt")
    assert extract_otp_from_text(_collect_text_parts(message)) == "654321"

    class SharedInbox:
        def __init__(self):
            self.batches = []

        def uid(self, command, *args):
            if command == "SEARCH":
                return "OK", [b" ".join(str(i).encode() for i in range(1, 82))]
            ids = args[0].split(",")
            self.batches.append(ids)
            rows = []
            for ident in ids:
                item = EmailMessage()
                item["To"] = "fixture@example.invalid" if ident == "1" else "other@example.invalid"
                item["Date"] = formatdate(usegmt=True)
                item.set_content("Your code is 654321")
                raw = item.as_bytes()
                rows.append((f"1 (UID {ident} BODY[] {{{len(raw)}}}".encode(), raw))
            return "OK", rows
    inbox, seen = SharedInbox(), set()
    codes = [_poll_inbox(inbox, to_address="fixture@example.invalid", since_ts=time.time() - 5,
        from_allowlist=[], subject_contains="", seen=seen, in_window=set(), matched=set(),
        refresh=False, guard=lambda mail: None, stats={}) for _ in range(3)]
    assert codes == ["", "", "654321"], codes
    assert max(map(len, inbox.batches)) <= 40
    print("PASS: OTP subject/body confirmation, year rejection, deduplication, MIME/HTML, ambiguity, attachments, pagination")


def checkpoint_progress_smoke():
    import json
    import sqlite3
    from contextlib import contextmanager
    from mino_scout.runtime import debug_checkpoints

    class MemoryStore:
        def __init__(self):
            self.db = sqlite3.connect(":memory:")
            self.db.row_factory = sqlite3.Row

        @contextmanager
        def _db(self, task):
            yield self.db

        def metadata(self, *args):
            return {"workspace_hash": "same"}

    store = MemoryStore()
    try:
        debug_commands._table(store.db)
        for ident, contract, digest in (("legacy", "", "same"), ("valid", "case_lifecycle.v1", "same"),
                                         ("edited", "case_lifecycle.v1", "old")):
            receipt = {"stage": "path_validated", "script_path": f"tests/{ident}.py",
                       "workspace_hash": digest, "validation_contract": contract}
            store.db.execute("INSERT INTO debug_commands(attempt_id,request_id,fingerprint,body,state,created_at,result) "
                             "VALUES(?,?,?,?,?,?,?)", ("a", ident, ident, json.dumps({"timeout_sec": 60}),
                             "completed", 1, json.dumps({"checkpoint": receipt})))
        progress = debug_checkpoints.progress(store, "t", "a")
        assert progress["stale"] == 2 and progress["counts"]["path_validated"] == 1, progress
        assert debug_checkpoints.get(store, "t", "a", "valid")["validation_contract"] == "case_lifecycle.v1"
        try:
            debug_checkpoints.get(store, "t", "a", "legacy")
        except ValueError as exc:
            assert str(exc) == "debug_checkpoint_validation_required"
        else:
            raise AssertionError("Legacy checkpoint must require revalidation")
    finally:
        store.db.close()
    print("PASS: checkpoint progress excludes legacy validation and changed workspace")


def otp_request_smoke():
    from unittest.mock import patch
    from check_mail_broker import FakeMailbox, ORIGIN, OWNER, bind_account, fixtures, wait_until
    from mino_scout.plugins.mail_broker import MailBroker
    from mino_scout.server_comm.mail_ipc import JobMail
    from mino_scout.runtime.script_exec import _Scout, ScriptAbort

    jobs = []
    policy = {"otp_mode": "gmail", "otp_max_wait_ms": 4500}
    recipient = "fixture@fixture.invalid"
    core = SimpleNamespace(node_id="offline", _plugins_ready=True)

    def make_case():
        job = JobMail(core, owner=OWNER, origin=ORIGIN, run_id=f"run-{len(jobs)}",
                      task_id=f"task-{len(jobs)}", attempt_id=f"attempt-{len(jobs)}", live=lambda: True)
        bind_account(job, "fixture", recipient, policy)
        bind_account(job, "other", "other@fixture.invalid", policy)
        jobs.append(job)
        return SimpleNamespace(core=SimpleNamespace(node_id="offline", _mail_rpc=lambda op, args, *, deadline:
                               job.dispatch(op, args, deadline)), _guard=lambda: None, deadline=0,
                               _otp_requests={}, _mail_to=recipient)

    def rejected(reason, call):
        try:
            call()
        except ScriptAbort as exc:
            assert exc.status == "blocked" and exc.reason_code == reason, (exc.reason_code, reason)
        else:
            raise AssertionError("Expected rejection: " + reason)

    inbox = FakeMailbox()
    inbox.add(500, recipient, "123456")
    account = SimpleNamespace(id="fixture", email=recipient, otp="", otp_policy=policy)
    case = make_case()
    scout = _Scout(case)
    with fixtures(inbox, MailBroker()):
        try:
            rejected("otp_request_required", lambda: scout.otp(account))
            assert inbox.connects == 0
            token = scout.otp_request(account)
            assert "boundary" not in case._otp_requests[token], "UID boundary belongs to parent only"
            with patch.object(inbox, "status", return_value=("NO", [])):
                rejected("otp_environment_unavailable", lambda: scout.otp_request(account))
            token = scout.otp_request(account)
            other = SimpleNamespace(id="other", email="other@fixture.invalid", otp="", otp_policy=policy)
            rejected("otp_request_mismatch", lambda: scout.otp(other, request=token))
            rejected("otp_request_invalid", lambda: _Scout(make_case()).otp(account, request=token))
            inbox.add(501, recipient, "654321")
            with patch("mino_scout.runtime.secret_redaction.remember_otp") as remember:
                assert scout.otp(account, request=token) == "654321"
                remember.assert_called_with("654321")
            assert "UID 501:*" in inbox.searches[-1][1]
            assert all(uid != 500 for uid, _ in inbox.fetches)
            rejected("otp_request_invalid", lambda: scout.otp(account, request=token))
            old = scout.otp_request(account)
            token = scout.otp_request(account)
            rejected("otp_request_invalid", lambda: scout.otp(account, request=old))
            case._otp_requests[token]["expires"] = time.monotonic() - 1
            rejected("otp_request_expired", lambda: scout.otp(account, request=token))
            token = scout.otp_request(account)
            inbox.epoch = 8
            rejected("otp_environment_unavailable", lambda: scout.otp(account, request=token))
            assert token not in case._otp_requests
            inbox.epoch = 7
            # A legacy call still uses the parent-recorded last account, never a worker-supplied address.
            bind_account(jobs[0], "fixture", recipient, policy)
            token = scout.otp_request()
            inbox.add(502, recipient, "765432")
            with patch("mino_scout.runtime.secret_redaction.remember_otp") as remember:
                assert scout.otp_mail(request=token) == "765432"
                remember.assert_called_with("765432")
            fixed = SimpleNamespace(otp="456789", otp_policy={})
            before = inbox.connects
            assert scout.otp_request(fixed) is None and scout.otp(fixed) == "456789"
            assert inbox.connects == before
            interrupted = make_case()
            def cancelled():
                raise ScriptAbort("cancelled fixture", reason_code="cancelled", status="blocked")
            interrupted._guard = cancelled
            rejected("cancelled", lambda: _Scout(interrupted).otp_request(account))
            assert inbox.connects == before
        finally:
            for job in jobs:
                job.close()
            wait_until(lambda: inbox.open == 0)
    print("PASS: parent-owned OTP UID boundary, account/session isolation, single use, expiry, mailbox epoch and fixed-code compatibility")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="scout-lifecycle-") as directory:
        runtime_smoke(Path(directory))
        mail_smoke()
        checkpoint_progress_smoke()
        otp_request_smoke()
