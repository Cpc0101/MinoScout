"""Bounded file-exchange contract shared by mobile instrumentation adapters."""
import json
import math
import re

CAPABILITIES = frozenset({'mobile_network_read', 'mobile_network_control'})
MAX_EVENTS_BYTES = 524288
MAX_CONTROL_BYTES = 65536
_SECRET = re.compile(r'password|passwd|secret|token|cookie|authorization|otp', re.I)


def package(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,200}', value):
        raise ValueError('mobile_network_package_invalid')
    return value


def conditions(value):
    if not isinstance(value, dict) or set(value) != {'offline', 'latency_ms', 'download_bps', 'upload_bps'} or type(value['offline']) is not bool:
        raise ValueError('network_conditions_invalid')
    for name, limit in [('latency_ms', 30000), ('download_bps', 1000000000), ('upload_bps', 1000000000)]:
        if type(value[name]) is not int or not 0 <= value[name] <= limit:
            raise ValueError('network_conditions_invalid')
    return dict(value)


def control(value, application_id):
    required = {'contract', 'application_id', 'control_id', 'session_id', 'challenge', 'lease_seq', 'lease_ms', 'conditions', 'capture_fields', 'disabled'}
    if not isinstance(value, dict) or set(value) != required or value['contract'] != 'mobile_network_control.v1' or value['application_id'] != package(application_id):
        raise ValueError('mobile_network_control_invalid')
    if not isinstance(value['control_id'], str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', value['control_id']):
        raise ValueError('mobile_network_control_invalid')
    if not isinstance(value['session_id'], str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,200}', value['session_id']) or not isinstance(value['challenge'], str) or not re.fullmatch(r'[a-f0-9]{64}', value['challenge']):
        raise ValueError('mobile_network_control_invalid')
    if type(value['lease_seq']) is not int or not 0 <= value['lease_seq'] <= 2147483647 or type(value['lease_ms']) is not int or not 1000 <= value['lease_ms'] <= 10000 or type(value['disabled']) is not bool:
        raise ValueError('mobile_network_control_invalid')
    conditions(value['conditions'])
    fields = value['capture_fields']
    if not isinstance(fields, list) or len(fields) > 32 or any(not isinstance(field, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,256}', field) or _SECRET.search(field) for field in fields):
        raise ValueError('mobile_network_capture_fields_invalid')
    raw = json.dumps(value, separators=(',', ':')).encode()
    if len(raw) > MAX_CONTROL_BYTES:
        raise ValueError('mobile_network_control_too_large')
    return raw


def decode(status_bytes, events_bytes):
    if len(status_bytes) > 65536 or len(events_bytes) > MAX_EVENTS_BYTES:
        raise ValueError('mobile_network_evidence_overflow')
    status = json.loads(status_bytes)
    if not isinstance(status, dict) or status.get('contract') != 'mobile_network_status.v1' or status.get('backend') not in {'okhttp.v1', 'urlsession.v1'}:
        raise ValueError('mobile_network_instrumentation_required')
    required = {'contract', 'backend', 'application_id', 'build', 'control_id', 'session_id', 'challenge', 'lease_seq', 'active', 'conditions', 'error', 'last_seq', 'scope', 'generation'}
    if set(status) != required or type(status['active']) is not bool or type(status['last_seq']) is not int or not isinstance(status['build'], str) or len(status['build']) > 200:
        raise ValueError('mobile_network_status_invalid')
    _generation(status)
    package(status['application_id']); conditions(status['conditions']); _identity(status, inactive=not status['active'])
    if type(status['lease_seq']) is not int or not -1 <= status['lease_seq'] <= 2147483647 or status['last_seq'] < 0 or not isinstance(status['error'], str) or len(status['error']) > 200 or status['scope'] != {'okhttp.v1': 'instrumented_okhttp_client', 'urlsession.v1': 'instrumented_urlsession_client'}[status['backend']]:
        raise ValueError('mobile_network_status_invalid')
    events, previous = [], -1
    for line in events_bytes.splitlines():
        if len(line) > 32768:
            raise ValueError('mobile_network_evidence_overflow')
        event = json.loads(line)
        if not isinstance(event, dict) or event.get('contract') != 'mobile_network_event.v1' or type(event.get('seq')) is not int or event['seq'] <= previous or previous != -1 and event['seq'] != previous + 1:
            raise ValueError('mobile_network_events_invalid')
        _event(event)
        previous = event['seq']
        events.append(event)
    if not events and status['last_seq'] > 0 or events and status['last_seq'] > events[-1]['seq']:
        raise ValueError('mobile_network_evidence_gap')
    return {'status': status, 'events': events}


def _identity(value, *, inactive=False):
    if not isinstance(value.get('control_id'), str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', value['control_id']):
        if not inactive or value.get('control_id') != '':
            raise ValueError('mobile_network_identity_invalid')
    if not isinstance(value.get('session_id'), str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,200}', value['session_id']):
        if not inactive or value.get('session_id') != '':
            raise ValueError('mobile_network_identity_invalid')
    if not isinstance(value.get('challenge'), str) or not re.fullmatch(r'[a-f0-9]{64}', value['challenge']):
        if not inactive or value.get('challenge') != '':
            raise ValueError('mobile_network_identity_invalid')


def _field_value(value, depth=0):
    if depth > 6:
        raise ValueError('mobile_network_field_invalid')
    if isinstance(value, dict):
        if len(value) > 50 or any(not isinstance(key, str) or _SECRET.search(key) for key in value):
            raise ValueError('mobile_network_field_private')
        for item in value.values():
            _field_value(item, depth+1)
    elif isinstance(value, list):
        if len(value) > 50:
            raise ValueError('mobile_network_field_invalid')
        for item in value:
            _field_value(item, depth+1)
    elif isinstance(value, str):
        if len(value) > 2048:
            raise ValueError('mobile_network_field_invalid')
    elif type(value) is float and not math.isfinite(value):
        raise ValueError('mobile_network_field_invalid')
    elif value is not None and type(value) not in {bool, int, float}:
        raise ValueError('mobile_network_field_invalid')


def _event(value):
    required = {'contract', 'seq', 'control_id', 'session_id', 'challenge', 'application_id', 'build', 'conditions', 'kind', 'generation'}
    permitted = required | {'request_id', 'method', 'path', 'host', 'status', 'elapsed_ms', 'download_bytes', 'upload_bytes', 'error_code', 'body', 'control_active_at_end'}
    if not required <= set(value) or set(value) - permitted:
        raise ValueError('mobile_network_events_invalid')
    _generation(value); _identity(value); package(value['application_id']); conditions(value['conditions'])
    if not isinstance(value['build'], str) or len(value['build']) > 200 or value['seq'] < 1:
        raise ValueError('mobile_network_events_invalid')
    if value['kind'] == 'lease_expired':
        return
    if value['kind'] not in {'request_started', 'response_headers', 'response_end', 'response_error'}:
        raise ValueError('mobile_network_events_invalid')
    if not isinstance(value.get('request_id'), str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', value['request_id']):
        raise ValueError('mobile_network_request_invalid')
    if value.get('method') not in {'GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS'}:
        raise ValueError('mobile_network_request_invalid')
    if not isinstance(value.get('path'), str) or not value['path'].startswith('/') or len(value['path']) > 2048 or '?' in value['path'] or '#' in value['path']:
        raise ValueError('mobile_network_request_invalid')
    if not isinstance(value.get('host'), str) or not 1 <= len(value['host']) <= 253 or any(char in value['host'] for char in '/?#@'):
        raise ValueError('mobile_network_request_invalid')
    if value['kind'] != 'request_started':
        if type(value.get('control_active_at_end')) is not bool or type(value.get('status')) is not int or not (value['status'] == 0 and value['kind'] == 'response_error' or 100 <= value['status'] <= 599):
            raise ValueError('mobile_network_response_invalid')
        for key in ('elapsed_ms', 'download_bytes', 'upload_bytes'):
            if key in value and (type(value[key]) is not int or not 0 <= value[key] <= 2**53):
                raise ValueError('mobile_network_response_invalid')
    body = value.get('body')
    if body is not None:
        required_body = {'available', 'truncated', 'size_bytes', 'sha256', 'format', 'fields'}
        if not isinstance(body, dict) or set(body) != required_body or type(body['available']) is not bool or type(body['truncated']) is not bool or type(body['size_bytes']) is not int or body['size_bytes'] < 0 or not isinstance(body['sha256'], str) or not re.fullmatch(r'[a-f0-9]{64}', body['sha256']):
            raise ValueError('mobile_network_body_invalid')
        if not isinstance(body['fields'], dict) or len(body['fields']) > 32 or body['format'] not in {'json', 'non_json', 'unknown'}:
            raise ValueError('mobile_network_body_invalid')
        if body['fields'] and (not body['available'] or body['truncated']):
            raise ValueError('mobile_network_body_invalid')
        for path, field in body['fields'].items():
            if not re.fullmatch(r'[A-Za-z0-9_.-]{1,256}', path) or _SECRET.search(path) or not isinstance(field, dict) or set(field) - {'available', 'found', 'value'} or type(field.get('available')) is not bool or type(field.get('found')) is not bool:
                raise ValueError('mobile_network_capture_fields_invalid')
            if not field['available'] and 'value' in field:
                raise ValueError('mobile_network_field_invalid')
            _field_value(field.get('value'))


def _generation(value):
    if not isinstance(value.get('generation'), str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', value['generation']):
        raise ValueError('mobile_network_generation_invalid')
