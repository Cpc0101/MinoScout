"""Private duplex pipe adapter for a real API Scout core and transport summary loop."""
from __future__ import annotations
import asyncio
from dataclasses import asdict
import json
import queue
import sys
import threading
from types import SimpleNamespace
import uuid


def serve(core, manager, metadata, counts):
    from mino_scout.server_comm import protocol as P
    from mino_scout.server_comm.transport.node import NodeTransport
    wire = sys.stdout
    sys.stdout = sys.stderr
    lock, pending_lock = threading.Lock(), threading.Lock()
    pending = {}
    stop = threading.Event()
    def emit(value):
        with lock: wire.write(json.dumps(value) + '\n'); wire.flush()
    def callback(request, timeout):
        ident = uuid.uuid4().hex; result_queue = queue.Queue()
        with pending_lock: pending[ident] = result_queue
        try:
            emit({'type': 'callback', 'id': ident, 'request': asdict(request)})
            result = result_queue.get(timeout=timeout + 2)
            result['status'] = P.EventStatus(result['status'])
            return P.Result(**result)
        finally:
            with pending_lock: pending.pop(ident, None)
    core.nexus_call = callback; core._script_records = manager
    transport = NodeTransport.__new__(NodeTransport)
    transport.core, transport._ws = core, SimpleNamespace()
    async def request(kind, payload, timeout):
        return SimpleNamespace(payload=await asyncio.to_thread(callback, payload, timeout))
    transport._request = request
    def sync():
        while not stop.wait(.1): asyncio.run(transport._sync_records())
    worker = threading.Thread(target=sync, daemon=True); worker.start()
    def execute(message):
        req = message['request']; req['platform'] = req.get('platform', '')
        event = core.execute(P.Execute(**req))
        emit({'type': 'result', 'id': message['id'], 'result': asdict(P.Result(
            run_id=req['run_id'], step_idx=req['step_idx'], status=P.EventStatus(event.status.value),
            data=event.raw_response, error=event.error, summary=event.summary, executor_used=event.executor_used))})
    emit({'type': 'ready', **metadata})
    try:
        for line in sys.stdin:
            message = json.loads(line)
            if message['type'] == 'callback_reply':
                with pending_lock: result_queue = pending.get(message['id'])
                if result_queue is not None: result_queue.put(message['result'])
            elif message['type'] == 'execute': threading.Thread(target=execute, args=(message,), daemon=True).start()
            elif message['type'] == 'counts': emit({'type': 'counts', 'id': message['id'], 'counts': counts, 'pending': len(manager.store.pending())})
            elif message['type'] == 'stop': break
    finally:
        stop.set(); worker.join(5); sys.stdout = wire
