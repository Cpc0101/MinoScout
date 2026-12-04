"""Finite implemented plugin surface; schemas contain no configured values."""
from copy import deepcopy
import math

OTP = 'plugin.gmail.fetch_otp'
PARAMS = {
    'type': 'object', 'additionalProperties': False,
    'properties': {
        'to_address': {'type': 'string', 'maxLength': 320},
        'since_ts': {'type': 'number', 'exclusiveMinimum': 0},
        'deadline_ts': {'type': 'number', 'exclusiveMinimum': 0},
        'from_allowlist': {'type': 'array', 'maxItems': 100, 'items': {'type': 'string', 'maxLength': 320}},
        'subject_contains': {'type': 'string', 'maxLength': 1000},
        'poll_interval_ms': {'type': 'integer', 'minimum': 200, 'maximum': 90000, 'default': 200},
        'max_wait_ms': {'type': 'integer', 'minimum': 1, 'maximum': 90000, 'default': 90000},
    },
}


def gmail_capabilities():
    return [{'id': OTP, 'input_schema': deepcopy(PARAMS),
             'execution_required': ['to_address', 'since_ts', 'deadline_ts', 'max_wait_ms'],
             'permissions': ['node_owner', 'configured_imap_readonly'],
             'result_fields': ['code', 'source', 'otp_diagnostics'],
             'semantics': 'OTP extraction only; filters are selection constraints, not mail-content assertion evidence',
             'unsupported': ['list', 'search', 'read_message', 'mail_content_assertion']}]


def validate_otp(params, *, bound, now):
    if not isinstance(params, dict):
        raise ValueError('otp_parameters_not_object')
    unknown = sorted(set(params) - set(PARAMS['properties']))
    if unknown:
        raise ValueError('otp_unsupported_parameters: ' + ','.join(str(k)[:80] for k in unknown))
    missing = [k for k in gmail_capabilities()[0]['execution_required'] if k not in params] if bound else []
    if missing:
        raise ValueError('otp_required_parameters: ' + ','.join(missing))
    for key in ('to_address', 'subject_contains'):
        if key in params and (not isinstance(params[key], str) or len(params[key]) > PARAMS['properties'][key]['maxLength']):
            raise ValueError('otp_parameter_invalid: ' + key)
    recipient = params.get('to_address', '')
    if recipient and ('@' not in recipient or any(c.isspace() for c in recipient)) or bound and not recipient:
        raise ValueError('otp_parameter_invalid: to_address')
    for key in ('since_ts', 'deadline_ts'):
        if key in params and (type(params[key]) not in (int, float) or not math.isfinite(params[key]) or params[key] <= 0):
            raise ValueError('otp_parameter_invalid: ' + key)
    if params.get('since_ts', now) > now or params.get('deadline_ts', now + 1) <= now:
        raise ValueError('otp_time_boundary_invalid')
    if params.get('since_ts', 0) >= params.get('deadline_ts', float('inf')):
        raise ValueError('otp_time_boundary_invalid')
    for key in ('poll_interval_ms', 'max_wait_ms'):
        rule = PARAMS['properties'][key]
        if key in params and (type(params[key]) is not int or not rule['minimum'] <= params[key] <= rule['maximum']):
            raise ValueError('otp_parameter_range_invalid: ' + key)
    allow = params.get('from_allowlist', [])
    if not isinstance(allow, list) or len(allow) > 100 or any(not isinstance(v, str) or not v.strip() or len(v) > 320 for v in allow):
        raise ValueError('otp_parameter_invalid: from_allowlist')
    return dict(params)
