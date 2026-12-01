"""Authenticated storage namespaces captured by each manager and spawned worker."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
import hashlib
import json

_active: ContextVar[tuple[str, str] | None] = ContextVar('scout_storage_scope', default=None)


def namespace(owner: str, origin: str) -> str:
    from mino_scout.config import nexus_origin
    if not owner or not origin:
        raise PermissionError('storage_scope_required')
    return hashlib.sha256(json.dumps([nexus_origin(origin), owner], ensure_ascii=False).encode()).hexdigest()


def authenticated(owner: str) -> tuple[str, str]:
    from mino_scout.config import load_config, nexus_origin
    selected = _active.get()
    if selected is None:
        cfg = load_config()
        selected = (str(cfg.get('authenticated_nexus_origin') or ''),
                    str(cfg.get('authenticated_owner_user_id') or ''))
        if cfg.get('pending_nexus_url') or not cfg.get('nexus_url') or (
                selected[0] and nexus_origin(cfg['nexus_url']) != nexus_origin(selected[0])):
            raise PermissionError('storage_origin_unverified')
    origin, verified_owner = selected
    if owner != verified_owner or not origin:
        raise PermissionError('storage_owner_or_origin_unverified')
    return nexus_origin(origin), verified_owner


def storage_key(owner: str) -> str:
    origin, verified_owner = authenticated(owner)
    return namespace(verified_owner, origin)


@contextmanager
def binding(origin: str, owner: str):
    from mino_scout.config import nexus_origin
    token = _active.set((nexus_origin(origin), owner))
    try:
        yield
    finally:
        _active.reset(token)


def manager_scope(method):
    @wraps(method)
    def call(self, *args, **kwargs):
        with binding(self.origin, self.owner):
            return method(self, *args, **kwargs)
    return call
