#!/usr/bin/env python3
"""Disposable JSON-wire Scout worker; only the Figma HTTPS provider is simulated."""
import contextlib
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    root = Path(sys.argv[1]).resolve()
    os.environ['MINO_SCOUT_DEV_HOME'] = str(root)
    with contextlib.redirect_stdout(sys.stderr):
        import httpx
        from mino_scout.core import ScoutCore
        from mino_scout.plugins import figma, service
        from mino_scout.server_comm import protocol as P
        from mino_scout.server_comm.transport.node import _result_from_event
        core = ScoutCore({}, node_id='sourcewire000001')
        core._plugins_ready = True
    plugins = [{'class': 'mcp', 'id': 'figma', 'installed': True, 'configured': True,
                'design_read_version': 1}]
    real_client = httpx.Client

    def upstream(request):
        assert request.url.host == 'api.figma.com' and request.method == 'GET'
        assert request.headers['X-Figma-Token'] == 'isolated-fixture-pat'
        if 'RATELIMIT' in request.url.path:
            return httpx.Response(429, headers={'retry-after': '7'})
        node = {'id': '1:1', 'name': 'Invitation', 'type': 'FRAME', 'children': []}
        return httpx.Response(200, json={'name': 'Wire design', 'version': 'v1',
            'document': {'id': '0:0', 'children': [{'id': '0:1', 'children': [node]}]},
            'nodes': {'1:1': {'document': node}}})

    def client(**kwargs):
        return real_client(transport=httpx.MockTransport(upstream), **kwargs)

    try:
        with patch.object(figma, 'secret_value', return_value='isolated-fixture-pat'), \
             patch.object(figma.httpx, 'Client', side_effect=client), \
             patch.object(service, 'status_list', return_value=plugins):
            for line in sys.stdin:
                with contextlib.redirect_stdout(sys.stderr):
                    envelope = P.loads(json.loads(line))
                    request = envelope.payload
                    assert request.step_idx < -1
                    event = core.execute(request)
                    result = P.dumps(P.Envelope(type=P.MsgType.RESULT, msg_id='source-result',
                        ts=envelope.ts, reply_to=envelope.msg_id, payload=_result_from_event(request, event)))
                print(json.dumps(result, ensure_ascii=False), flush=True)
    finally:
        core._pool.shutdown(wait=True)
        for pool in core._pw_shards:
            pool.shutdown(wait=True)


if __name__ == '__main__':
    main()
