#!/usr/bin/env python3
"""Offline SDK identity smoke using a deterministic callback stub."""
import inspect
import sys
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mino_scout.runtime.script_exec import _Nexus, ScriptAbort


class Case:
    def __init__(self, inputs=None):
        self.session_id = "offline-account-attempt"
        self.data = SimpleNamespace(inputs=inputs or {})
        self._source_snapshot = {}
        self._accounts_by_slot = {}
        self.calls = []
        self.bindings = {}
        self.wrong_identity = False

    def _guard(self):
        pass

    def _callback(self, capability, params, timeout):
        self.calls.append(params)
        assert capability == 'script.callback'
        ids = [item['value'] for item in params.get('requirements', {}).get('all', []) if item['facet'] == 'id']
        identity = ids[-1] if ids else 'automatic'
        slot = params['slot']
        if slot in self.bindings and self.bindings[slot] != identity:
            raise ScriptAbort('slot already bound', reason_code='account_slot_already_bound', status='blocked')
        self.bindings[slot] = identity
        return {'id': 'wrong' if self.wrong_identity else identity, 'slot': slot}


def reject(call, code):
    try:
        call()
    except ScriptAbort as exc:
        assert exc.reason_code == code, (exc.reason_code, code)
    else:
        raise AssertionError(code)


def main():
    assert 'account_id' in inspect.signature(_Nexus.account).parameters
    case = Case()
    sdk = _Nexus(case)
    assert sdk.account(account_id='acc-1', slot='buyer').id == 'acc-1'
    assert sdk.account(account_id='acc-1', slot='buyer').id == 'acc-1'
    reject(lambda: sdk.account(account_id='acc-2', slot='buyer'), 'account_slot_already_bound')
    assert sdk.account(account_id='acc-2', slot='other').id == 'acc-2'
    assert sdk.account(slot='auto').id == 'automatic'
    for bad in ('', '  ', 123, False):
        reject(lambda: sdk.account(account_id=bad), 'account_identity_invalid')
    before = len(case.calls)
    reject(lambda: sdk.account(account_id='acc-1', requirements={'all': [{'facet': 'id', 'op': 'eq', 'value': 'acc-2'}]}), 'account_identity_mismatch')
    assert len(case.calls) == before
    reject(lambda: sdk.account(account_id="acc-1", requirements={"all": {}}), "account_requirements_invalid")
    reject(lambda: sdk.account(account_id="acc-1", requirements={"all": [{"facet": "account_id", "op": "eq", "value": "acc-2"}]}), "account_identity_mismatch")
    fixed = _Nexus(Case({'account_id': 'acc-fixed'}))
    assert fixed.account().id == 'acc-fixed'
    reject(lambda: fixed.account(account_id='acc-other'), 'account_identity_mismatch')
    case.wrong_identity = True
    reject(lambda: sdk.account(account_id='acc-3', slot='bad-response'), 'account_identity_mismatch')
    print('PASS: public SDK account_id, exact selection, same-slot idempotence, independent slots, automatic/fixed inputs, invalid/conflicting IDs and wrong response rejected')
    print('Offline callback stub only; no real account or device.')


if __name__ == '__main__':
    main()
