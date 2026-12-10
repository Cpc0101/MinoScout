"""Offline smoke: temporary logs, fake REGISTER transport, no service/device access."""
from __future__ import annotations

import asyncio
from dataclasses import asdict
import importlib.util
import json
import os
import signal
import time
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main():
    with tempfile.TemporaryDirectory(prefix='scout-log-contract-') as temporary:
        base = Path(temporary).resolve()
        os.environ['MINO_SCOUT_DEV_HOME'] = str(base / 'home')
        from mino_scout.core import ScoutCore, _probe_executor
        from mino_scout.executors.api_executor import ApiExecutor
        from mino_scout.runtime.input_contract import runtime_input_capabilities
        from mino_scout.runtime.execution_binding import BindingGuard
        from mino_scout.runtime.service_logs import BoundedStream, supervise
        from mino_scout.server_comm.transport.node import NodeTransport
        from mino_scout.tools.keep_alive.log import logger

        executor = ApiExecutor()
        assert executor.probe() == (True, '')
        assert not executor.supports('api.testing')
        core = ScoutCore.__new__(ScoutCore)
        core.executors = {'api': executor}
        core.node_id = core.scout_id = 'fixture'
        core.binding_guard = BindingGuard()
        core.manifest = lambda: (core.executor_manifest(), executor.discover_targets('fixture'))
        core.host_mode = lambda: 'fixture'
        captured = []
        class Captured(Exception):
            pass
        async def request(kind, payload):
            captured.append(json.loads(json.dumps(asdict(payload))))
            raise Captured
        transport = NodeTransport.__new__(NodeTransport)
        transport.core, transport.nexus_url, transport.token = core, 'https://fixture.invalid/node', 'fixture'
        transport._request = request
        with patch('mino_scout.tools.update.stale_process.ensure_process_matches_app_layer', return_value=False), \
             patch('mino_scout.server_comm.transport.node._announce_host', return_value={'os': 'mac'}), \
             patch('mino_scout.config.resolve_hostname', return_value='fixture'), \
             patch('mino_scout.config.resolve_studio_id', return_value='fixture'), \
             patch.object(logger, 'warning') as warning:
            for _ in range(3):
                assert _probe_executor('api', executor) == (True, [], '')
            assert not warning.called
            try:
                asyncio.run(transport._register())
            except Captured:
                pass
            else:
                raise AssertionError('REGISTER was not intercepted')
        register = captured[0]
        api_executor = next(row for row in register['executors'] if row['id'] == 'api')
        assert api_executor == {'id': 'api', 'available': True, 'provides': [], 'reason': ''}
        api = next(row for row in register['runtime_capabilities'] if row['id'] == 'api.testing')
        assert api['executor'] == api['platform'] == 'api'
        assert api in runtime_input_capabilities()
        if len(sys.argv) > 1:
            import types

            nexus = Path(sys.argv[1])
            node = SimpleNamespace(node_id='fixture', executors={'api': SimpleNamespace(**api_executor)},
                devices={row['sn']: SimpleNamespace(**row) for row in register['devices']}, runtime_capabilities=register['runtime_capabilities'])
            # Load only these stdlib contract modules, not the Nexus app or database.
            with patch.dict(sys.modules, {name: types.ModuleType(name) for name in ('mino_nexus', 'mino_nexus.core')}):
                for name in ('protocol', 'platform_contract', 'api_contract'):
                    full_name = f'mino_nexus.core.{name}'
                    spec = importlib.util.spec_from_file_location(full_name, nexus / f'mino_nexus/core/{name}.py')
                    module = importlib.util.module_from_spec(spec)
                    sys.modules[full_name] = module
                    setattr(sys.modules['mino_nexus.core'], name, module)
                    spec.loader.exec_module(module)
                contract = sys.modules['mino_nexus.core.api_contract']
                assert contract.runtime_error(node, 'apifixture') == ''
                api['features'] = ['new_feature', *reversed(contract.FEATURES)]
                assert contract.runtime_error(node, 'apifixture') == ''
                api['features'] = ['http']
                assert contract.runtime_error(node, 'apifixture') == 'api_testing_contract_required'
                api['features'] = contract.FEATURES
                node.runtime_capabilities = []
                assert contract.runtime_error(node, 'apifixture') == 'api_testing_contract_required'
                node.runtime_capabilities = register['runtime_capabilities']
                node.executors['api'].available = False
                assert contract.runtime_error(node, 'apifixture') == 'api_runtime_unavailable'

        env = {**os.environ, 'PYTHONPATH': str(ROOT)}
        result = subprocess.run([sys.executable, '-c',
            'from mino_scout.tools.keep_alive.log import SLog; '
            'SLog.i("RESULT", "result-marker"); SLog.i("PERF", "perf-marker"); '
            'SLog.w("fixture", "warning-marker"); SLog.e("fixture", "error-marker")'],
            env=env, capture_output=True, check=True)
        assert b'result-marker' in result.stdout and b'perf-marker' in result.stdout
        assert b'error-marker' not in result.stdout and b'warning-marker' not in result.stdout
        assert b'error-marker' in result.stderr and b'warning-marker' in result.stderr
        assert b'result-marker' not in result.stderr and b'perf-marker' not in result.stderr
        assert supervise([sys.executable, '-c', 'import nonexistent_scout_fixture_dependency'], base / 'import-error') == 1
        assert b'ModuleNotFoundError' in (base / 'import-error/scout.stderr.log').read_bytes()
        # Native output, a long line, invalid UTF-8 and exit status survive capture.
        assert supervise([sys.executable, '-c',
            'import os; os.write(1,b"native\\xff"*20000); os.write(2,b"ERROR-tail\\n"); raise SystemExit(7)'], base / 'logs') == 7
        assert (base / 'logs/scout.stdout.log').read_bytes() == b'native\xff' * 20000
        assert (base / 'logs/scout.stderr.log').read_bytes() == b'ERROR-tail\n'
        assert supervise([sys.executable, '-c',
            'import os; chunk=b"x"*1048576; '
            '[(os.write(1,chunk),os.write(2,chunk)) for _ in range(40)]; '
            'os.write(2,b"ERROR-retained\\n")'], base / 'stress') == 0
        stress = list((base / 'stress').glob('scout*'))
        assert len(stress) == 8
        assert sum(p.stat().st_size for p in stress) <= 64 * 1024 * 1024
        assert (base / 'stress/scout.stderr.log').read_bytes().endswith(b'ERROR-retained\n')
        child_source = 'import os; os.write(1,b"out"); os.write(2,b"err")'
        wrapper = ('import sys; from pathlib import Path; '
                   'from mino_scout.runtime.service_logs import supervise; '
                   f'sys.exit(supervise([sys.executable,"-c",{child_source!r}], '
                   f'Path({str(base / "parent-capture")!r}), capture_parent=True))')
        subprocess.run([sys.executable, '-c', wrapper], env=env, check=True, capture_output=True)
        assert (base / 'parent-capture/scout.stdout.log').read_bytes() == b'out'
        assert (base / 'parent-capture/scout.stderr.log').read_bytes() == b'err'
        ready = base / 'signal-ready'
        child_source = ('import signal,sys,time; from pathlib import Path; '
                        'signal.signal(signal.SIGTERM,lambda *_:sys.exit(0)); '
                        f'Path({str(ready)!r}).write_text("ready"); time.sleep(30)')
        wrapper = ('import sys; from pathlib import Path; '
                   'from mino_scout.runtime.service_logs import supervise; '
                   f'sys.exit(supervise([sys.executable,"-c",{child_source!r}], '
                   f'Path({str(base / "signal")!r}), capture_parent=True))')
        process = subprocess.Popen([sys.executable, '-c', wrapper], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 5
            while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            assert ready.exists(), 'signal fixture did not start'
            process.send_signal(signal.SIGTERM)
            assert process.wait(timeout=5) == 0, 'graceful stop must not restart launchd'
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            process.stdout.close()
            process.stderr.close()
        sink = BoundedStream(base / 'rotation', max_bytes=32, backups=3)
        sink.write(bytes(range(256)) * 5)
        sink.close()
        files = sorted(base.glob('rotation*'))
        assert len(files) == 4 and sum(p.stat().st_size for p in files) == 128
        retained = b''.join((base / ('rotation' + (f'.{i}' if i else ''))).read_bytes() for i in (3, 2, 1, 0))
        assert retained == (bytes(range(256)) * 5)[-128:]
        from mino_scout.tools.keep_alive.local_logs import log_paths
        assert Path(log_paths()['stdout']).name == 'scout.stdout.log'
        assert Path(log_paths()['stderr']).name == 'scout.stderr.log'
        from mino_scout.service import _launch_agent_payload
        with patch('mino_scout.service._service_argv', return_value=(Path('/fixture/bin/scout'), ['run'])):
            payload = _launch_agent_payload()
        assert payload['ProgramArguments'][-1] == 'service-run'
        assert payload['KeepAlive'] == {'SuccessfulExit': False}
        assert payload['StandardOutPath'] == str(base / 'home/logs/scout.stdout.log')
        assert payload['StandardErrorPath'] == str(base / 'home/logs/scout.stderr.log')
        print('PASS: actual REGISTER discovery; explicit empty provides; split stdio; native bytes; 80 MiB stress/64 MiB retention; child exit; launchd payload')
        print('Nexus admission: PASS' if len(sys.argv) > 1 else 'Nexus admission: not requested')


if __name__ == '__main__':
    main()
