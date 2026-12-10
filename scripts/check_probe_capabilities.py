#!/usr/bin/env python3
"""Disposable debug and mocked OTP/Chromium probe checks; no external access."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))


def main():
    from check_case_lifecycle import prepare, record, wait_for, Channel, HEADER
    from mino_scout.runtime import debug_session, debug_commands
    from mino_scout.runtime.records import RecordStore
    from mino_scout.runtime.case_dependencies import admission_check
    from mino_scout.runtime.probe_contract import signals
    from mino_scout.plugins.capabilities import gmail_capabilities, validate_otp
    from mino_scout.plugins import service, state
    from mino_scout.server_comm import protocol as P
    with tempfile.TemporaryDirectory(prefix='mino-probe-fixture-') as folder:
        base = Path(folder); root = base / 'repo'; prepare(root)
        (root / 'probes').mkdir()
        (root / 'probes/surface.py').write_text("RUN_PURPOSE = 'probe'\nMODEL_POLICY = {'mode':'off'}\ncase.nexus.note('auxiliary observation only')\n")
        assert admission_check(root, 'probes/surface.py')['passed']
        (root / 'tests/REQ/C1.py').write_text(HEADER + "def run(case):\n    case.nexus.note('not a business assertion')\n")
        findings = admission_check(root, 'tests/REQ/C1.py')['findings']
        assert any(f['code'] == 'case_assertion_missing' for f in findings)
        (root / 'tests/REQ/C1.py').unlink()
        store = RecordStore(base / 'records')
        core, payload = record(store, 'debug', 'debug.py')
        core.executors = {'adb': Channel()}
        core._hierarchy_fields = lambda *args, **kwargs: (P.EventStatus.PASS, {'nodes': [], 'observation': {'truncated': False}})
        payload.workspace = str(root)
        stop = threading.Event(); errors = []
        def worker():
            try:
                debug_session.run(core, payload, store, stop)
            except BaseException as error:
                errors.append(error)
        previous = Path.cwd()
        thread = threading.Thread(target=worker, daemon=True); thread.start()
        try:
            wait_for(lambda: store.metadata(payload.task_id, payload.attempt_id), lambda m: m.get('debug_state') == 'ready')
            debug_commands.submit(store, payload.task_id, payload.attempt_id, {
                'client_request_id': 'probe-one', 'script_path': 'probes/surface.py'})
            result = wait_for(lambda: debug_commands.current(store, payload.task_id, payload.attempt_id, 'probe-one'),
                              lambda r: r and r['state'] == 'completed')['result']
            assert result['status'] == 'completed' and result['result_semantics'] == 'auxiliary_probe', result
            counts = result['execution_signals']
            assert counts['debug_completed'] == 1 and counts['assertions_judged'] == 0
            assert counts['formal_case_verdicts'] == 0 and not counts['source_mapping_present']
            assert result['formal_case_verdict'] is None
            # Recorded assertions in debug still cannot become formal verdicts.
            assert signals({'status': 'completed'}, [{'status': 'pass'}], source_mapping={'case_id': 'C1'}, evidence_count=1)['execution_signals']['formal_case_verdicts'] == 0
        finally:
            stop.set(); thread.join(timeout=10); os.chdir(previous)
        assert not thread.is_alive() and not errors, errors
    now = time.time()
    params = {'to_address': 'fixture@example.invalid', 'since_ts': now - 1, 'deadline_ts': now + 60,
              'max_wait_ms': 1000, 'poll_interval_ms': 200, 'subject_contains': 'OTP', 'from_allowlist': ['sender@example.invalid']}
    assert validate_otp(params, bound=True, now=now) == params
    invalid = [dict(params, list=True), dict(params, max_wait_ms=90001), dict(params, poll_interval_ms=0),
               dict(params, since_ts='yesterday'), dict(params, from_allowlist='sender'), dict(params, max_wait_ms=True)]
    for value in invalid:
        try:
            validate_otp(value, bound=True, now=now)
        except ValueError as error:
            assert 'fixture@example.invalid' not in str(error)
        else:
            raise AssertionError('Invalid OTP parameters accepted')
    req = SimpleNamespace(params=dict(params, search='unimplemented'), execution_contract_version=1,
                          timeout_sec=10, run_id='fixture', binding_id='')
    core = SimpleNamespace(node_id='fixture', _plugins_ready=True, _requests=SimpleNamespace(stopped=lambda _: False),
                           binding_guard=SimpleNamespace(validate=lambda _: None))
    def failure(event, started, summary, command, **kwargs):
        return SimpleNamespace(status='fail', summary=summary, raw_response={})
    with patch.object(service, '_fail', side_effect=failure), patch.object(service, '_event', return_value=None), \
         patch.object(service, 'request_direct', side_effect=AssertionError('Invalid arguments must not start mailbox broker')):
        rejected = service._gmail(core, req, None, 'fixture')
        assert rejected.raw_response['operation_executed'] is False
        unsupported = service.handle_plugin_cap(core, req, 'plugin.gmail.search')
        assert unsupported.raw_response['reason_code'] == 'unsupported_capability'
        assert [c['id'] for c in unsupported.raw_response['capabilities']] == ['plugin.gmail.fetch_otp']
    req.params = params
    with patch.object(service, 'request_direct', return_value='123456') as fetch, \
         patch.object(service, 'make_event_result', side_effect=lambda event, **kwargs: SimpleNamespace(**kwargs)):
        result = service._gmail(core, req, None, 'fixture')
        assert result.raw_response['source'] == 'gmail' and 'mail_body' not in result.raw_response
        assert fetch.call_args.args[1]['subject_contains'] == 'OTP'
        assert fetch.call_args.args[1]['from_allowlist'] == ['sender@example.invalid']
    with patch.object(state, '_item', return_value={}), patch.object(state, 'account_name', return_value='fixture-account'), \
         patch.object(state, 'has_secret', return_value=False), \
         patch.object(state, 'installed', return_value=True), patch.object(state, 'configured', return_value=True):
        gmail = next(p for p in state.status_list('fixture') if p['id'] == 'gmail')
        assert gmail['capabilities'] == gmail_capabilities()
    print('PASS: real disposable debug probe; source-less/no-assertion not formal completion; static assertion rejection; OTP filters forwarded; unsupported capability discoverable; invalid/unknown parameters rejected before config/IO; no mail-content claim')


def playwright_probe_smoke():
    from playwright import sync_api
    from mino_scout.platform.web import playwright_hub as hub

    with tempfile.TemporaryDirectory(prefix="mino-playwright-probe-") as folder:
        base = Path(folder)
        package = base / "playwright" / "__init__.py"
        bundle = package.parent / "driver" / "package"
        bundle.mkdir(parents=True)
        launcher = base / ("scout.exe" if os.name == "nt" else "scout")
        node = bundle.parent / ("node.exe" if sys.platform == "win32" else "node")
        install = base / "ms-playwright"

        def write(path, contents=b"fixture", *, executable=False):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(contents)
            path.chmod(0o700 if executable else 0o600)
            return path

        write(package)
        write(launcher, executable=True)
        write(node, executable=True)
        write(bundle / "cli.js")
        write(bundle / "package.json", b'{"version":"1.49.1"}')
        revision_file = write(bundle / "browsers.json", b'{"browsers":[]}')
        chrome = [write(install / "a" / "chrome", executable=True)]
        counts = {"start": 0, "stop": 0}
        break_start = [False]
        clock = [100.0]
        entered, release = threading.Event(), threading.Event()
        pause = [False]

        def stop():
            counts["stop"] += 1

        def start():
            counts["start"] += 1
            if pause[0]:
                entered.set()
                assert release.wait(5), "fixture did not release Playwright startup"
            if break_start[0]:
                raise OSError("fixture: no driver")
            return SimpleNamespace(chromium=SimpleNamespace(executable_path=str(chrome[0])), stop=stop)

        healthy = "available"
        unavailable = "disconnected"
        actual_access = os.access
        actual_find = hub.importlib.util.find_spec

        def probe_access(path, *args, **kwargs):
            if Path(path) in denied:
                return False
            return actual_access(path, *args, **kwargs)

        denied = set()
        env = {"PLAYWRIGHT_BROWSERS_PATH": str(install), "PATH": os.defpath, "MINIORANGE_PLAYWRIGHT_HEADED": "0"}
        with patch.dict(os.environ, env, clear=True), \
             patch.object(hub, "_probe_cache", None), patch.object(hub, "_probe_inflight", False), \
             patch.object(hub, "sys", SimpleNamespace(executable=str(launcher), platform=sys.platform, frozen=True)), \
             patch.object(hub, "time", SimpleNamespace(monotonic=lambda: clock[0])), \
             patch.object(hub.os, "access", side_effect=probe_access), \
             patch.object(hub.importlib.util, "find_spec", side_effect=lambda name: (
                 SimpleNamespace(origin=str(package)) if name == "playwright" else actual_find(name))), \
             patch.object(sync_api, "sync_playwright", side_effect=lambda: SimpleNamespace(start=start)):

            state, meta = hub.probe_playwright()
            assert state == healthy and meta == {"path": str(chrome[0]), "browser": "chromium", "headed": False}
            meta["path"] = "caller mutation"
            for _ in range(80):
                clock[0] += 60
                assert hub.probe_playwright()[1]["path"] == str(chrome[0])
            assert counts == {"start": 1, "stop": 1}

            denied.add(chrome[0])
            for _ in range(10):
                assert hub.probe_playwright()[0] == unavailable
            assert counts == {"start": 2, "stop": 2}
            denied.clear()
            assert hub.probe_playwright()[0] == healthy and counts["start"] == 2

            old = chrome[0]
            old.unlink()
            chrome[0] = write(install / "b" / "chrome", executable=True)
            assert hub.probe_playwright()[1]["path"] == str(chrome[0])
            assert counts == {"start": 3, "stop": 3}
            chrome[0].unlink()
            for _ in range(10):
                assert hub.probe_playwright()[0] == unavailable
            assert counts == {"start": 4, "stop": 4}
            write(chrome[0], executable=True)
            assert hub.probe_playwright()[0] == healthy and counts["start"] == 4

            # A package/layer revision or explicit browser root is a new driver generation.
            newer = write(bundle / "new-package.json", b'{"version":"fixture-next"}')
            newer.replace(bundle / "package.json")
            chrome[0] = write(install / "next" / "chrome", executable=True)
            assert hub.probe_playwright()[1]["path"] == str(chrome[0])
            assert counts == {"start": 5, "stop": 5}
            env_browser = base / "other-root"
            os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(env_browser)
            chrome[0] = write(env_browser / "chrome", executable=True)
            assert hub.probe_playwright()[1]["path"] == str(chrome[0])
            assert counts == {"start": 6, "stop": 6}
            os.environ["MINIORANGE_PLAYWRIGHT_HEADED"] = "1"
            assert hub.probe_playwright()[1]["headed"] is True and counts["start"] == 6

            denied.add(node)
            assert hub.probe_playwright()[0] == unavailable and counts["start"] == 6
            denied.clear()
            assert hub.probe_playwright()[0] == healthy and counts["start"] == 6
            write(node, b"new bundle launcher", executable=True)
            assert hub.probe_playwright()[0] == healthy and counts["start"] == 7

            # Driver failures aren't sticky; repeated heartbeats during the small
            # retry window must not start more drivers.
            break_start[0] = True
            write(revision_file, b'{"fixture":"second revision"}')
            for _ in range(12):
                assert hub.probe_playwright()[0] == unavailable
            assert counts == {"start": 8, "stop": 7}
            break_start[0] = False
            clock[0] += 10
            assert hub.probe_playwright()[0] == healthy
            assert counts == {"start": 9, "stop": 8}

            # No other caller launches while a resolution is in flight; a driver
            # started before a layer switch cannot publish into the new generation.
            write(launcher, b"launcher in-flight generation", executable=True)
            pause[0] = True
            with ThreadPoolExecutor(max_workers=2) as pool:
                pending = pool.submit(hub.probe_playwright)
                try:
                    assert entered.wait(5)
                    assert pool.submit(hub.probe_playwright).result(2)[0] == unavailable
                    assert counts["start"] == 10
                    write(launcher, b"launcher complete generation", executable=True)
                finally:
                    pause[0] = False
                    release.set()
                assert pending.result(5)[0] == unavailable
            assert hub.probe_playwright()[0] == healthy
            assert counts == {"start": 11, "stop": 10}
    print("PASS: Chromium static heartbeats, revoked permissions, removed/reinstalled path, package/update generations, single-flight and transient failure")


if __name__ == '__main__':
    playwright_probe_smoke()
    main()
