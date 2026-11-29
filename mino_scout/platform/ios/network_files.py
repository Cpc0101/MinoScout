"""CoreDevice app-container file exchange; JSON receipts, no WDA or host listener."""
import json
import subprocess
import tempfile
from pathlib import Path
from mino_scout.platform.network.contract import control, decode, package, MAX_EVENTS_BYTES


def _command(udid, application_id, arguments, directory):
    receipt = directory / 'command.json'
    receipt.unlink(missing_ok=True)
    command = ['xcrun', 'devicectl', 'device', *arguments, '--device', udid,
               '--domain-type', 'appDataContainer', '--domain-identifier', application_id,
               '--timeout', '10', '--json-output', str(receipt)]
    # A corrupt app log cannot fill the host disk before post-copy validation.
    result = subprocess.run(['/bin/sh', '-c', 'ulimit -f 2048 || exit 125; exec "$@"', 'mino-network', *command],
                            capture_output=True, timeout=15)
    if result.returncode or not receipt.is_file() or receipt.stat().st_size > 1048576:
        raise ValueError('mobile_network_instrumentation_unavailable')
    payload = json.loads(receipt.read_bytes())
    if payload.get('error') or (payload.get('info') or {}).get('outcome') != 'success':
        raise ValueError('mobile_network_file_receipt_invalid')
    return payload


def execute(capability, params, device):
    application_id = package(device.extra.get('target_package'))
    if not device.udid:
        raise ValueError('mobile_network_udid_required')
    with tempfile.TemporaryDirectory(prefix='mino-network-') as temporary:
        root = Path(temporary)
        if capability == 'mobile_network_control':
            path = root / 'control.json'; path.write_bytes(control(params.get('control'), application_id))
            _command(device.udid, application_id, ['copy', 'to', '--source', str(path), '--destination', 'Documents/mino-network/control.json'], root)
            return {'control_written': True, 'execution': {'execution_started': 'no', 'phase': 'completed', 'source': 'ios.network_files.v1'}}
        output = []
        for name, maximum in [('status.json', 65536), ('events.jsonl', MAX_EVENTS_BYTES)]:
            path = root / name
            _command(device.udid, application_id, ['copy', 'from', '--source', 'Documents/mino-network/' + name, '--destination', str(path)], root)
            if path.is_symlink() or not path.is_file() or path.stat().st_size > maximum:
                raise ValueError('mobile_network_evidence_overflow')
            output.append(path.read_bytes())
        return {**decode(*output), 'execution': {'execution_started': 'no', 'phase': 'completed', 'source': 'ios.network_files.v1'}}
