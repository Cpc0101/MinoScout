"""Offline Git pinned-object repair, archive and cross-process lock smoke."""
from __future__ import annotations

import io
import json
import multiprocessing as mp
import os
import subprocess
import sys
import tarfile
import zlib
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mino_scout.runtime import script_repo


def git(cwd, *args):
    call = subprocess.run(["git", *args], cwd=cwd, check=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, timeout=30)
    return call.stdout.decode().strip()


def init(repo):
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")


def commit(repo, name):
    git(repo, "-c", "core.bigFileThreshold=1m", "add", ".")
    git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", name)
    return git(repo, "rev-parse", "HEAD")


def cache_for(source):
    cache = script_repo._cache_dir(str(source))
    cache.parent.mkdir(parents=True, exist_ok=True)
    return cache


def expect_error(code, call):
    try:
        call()
    except script_repo.RepoError as exc:
        assert exc.code == code, (exc.code, str(exc))
    else:
        raise AssertionError(f"Expected {code}")


def pins(root):
    root.mkdir()
    source = root / "remote"
    init(source)
    (source / "fixture").write_text("original")
    sha = commit(source, "original")
    cache = cache_for(source)
    git(root, "clone", "--bare", "--no-hardlinks", str(source), str(cache))
    blob = git(source, "rev-parse", f"{sha}:fixture")
    loose = cache / "objects" / blob[:2] / blob[2:]
    assert loose.is_file()

    offline = root / "offline"
    source.rename(offline)
    calls = []
    real_git = script_repo._git

    def local_only(args, *a, **kw):
        assert kw.get("local") is True, args
        calls.append(args)
        return real_git(args, *a, **kw)

    with patch.object(script_repo, "_git", side_effect=local_only):
        assert script_repo.resolve_revision(str(source), revision=sha.upper()) == sha
        dest, actual = script_repo.checkout(str(source), revision=sha, destination=root / "offline-checkout")
        assert actual == sha and (dest / "fixture").read_text() == "original"
        assert any("archive" in command for command in calls)
    offline.rename(source)

    def remove_blob():
        loose.chmod(0o600)
        loose.unlink()

    remove_blob()
    with patch.object(script_repo, "_fetch_pin", wraps=script_repo._fetch_pin) as fetch:
        assert script_repo.resolve_revision(str(source), revision=sha) == sha
        assert fetch.call_count == 1 and fetch.call_args.kwargs["repair"] is True
    assert script_repo._pin_state(cache, sha) == "ready"

    # A valid zlib stream at the wrong object hash is not a valid pinned file.
    loose.parent.mkdir(parents=True, exist_ok=True)
    if loose.exists():
        loose.chmod(0o600)
    wrong = zlib.compress(b"blob 8" + bytes([0]) + b"tampered")
    loose.write_bytes(wrong)
    assert script_repo._pin_state(cache, sha) == "bad"
    source.rename(offline)
    expect_error("repo_unavailable", lambda: script_repo.resolve_revision(str(source), revision=sha))
    assert loose.read_bytes() == wrong
    offline.rename(source)
    dest, actual = script_repo.checkout(str(source), revision=sha, destination=root / "repaired")
    assert actual == sha and (dest / "fixture").read_text() == "original"
    assert script_repo._pin_state(cache, sha) == "ready"

    expect_error("revision_missing", lambda: script_repo.resolve_revision(str(source), revision="f" * 40))
    absent = root / "absent"
    expect_error("revision_missing", lambda: script_repo.checkout(str(source), revision="f" * 40, destination=absent))
    assert not absent.exists()
    assert script_repo._pin_state(cache, sha) == "ready"
    git(source, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "tag", "-a", "annotated", "-m", "fixture")
    tag_object = git(source, "rev-parse", "annotated")
    assert tag_object != sha and script_repo.resolve_revision(str(source), revision="annotated") == sha
    expect_error("revision_missing", lambda: script_repo.resolve_revision(str(source), revision=tag_object))

    (source / "fixture").write_text("next")
    new = commit(source, "next")
    assert script_repo._pin_state(cache, new) == "missing"
    assert script_repo.resolve_revision(str(source), revision=new) == new
    assert script_repo.resolve_revision(str(source), branch="main") == new
    git(source, "tag", "-f", "moving", new)
    assert script_repo.resolve_revision(str(source), revision="moving") == new
    git(source, "tag", "-f", "moving", sha)
    assert script_repo.resolve_revision(str(source), revision="moving") == sha
    git(cache, "replace", sha, new)
    dest, actual = script_repo.checkout(str(source), revision=sha, destination=root / "without-replacements")
    assert actual == sha and (dest / "fixture").read_text() == "original"
    git(cache, "replace", "-d", sha)

    # Extraction failure only cleans the newly allocated destination.
    def truncated(_cache, _sha, archive):
        archive.write(b"broken archive")

    broken = root / "broken"
    with patch.object(script_repo, "_archive", side_effect=truncated):
        try:
            script_repo.checkout(str(source), revision=sha, destination=broken)
        except tarfile.TarError:
            pass
        else:
            raise AssertionError("accepted truncated archive")
    assert not broken.exists()


