#!/usr/bin/env python3
"""Offline feedback regression contracts; disposable records and fake Web nodes only."""
from __future__ import annotations

import ast
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hardening_fixture import patch_source
from check_case_lifecycle import record, source
from mino_scout.executors.playwright_executor import PlaywrightExecutor
from mino_scout.runtime import script_exec
from mino_scout.runtime.business_report import build_report
from mino_scout.runtime.records import RecordStore
from mino_scout.runtime.script_check import _scan
from mino_scout.runtime.script_validation import _assertion_calls, validate_sources
from mino_scout.schemas import EventStatus, PlanEvent


def runtime_checks(base):
    from hardening_fixture import prepare, record as fixture_record, PREFIX, GOOD, SOURCE
    from unittest.mock import patch
    from mino_scout.runtime import script_source
    root = base / 'repo'
    prepare(root)
    pages = root / 'pages/sample'
    pages.mkdir(parents=True)
    (pages / 'main.yaml').write_text('page_key: main\ncontrols: []\nstates:\n  - name: ready\n    anchors: [READY]\n')
    store = RecordStore(base / 'records')
    bodies = [
        ("app.on_page('main')", 'blocked', 'script_admission_failed'),
        ("app.on_page('main')\n        case.nexus.assert_equal(app.observe(field='text_present', text='READY'), True)", 'pass', ''),
        ("case.nexus.assert_equal(app.observe(field='text_present', text='READY'), False)", 'fail', 'assertion_failed'),
        ("pass", 'blocked', 'script_admission_failed'),
    ]
    raw = {'complete':True, 'table':[[SOURCE[k] for k in ('case_id','preconditions','steps','expectations')]]}
    for body, status, reason in bodies:
        core, payload, _ = fixture_record(store, root, body=PREFIX + "    with case.nexus.check('business expectation', source_ref='E1'):\n        " + body + '\n')
        with patch_source(return_value=raw):
            outcome = script_exec.run(core, payload, root, deadline=time.monotonic() + 5, stop=threading.Event())
        assert (outcome['status'], outcome.get('reason_code', '')) == (status, reason), outcome
        if reason == 'check_page_only':
            assert 'E1' in outcome['source_coverage']['missing'], outcome
            assert outcome['test_report']['items'][0]['status'] == 'unknown', outcome
    case = SimpleNamespace(_guard=lambda: None, _source_clauses={}, _source_roles={}, _step='', _role='',
                           _source_ref='', _step_id='', _assertions=[], _latched_error=None, _covered=set(),
                           _obligations={}, _obligations_covered=set(), _obligation='', _successful_actions=[],
                           _knowledge_mapping={}, _knowledge_used=set(), _action_mapping={}, _callback=lambda *args: None)
    case._execution_contract = {}
    case._inconclusive_steps = []
    case.authoring = False
    with script_exec._Scope(case, 'debug identity', 'check', 'unbound'):
        case._assertions.append({'status': 'pass', 'checker': 'on_page'})
    assert case._covered == {'unbound'}
    print('PASS: genuine page-only evidence rejected; observed business assertion accepted; failure and static admission preserved')


def static_checks(base):
    bad = ast.parse("case.nexus.assert_equal(1, 1)")
    assert any(code == 'assertion_constant' for _, code, _ in _scan(bad))
    for code in ("case.nexus.assert_equal(actual, 1)", "case.nexus.assert_equal(1, 2)"):
        assert not any(kind == 'assertion_constant' for _, kind, _ in _scan(ast.parse(code)))
    def analyse(code):
        return _assertion_calls(ast.parse(code).body)
    assert analyse("app.hover('shop.nav'); app.on_page('shop')") == (True, False, False)
    assert analyse("app.expect(page='shop')") == (True, False, False)
    assert analyse("app.expect(prompt='the overlay is absent')")[2]
    assert analyse("app.expect_state('shop.panel', 'visible', False)")[2]
    path = base / 'tests/REQ/C1.py'
    text = "def run(case):\n    with case.nexus.check('expectation', source_ref='E1'):\n        app.on_page('shop')\n"
    findings = validate_sources(base, {path: ast.parse(text)})
    assert any(row[2] == 'check_page_only' for row in findings), findings
    print('PASS: equal-literal assertion rejected statically; page identity distinguished from business assertions')


