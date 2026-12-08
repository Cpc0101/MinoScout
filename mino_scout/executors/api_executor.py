"""HTTP script target; no screen, browser, or device action surface."""
from __future__ import annotations

from mino_scout.executors.base import make_event_result, now_iso
from mino_scout.schemas import EventStatus
from mino_scout.server_comm.protocol import DeviceManifest


class ApiExecutor:
    id = "api"
    # HTTP/assertions run through case.api, not the EXECUTE action router.
    # Discovery consumes runtime_capabilities[api.testing], not action provides.
    provides = ()

    def probe(self):
        try:
            import httpx
            from jsonschema.validators import validator_for
            httpx.Request("GET", "https://example.invalid/")
            validator_for({"type": "object"}).check_schema({"type": "object"})
            return True, ""
        except Exception as exc:
            return False, "api_dependencies_unavailable:" + type(exc).__name__

    def discover_targets(self, node_id):
        available, _ = self.probe()
        return [DeviceManifest(sn=f"api{node_id}", platform="api", model="API runner",
            channels={"api": "connected" if available else "disconnected"})]

    def supports(self, capability_id, low_level=None):
        return False

    def execute(self, event, ctx):
        return make_event_result(event, status=EventStatus.DECLINED, executor_used=self.id,
            started_at=now_iso(), elapsed_ms=0, summary="api_ui_forbidden",
            raw_response={"execution": {"execution_started": "no", "phase": "admission",
                "reason_code": "api_ui_forbidden"}})
