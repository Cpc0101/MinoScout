"""Receipt-driven reclamation; legacy and unrecognised trees are never adopted."""
from __future__ import annotations

import json
import math
from pathlib import Path
import shutil

OWNER = 'mino-scout.fixed-update.v1'
KEEP = 3


def _json(path):
    if path.is_symlink():
        raise ValueError('linked receipt')
    value = json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(value, dict):
        raise ValueError('invalid receipt')
    return value


def _plain_tree(path):
    # Junctions and links are not evidence of component ownership.
    return not any(p.is_symlink() or getattr(p, 'is_junction', lambda: False)()
                   for p in [path, *path.rglob('*')])


def prune_locked(home: Path, *, current_build: str, keep: int = KEEP):
    """Caller holds fixed_update.install.lock; keep receipts for idempotency.

    Only newly stamped, terminal operations with released helper locks qualify.
    Current-build predecessors and every rollback reference are pinned. Small
    operation receipts remain at their original paths; only bulky payloads expire.
    """
    from mino_scout.tools.update.fixed_update import FINAL, ID, lock, save
    if type(keep) is not int or keep < 1:
        raise ValueError('keep must be positive')
    if not current_build:
        return []
    from mino_scout.config import config_dir
    if home.resolve() != config_dir().resolve():
        raise ValueError('retention must use the locked installation')
    root = home / 'updates'
    if root.is_symlink() or not root.is_dir():
        return []
    rows = []
    protected = set()
    try:
        for directory in root.iterdir():
            if not directory.is_dir():
                if directory.name == 'install.lock' and not directory.is_symlink():
                    continue
                return []
            if not ID.fullmatch(directory.name) or not _plain_tree(directory):
                return []  # Unknown entries can contain references; fail closed.
            data = _json(directory / 'operation.json')
            if data.get('operation_id') != directory.name:
                return []
            params = data.get('params')
            if params is None and data.get('phase') == 'unstarted_fenced' and data.get('state') == 'failed':
                params = {}  # Original v1 tombstones have neither payloads nor rollback references.
            if not isinstance(params, dict):
                return []
            ref = params.get('rollback_of')
            if ref:
                if not isinstance(ref, str) or not ID.fullmatch(ref):
                    return []
                protected.add(ref)
            if data.get('state') not in FINAL or data.get('build_id') == current_build:
                protected.add(directory.name)
            rows.append((directory, data))
    except (OSError, ValueError, TypeError):
        return []
    candidates = []
    for directory, data in rows:
        stamp = data.get('retention') or {}
        if not isinstance(stamp, dict):
            continue
        ended = stamp.get('ended_at')
        if (stamp.get('owner') != OWNER or stamp.get('closed') is not True
                or type(ended) not in (float, int) or not math.isfinite(ended)
                or stamp.get('payloads_removed') is True or directory.name in protected):
            continue
        candidates.append((ended, directory, data))
    removed = []
    for _, directory, data in sorted(candidates, key=lambda row: (row[0], row[1].name), reverse=True)[keep:]:
        # The helper holds this lock until it exits, including after final receipt.
        try:
            with lock(directory.name + '/helper.lock'):
                allowed = {'operation.json', 'helper.lock', 'helper-bin', 'previous-bin', 'next-bin', 'manifest.json'}
                entries = list(directory.iterdir())
                def payload(name):
                    import re
                    return bool(re.fullmatch(r'(?:layer-\d+\.zip|payload-\d+|recovery-bin-[0-9a-f]{32})', name))
                if any(p.name not in allowed and not payload(p.name) for p in entries):
                    continue
                for path in entries:
                    if path.name in {'operation.json', 'helper.lock'}:
                        continue
                    if path.is_dir():
                        shutil.rmtree(path)
                    else:
                        path.unlink()
                data['retention']['payloads_removed'] = True
                save(directory / 'operation.json', data)
                removed.append(directory.name)
        except OSError:
            continue
    return removed
