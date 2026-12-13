"""Isolate project imports and run project/case hooks for disk and captured sources."""
from __future__ import annotations

import ast
import importlib.util
from pathlib import Path
import sys
from typing import Any, Callable

from mino_scout.runtime.script_contract import ScriptAbort, _BANNED


class _BlockImports:
    """只拦住脚本仓库自己写的 import。Scout 执行时的渠道导入照常放行。"""

    def __init__(self, root: Path):
        self._root = Path(root).resolve()

    def find_spec(self, fullname, path, target=None):
        name = str(fullname or "")
        top = name.split(".", 1)[0]
        if top not in _BANNED and name not in _BANNED:
            return None
        if not _issued_by_script(self._root):
            return None
        raise ScriptAbort("脚本不能连接 adb、WDA、Playwright 或 Appium", reason_code="script_forbidden")


def _issued_by_script(root: Path) -> bool:
    """import 语句所在文件在脚本仓库里，才算脚本自己在连设备。"""
    hook = Path(__file__).resolve()
    frame = sys._getframe(1)
    while frame is not None:
        filename = frame.f_code.co_filename or ""
        if _outside_import_machinery(filename) and not _is_hook(filename, hook):
            try:
                return Path(filename).resolve().is_relative_to(root)
            except (OSError, ValueError):
                return False
        frame = frame.f_back
    return False


def _is_hook(filename: str, hook: Path) -> bool:
    try:
        return Path(filename).resolve() == hook
    except OSError:
        return False


def _outside_import_machinery(filename: str) -> bool:
    if filename.startswith("<frozen importlib"):
        return False
    if "importlib._bootstrap" in filename:
        return False
    normalized = filename.replace("\\", "/")
    return "/importlib/" not in f"/{normalized}" and not normalized.endswith("/importlib")


def _execute_hooks(root: Path, script_path: str, case: Any, *, source_files=None) -> None:
    inserted = str(root) not in sys.path
    if inserted:
        sys.path.insert(0, str(root))
    blocker = _BlockImports(root)
    sys.meta_path.insert(0, blocker)
    loaded: list[str] = []
    def load(path, name, hook=""):
        if source_files is None:
            return _load_hook(path, hook, name, loaded) if hook else _load(path, name, loaded)
        raw = source_files.get(path.relative_to(root).as_posix())
        if raw is None and hook:
            return None
        tree = ast.parse(raw, filename=str(path))
        if hook and not any(isinstance(node, ast.FunctionDef) and node.name == hook for node in tree.body):
            return None
        from types import ModuleType
        module = ModuleType(name)
        module.__file__ = str(path)
        sys.modules[name] = module
        loaded.append(name)
        exec(compile(tree, str(path), "exec"), module.__dict__)
        return getattr(module, hook, None) if hook else module
    try:
        project_pre = load(root / "pretest.py", "mino_project_pretest", "pretest")
        project_post = load(root / "posttest.py", "mino_project_posttest", "posttest")
        module = load(root / script_path, "mino_case_run")
        run_fn = getattr(module, "run", None)
        if not callable(run_fn):
            raise ScriptAbort("用例没有 run(case)", reason_code="script_failed")
        case_pre = getattr(module, "pretest", None)
        case_post = getattr(module, "posttest", None)
        run_error: BaseException | None = None
        try:
            if callable(project_pre):
                project_pre(case)
            if callable(case_pre):
                case_pre(case)
            case._case_body_started = True
            if case._recorder:
                case._recorder.store.update_metadata(case._recorder.task_id, case._recorder.attempt_id,
                                                     {'case_body_started': True})
                case._recorder.append('case/body_enter', {'case_id':case._case_id,
                    'contract_hash':case._contract_hash, 'source_hash':case._source_hash})
            run_fn(case)
        except BaseException as exc:
            run_error = exc
            raise
        finally:
            post_error: BaseException | None = None
            for name, hook in (("case_posttest", case_post), ("project_posttest", project_post)):
                try:
                    if callable(hook):
                        hook(case)
                except BaseException as exc:
                    post_error = post_error or exc
                    if case._recorder:
                        from mino_scout.runtime.records import scrub
                        case._recorder.append("cleanup/error", {"hook": name, "summary": scrub(str(exc))[:300],
                            "reason_code": str(getattr(exc, "reason_code", "") or type(exc).__name__)})
            if post_error is not None and run_error is None:
                raise post_error
    finally:
        if blocker in sys.meta_path:
            sys.meta_path.remove(blocker)
        if inserted:
            try:
                sys.path.remove(str(root))
            except ValueError:
                pass
        for name in loaded:
            sys.modules.pop(name, None)
        for name in [key for key in sys.modules if key in {"scripts", "flows"} or key.startswith(("scripts.", "flows."))]:
            sys.modules.pop(name, None)


def _load_hook(path: Path, name: str, module_name: str, loaded: list[str]) -> Callable | None:
    if not path.is_file() or not _has_function(path, name):
        return None
    module = _load(path, module_name, loaded)
    fn = getattr(module, name, None)
    return fn if callable(fn) else None


def _has_function(path: Path, name: str) -> bool:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return any(isinstance(node, ast.FunctionDef) and node.name == name for node in tree.body)


def _load(path: Path, module_name: str, loaded: list[str]):
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ScriptAbort("脚本无法加载", reason_code="script_failed")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    loaded.append(module_name)
    spec.loader.exec_module(module)
    return module
