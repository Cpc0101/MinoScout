#!/usr/bin/env python3
"""Measure disposable process inspection and closed-page retention, without target UI."""
from __future__ import annotations

import argparse
import gc
import importlib.machinery
import importlib.util
import json
import subprocess
import sys
import tempfile
import time
import weakref
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import psutil
from mino_scout.runtime.worker_stop import WorkerTree
from mino_scout.platform.web.playwright_observability import WebObservability


def load(path, name):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    loader.exec_module(module)
    return module


class Emitter:
    def __init__(self):
        self.listeners = {}

    def on(self, event, callback):
        self.listeners.setdefault(event, []).append(callback)

    def remove_listener(self, event, callback):
        self.listeners[event].remove(callback)

    def emit(self, event, *args):
        for callback in list(self.listeners.get(event, [])):
            callback(*args)


class Page(Emitter):
    def __init__(self, context):
        super().__init__()
        self.context = context

    def close(self):
        self.emit('close', self)


def page_retention(cls):
    context = Emitter()
    main = Page(context)
    observer = cls(main, {'page_id': 'main'}, {})
    refs, labels = [], set()
    cpu_start = time.process_time()
    for _ in range(2000):
        page = Page(context)
        observer.attach_page(page)
        labels.add(observer._page_labels[id(page)])
        refs.append(weakref.ref(page))
        page.close()
    del page
    gc.collect()
    return {'retained_closed_pages': sum(ref() is not None for ref in refs),
            'observer_pages': len(observer._pages), 'observer_labels': len(observer._page_labels),
            'unique_tab_labels': len(labels), 'cpu_ms': round((time.process_time() - cpu_start) * 1000, 3)}


def browser_pages():
    from playwright.sync_api import sync_playwright
    from mino_scout.platform.web.playwright_hub import apply_browsers_path
    apply_browsers_path()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            context = browser.new_context()
            main = context.new_page()
            observer = WebObservability(main, {'page_id': 'main'}, {})
            for _ in range(100):
                page = context.new_page()
                assert page in observer._pages
                page.close()
                assert page not in observer._pages
                assert id(page) not in observer._page_labels
                assert page not in observer._page_handlers
            assert context.pages == [main]
            assert observer._pages == [main]
            assert observer._page_labels[id(main)] == 'main'
            main.close()
            assert not observer._pages and not observer._page_labels and not observer._page_handlers
            return {'closed_tabs': 100, 'retained_tabs': 0, 'browser_version': browser.version}
        finally:
            browser.close()


def summary_scan(folder):
    from mino_scout.runtime.records import RecordStore
    store = RecordStore(Path(folder, 'records'))
    store.create('history', 'attempt', {}, 'fixture')
    with store._db('history') as db:
        db.execute('DROP INDEX events_by_type')
        raw = json.dumps({'message': 'bounded fixture payload' * 40})
        db.executemany('INSERT INTO events VALUES(?,?,?,?,?)',
                       (('attempt', seq, 1.0, 'tool/result', raw) for seq in range(2, 30002)))
        db.executemany('INSERT INTO events VALUES(?,?,?,?,?)',
                       (('attempt', seq, 1.0, 'assertion/result', json.dumps({'status': value}))
                        for seq, value in enumerate(('pass', 'fail', 'unknown'), 30002)))

    def measure():
        with store._db('history') as db:
            row = store._row(db, 'attempt')
            plan = [item[3] for item in db.execute("EXPLAIN QUERY PLAN SELECT data FROM events WHERE attempt_id=? AND type='assertion/result'", ('attempt',))]
            cpu = time.process_time()
            for _ in range(20):
                result = store._summary(db, 'history', row)
            return {'calls': 20, 'cpu_ms': round((time.process_time() - cpu) * 1000, 3),
                    'query_plan': plan, 'assertions': result['assertions']}
    before = measure()
    # Reopening through the create path also upgrades an existing task schema.
    with store._db('history', create=True):
        pass
    after = measure()
    assert before['assertions'] == after['assertions'] == {'total': 3, 'pass': 1, 'fail': 1, 'unknown': 1}
    assert any('events_by_type' in row for row in after['query_plan'])
    return {'history_events': 30000, 'before': before, 'after': after}


