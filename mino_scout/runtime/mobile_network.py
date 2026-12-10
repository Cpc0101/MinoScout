"""Read-only mobile assertions over test-build instrumentation and expiring transport controls."""
from __future__ import annotations
import hashlib
import json
import threading
import time
import uuid
from copy import deepcopy

from mino_scout.platform.network.contract import conditions, control
from mino_scout.runtime.records import scrub
from mino_scout.runtime.web_api import _NetworkResponse, _NetworkResponseExpectation, _abort

_NORMAL = {'offline': False, 'latency_ms': 0, 'download_bps': 0, 'upload_bps': 0}


class NativeResponse(_NetworkResponse):
    def __init__(self, app, data):
        super().__init__(app, data)
        self.expect = _NetworkResponseExpectation(self)


class NativeExpectation:
    def __init__(self, network, *, method='', path='', host='', url_contains='', status=None, json_fields=None,
                 timeout_ms=10000, occurrence=None, capture_fields=None, failure=False):
        self.network, self.app = network, network.app
        if not isinstance(method, str) or json_fields is not None and not isinstance(json_fields, dict) or capture_fields is not None and not isinstance(capture_fields, list):
            raise _abort('网络期望参数类型无效', 'network_expectation_invalid', status='blocked', app=self.app)
        if not isinstance(host, str) or len(host) > 253 or any(char in host for char in '/?#@'):
            raise _abort('网络期望 host 无效', 'network_expectation_invalid', status='blocked', app=self.app)
        self.host = host.lower()
        self.method, self.path, self.status = method.upper(), path, status
        self.json_fields = dict(json_fields or {})
        self.fields = list(dict.fromkeys([*(capture_fields or []), *self.json_fields]))
        self.timeout = timeout_ms
        self.occurrence, self.failure = occurrence, failure
        self.entered, self.exited = False, False
        self.start_seq = 0
        self.response = NativeResponse(self.app, {})
        if url_contains:
            raise _abort('移动端只记录精确 path/host，不保存含凭据的 URL 查询串', 'network_url_filter_unsupported', status='blocked', app=self.app)
        if not isinstance(path, str) or not path.startswith('/') or len(path) > 2048 or '?' in path or '#' in path:
            raise _abort('移动网络期望需要精确路径', 'network_expectation_invalid', status='blocked', app=self.app)
        if self.method and self.method not in {'GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS'}:
            raise _abort('网络期望 HTTP 方法无效', 'network_expectation_invalid', status='blocked', app=self.app)
        if status is not None and (type(status) is not int or not 100 <= status <= 599):
            raise _abort('网络期望状态码无效', 'network_expectation_invalid', status='blocked', app=self.app)
        if type(timeout_ms) is not int or not 1 <= timeout_ms <= 120000 or occurrence is not None and (type(occurrence) is not int or not 1 <= occurrence <= 100):
            raise _abort('网络期望预算无效', 'network_expectation_invalid', status='blocked', app=self.app)

    def __enter__(self):
        if self.entered:
            raise _abort('网络期望不能重复进入', 'network_expectation_invalid', status='blocked', app=self.app)
        self.app._guard()
        self.entered = True
        self.network.start(self.fields)
        snapshot = self.network.read()
        self.start_seq = snapshot['last_seq']
        self.network._record('expectation', {'path': self.path, 'method': self.method, 'start_seq': self.start_seq, 'capture_fields': self.fields})
        return self.response

    def __exit__(self, kind, exception, traceback):
        if self.exited or not self.entered:
            return False
        self.exited = True
        if kind:
            return False
        deadline = time.monotonic() + self.timeout / 1000
        while True:
            self.app._guard()
            snapshot = self.network.read()
            events = snapshot['events']
            if snapshot['first_seq'] is not None and snapshot['first_seq'] > self.start_seq + 1:
                raise _abort('网络观察窗口已溢出，不能补猜响应', 'network_observation_overflow', status='blocked', app=self.app)
            starts = {event.get('request_id') for event in events if event['seq'] > self.start_seq and event.get('kind') == 'request_started'}
            selected = {}
            for event in events:
                if event['seq'] <= self.start_seq or event.get('session_id') != self.network.session or event.get('challenge') != self.network.challenge:
                    continue
                if event.get('request_id') not in starts:
                    continue
                if event.get('path') != self.path or self.method and event.get('method') != self.method or self.host and event.get('host', '').lower() != self.host:
                    continue
                if event.get('kind') in {'response_end', 'response_headers', 'response_error'}:
                    selected[event['request_id']] = event
            matches = []
            for event in selected.values():
                if self.failure and event.get('kind') != 'response_error' or not self.failure and event.get('kind') == 'response_error':
                    continue
                if self.fields and event.get('kind') != 'response_end':
                    continue
                if any(self.network._conditions.values()) and not self.failure and event.get('kind') != 'response_end':
                    continue
                if self.status is not None and event.get('status') != self.status:
                    continue
                captured = (event.get('body') or {}).get('fields') or {}
                if any(not captured.get(path, {}).get('found') or captured[path].get('available') is not True or captured[path].get('value') != wanted or type(captured[path].get('value')) is not type(wanted) for path, wanted in self.json_fields.items()):
                    continue
                matches.append(event)
            if matches:
                if self.occurrence is None and len(matches) > 1:
                    raise _abort('同一观察窗口有多个响应，必须指定 occurrence', 'network_expectation_ambiguous', status='blocked', app=self.app)
                index = (self.occurrence or 1) - 1
                if len(matches) > index:
                    event = deepcopy(matches[index])
                    from mino_scout.runtime.script_exec import ActionResult
                    result = ActionResult(ok=True, status='pass', summary='本次移动端网络响应', data=event)
                    self.app._report('network_expect_wait', result, 'mobile_instrumentation', 0)
                    self.response.update(event); self.response._receipt = result
                    return False
            if time.monotonic() >= deadline:
                raise _abort('未取得完整移动网络响应，不能判通过', 'network_expectation_timeout', status='blocked', app=self.app)
            time.sleep(.1)


