"""本进程实际支持的输入组合。只报已经实现的，不凭包版本猜测。"""
from __future__ import annotations

from typing import Any

from mino_scout.server_comm.protocol import SCOUT_UPDATE_FENCE_FEATURE, WEB_CAPABILITIES


def runtime_input_capabilities() -> list[dict[str, Any]]:
    import platform
    from mino_scout.runtime.platform_contract import host_os_from_system
    system = host_os_from_system(platform.system())
    rows: list[dict[str, Any]] = []
    if system in {"mac", "win"}:
        rows.append({
            "id": "input_text", "executor": system, "platform": system, "contract_version": 2,
            "supported_combinations": [{"target_mode": "current_focus", "write_modes": ["replace", "append"]}],
        })
    rows.extend([
        {
            "id": "input_text",
            "executor": "playwright",
            "platform": "web",
            "contract_version": 2,
            "supported_combinations": [
                {"target_mode": "current_focus", "write_modes": ["replace", "append"]},
                {"target_mode": "coordinate", "write_modes": ["replace"]},
                {"target_mode": "node", "write_modes": ["replace"]},
            ],
        },
        {
            "id": "input_text",
            "executor": "adb",
            "platform": "android",
            "contract_version": 2,
            "supported_combinations": [
                {"target_mode": "current_focus", "write_modes": ["append"]},
                {"target_mode": "coordinate", "write_modes": ["replace"]},
            ],
        },
        {
            "id": "input_text",
            "executor": "ios_wda",
            "platform": "ios",
            "contract_version": 2,
            "supported_combinations": [
                {"target_mode": "current_focus", "write_modes": ["replace"]},
            ],
        },
    ])

    rows.append({"id": "api.testing", "executor": "api", "platform": "api", "contract_version": 1,
        "features": ["http", "frozen_response", "assertions", "no_ui", "owner_profiles"]})
    rows.append({"id": "asset.transfer", "executor": "core", "platform_scope": "all", "platforms": [],
        "contract_version": 1, "features": ["publish", "fetch", "sha256", "local_library", "pending_register"]})
    rows.append({"id": "node.update", "executor": "core", "platform_scope": "all", "platforms": [],
        "contract_version": 1, "features": ["fixed_build", "status", "rollback", SCOUT_UPDATE_FENCE_FEATURE]})
    rows.append({"id": "node.source_read", "executor": "core", "platform_scope": "all", "platforms": [],
        "contract_version": 1, "features": ["csv", "xlsx", "case_api", "complete_snapshot"]})
    rows.append({
        "id": "web.capabilities",
        "executor": "playwright",
        "platform": "web",
        "contract_version": 1,
        "features": list(WEB_CAPABILITIES),
    })
    rows.append({'id': 'case.execution', 'executor': 'core', 'platform_scope': 'all', 'platforms': [],
                 'contract_version': 1, 'features': ['frozen_source', 'fixed_commit', 'static_admission',
                     'observation_bound_assertion', 'atomic_expectations', 'reviewed_knowledge',
                     'defer_capacity_v1', 'admission_store_v1', 'dynamic_account_requeue_v1']})
    from mino_scout.runtime.native_web import available
    if available():
        rows[-1]["features"].append("native_playwright_ts_v1")
    rows.append({"id": "case.flow", "executor": "core", "platform_scope": "all", "platforms": [],
                 "contract_version": 1, "features": ["phase_budgets", "readonly_reconcile",
                     "shared_require", "debug.wait", "record.wait", "record.network",
                     "investigation_progress", "automatic_fragment_progress", "calibration_context"]})
    from mino_scout.tools.update.app_version import process_build_identity
    for row in rows:
        row["build"] = process_build_identity()
    return rows