def screenshot_cleanup(folder):
    import base64
    from types import SimpleNamespace
    from mino_scout import screen
    from mino_scout.core import ScoutCore
    from mino_scout.runtime.records import RecordStore, Recorder
    from mino_scout.runtime.script_exec import App, ScriptAbort
    from mino_scout.schemas import CapturedScreen
    from mino_scout.server_comm.protocol import Execute
    raw = b'isolated screenshot bytes'
    original = screen.capture
    scratch = Path(folder, 'screenshot.tmp')
    store = RecordStore(Path(folder, 'screenshot-record'))
    store.create('shot', 'attempt', {}, 'fixture')
    recorder = Recorder(store, 'shot', 'attempt')
    artifacts = []
    def report(*args, image=None, **kwargs):
        if image is not None:
            artifact = recorder.image(image.image_base64, image.image_mime)
            artifacts.append(artifact)
            return artifact
        return {}
    app = SimpleNamespace(_guard=lambda: None, _require_channel=lambda: None,
        _platform='web', _begin_action=lambda *args: None, _device_ref=lambda: None,
        _report=report, touched=False)
    def capture(*args, **kwargs):
        scratch.write_bytes(raw)
        return CapturedScreen(ok=True, path=str(scratch), image_base64=base64.b64encode(raw).decode(),
                              image_mime='image/png', source='fixture', width=2, height=2)
    screen.capture = capture
    try:
        assert App.screenshot(app).ok
        assert not scratch.exists()
        assert base64.b64decode(store.read_artifact('shot', 'attempt', artifacts[0]['artifact_id'])['data_base64']) == raw
        app._report = lambda *args, **kwargs: (_ for _ in ()).throw(OSError('fixture persistence failure'))
        try:
            App.screenshot(app)
        except OSError:
            pass
        else:
            raise AssertionError('persistence error was swallowed')
        assert not scratch.exists()
        app._report = report
        def blank(*args, **kwargs):
            shot = capture()
            shot.ok, shot.error = False, 'blank fixture'
            return shot
        screen.capture = blank
        try:
            App.screenshot(app)
        except ScriptAbort:
            pass
        else:
            raise AssertionError('blank screenshot was accepted')
        assert not scratch.exists()
        req = Execute(run_id='fixture', sn='webfixture', platform='web', step_idx=1, capability_id='screenshot')
        for valid in (True, False):
            screen.capture = capture if valid else blank
            result = ScoutCore._dispatch_screenshot(SimpleNamespace(node_id='fixture'), req)
            assert str(result.status.value) == ('pass' if valid else 'fail')
            assert not scratch.exists()
    finally:
        screen.capture = original
    return {'scratch_files_remaining': 0, 'durable_artifact_preserved': True,
            'checks': ['script_success', 'script_persistence_error', 'script_blank', 'core_success', 'core_blank']}


class Process:
    def __init__(self, popen):
        self.popen = popen

    def is_alive(self):
        return self.popen.poll() is None

    def kill(self):
        self.popen.kill()

    def join(self, timeout):
        try:
            self.popen.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            pass


def inspection(tree, captures=5):
    scans = 0
    original = psutil.Process.children

    def children(process, *args, **kwargs):
        nonlocal scans
        scans += 1
        return original(process, *args, **kwargs)

    psutil.Process.children = children
    start, cpu = time.perf_counter(), time.process_time()
    try:
        for _ in range(captures):
            tree.capture()
    finally:
        psutil.Process.children = original
    return {'captures': captures, 'recursive_scans': scans, 'known_processes': len(tree.identities),
            'wall_ms': round((time.perf_counter() - start) * 1000, 3),
            'cpu_ms': round((time.process_time() - cpu) * 1000, 3)}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--baseline-dir', type=Path)
    parser.add_argument('--browser', action='store_true')
    args = parser.parse_args()
    result = {}
    with tempfile.TemporaryDirectory(prefix='scout-resource-check-') as folder:
        result['summary_scan'] = summary_scan(folder)
        result['screenshot_cleanup'] = screenshot_cleanup(folder)
        script = Path(folder, 'fixture.py')
        script.write_text('''import subprocess,sys,time,json
children = [subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)']) for _ in range(5)]
print(json.dumps([child.pid for child in children]), flush=True)
time.sleep(120)
''')
        process = subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE,
                                   text=True, start_new_session=sys.platform != 'win32')
        tree = None
        try:
            pids = json.loads(process.stdout.readline())
            tree = WorkerTree(process.pid, contain=True)
            if args.baseline_dir:
                old = load(args.baseline_dir / 'worker_stop.py.before', 'resource_baseline_stop')
                result['before_inspection'] = inspection(old.WorkerTree(process.pid))
                old_web = load(args.baseline_dir / 'playwright_observability.py.before', 'resource_baseline_web')
                result['before_pages'] = page_retention(old_web.WebObservability)
            result['after_inspection'] = inspection(tree)
            assert set(pids).issubset(tree.identities), tree.identities
            assert result['after_inspection']['recursive_scans'] == 5, result
            result['after_pages'] = page_retention(WebObservability)
            assert result['after_pages']['retained_closed_pages'] == 0, result
            assert result['after_pages']['observer_pages'] == 1, result
            assert result['after_pages']['observer_labels'] == 1, result
            assert result['after_pages']['unique_tab_labels'] == 2000, result
        finally:
            if tree is not None:
                proof = tree.terminate(Process(process))
                assert proof['inspection_complete'] and proof['process_tree_stopped'], proof
                result['forced_stop_confirmed'] = True
            elif process.poll() is None:
                process.kill()
                process.wait()
            process.stdout.close()
    if args.browser:
        result['browser_pages'] = browser_pages()
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
