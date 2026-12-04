"""Shared component/configuration locks; no third-party CLI installer."""
import threading

_locks_guard = threading.Lock()
_locks = {}


def acquire_plugin(kind: str, plugin_id: str):
    with _locks_guard:
        lock = _locks.setdefault((kind, plugin_id), threading.Lock())
    if not lock.acquire(blocking=False):
        raise PluginInstallError("tool_busy")
    return lock


class PluginInstallError(Exception):
    pass


def install(node_id, kind, plugin_id, *, _held_lock=None, update=False):
    raise PluginInstallError('integration_agent_native: connect using the official skill')


def remove(node_id, kind, plugin_id):
    raise PluginInstallError('integration_agent_native: existing credentials are left untouched')
