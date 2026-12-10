"""脚本仓库：Scout 自己拉取项目的用例仓库，在指定提交上取出一份干净副本。

Nexus 只下发仓库地址、分支和（可选）提交，不打包、不检查、不保存令牌。私有仓库用本机
git 自己的凭据（SSH agent / credential helper）。取不到时返回错误码，不弹认证。
"""
from __future__ import annotations

import hashlib
import errno
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

_GIT_TIMEOUT = 180
_SAFE_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/\-]{0,120}$")
_FULL_COMMIT = re.compile(r"[0-9a-fA-F]{40}")
_ENV = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
_LOCAL_ENV = {**_ENV, "GIT_ALLOW_PROTOCOL": "", "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1", "LC_ALL": "C"}
_GIT_OBJECT_ERROR = re.compile(rb"^(error|fatal):", re.MULTILINE)
_STREAM_LARGE = ["-c", "core.bigFileThreshold=1m"]


class RepoError(ValueError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def checkout(repo_url: str, branch: str = "", revision: str = "", *, destination: Path | None = None) -> tuple[Path, str]:
    """返回（副本目录, 实际提交）。revision 为空取分支最新；目录保留策略由调用方决定。"""
    url = str(repo_url or "").strip()
    if not url or url.startswith("-"):
        raise RepoError("script_repo_missing", "没有脚本仓库地址")
    branch = str(branch or "").strip()
    revision = str(revision or "").strip()
    for name, value in (("分支", branch), ("提交", revision)):
        if value and not _SAFE_REF.match(value):
            raise RepoError("repo_unavailable", f"{name}名不合法")
    cache = _cache_dir(url)
    with tempfile.TemporaryFile(mode="w+b") as archive:
        with _lock(cache):
            sha = _resolve_fresh(url, cache, branch, revision)
            _archive(cache, sha, archive)
        archive.seek(0)
        root = Path(destination) if destination is not None else Path(tempfile.mkdtemp(prefix="mino-script-"))
        if destination is not None:
            root.mkdir(parents=True, exist_ok=False, mode=0o700)
        try:
            _extract(archive, root)
        except BaseException:
            shutil.rmtree(root, ignore_errors=True)
            raise
    return root, sha


def resolve_revision(repo_url, branch='', revision=''):
    url = str(repo_url or '').strip()
    if not url or url.startswith('-') or any(value and not _SAFE_REF.match(value) for value in (branch, revision)):
        raise RepoError('repo_unavailable', '仓库或提交无效')
    cache = _cache_dir(url)
    with _lock(cache):
        return _resolve_fresh(url, cache, branch, revision)


def locate_script(root: Path, case_id: str, script_path: str = "") -> str:
    """用例脚本的仓库内相对路径。给了路径就用它，否则找 tests/**/<case_id>.py。"""
    base = Path(root).resolve()
    given = str(script_path or "").strip().replace("\\", "/")
    if given:
        path = (base / given).resolve()
        if base not in path.parents or path.suffix != ".py" or not path.is_file():
            raise RepoError("script_missing", f"仓库里没有 {given}")
        return path.relative_to(base).as_posix()
    cid = str(case_id or "").strip()
    tests = base / "tests"
    found = sorted(p for p in tests.rglob(f"{cid}.py") if p.is_file()) if tests.is_dir() and cid else []
    if not found:
        raise RepoError("script_missing", f"仓库里没有 tests/<需求ID>/{cid}.py")
    if len(found) > 1:
        shown = ", ".join(p.relative_to(base).as_posix() for p in found[:8])
        raise RepoError("script_ambiguous", f"tests 里有多份 {cid}.py：{shown}")
    return found[0].relative_to(base).as_posix()


_SCRIPT_ID = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")


def list_requirement(root: Path, requirement_id: str) -> list[dict[str, str]]:
    """tests/<需求ID> 目录下直接放置的用例脚本。渠道后缀和不合法文件名跳过。"""
    rid = str(requirement_id or "").strip()
    if not _SCRIPT_ID.fullmatch(rid):
        raise RepoError("script_path_invalid", "需求 ID 不合法")
    base = Path(root).resolve()
    folder = (base / "tests" / rid).resolve()
    if base not in folder.parents:
        raise RepoError("script_path_invalid", "需求目录超出仓库")
    if not folder.is_dir():
        return []
    rows: list[dict[str, str]] = []
    for path in sorted(folder.iterdir()):
        if not path.is_file() or path.suffix != ".py" or not _SCRIPT_ID.fullmatch(path.stem):
            continue
        resolved = path.resolve()
        if base not in resolved.parents:
            continue
        rows.append({"case_id": path.stem, "script_path": resolved.relative_to(base).as_posix()})
    return rows


def _cache_dir(url: str) -> Path:
    from mino_scout.config import config_dir

    return config_dir() / "script-repos" / (hashlib.sha1(url.encode("utf-8")).hexdigest()[:16] + ".git")


@contextmanager
def _lock(cache: Path):
    # The lock must be a stable sibling: clone publishes the Git directory by
    # rename, and a spawn worker must never lock an inode another worker replaces.
    try:
        cache.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(cache.with_suffix(".lock"), os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except OSError as exc:
        raise RepoError("repo_unavailable", "无法打开脚本仓缓存锁") from exc
    try:
        deadline = time.monotonic() + _GIT_TIMEOUT
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK} or time.monotonic() >= deadline:
                    raise RepoError("repo_unavailable", "无法取得脚本仓缓存锁") from exc
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def _git(args: list[str], cwd: Path | None = None, *, stdout=subprocess.PIPE, local=False) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["git", *args], cwd=str(cwd) if cwd else None, env=_LOCAL_ENV if local else _ENV,
                              stdout=stdout, stderr=subprocess.PIPE, timeout=_GIT_TIMEOUT)
    except FileNotFoundError as exc:
        raise RepoError("repo_unavailable", "本机没有安装 git") from exc
    except subprocess.TimeoutExpired as exc:
        raise RepoError("repo_unavailable", "git 操作超时") from exc