class NetworkConditions:
    def __init__(self, network, values):
        self.network, self.values = network, conditions(values)
        self.previous = None
        self.entered = False

    def __enter__(self):
        if self.entered:
            raise _abort('网络配置上下文不能重复进入', 'network_conditions_invalid', status='blocked', app=self.network.app)
        self.entered = True
        self.network.app._guard()
        self.network.start([])
        self.previous = deepcopy(self.network._conditions)
        self.network.apply(self.values)
        return self

    def __exit__(self, kind, exception, traceback):
        try:
            self.network.apply(self.previous, cleanup=True)
        except Exception as error:
            self.network._record('restore_gap', {'reason_code': type(error).__name__, 'automatic_expiry_ms': 10000})
            if kind is None:
                raise
        return False


class NativeNetwork:
    def __init__(self, app):
        self.app = app
        self.session = app._case.session_id
        self.challenge = hashlib.sha256(uuid.uuid4().bytes).hexdigest()
        self._conditions = dict(_NORMAL)
        self._fields = []
        self._payload = None
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = None
        self._ring = []
        self._error = ''
        self._closed = False
        self._generation = None

    def _record(self, kind, data):
        recorder = self.app._case._recorder
        if recorder:
            recorder.append('network/' + kind, scrub({'app': self.app.key, 'session_id': self.session, **data}))

    def _invoke(self, capability, params):
        from mino_scout.executors.base import ExecutorContext
        from mino_scout.schemas import PlanEvent
        executor = self.app._require_channel()
        result = executor.execute(PlanEvent(seq=0, capability_id=capability, params=params),
                                  ExecutorContext(device=self.app._device_ref(), run_id=self.app.run_id))
        if str(getattr(result.status, 'value', result.status)) != 'pass':
            raise ValueError((result.raw_response or {}).get('reason_code', 'mobile_network_unavailable'))
        return dict(result.raw_response or {})

    def _snapshot(self, *, cleanup=False):
        raw = self._invoke('mobile_network_read', {}) if cleanup else self.app._device('mobile_network_read', {}).data
        status = raw.get('status') or {}
        if status.get('application_id') != self.app._package or status.get('backend') != {'android': 'okhttp.v1', 'ios': 'urlsession.v1'}[self.app._platform]:
            raise _abort('需要 Agent 接入对应测试构建的网络只读 SDK', 'mobile_network_instrumentation_required', status='blocked', app=self.app)
        if status.get('error'):
            raise _abort('SDK 网络状态包含取证缺口', 'mobile_network_status_error', status='blocked', app=self.app)
        if self._generation is not None and status.get('generation') != self._generation:
            raise _abort('应用网络SDK已重启，旧观察窗口不可复用', 'mobile_network_generation_changed', status='blocked', app=self.app)
        self._generation = status['generation']
        actual = self.app._case._tested_build
        if actual and status.get('build') != actual:
            raise _abort('网络 SDK 与当前被测构建不一致', 'mobile_network_build_mismatch', status='blocked', app=self.app)
        return raw

    def read(self):
        if self._error:
            raise _abort('网络控制租约已失效，保留未验证结果', self._error, status='blocked', app=self.app)
        raw = self._snapshot()
        return self._validated(raw)

    def _validated(self, raw):
        events = []
        for row in raw.get('events', []):
            if row.get('session_id') != self.session or row.get('challenge') != self.challenge:
                continue
            allowed = {'contract', 'seq', 'control_id', 'session_id', 'challenge', 'application_id', 'build', 'conditions',
                       'generation', 'kind', 'request_id', 'method', 'path', 'host', 'status', 'elapsed_ms', 'download_bytes', 'upload_bytes',
                       'error_code', 'body', 'control_active_at_end'}
            event = scrub({key: row[key] for key in allowed if key in row})
            if row.get('application_id') != self.app._package or row.get('build') != raw['status']['build'] or row.get('generation') != self._generation or row.get('kind') not in {'request_started', 'response_headers', 'response_end', 'response_error', 'lease_expired'}:
                raise _abort('网络证据来源或事件类型无效', 'mobile_network_events_invalid', status='blocked', app=self.app)
            if event.get('body'):
                body = event['body']
                if not isinstance(body, dict) or not isinstance(body.get('fields', {}), dict) or set(body.get('fields', {})) - set(self._fields):
                    raise _abort('网络证据包含未授权字段', 'mobile_network_capture_fields_invalid', status='blocked', app=self.app)
            events.append(event)
        self._ring = events
        return {'status': raw['status'], 'events': events,
                'last_seq': max(raw['status'].get('last_seq', 0), max((row['seq'] for row in raw.get('events', [])), default=0)),
                'first_seq': raw['events'][0]['seq'] if raw.get('events') else None}

    def start(self, fields):
        if self._closed:
            raise _abort('网络观察已结束', 'mobile_network_closed', status='blocked', app=self.app)
        expanded = list(dict.fromkeys([*self._fields, *fields]))
        if self._payload is not None:
            if expanded != self._fields:
                self._fields = expanded
                self.apply(self._conditions)
            return
        initial = self._snapshot()
        deadline = time.monotonic() + 11
        while initial['status'].get('active') and initial['status'].get('session_id') != self.session:
            if time.monotonic() > deadline:
                raise _abort('应用仍由其他网络租约控制', 'mobile_network_control_busy', status='blocked', app=self.app)
            self.app._guard(); time.sleep(.2); initial = self._snapshot()
        self._fields = expanded
        self.apply(self._conditions)
        self._thread = threading.Thread(target=self._renew, name='mino-network-lease', daemon=True)
        self._thread.start()

    def apply(self, values, *, cleanup=False, disabled=False):
        with self._lock:
            payload = {'contract': 'mobile_network_control.v1', 'application_id': self.app._package,
                       'control_id': 'control_' + uuid.uuid4().hex, 'session_id': self.session, 'challenge': self.challenge,
                       'lease_seq': 0, 'lease_ms': 10000, 'conditions': conditions(values), 'capture_fields': self._fields, 'disabled': disabled}
            control(payload, self.app._package)
            # Keep attempted controls even when the write/ACK is lost, so finish must restore or isolate.
            self._payload = deepcopy(payload)
            if cleanup:
                self._invoke('mobile_network_control', {'control': payload})
            else:
                self.app._device('mobile_network_control', {'control': payload})
            deadline = time.monotonic() + 6
            while True:
                raw = self._snapshot(cleanup=cleanup)
                status = raw['status']
                if all(status.get(key) == payload[key] for key in ('control_id', 'session_id', 'challenge', 'lease_seq')):
                    expected = dict(_NORMAL) if disabled else payload['conditions']
                    if status.get('error') or status.get('conditions') != expected or status.get('active') is not (not disabled):
                        raise _abort('网络配置未生效', 'network_conditions_unverified', status='blocked', app=self.app)
                    break
                if time.monotonic() >= deadline:
                    raise _abort('网络控制没有收到新 SDK 回执', 'mobile_network_control_unacknowledged', status='blocked', app=self.app)
                time.sleep(.1)
            self._payload, self._conditions = payload, deepcopy(values)
            self._record('configured', {'control_id': payload['control_id'], 'conditions': expected, 'active': status['active'],
                                        'backend': status['backend'], 'scope': status['scope']})

    def _renew(self):
        while not self._stop.wait(2):
            core = self.app.core
            connected = getattr(core, '_record_connection', None)
            changed = getattr(core, '_record_connection_interrupted', getattr(core, '_record_connection_changed', None))
            if connected is not None and not connected.is_set() or changed is not None and changed.is_set():
                self._error = 'mobile_network_lease_connection_lost'
                return
            try:
                with self._lock:
                    if not self._payload or self._payload['disabled']:
                        return
                    self._payload['lease_seq'] += 1
                    self._invoke('mobile_network_control', {'control': self._payload})
                    deadline = time.monotonic() + 4
                    while True:
                        status = self._snapshot(cleanup=True)['status']
                        if all(status.get(key) == self._payload[key] for key in ('control_id', 'session_id', 'challenge', 'lease_seq')):
                            if status.get('active') is not True or status.get('error') or status.get('conditions') != self._conditions:
                                raise ValueError('mobile_network_lease_unverified')
                            break
                        if time.monotonic() > deadline:
                            raise ValueError('mobile_network_lease_unacknowledged')
                        time.sleep(.1)
            except Exception:
                self._error = 'mobile_network_lease_renewal_failed'
                return

    def expect_response(self, **options):
        return NativeExpectation(self, **options)

    def expect_failure(self, **options):
        return NativeExpectation(self, failure=True, **options)

    def conditions(self, *, offline=False, latency_ms=0, download_bps=0, upload_bps=0):
        return NetworkConditions(self, {'offline': offline, 'latency_ms': latency_ms, 'download_bps': download_bps, 'upload_bps': upload_bps})

    def close(self, *, failed=False):
        if self._closed:
            return
        self._stop.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=16)
        if failed and self._payload:
            try:
                raw = self._snapshot(cleanup=True)
                self._validated(raw)
            except Exception:
                self._record('failure_evidence_gap', {'reason_code': 'mobile_network_snapshot_unavailable'})
            recorder = self.app._case._recorder
            if recorder:
                data = json.dumps({'contract': 'mobile_network_failure_evidence.v1', 'app': self.app.key, 'session_id': self.session,
                                   'events': self._ring, 'lease_error': self._error}, ensure_ascii=False).encode()
                reference = recorder.store.artifact(recorder.task_id, recorder.attempt_id, data, 'application/json')
                self._record('failure_evidence', reference)
        try:
            if self._payload:
                self.apply(_NORMAL, cleanup=True, disabled=True)
        finally:
            self._closed = True
