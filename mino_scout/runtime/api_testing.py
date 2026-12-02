"""Bounded HTTP execution with frozen response observations and no write retries."""
from __future__ import annotations

import hashlib
import json
import math
import time
import uuid
from copy import deepcopy
from dataclasses import dataclass
from types import MappingProxyType
from urllib.parse import urlsplit, urljoin

import httpx

from mino_scout.runtime.records import scrub

MAX_BODY = 1024 * 1024
_SECRET_HEADERS = {'authorization', 'proxy-authorization', 'cookie', 'set-cookie', 'x-api-key'}


def _abort(case, code, message, *, status='blocked'):
    from mino_scout.runtime.script_exec import ScriptAbort
    error = ScriptAbort(message, reason_code=code, status=status, details={
        'resource_isolated': code == 'api_write_outcome_unknown',
        **({'execution_started': 'unknown'} if code == 'api_write_outcome_unknown' else {})})
    case._latched_error = case._latched_error or error
    raise error


def _field(value, path):
    current = value
    for part in path.split('.'):
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif isinstance(current, list) and part.isdigit() and int(part) < len(current):
            current = current[int(part)]
        else:
            return False, None
    return True, current


def _headers(values):
    from mino_scout.runtime.secret_redaction import remember
    out = {}
    for key, value in values.items():
        if key.lower() in _SECRET_HEADERS:
            remember(str(value))
            if key.lower() == 'authorization' and ' ' in str(value):
                remember(str(value).split(' ', 1)[1])
            out[key] = '[REDACTED]'
        else:
            out[key] = str(value)[:2048]
    return scrub(out)


@dataclass(frozen=True, slots=True)
class ApiResponse:
    _api: object
    request_id: str
    _observation_id: str
    _status: int
    _headers: object
    _body: bytes
    _elapsed_ms: int
    _object_url: str = ""

    @property
    def expect(self):
        return ApiExpectation(self)

    @property
    def status_code(self):
        return self._status

    @property
    def elapsed_ms(self):
        return self._elapsed_ms

    @property
    def headers(self):
        return dict(self._headers)

    def json(self):
        try:
            return json.loads(self._body)
        except (ValueError, UnicodeError):
            _abort(self._api.case, 'api_body_not_json', '本次响应不是完整 JSON')

    def observed(self, path):
        from mino_scout.runtime.script_exec import ActionResult
        found, value = _field(self.json(), path)
        if not found:
            _abort(self._api.case, 'api_field_missing', '本次响应缺少指定字段')
        signal = ActionResult(ok=True, status='pass', summary='HTTP 响应字段', data={'known': True, 'value': deepcopy(value)})
        case = self._api.case
        case._result_observations[id(signal)] = {'result': signal, 'observation_id': self._observation_id,
                                                'app': 'api', 'data': deepcopy(signal.data), 'object': {'app_key': 'api', 'control': self._object_url, 'field': path, 'text': ''}}
        return signal