def _tail(proc: subprocess.CompletedProcess) -> str:
    text = (proc.stderr or b"").decode("utf-8", "replace").strip().splitlines()
    return (text[-1] if text else "")[:200]


def _sync(url: str, cache: Path) -> None:
    if (cache / "HEAD").is_file():
        proc = _git(["fetch", "--prune", "--force", "origin", "+refs/heads/*:refs/heads/*", "+refs/tags/*:refs/tags/*"], cwd=cache)
        if proc.returncode != 0:
            raise RepoError("repo_unavailable", f"拉取仓库失败（检查本机 git 凭据）：{_tail(proc)}")
        return
    shutil.rmtree(cache, ignore_errors=True)
    with tempfile.TemporaryDirectory(prefix=f".{cache.stem}-", dir=cache.parent) as temp:
        staged = Path(temp) / "repository.git"
        proc = _git(["clone", "--bare", "--", url, str(staged)])
        if proc.returncode != 0:
            raise RepoError("repo_unavailable", f"克隆仓库失败（检查地址和本机 git 凭据）：{_tail(proc)}")
        staged.replace(cache)


def _resolve_fresh(url: str, cache: Path, branch: str, revision: str) -> str:
    if not _FULL_COMMIT.fullmatch(revision):
        _sync(url, cache)
        return _resolve(cache, branch, revision)
    sha = revision.lower()
    if not (cache / "HEAD").is_file():
        return _stage_pin(url, cache, sha)
    state = _pin_state(cache, sha)
    if state == "ready":
        return sha
    _fetch_pin(cache, sha, repair=state == "bad")
    state_after = _pin_state(cache, sha)
    if state_after == "ready":
        return sha
    if "bad" in {state, state_after}:
        # A corrupt loose object can shadow valid data in an incoming pack.
        return _stage_pin(url, cache, sha)
    # Not all servers allow requesting an object by SHA. Refresh advertised
    # refs without replacing a healthy clone merely missing the requested pin.
    _sync(url, cache)
    state_after = _pin_state(cache, sha)
    if state_after == "ready":
        return sha
    if state_after == "bad":
        return _stage_pin(url, cache, sha)
    raise _missing_pin(sha)


