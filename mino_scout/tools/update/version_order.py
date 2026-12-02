"""SemVer precedence, independent of layer fingerprints and release timestamps."""
import re

_VERSION = re.compile(
    r'[vV]?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)'
    r'(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?'
    r'(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?')


def _key(value):
    match = _VERSION.fullmatch(str(value or '').strip())
    if not match:
        return None
    parts = []
    if match[4]:
        for part in match[4].split('.'):
            if part.isdigit() and len(part) > 1 and part[0] == '0':
                return None
            parts.append((0, int(part)) if part.isdigit() else (1, part))
    return tuple(int(match[i]) for i in (1, 2, 3)), not bool(match[4]), tuple(parts)


def compare_versions(current, candidate):
    """Return -1/0/1 for current versus candidate, or None if unorderable."""
    left, right = _key(current), _key(candidate)
    if left is None or right is None:
        return None
    return (left > right) - (left < right)
