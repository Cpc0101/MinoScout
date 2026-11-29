"""Mobile files are read only by the selected native device executor."""
import importlib
import time
from mino_scout.executors.base import make_event_result, now_iso
from mino_scout.schemas import EventStatus

_ADAPTERS = {'android': 'mino_scout.platform.android.network_files', 'ios': 'mino_scout.platform.ios.network_files'}


def execute(event, ctx, executor_id):
    started, tick = now_iso(), time.monotonic()
    try:
        adapter = importlib.import_module(_ADAPTERS[ctx.device.platform])
        data = adapter.execute(event.capability_id, event.params or {}, ctx.device)
        return make_event_result(event, status=EventStatus.PASS, executor_used=executor_id, started_at=started,
            elapsed_ms=int((time.monotonic() - tick) * 1000), summary='移动端网络文件已核验', raw_response=data)
    except Exception as exc:
        code = str(exc) if isinstance(exc, ValueError) else 'mobile_network_channel_unavailable'
        return make_event_result(event, status=EventStatus.BLOCKED, executor_used=executor_id, started_at=started,
            elapsed_ms=int((time.monotonic() - tick) * 1000), summary=code, error=code,
            raw_response={'reason_code': code, 'execution': {'execution_started': 'no', 'phase': 'instrumentation', 'reason_code': code}})