class ApiExpectation:
    def __init__(self, response):
        self._response = response

    def _check(self, checker, passed, expected, actual):
        response = self._response
        case = response._api.case
        case._guard()
        if response.request_id not in response._api._responses or response._api._responses[response.request_id] is not response:
            _abort(case, 'observation_required', '断言必须绑定本次真实 HTTP 响应')
        field = str(expected['path']) if checker == 'api_json_field' else 'header:' + str(expected['header']) if checker == 'api_header' else checker.removeprefix('api_')
        obj = {'app_key': 'api', 'control': response._object_url, 'field': field, 'text': ''}
        row = case._assert(checker, 'pass' if passed else 'fail', app='api',
                           observation_id=response._observation_id, expected=scrub(expected), actual=scrub(actual),
                           request_id=response.request_id, _observed_object=obj, reason_code='' if passed else 'assertion_failed')
        if not passed:
            raise case._latched_error
        return row

    def status(self, expected):
        if type(expected) is not int or not 100 <= expected <= 599:
            _abort(self._response._api.case, 'api_assertion_invalid', '状态码必须是 100..599 的整数')
        return self._check('api_status', self._response.status_code == expected, expected, self._response.status_code)

    def json_field(self, path, expected):
        if not isinstance(path, str) or not path or len(path) > 256:
            _abort(self._response._api.case, 'api_assertion_invalid', 'JSON 字段路径无效')
        found, actual = _field(self._response.json(), path)
        return self._check('api_json_field', found and type(actual) is type(expected) and actual == expected,
                           {'path': path, 'value': expected}, {'found': found, 'value': actual})

    def header(self, name, expected):
        actual = self._response._headers.get(str(name).lower())
        return self._check('api_header', actual == expected, {'header': name, 'value': expected}, actual)

    def latency(self, max_ms):
        if isinstance(max_ms, bool) or not isinstance(max_ms, (int, float)) or not math.isfinite(max_ms) or max_ms <= 0:
            _abort(self._response._api.case, 'api_assertion_invalid', '延迟上限必须是正数')
        return self._check('api_latency', self._response.elapsed_ms <= max_ms, {'max_ms': max_ms}, self._response.elapsed_ms)

    def schema(self, schema):
        from jsonschema.validators import validator_for
        from jsonschema.exceptions import SchemaError
        if not isinstance(schema, dict):
            _abort(self._response._api.case, 'api_schema_invalid', 'JSON Schema 必须是对象')
        # Remote references would create unrecorded network traffic and leak response data.
        pending = [schema]
        while pending:
            item = pending.pop()
            if isinstance(item, dict):
                if any(key in item and not str(item[key]).startswith('#') for key in ('$ref', '$dynamicRef')):
                    _abort(self._response._api.case, 'api_schema_remote_ref', 'Schema 引用必须内联或使用本地片段')
                pending.extend(item.values())
            elif isinstance(item, list):
                pending.extend(item)
        validator = validator_for(schema)
        try:
            validator.check_schema(schema)
        except SchemaError:
            _abort(self._response._api.case, 'api_schema_invalid', 'JSON Schema 无效')
        errors = list(validator(schema).iter_errors(self._response.json()))
        return self._check('api_schema', not errors,
                           {'schema_sha256': hashlib.sha256(json.dumps(schema, sort_keys=True).encode()).hexdigest()},
                           {'error_count': len(errors), 'paths': [list(error.path) for error in errors[:20]]})


