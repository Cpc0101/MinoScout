"""Scoped Web faults restore through the same bound Playwright executor."""
from copy import deepcopy
from mino_scout.platform.network.contract import conditions
from mino_scout.platform.web.network_conditions import NORMAL
from mino_scout.runtime.web_api import _abort


class WebNetworkConditions:
    def __init__(self, app):
        self.app = app
        self.current = dict(NORMAL)
        self.configured = False
        self.closed = False

    def apply(self, values, *, cleanup=False):
        self.app._case._require_web_capability('network_conditions')
        self.configured = True
        result = self.app._device('network_conditions_set', {'conditions': conditions(values)}, allow_latched=cleanup)
        actual = result.data.get('conditions')
        control = result.data.get('control') or {}
        if actual != values or not control.get('control_id') or control.get('active') is not True:
            raise _abort('浏览器网络配置回执缺失', 'network_conditions_unverified', status='blocked', app=self.app)
        self.current, self.configured = deepcopy(actual), True

    def close(self, *, failed=False):
        if not self.closed and self.configured:
            result = self.app._device('network_conditions_close', {}, allow_latched=True)
            if result.data.get('restored') is not True:
                raise _abort('浏览器网络配置恢复未核验', 'network_restore_unverified', status='blocked', app=self.app)
        self.closed = True


class WebNetworkConditionsContext:
    def __init__(self, app, value):
        if not hasattr(app, '_web_network_conditions'):
            app._web_network_conditions = WebNetworkConditions(app)
        self.network = app._web_network_conditions
        self.desired = conditions(value)
        self.previous = None
        self.entered = False

    def __enter__(self):
        if self.entered:
            raise _abort('网络条件上下文不能重复进入', 'network_conditions_invalid', status='blocked', app=self.network.app)
        self.entered = True
        self.previous = deepcopy(self.network.current)
        self.network.apply(self.desired)
        return self

    def __exit__(self, kind, error, traceback):
        try:
            self.network.apply(self.previous, cleanup=True)
        except Exception:
            if kind is None:
                raise
            recorder = self.network.app._case._recorder
            if recorder:
                recorder.append('network/restore_gap', {'scope': 'chromium_page_target', 'context_retirement_required': True})
        return False
