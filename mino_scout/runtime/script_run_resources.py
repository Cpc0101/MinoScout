"""Local run resources; cleanup gaps retain the original outcome or isolate a failed restore."""
from __future__ import annotations


def prepare_lane(payload) -> None:
    if str(payload.platform) == "web":
        from mino_scout.platform.web.playwright_hub import get_hub
        get_hub().note_lane(str(payload.run_id or ""))


def close_network(case, outcome) -> None:
    for app in case._apps.values():
        network = getattr(app, '_native_network', None) or getattr(app, '_web_network_conditions', None)
        if network is not None:
            try:
                network.close(failed=outcome.get('status') != 'pass')
            except Exception as exc:
                if case._recorder:
                    case._recorder.append('network/cleanup_gap', {'app': app.key, 'reason_code': type(exc).__name__,
                        **({'automatic_expiry_ms': 10000} if app._platform in {'android', 'ios'} else {'context_retirement_required': True})})
                outcome['resource_isolated'] = True
                if outcome.get('status') == 'pass':
                    outcome.update(status='blocked', reason_code='network_restore_unverified', summary='网络配置恢复尚未核验')


def flush_browser(case) -> None:
    if case._recorder:
        from mino_scout.platform.web.playwright_hub import get_hub
        for app in case._apps.values():
            if app._platform == "web":
                try:
                    obs = get_hub().current_observability(app._sn, run_id=app.run_id, **app._web_identity())
                    if obs is not None:
                        obs.flush_summary()
                except Exception as exc:
                    case._recorder.append("browser/observation", {
                        "app": app.key, **app._web_identity(), "collection_gap": type(exc).__name__,
                    })


def close_assets(case) -> None:
    if case is not None and hasattr(case, "assets"):
        try:
            case.assets.close()
        except Exception as exc:
            try:
                if case._recorder:
                    case._recorder.append("asset/cleanup_gap", {"exception_type": type(exc).__name__})
            except Exception:
                pass  # Cleanup diagnostics cannot replace the execution outcome.