class CaseApi:
    def __init__(self, case):
        self.case = case
        self._responses = {}

    def request(self, method, url, *, profile='', headers=None, params=None, json=None, content=None,
                timeout_ms=30000, max_body_bytes=MAX_BODY, capture_fields=None):
        case = self.case
        case._guard()
        method = str(method).upper()
        if method not in {'GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS'}:
            _abort(case, 'api_request_invalid', '不支持的 HTTP 方法')
        if type(timeout_ms) is not int or not 1 <= timeout_ms <= 120000 or type(max_body_bytes) is not int or not 1 <= max_body_bytes <= MAX_BODY:
            _abort(case, 'api_request_invalid', 'HTTP 超时或响应大小限制无效')
        capture_fields = [] if capture_fields is None else capture_fields
        if not isinstance(capture_fields, list) or len(capture_fields) > 32 or any(not isinstance(p, str) or not p or len(p) > 256 for p in capture_fields):
            _abort(case, 'api_request_invalid', '响应取证字段无效')
        configured = {}
        if profile:
            from mino_scout.runtime.testing_settings import TestingSettings
            if case._recorder is None:
                _abort(case, 'api_profile_owner_required', '凭据配置需要已认证的 Scout 执行记录')
            meta = case._recorder.store.metadata(case._recorder.task_id, case._recorder.attempt_id)
            owner_id = meta['owner_user_id']
            if meta.get('testing_owner_user_id') and meta['testing_owner_user_id'] != owner_id:
                _abort(case, 'testing_profile_owner_mismatch', '不能使用另一账号节点上的接口凭据')
            configured = TestingSettings(owner_id).get()['api_profiles'].get(profile) or {}
            if not configured:
                _abort(case, 'api_profile_missing', '本账号未配置该 API 凭据引用')
            base = configured['base_url']
            url = urljoin(base.rstrip('/') + '/', str(url))
            if (urlsplit(url).scheme, urlsplit(url).netloc) != (urlsplit(base).scheme, urlsplit(base).netloc):
                _abort(case, 'api_credential_origin_mismatch', '凭据不能发送到配置范围外的地址')
        if getattr(case, '_platform', '') == 'api':
            target = (case._execution_contract or {}).get('target') or {}
            base = str(target.get('package') or case._hint.get('package') or '')
            target_url = urlsplit(base)
            if (target_url.scheme not in {'http', 'https'} or not target_url.hostname
                    or target_url.username or target_url.password or target_url.query or target_url.fragment):
                _abort(case, 'api_target_url_required', 'API 目标需要冻结的 HTTP(S) 基础地址')
            if profile and configured['base_url'].rstrip('/') != base.rstrip('/'):
                _abort(case, 'api_profile_environment_mismatch', '本地凭据基础地址与冻结环境不一致')
            url = urljoin(base.rstrip('/') + '/', str(url))
            if (urlsplit(url).scheme, urlsplit(url).netloc) != (target_url.scheme, target_url.netloc):
                _abort(case, 'api_target_origin_mismatch', 'API 请求不能离开冻结目标地址')
        parsed = urlsplit(str(url))
        if parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
            _abort(case, 'api_url_invalid', 'API 地址必须是无内嵌凭据的 HTTP(S) URL')
        request_headers = {**configured.get('headers', {}), **(headers or {})}
        _headers(request_headers)
        from mino_scout.runtime.secret_redaction import remember
        auth = configured.get('auth', {})
        http_auth = None
        if auth.get('type') == 'bearer':
            remember(auth['token'])
            request_headers['Authorization'] = 'Bearer ' + auth['token']
        elif auth.get('type') == 'basic':
            remember(auth['password'])
            http_auth = (auth['username'], auth['password'])
        if content is not None and not isinstance(content, (str, bytes)):
            _abort(case, 'api_request_invalid', '请求体必须是字符串或字节串')
        try:
            prepared = httpx.Request(method, str(url), headers=request_headers, params=params, json=json, content=content)
            if len(prepared.content) > MAX_BODY:
                _abort(case, 'api_request_body_too_large', '请求体超过大小限制')
        except (TypeError, ValueError, httpx.InvalidURL):
            _abort(case, 'api_request_invalid', '请求地址、参数、请求头或请求体无效')
        request_id, started = 'http_' + uuid.uuid4().hex, time.monotonic()
        budget = min(timeout_ms / 1000, max(0.001, case.deadline - started) if case.deadline else 120)
        identity = {'request_id': request_id, 'method': method, 'url': scrub(str(prepared.url)), 'headers': _headers(prepared.headers),
                    'source_ref': case._source_ref, 'step_id': case._step_id}
        writing = method not in {'GET', 'HEAD', 'OPTIONS'}
        if writing and getattr(case, '_recipe_inspecting', False):
            _abort(case, 'recipe_inspection_wrote', '配方 inspect 禁止 HTTP 写请求')
        if writing:
            latched = getattr(case, '_debug_write_error', None) or case._latched_error
            if latched:
                raise latched
            if case.authoring:
                from mino_scout.runtime.investigation_progress import context_key
                progress = getattr(case, '_investigation_progress_blocks', {}).get(context_key(case, identity={}))
                if progress:
                    from mino_scout.runtime.script_exec import ScriptAbort
                    raise ScriptAbort('当前调查路径没有新事实，先读取或继续独立路径',
                        reason_code='investigation_no_progress', status='blocked',
                        details={'phase': 'admission', 'execution_started': 'no', 'investigation_progress': progress})
            connected = getattr(case.core, '_record_connection', None)
            if connected is not None and not connected.is_set():
                _abort(case, 'nexus_unreachable', 'API 写请求前必须确认执行连接')
            if case._execution_contract and case._source_roles.get(case._source_ref) == 'do' and 'api.request' not in case._action_mapping.get(case._source_ref, []):
                _abort(case, 'action_mapping_missing', 'API 写请求需要 CASE_ACTIONS 映射 api.request')
        if case._recorder:
            case._recorder.append('api/intent', identity)
            from mino_scout.runtime.network_records import request_data
            _network_event(case, 'network/request', {**request_data(prepared), 'request_id': request_id,
                'phase': getattr(getattr(case, 'flow', None), 'active', ''), 'source_ref': case._source_ref})
        case.touched = True
        raw = bytearray()
        try:
            with httpx.Client(timeout=budget, follow_redirects=False, trust_env=False) as client:
                with client.stream(method, str(url), headers=request_headers, params=params, json=json,
                                   content=content, auth=http_auth) as response:
                    for chunk in response.iter_bytes():
                        case._guard()
                        if time.monotonic() - started > budget:
                            raise httpx.TimeoutException('HTTP total deadline')
                        if len(raw) + len(chunk) > max_body_bytes:
                            _abort(case, 'api_body_too_large', '响应超过取证限制，不能对截断响应判通过')
                        raw.extend(chunk)
                    response_status, response_headers = response.status_code, dict(response.headers)
        except httpx.HTTPError as exc:
            _network_event(case, 'network/error', {**identity, 'status_code': 0, 'exception_type': type(exc).__name__, 'write_outcome': 'unknown' if writing else 'not_applicable'})
            if case._recorder:
                case._recorder.append('api/error', {**identity, 'exception_type': type(exc).__name__,
                                      'write_outcome': 'unknown' if writing else 'not_applicable'})
            _abort(case, 'api_write_outcome_unknown' if writing else 'api_transport_failed',
                   'HTTP 请求未取得完整回执；未自动重发')
        except BaseException as exc:
            _network_event(case, 'network/error', {**identity, 'status_code': 0, 'exception_type': type(exc).__name__, 'write_outcome': 'unknown' if writing else 'not_applicable'})
            if writing:
                details = getattr(exc, 'details', None)
                if isinstance(details, dict):
                    details.update(resource_isolated=True, execution_started='unknown')
                if case._recorder:
                    case._recorder.append('api/error', {**identity, 'exception_type': type(exc).__name__, 'write_outcome': 'unknown'})
            raise
        elapsed_ms = int((time.monotonic() - started) * 1000)
        try:
            data = __import__('json').loads(raw)
            scrub(data)  # Register returned credential fields before later assertions/notes.
        except (ValueError, UnicodeError):
            data = None
        fields = {path: {'found': found, 'value': scrub(value)} for path in capture_fields
                  for found, value in [_field(data, path)]}
        observation_id = 'obs_' + uuid.uuid4().hex
        case._event_serial = getattr(case, '_event_serial', 0) + 1
        if not getattr(case, '_recipe_inspecting', False):
            case._successful_actions.append({'capability': 'api.request', 'app': 'api', 'source_ref': case._source_ref,
                'serial': case._event_serial, 'identity': {}, 'control': parsed._replace(query='', fragment='').geturl()})
            case._event_serial += 1
        object_url = parsed._replace(query='', fragment='').geturl()
        case._observations[observation_id] = {'app': 'api', 'valid': True, 'transient': False, 'identity': {}, 'serial': case._event_serial}
        result = ApiResponse(self, request_id, observation_id, response_status,
                             MappingProxyType(response_headers), bytes(raw), elapsed_ms, object_url)
        self._responses[request_id] = result
        evidence = {**identity, 'observation_id': observation_id, 'status_code': response_status,
                    'elapsed_ms': elapsed_ms, 'response_headers': _headers(response_headers),
                    'body': {'sha256': hashlib.sha256(raw).hexdigest(), 'size_bytes': len(raw), 'fields': fields}}
        if case._recorder:
            case._recorder.append('api/response', evidence)
            from mino_scout.runtime.network_records import redact
            _network_event(case, 'network/response', {'request_id': request_id,
                'status_code': response_status, 'elapsed_ms': elapsed_ms, 'response_body': redact(data) if len(raw) <= 65536 else None,
                'response_body_available': data is not None and len(raw) <= 65536, 'response_body_omitted': len(raw) > 65536,
                'retry_after': response_headers.get('retry-after', '')})
        return result

    def get(self, url, **options):
        return self.request('GET', url, **options)

    def post(self, url, **options):
        return self.request('POST', url, **options)

    def put(self, url, **options):
        return self.request('PUT', url, **options)

    def patch(self, url, **options):
        return self.request('PATCH', url, **options)

    def delete(self, url, **options):
        return self.request('DELETE', url, **options)


def _network_event(case, kind, data):
    if not case._recorder:
        return
    try:
        case._recorder.append(kind, data)
    except Exception:
        # Evidence failures cannot turn a completed write into a retry.
        case._network_evidence_gaps = getattr(case, '_network_evidence_gaps', 0) + 1
