"""Trace fixture names from case scripts through repo helper functions.

Case scripts rarely call ``case.config.<app>.fixture("name")`` directly. They
call a helper such as ``product_id(case.config.shop, "product_fdm")`` and the
helper resolves ``config.fixture(name)`` internally. A direct-call scan misses
that dependency, so a pre environment that only configures the fixtures a
script names literally looks complete while the helper asks for another one.

This module parses the repository without importing or executing it, follows
``return <param>.fixture(<param>)`` pass-through helpers (including helpers
that delegate to other helpers), and reports either resolved fixture names or
an explicit dynamic marker. Anything it cannot prove statically is reported as
dynamic and must be resolved by asking the operator, never by guessing.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass, field
from pathlib import Path

_SKIP_DIRS = {".git", ".hg", ".svn", ".venv", "venv", "env", "node_modules", "__pycache__",
              ".mypy_cache", ".pytest_cache", ".ruff_cache", "build", "dist", ".tox"}
_MAX_BYTES = 512 * 1024
_MAX_FILES = 5000
_MAX_DEPTH = 12

# ("literal", "name") or ("param", 1)
Ref = tuple[str, object]
# (config_param_index, fixture_ref)
Spec = tuple[int, Ref]


@dataclass
class FunctionInfo:
    module: str
    name: str
    params: list[str]
    returns: list[ast.AST] = field(default_factory=list)
    assigns: dict[str, ast.AST] = field(default_factory=dict)
    calls: list[ast.Call] = field(default_factory=list)


@dataclass
class TraceResult:
    fixtures: dict[str, set[str]] = field(default_factory=dict)
    apps: set[str] = field(default_factory=set)
    dynamic: set[str] = field(default_factory=set)
    # (app, fixture) -> relative script paths that depend on it through any call chain
    users: dict[tuple[str, str], set[str]] = field(default_factory=dict)

    def add_fixture(self, app: str, name: str, user: str = "") -> None:
        self.apps.add(app)
        self.fixtures.setdefault(app, set()).add(name)
        if user:
            self.users.setdefault((app, name), set()).add(user)

    def add_dynamic(self, detail: str) -> None:
        self.dynamic.add(detail)


def _module_name(root: Path, path: Path) -> str:
    rel = path.relative_to(root).with_suffix("")
    parts = list(rel.parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _parse_repo(root: Path) -> dict[str, ast.Module]:
    modules: dict[str, ast.Module] = {}
    count = 0
    for path in sorted(root.rglob("*.py")):
        rel_parts = path.relative_to(root).parts
        if any(part in _SKIP_DIRS or part.startswith(".") for part in rel_parts[:-1]):
            continue
        try:
            if path.stat().st_size > _MAX_BYTES:
                continue
            modules[_module_name(root, path)] = ast.parse(path.read_text(encoding="utf-8"),
                                                          filename=str(path))
            count += 1
            if count >= _MAX_FILES:
                break
        except (SyntaxError, UnicodeError, OSError):
            continue
    return modules


def _params(func: ast.AST) -> list[str]:
    args = getattr(func, "args", None)
    if args is None:
        return []
    names = [arg.arg for arg in list(getattr(args, "posonlyargs", [])) + list(args.args)]
    return names


def _function_infos(modules: dict[str, ast.Module]) -> dict[str, FunctionInfo]:
    infos: dict[str, FunctionInfo] = {}
    for module, tree in modules.items():
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            info = FunctionInfo(module=module, name=node.name, params=_params(node))
            for child in ast.walk(node):
                if isinstance(child, ast.Return) and child.value is not None:
                    info.returns.append(child.value)
                elif isinstance(child, ast.Call):
                    # A wrapper can resolve a fixture and then transform or
                    # validate it before returning (``value = config.fixture``
                    # followed by ``return str(value)``). The return expression
                    # alone is not enough to see that dependency.
                    info.calls.append(child)
                elif isinstance(child, ast.Assign) and isinstance(child.value, ast.AST):
                    if len(child.targets) == 1 and isinstance(child.targets[0], ast.Name):
                        info.assigns[child.targets[0].id] = child.value
                elif isinstance(child, ast.AnnAssign) and child.value is not None and isinstance(child.target, ast.Name):
                    info.assigns[child.target.id] = child.value
            infos[f"{module}.{node.name}"] = info
    return infos


def _import_map(tree: ast.Module) -> tuple[dict[str, tuple[str, str | None]], set[str]]:
    """local name -> (module, symbol or None for a module prefix)."""
    mapping: dict[str, tuple[str, str | None]] = {}
    broken: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            for alias in node.names:
                if alias.name == "*":
                    continue
                mapping[alias.asname or alias.name] = (node.module, alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    mapping[alias.asname] = (alias.name, None)
                else:
                    mapping[alias.name.split(".")[0]] = (alias.name, None)
    return mapping, broken


def _dotted(node: ast.AST) -> str | None:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


def _resolve_callee(node: ast.AST, module: str, imports: dict[str, tuple[str, str | None]],
                    known: set[str]) -> str | None:
    if isinstance(node, ast.Name):
        imported = imports.get(node.id)
        if imported:
            mod, symbol = imported
            return f"{mod}.{symbol}" if symbol else None
        candidate = f"{module}.{node.id}"
        return candidate if candidate in known else None
    dotted = _dotted(node)
    if not dotted:
        return None
    if dotted in known:
        return dotted
    head, _, rest = dotted.partition(".")
    imported = imports.get(head)
    if imported:
        mod, symbol = imported
        if symbol:
            return None
        candidate = f"{mod}.{rest}"
        return candidate if candidate in known else None
    return dotted if dotted in known else None


def _fixture_arg(node: ast.AST, params: list[str], depth: int) -> Ref | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return ("literal", node.value)
    if isinstance(node, ast.Name) and node.id in params:
        return ("param", params.index(node.id))
    return None


def _as_ref(node: ast.AST, params: list[str]) -> Ref | None:
    if isinstance(node, ast.Name) and node.id in params:
        return ("param", params.index(node.id))
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return ("literal", node.value)
    return None


def _resolve_pass_through(expr: ast.AST, info: FunctionInfo,
                          callees: dict[str, FunctionInfo], imports: dict[str, tuple[str, str | None]],
                          known: set[str], depth: int = 0) -> list[tuple[str, object]]:
    """Return [("fixture", config_idx, ref)] or [("delegate", qualname, mapping)]."""
    if depth > _MAX_DEPTH:
        return []
    if isinstance(expr, ast.Name) and expr.id in info.assigns:
        return _resolve_pass_through(info.assigns[expr.id], info, callees, imports, known, depth + 1)
    if not isinstance(expr, ast.Call):
        return []
    func = expr.func
    if isinstance(func, ast.Attribute) and func.attr == "fixture":
        base = func.value
        if isinstance(base, ast.Name) and base.id in info.params:
            ref = _fixture_arg(expr.args[0], info.params, depth) if expr.args else None
            if ref is None:
                return [("fixture_dynamic", info.params.index(base.id), None)]
            return [("fixture", info.params.index(base.id), ref)]
        return []
    qual = _resolve_callee(func, info.module, imports, known)
    if not qual or qual not in callees:
        return []
    target = callees[qual]
    mapping: dict[int, Ref | None] = {}
    for index, arg in enumerate(expr.args):
        if index < len(target.params):
            mapping[index] = _as_ref(arg, info.params)
    for keyword in expr.keywords:
        if keyword.arg in target.params:
            mapping[target.params.index(keyword.arg)] = _as_ref(keyword.value, info.params)
    return [("delegate", qual, mapping)]


def _function_specs(infos: dict[str, FunctionInfo], modules: dict[str, ast.Module]) -> dict[str, list[Spec | tuple[str, int, None]]]:
    imports_by_module = {module: _import_map(tree) for module, tree in modules.items()}
    known = set(infos)
    memo: dict[str, list] = {}

    def resolve(qualname: str, stack: frozenset[str]) -> list:
        if qualname in memo:
            return memo[qualname]
        if qualname in stack or qualname not in infos:
            return []
        info = infos[qualname]
        imports, _ = imports_by_module.get(info.module, ({}, set()))
        specs: list = []
        # Trace both returned values (pass-through helpers) and calls made
        # anywhere in the helper body. The latter covers wrappers that resolve
        # a fixture into a local variable, validate it, and return a derived
        # value rather than returning the fixture call directly.
        expressions = list(info.returns) + list(info.calls)
        for expr in expressions:
            for entry in _resolve_pass_through(expr, info, infos, imports, known):
                if entry[0] == "fixture":
                    _, config_idx, ref = entry  # type: ignore[misc]
                    specs.append((int(config_idx), ref))
                elif entry[0] == "fixture_dynamic":
                    specs.append(("dynamic", int(entry[1]), None))
                elif entry[0] == "delegate":
                    _, callee, mapping = entry  # type: ignore[misc]
                    for inner in resolve(str(callee), stack | {qualname}):
                        if inner[0] == "dynamic":
                            config_ref = mapping.get(int(inner[1]))  # type: ignore[union-attr]
                            config_idx = int(config_ref[1]) if config_ref and config_ref[0] == "param" else -1
                            specs.append(("dynamic", config_idx, None))
                            continue
                        config_idx, ref = inner
                        config_ref = mapping.get(int(config_idx))  # type: ignore[union-attr]
                        if config_ref and config_ref[0] == "param":
                            new_config = int(config_ref[1])
                        elif config_ref and config_ref[0] == "literal":
                            # Helper is fixed to one app object; not expressible as
                            # a per-app dependency, so report it as dynamic.
                            specs.append(("dynamic", -1, None))
                            continue
                        else:
                            specs.append(("dynamic", -1, None))
                            continue
                        if ref and ref[0] == "param":  # type: ignore[index]
                            mapped = mapping.get(int(ref[1]))  # type: ignore[index,union-attr]
                            if not mapped:
                                specs.append(("dynamic", new_config, None))
                                continue
                            ref = mapped
                        if ref:
                            specs.append((new_config, ref))
        seen = set()
        unique = []
        for spec in specs:
            key = repr(spec)
            if key not in seen:
                seen.add(key)
                unique.append(spec)
        memo[qualname] = unique
        return unique

    return {qualname: resolve(qualname, frozenset()) for qualname in infos}


def _app_from_config(node: ast.AST) -> str | None:
    if not isinstance(node, ast.Attribute):
        return None
    inner = node.value
    if (isinstance(inner, ast.Attribute) and inner.attr == "config"
            and isinstance(inner.value, ast.Name) and inner.value.id == "case"):
        return node.attr
    return None


def _app_from_node(node: ast.AST, aliases: dict[str, str]) -> str | None:
    app = _app_from_config(node)
    if app:
        return app
    if isinstance(node, ast.Name):
        return aliases.get(node.id)
    if isinstance(node, ast.Call):
        for arg in node.args:
            app = _app_from_node(arg, aliases)
            if app:
                return app
    return None


def _call_argument(call: ast.Call, target: FunctionInfo, index: int) -> ast.AST | None:
    if index < len(call.args):
        return call.args[index]
    if index < len(target.params):
        name = target.params[index]
        for keyword in call.keywords:
            if keyword.arg == name:
                return keyword.value
    return None


def _fixture_value(node: ast.AST | None, consts: dict[str, str], depth: int = 0) -> str | None:
    if node is None or depth > _MAX_DEPTH:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return consts.get(node.id)
    return None


def _script_locals(tree: ast.Module) -> tuple[dict[str, str], dict[str, str]]:
    app_aliases: dict[str, str] = {}
    consts: dict[str, str] = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        value = node.value
        if value is None or len(targets) != 1 or not isinstance(targets[0], ast.Name):
            continue
        name = targets[0].id
        app = _app_from_node(value, app_aliases)
        if app and isinstance(value, ast.Call):
            app_aliases[name] = app
        elif isinstance(value, ast.Constant) and isinstance(value.value, str):
            consts[name] = value.value
    return app_aliases, consts


def trace_repository(root: Path, scripts: dict[Path, ast.Module]) -> TraceResult:
    """Trace fixture dependencies for the given case scripts.

    ``scripts`` maps script path -> parsed module. Helper definitions are read
    from every Python file in the repository (config/fixtures are repo-level),
    while only the given scripts contribute call sites.
    """
    result = TraceResult()
    modules = _parse_repo(root)
    infos = _function_infos(modules)
    specs = _function_specs(infos, modules)

    for path, tree in scripts.items():
        module = _module_name(root, path)
        user = str(path)
        imports, _ = _import_map(tree)
        app_aliases, consts = _script_locals(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr != "config":
                app = _app_from_config(node)
                if app:
                    result.apps.add(app)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            # Direct form: case.config.<app>.fixture("name")
            if isinstance(func, ast.Attribute) and func.attr == "fixture":
                app = _app_from_node(func.value, app_aliases)
                if not app:
                    continue
                result.apps.add(app)
                name = _fixture_value(node.args[0] if node.args else None, consts)
                if name:
                    result.add_fixture(app, name, user)
                else:
                    result.add_dynamic(f"{user}: {app}.fixture(<dynamic>)")
                continue
            qual = _resolve_callee(func, module, imports, set(specs))
            if not qual or qual not in specs:
                continue
            target = infos[qual]
            for spec in specs[qual]:
                if spec[0] == "dynamic":
                    config_arg = _call_argument(node, target, int(spec[1]))
                    app = _app_from_node(config_arg, app_aliases) if config_arg else None
                    result.add_dynamic(f"{user}: {qual}({app or '<dynamic app>'}.fixture(<dynamic>))")
                    continue
                config_idx, ref = spec
                config_arg = _call_argument(node, target, config_idx)
                app = _app_from_node(config_arg, app_aliases) if config_arg else None
                if not app:
                    result.add_dynamic(f"{user}: {qual}(<dynamic app>, <fixture>)")
                    continue
                if ref[0] == "literal":
                    result.add_fixture(app, str(ref[1]), user)
                else:
                    value_arg = _call_argument(node, target, int(ref[1]))
                    name = _fixture_value(value_arg, consts)
                    if name:
                        result.add_fixture(app, name, user)
                    else:
                        result.add_dynamic(f"{user}: {qual}({app}, <dynamic fixture>)")
    return result
