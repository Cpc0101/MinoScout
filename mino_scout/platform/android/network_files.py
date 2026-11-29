"""Android test-app sandbox exchange over the existing adb channel; no listener."""
import base64
import shlex
import subprocess
from mino_scout.platform.network.contract import control, decode, package, MAX_EVENTS_BYTES


def _run(serial, application_id, command):
    if not serial:
        raise ValueError('mobile_network_serial_required')
    result = subprocess.run(['adb', '-s', serial, 'exec-out', 'run-as', package(application_id), 'sh', '-c', shlex.quote(command)],
                            capture_output=True, timeout=10)
    if result.returncode:
        raise ValueError('mobile_network_instrumentation_unavailable')
    return result.stdout


def execute(capability, params, device):
    application_id = package(device.extra.get('target_package'))
    if capability == 'mobile_network_control':
        raw = control(params.get('control'), application_id)
        encoded = base64.b64encode(raw).decode()
        _run(device.adb_serial, application_id, 'mkdir -p files/mino-network && printf %s ' + shlex.quote(encoded)
             + ' | base64 -d > files/mino-network/control.tmp && mv files/mino-network/control.tmp files/mino-network/control.json')
        return {'control_written': True, 'execution': {'execution_started': 'no', 'phase': 'completed', 'source': 'android.network_files.v1'}}
    status = _run(device.adb_serial, application_id, 'head -c 65537 files/mino-network/status.json')
    events = _run(device.adb_serial, application_id, 'if test -f files/mino-network/events.jsonl; then head -c ' + str(MAX_EVENTS_BYTES + 1) + ' files/mino-network/events.jsonl; fi')
    return {**decode(status, events), 'execution': {'execution_started': 'no', 'phase': 'completed', 'source': 'android.network_files.v1'}}