def _missing_pin(sha: str) -> RepoError:
    return RepoError("revision_missing", f"仓库里取不到完整提交 {sha}，确认已 push")


def _pin_state(cache: Path, sha: str) -> str:
    proc = _git(["rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}"], cwd=cache, local=True)
    if proc.returncode or proc.stdout.strip() != sha.encode("ascii"):
        return "bad" if _GIT_OBJECT_ERROR.search(proc.stderr) else "missing"
    # -1 selects this commit and its complete tree without verifying unrelated
    # history. Git can report an object hash mismatch on stderr with rc=0.
    verify = _git([*_STREAM_LARGE, "rev-list", "--verify-objects", "--max-count=1", "--no-object-names", sha],
                  cwd=cache, stdout=subprocess.DEVNULL, local=True)
    return "bad" if verify.returncode or _GIT_OBJECT_ERROR.search(verify.stderr) else "ready"


def _fetch_pin(cache: Path, sha: str, *, repair=False) -> None:
    opts = ["--refetch"] if repair else []
    _git(["fetch", "--force", "--no-tags", *opts, "origin", sha], cwd=cache)


def _stage_pin(url: str, cache: Path, sha: str) -> str:
    with tempfile.TemporaryDirectory(prefix=f".{cache.stem}-", dir=cache.parent) as temp:
        staged = Path(temp) / "repository.git"
        proc = _git(["clone", "--bare", "--no-local", "--", url, str(staged)])
        if proc.returncode != 0:
            raise RepoError("repo_unavailable", f"克隆仓库失败（检查地址和本机 git 凭据）：{_tail(proc)}")
        state = _pin_state(staged, sha)
        if state != "ready":
            _fetch_pin(staged, sha, repair=state == "bad")
            if _pin_state(staged, sha) != "ready":
                raise _missing_pin(sha)
        previous = None
        if cache.exists():
            # Both renames are protected by the caller's stable sibling lock.
            previous = cache.with_name(Path(temp).name + ".previous.git")
            cache.replace(previous)
        try:
            staged.replace(cache)
        except BaseException:
            if previous is not None:
                previous.replace(cache)
            raise
    return sha


def _resolve(cache: Path, branch: str, revision: str) -> str:
    ref = revision or (f"refs/heads/{branch}" if branch else "HEAD")
    proc = _git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], cwd=cache)
    sha = (proc.stdout or b"").decode().strip()
    if proc.returncode != 0 or not sha:
        if revision:
            raise RepoError("revision_missing", f"仓库里取不到提交 {revision}，确认已 push")
        raise RepoError("repo_unavailable", f"仓库里没有分支 {branch or 'HEAD'}")
    return sha


def _archive(cache: Path, sha: str, archive) -> None:
    proc = _git([*_STREAM_LARGE, "archive", "--format=tar", sha], cwd=cache, stdout=archive, local=True)
    if proc.returncode != 0:
        raise RepoError("repo_unavailable", f"导出提交失败：{_tail(proc)}")


def _extract(archive, root: Path) -> None:
    with tarfile.open(fileobj=archive, mode="r|") as tar:
        while (member := tar.next()) is not None:
            # Python 3.12 keeps member headers even in pipe mode. Links are
            # never extracted, so no later entry needs this lookup cache.
            tar.members.clear()
            path = Path(member.name)
            if path.is_absolute() or member.name.startswith("/") or ".." in path.parts or not (member.isreg() or member.isdir()):
                continue
            tar.extract(member, root, filter="data")
