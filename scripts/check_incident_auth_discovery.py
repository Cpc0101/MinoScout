#!/usr/bin/env python3
"""Offline incident regression; synthetic controls, no browser/account/network."""
from __future__ import annotations

import ast
import itertools
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mino_scout.platform.web import auth
from mino_scout.runtime.script_exec import ScriptAbort, _Nexus, _Scout
from mino_scout.runtime.script_check import _scan


def fixture():
    account = SimpleNamespace(slot='default', id='account-fixture', app_id='app-fixture',
        project_id='project-fixture', platform='web', target_package='https://example.test/', username='fixture-user')
    callbacks, reports, devices = [], [], []
    snapshot = {'state':'available', 'revision':'snapshot-fixture',
                'credential':{'identity_field':'username', 'identity_value':'fixture-user'}}
    def callback(cap, args, timeout):
        callbacks.append(args)
        return snapshot if args['op'] == 'web_auth_get' else {'state':'invalidated'}
    app = SimpleNamespace(_platform='web', _url='https://example.test/', _package='https://example.test/',
        _web_resolution='', _sn='web-fixture', run_id='run-fixture', identity={},
        _guard=lambda:None, _control_cell=lambda c:{'selector':{'kind':'test_id', 'value':c}},
        _callback=callback, _report=lambda op,result,*args:reports.append(result),
        _device=lambda cap,params:devices.append((cap,params)))
    app.case = app._case = SimpleNamespace(authoring=False, app_id='app-fixture',
        _accounts_by_slot={'default':account}, _require_web_capability=lambda c:None)
    return app, account, callbacks, reports, devices


def launch(app, account):
    return auth.launch(app, '/orders', account, 'required', 'identity', 'username', 'orders', 1)


def expect_error(reason, operation):
    try:
        operation()
    except ScriptAbort as exc:
        assert exc.reason_code == reason, (reason, exc.reason_code)
        return exc
    raise AssertionError('accepted: ' + reason)


def check_auth():
    good = {'count':1, 'complete':True, 'nodes':[{'visible':True, 'text':'fixture-user'}]}
    for observation, reason in [
        ({'count':0, 'nodes':[]}, 'web_auth_identity_unverified'),
        ({'count':2, 'nodes':good['nodes']*2}, 'web_auth_identity_unverified'),
        ({**good, 'complete':False}, 'web_auth_identity_unverified'),
        ({**good, 'nodes':[{'visible':False, 'text':'wrong-user'}]}, 'web_auth_identity_unverified'),
        ({**good, 'nodes':[{'visible':True, 'text':''}]}, 'web_auth_identity_unverified'),
        ({**good, 'nodes':[{'visible':True, 'text':'wrong-user'}]}, 'web_auth_identity_mismatch')]:
        app, account, callbacks, reports, devices = fixture()
        with patch('mino_scout.platform.web.script.observe_control', return_value=observation), \
             patch.object(auth.time, 'monotonic', side_effect=itertools.count()):
            error = expect_error(reason, lambda:launch(app, account))
        assert len(devices) == 1 and reports[-1].data['stage'] == 'identity'
        assert reports[-1].data['business_verified'] is False
        assert (callbacks[-1]['op'] == 'web_auth_invalidate') == (reason == 'web_auth_identity_mismatch')
        assert error.details['auth_preparation']['identity_verified'] is False
        assert 'wrong-user' not in json.dumps(reports[-1].data)
    app, account, callbacks, reports, devices = fixture()
    app._control_cell = lambda c:{'selector':{'kind':'text', 'value':'identity'}}
    expect_error('web_auth_identity_control_invalid', lambda:launch(app, account))
    assert not devices and not callbacks and reports[-1].data['stage'] == 'controls'
    for authoring in (False, True):
        app, account, callbacks, reports, devices = fixture()
        app.case.authoring = authoring
        app._control_cell = lambda c:{'selector':{'kind':'role', 'value':'button', 'name_regex':'.*'}}
        try: launch(app, account)
        except ScriptAbort as error:
            assert error.reason_code in {'locator_exploration_denied', 'web_auth_identity_control_invalid'}
        else: raise AssertionError('exploratory auth selector accepted')
        assert not devices and not callbacks
    app, account, callbacks, reports, devices = fixture()
    with patch('mino_scout.platform.web.script.observe_control', side_effect=lambda a,s:
               good if s['value']=='identity' else {'count':0, 'nodes':[]}), \
         patch.object(auth.time, 'monotonic', side_effect=itertools.count()):
        error = expect_error('web_entry_not_ready', lambda:launch(app, account))
    assert callbacks[-1]['op'] == 'web_auth_get'
    assert error.details['auth_preparation']['identity_verified']
    assert reports[-1].data['stage'] == 'readiness'
    for url, reason in [('https://example.test/', 'web_entry_uri_mismatch'),
                        ('https://other.test/orders', 'web_uri_origin_mismatch')]:
        app, account, callbacks, reports, devices = fixture()
        hub = SimpleNamespace(current_page=lambda *a,**k:SimpleNamespace(url=url))
        with patch('mino_scout.platform.web.script.observe_control',return_value=good), \
             patch('mino_scout.platform.web.playwright_hub.get_hub',return_value=hub):
            error = expect_error(reason,lambda:launch(app,account))
        assert reports[-1].data['stage']=='entry' and callbacks[-1]['op']=='web_auth_get'
        assert error.details['auth_preparation']['ready_verified']
    app, account, callbacks, reports, devices = fixture()
    original = ScriptAbort('original unknown write', reason_code='write_outcome_unknown',
                           details={'execution_started':'unknown', 'original_event_seq':199})
    def fail_device(*args): raise original
    app._device = fail_device
    app._report = lambda *args: (_ for _ in ()).throw(RuntimeError('diagnostic failure'))
    error = expect_error('write_outcome_unknown',lambda:launch(app,account))
    assert error is original and error.details['original_event_seq']==199
    assert error.details['execution_started']=='unknown'
    assert error.details['auth_preparation']['diagnostic_recorded'] is False
    assert callbacks[-1]['op']=='web_auth_get'
    app, account, callbacks, reports, devices = fixture()
    old_callback = app._callback
    def fail_invalidation(cap,args,timeout):
        if args['op']=='web_auth_invalidate': raise RuntimeError('callback failed')
        return old_callback(cap,args,timeout)
    app._callback = fail_invalidation
    with patch('mino_scout.platform.web.script.observe_control',return_value={**good,'nodes':[{'visible':True,'text':'wrong-user'}]}), \
         patch.object(auth.time,'monotonic',side_effect=itertools.count()):
        error = expect_error('web_auth_identity_mismatch',lambda:launch(app,account))
    assert error.details['auth_preparation']['invalidation']=='unconfirmed'