def locked_checkout(source, sha, target, attempted, cloning, release):
    git_once, lock_once = script_repo._git, script_repo._lock

    @contextmanager
    def approached(cache):
        attempted.set()
        with lock_once(cache):
            yield

    def probe(args, *a, **kw):
        if args[0] == "clone":
            cloning.set()
            assert release.wait(10)
        return git_once(args, *a, **kw)

    with patch.object(script_repo, "_git", side_effect=probe), patch.object(script_repo, "_lock", approached):
        dest, actual = script_repo.checkout(source, revision=sha, destination=Path(target))
        assert actual == sha and (dest / "fixture").read_text() == "concurrent"


def concurrent(root):
    root.mkdir()
    source = root / "remote"
    init(source)
    (source / "fixture").write_text("concurrent")
    sha = commit(source, "concurrent")
    cache = cache_for(source)
    cache.mkdir()
    (cache / "partial").write_text("unfinished bare cache")
    ctx = mp.get_context("spawn")
    attempts = [ctx.Event(), ctx.Event()]
    clones = [ctx.Event(), ctx.Event()]
    release = ctx.Event()
    workers = [ctx.Process(target=locked_checkout, args=(str(source), sha, str(root / f"out{i}"), attempts[i],
                                                       clones[i], release)) for i in range(2)]
    first, second = workers
    first.start()
    try:
        assert clones[0].wait(5)
        second.start()
        assert attempts[1].wait(5)
        assert not clones[1].wait(.25) and (cache / "partial").is_file()
        release.set()
        for worker in workers:
            worker.join(10)
            assert worker.exitcode == 0, worker.exitcode
        assert not clones[1].is_set() and script_repo._pin_state(cache, sha) == "ready"
    finally:
        release.set()
        for worker in workers:
            if worker.pid is not None and worker.is_alive():
                worker.kill()
                worker.join()
            worker.close()


def archive_safety(root):
    root.mkdir()
    dest = root / "dest"
    dest.mkdir()
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as tar:
        for name in ("../escape", str(root / "absolute"), "normal"):
            item = tarfile.TarInfo(name)
            item.size = 4
            tar.addfile(item, io.BytesIO(b"data"))
        for kind in (tarfile.SYMTYPE, tarfile.LNKTYPE):
            item = tarfile.TarInfo(f"link-{kind.decode()}")
            item.type = kind
            item.linkname = "../normal"
            tar.addfile(item)
    archive.seek(0)
    script_repo._extract(archive, dest)
    assert list(dest.iterdir()) == [dest / "normal"] and (dest / "normal").read_bytes() == b"data"
    assert not (root / "escape").exists() and not (root / "absolute").exists()


def memory_bound(root):
    root.mkdir()
    source = root / "remote"
    init(source)
    sizes = (4, 96)
    shas = []
    for size, byte in zip(sizes, (b"a", b"b")):
        block = byte * (2 ** 20)
        with (source / "large.bin").open("wb") as stream:
            for _ in range(size):
                stream.write(block)
        shas.append(commit(source, str(size)))
    assert script_repo.resolve_revision(str(source), branch="main") == shas[-1]  # Warm the clone outside measurement.
    code = """
import json, sys, tracemalloc
from pathlib import Path
from mino_scout.runtime.script_repo import checkout
tracemalloc.start()
root, _ = checkout(sys.argv[1], revision=sys.argv[2], destination=Path(sys.argv[3]))
size = (root / 'large.bin').stat().st_size
python_peak = tracemalloc.get_traced_memory()[1]
try:
    import resource
    child_peak = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss * (1 if sys.platform == 'darwin' else 1024)
except ImportError:
    child_peak = None
print(json.dumps((size, python_peak, child_peak)))
"""
    results = [json.loads(subprocess.check_output(
        [sys.executable, "-B", "-c", code, str(source), sha, str(root / f"measure{i}")], timeout=30,
    )) for i, sha in enumerate(shas)]
    small, large = results
    assert [small[0], large[0]] == [size * 2 ** 20 for size in sizes], results
    assert large[1] <= small[1] + 3 * 2 ** 20 and large[1] < 8 * 2 ** 20, results
    if large[2] is not None:
        assert large[2] <= small[2] + 16 * 2 ** 20, results
    print(f"Archive bytes / peak Python allocations / peak Git child RSS: {results}")


if __name__ == "__main__":
    mp.freeze_support()
    with TemporaryDirectory(prefix="scout-script-pins-") as tmp, patch.dict(
            os.environ, {"MINO_SCOUT_HOME": str(Path(tmp) / "prod"), "MINO_SCOUT_DEV_HOME": str(Path(tmp) / "dev")}):
        root = Path(tmp)
        pins(root / "pins")
        concurrent(root / "concurrent")
        archive_safety(root / "paths")
        memory_bound(root / "memory")
    print("OK: offline pinned content, missing/corrupt object recovery, exact commit, live refs, archive safety and lock")
