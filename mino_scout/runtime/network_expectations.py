"""Frozen network timing/fault assertions shared by native and browser responses."""
import math
from copy import deepcopy
from mino_scout.platform.network.contract import conditions


def _abort(*args, **kwargs):
    from mino_scout.runtime.web_api import _abort as abort
    return abort(*args, **kwargs)


def _assert(*args, **kwargs):
    from mino_scout.runtime.web_api import _assert as check
    return check(*args, **kwargs)


class ResponseConditionsMixin:
    def _data(self):
        response = self._response
        response._frozen()
        record = response.app._case._result_observations[id(response._receipt)]
        return deepcopy(record['data']), record['observation_id']

    def failure(self, code):
        if code not in {'offline', 'cancelled', 'io_error'}:
            raise _abort('网络失败断言需要明确错误类型', 'network_assertion_invalid', status='blocked', app=self._response.app)
        data, observation = self._data()
        passed = data.get('kind') == 'response_error' and data.get('error_code') == code
        return _assert(self._response.app, 'network_failure', 'pass' if passed else 'fail',
                       expected={'error_code': code}, actual={'error_code': data.get('error_code'), 'request_id': data.get('request_id')},
                       observation_id=observation, reason_code='' if passed else 'network_failure_mismatch')

    def latency(self, max_ms, *, min_ms=0):
        if any(isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) for value in (min_ms, max_ms)) or not 0 <= min_ms <= max_ms:
            raise _abort('时延断言区间无效', 'network_assertion_invalid', status='blocked', app=self._response.app)
        data, observation = self._data()
        elapsed = data.get('elapsed_ms')
        known = type(elapsed) is int and elapsed >= 0
        passed = known and min_ms <= elapsed <= max_ms
        return _assert(self._response.app, 'network_latency', 'pass' if passed else 'fail' if known else 'unknown',
                       expected={'min_ms': min_ms, 'max_ms': max_ms}, actual={'elapsed_ms': elapsed}, observation_id=observation,
                       reason_code='' if passed else 'network_latency_mismatch' if known else 'network_timing_unavailable')

    def conditions(self, *, offline=False, latency_ms=0, download_bps=0, upload_bps=0):
        desired = conditions({'offline': offline, 'latency_ms': latency_ms, 'download_bps': download_bps, 'upload_bps': upload_bps})
        data, observation = self._data()
        observed = data.get('conditions')
        known = data.get('control_active_at_end') is True
        passed = known and observed == desired
        if passed and offline:
            passed = data.get('kind') == 'response_error' and data.get('error_code') == 'offline'
        if passed and not offline:
            if data.get('kind') != 'response_end':
                known, passed = False, False
            else:
                elapsed = data.get('elapsed_ms', -1)
                minimum = latency_ms
                for name, rate in [('download_bytes', download_bps), ('upload_bytes', upload_bps)]:
                    count = data.get(name)
                    if rate:
                        if type(count) is not int or count <= 0:
                            known, passed = False, False
                        else:
                            minimum += count / rate * 1000
                passed = passed and type(elapsed) is int and elapsed >= minimum * .9
        return _assert(self._response.app, 'network_conditions', 'pass' if passed else 'fail' if known else 'unknown',
                       expected=desired, actual={'conditions': observed, 'elapsed_ms': data.get('elapsed_ms'),
                                                'download_bytes': data.get('download_bytes'), 'upload_bytes': data.get('upload_bytes'),
                                                'control_active_at_end': data.get('control_active_at_end')},
                       observation_id=observation, reason_code='' if passed else 'network_conditions_mismatch' if known else 'network_conditions_unverified')