def check_discovery():
    for namespace in (_Nexus, _Scout):
        try: getattr(namespace(SimpleNamespace()), 'nonexistent')
        except ScriptAbort as error:
            assert error.reason_code=='method_unknown' and '可用' in str(error)
        else: raise AssertionError('unknown method accepted')
    for body in ['case.nexus.scout.wait(100)', 'case.scout.devices()',
                 'nexus = case.nexus\n    nexus.scout.wait(100)',
                 'scout = case.scout\n    scout.nonexistent()']:
        findings = _scan(ast.parse('def run(case):\n    '+body+'\n'))
        assert any(code=='sdk_method_unknown' for _,code,_ in findings), body
    for body in ['case.scout.wait(100)', 'case.scout.otp(account)',
                 'case.nexus.note("facts", facts={"ready":True})',
                 'nexus = case.nexus\n    nexus = unrelated\n    nexus.anything()',
                 'nexus = unrelated\n    if flag:\n        nexus = case.nexus\n    nexus.anything()',
                 'case.nexus.observed(result,"stdout")',
                 'scout = case.scout\n    scout, other = pair\n    scout.anything()',
                 'scout = case.scout\n    scout += unrelated\n    scout.anything()',
                 'scout = case.scout\n    for scout in objects:\n        scout.anything()',
                 'scout = case.scout\n    callback = lambda scout: scout.anything()',
                 'scout = case.scout\n    with unrelated as scout:\n        scout.anything()',
                 'scout = case.scout\n    objects = [scout.anything() for scout in unrelated]',
                 'scout = case.scout\n    def scout():\n        return None\n    scout.anything()',
                 'scout = case.scout\n    class scout:\n        pass\n    scout.anything()']:
        assert not any(code=='sdk_method_unknown' for _,code,_ in
                       _scan(ast.parse('def run(case):\n    '+body+'\n'))), body


if __name__=='__main__':
    check_auth(); check_discovery()
    print('PASS: auth stage diagnostics, exact identity vs unknown, no false invalidation, pre-write locator rejection, original unknown-write preservation, public SDK discovery')
    print('Offline synthetic fixtures only; no business PASS/FAIL.')
