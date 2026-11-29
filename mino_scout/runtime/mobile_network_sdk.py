"""Export bundled, immutable test-build SDK sources for agent integration into app code."""
from __future__ import annotations
import hashlib
import os
from pathlib import Path
import tempfile


def export(platform: str, destination: str) -> dict:
    if platform not in {'android', 'ios'}:
        raise ValueError('mobile_network_platform_invalid')
    directory = Path(destination).expanduser().absolute()
    directory.mkdir(parents=True, exist_ok=True)
    if directory.is_symlink():
        raise ValueError('mobile_network_destination_invalid')
    name = 'MinoNetwork.java' if platform == 'android' else 'MinoNetwork.swift'
    source = Path(__file__).resolve().parents[1] / 'templates/mobile_network' / platform / name
    entries = [(source, name), (source.parent.parent / 'INTEGRATION.md', 'INTEGRATION.md')]
    prepared = [(path.read_bytes(), directory / filename) for path, filename in entries]
    for raw, target in prepared:
        if target.is_symlink() or target.exists() and target.read_bytes() != raw:
            raise ValueError('mobile_network_export_would_overwrite_changes')
    outputs = []
    for raw, target in prepared:
        if not target.exists():
            fd, temporary = tempfile.mkstemp(prefix='.mino-sdk-', dir=directory)
            try:
                with os.fdopen(fd, 'wb') as stream:
                    stream.write(raw); stream.flush(); os.fsync(stream.fileno())
                # Link does not overwrite a concurrent edit; temp and destination share a filesystem.
                try:
                    os.link(temporary, target)
                except FileExistsError:
                    if target.is_symlink() or target.read_bytes() != raw:
                        raise ValueError('mobile_network_export_would_overwrite_changes')
            finally:
                Path(temporary).unlink(missing_ok=True)
        outputs.append({'path': str(target), 'sha256': hashlib.sha256(raw).hexdigest(), 'size_bytes': len(raw)})
    return {'contract': 'mobile_network_sdk.v1', 'platform': platform, 'files': outputs,
            'integration': 'agent_app_source_test_build', 'device_acceptance': False}
