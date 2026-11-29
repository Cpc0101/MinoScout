"""Chromium page-target faults, scoped to the worker-owned browser context."""
from __future__ import annotations
from copy import deepcopy
import uuid
from mino_scout.platform.network.contract import conditions

NORMAL = {'offline': False, 'latency_ms': 0, 'download_bps': 0, 'upload_bps': 0}


class NetworkConditions:
    def __init__(self, observability):
        self.observability = observability
        self.page = observability.page
        self.current = dict(NORMAL)
        self.control_id = ''
        self.session = None
        self.closed = False

    def configure(self, value):
        desired = conditions(value)
        if self.closed:
            raise ValueError('network_conditions_closed')
        if self.session is None:
            self.session = self.page.context.new_cdp_session(self.page)
            self.session.send('Network.enable')
        previous = dict(self.current)
        control_id = 'control_' + uuid.uuid4().hex
        try:
            self._send(desired)
            actual_online = self.page.evaluate('navigator.onLine')
            if type(actual_online) is not bool or actual_online is desired['offline']:
                raise ValueError('network_offline_readback_mismatch')
        except Exception:
            try:
                self._send(previous)
            except Exception:
                self.control_id = ''
            raise
        self.current, self.control_id = desired, control_id
        receipt = self.snapshot()
        self.observability._emit('network/configured', receipt)
        return {'conditions': deepcopy(desired), 'previous': previous, 'control': receipt}

    def _send(self, desired):
        self.session.send('Network.emulateNetworkConditions', {
            'offline': desired['offline'], 'latency': desired['latency_ms'],
            'downloadThroughput': desired['download_bps'] or -1,
            'uploadThroughput': desired['upload_bps'] or -1,
        })

    def snapshot(self):
        return {'control_id': self.control_id, 'conditions': deepcopy(self.current),
                'scope': 'chromium_page_target', 'lifetime': 'worker_owned_context',
                'active': not self.closed and bool(self.control_id)}

    def close(self):
        if self.closed:
            return
        if self.session is not None:
            self.configure(NORMAL)
            self.session.detach()
        self.closed = True