def report_checks():
    meta = {'source_snapshot': {'expectations': [{'id': 'E1', 'text': 'no old overlay'}]}}
    page = {'source_ref': 'E1', 'status': 'pass', 'checker': 'on_page', 'expected': 'shop', 'actual': {'matched': True}}
    first = build_report(meta, {'status': 'blocked', 'reason_code': 'check_page_only'}, [(1, 'assertion/result', page)])
    assert first['items'][0]['expected'] == 'no old overlay'
    assert first['items'][0]['attribution'] == 'automation'
    failed = {'source_ref': 'E1', 'status': 'fail', 'checker': 'state', 'expected': False, 'actual': True}
    report = build_report(meta, {'status': 'fail'}, [(1, 'assertion/result', failed), (2, 'assertion/result', page)])
    assert report['counts']['fail'] == 1 and report['items'][0]['event_seq'] == 1, report
    print('PASS: page-only result not projected as business pass; earlier failure not hidden by later navigation')


def hover_checks():
    class Node:
        def __init__(self, count=1, error=None):
            self.n, self.error, self.calls = count, error, []
        def count(self):
            return self.n
        def hover(self, **kwargs):
            self.calls.append(kwargs)
            if self.error:
                raise self.error
    class Page:
        def __init__(self, node):
            self.node, self.calls = node, []
        def locator(self, css):
            self.calls.append(css)
            return self.node
    executor = PlaywrightExecutor()
    assert executor.supports('hover_element')
    def invoke(node, timeout=123):
        page = Page(node)
        event = PlanEvent(seq=1, capability_id='hover_element', params={'selector': '#product-row .edit', 'timeout_ms': timeout})
        return executor._hover(event, page, 'fixture', time.time()), page
    node = Node()
    result, page = invoke(node)
    assert result.status == EventStatus.PASS and node.calls == [{'timeout': 123}]
    assert page.calls == ['#product-row .edit']
    for count, reason in ((0, 'locator_missing'), (2, 'locator_ambiguous')):
        node = Node(count)
        result, _ = invoke(node)
        assert result.status == EventStatus.FAIL and result.error == reason and not node.calls, result
        assert result.raw_response['execution']['execution_started'] == 'no'
    for timeout in (0, 60001, True, '5000'):
        node = Node()
        result, page = invoke(node, timeout)
        assert result.error == 'hover_invalid' and not page.calls
    node = Node(error=TimeoutError('hover timed out'))
    result, _ = invoke(node)
    assert result.status == EventStatus.BLOCKED and len(node.calls) == 1
    assert result.raw_response['execution_control']['resource_isolated'] is True
    assert result.raw_response['execution']['reason_code'] == 'write_outcome_unknown'
    app = script_exec.App.__new__(script_exec.App)
    app._case = SimpleNamespace()
    app._platform = 'web'
    app._locate = lambda control, kind: {'selector': '#scoped-edit', 'control': control}
    sent = []
    app._device = lambda cap, params: sent.append((cap, params))
    app.hover('products.row.edit', timeout_ms=300)
    assert sent == [('hover_element', {'selector': '#scoped-edit', 'control': 'products.row.edit', 'require_unique': True, 'timeout_ms': 300})]
    app._platform = 'android'
    try:
        app.hover('products.row.edit')
    except script_exec.ScriptAbort as exc:
        assert exc.reason_code == 'web_capability_platform_invalid'
    else:
        raise AssertionError('non-Web hover accepted')
    print('PASS: native hover dispatch, unique/missing/ambiguous targets, timeout bounds, unknown-outcome isolation, non-Web rejection')


def main():
    with tempfile.TemporaryDirectory(prefix='mino-feedback-') as root:
        runtime_checks(Path(root))
        static_checks(Path(root))
        report_checks()
        hover_checks()
    print('No target UI, network, model, or business test was executed.')


if __name__ == '__main__':
    main()
