"""Local post-run diagnostics never amend a sealed business verdict."""
import json
import os
from pathlib import Path
from mino_scout.runtime.asset_cache import AssetCache, AssetTransferError


def save(owner, task_id, attempt_id, operation, reason):
    try:
        root = AssetCache(owner).root / 'postrun'
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        import hashlib
        key = hashlib.sha256(json.dumps([task_id, attempt_id, operation]).encode()).hexdigest()
        path = root / (key + '.json')
        with path.open('w') as file:
            json.dump({'task_id': task_id, 'attempt_id': attempt_id, 'operation': operation, 'reason_code': reason}, file)
        os.chmod(path, 0o600)
    except (OSError, AssetTransferError, TypeError, ValueError):
        pass
