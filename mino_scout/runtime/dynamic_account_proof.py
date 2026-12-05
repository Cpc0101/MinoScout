"""A stopped worker's sealed evidence for a Nexus-marked dynamic account miss."""

# Unknown evidence types are not proof of no effects. In particular, network
# requests, callback intents, cleanup gaps, and UI write intents are excluded.
_LOCAL = frozenset({"run/accepted", "run/started", "run/snapshot", "run/admission", "case/body_enter",
                   "node/enter", "node/leave", "script/note", "assertion/result", "locator/result",
                   "step/inconclusive", "flow/phase", "browser/observation"})
_READS = frozenset({"screenshot", "hierarchy", "get_foreground_app", "get_app_version",
                   "read_url", "read_clipboard", "check_focused", "read_focused", "assert_clipboard"})


_PURE_IMPORTS = frozenset({"collections", "dataclasses", "datetime", "decimal", "enum", "functools", "hashlib",
                           "itertools", "json", "math", "operator", "re", "statistics", "string", "time", "typing",
                           "__future__"})
_UNTRACKED = frozenset({"open", "exec", "eval", "compile", "__import__", "getattr", "setattr", "globals",
                        "locals", "vars", "breakpoint", "input", "read_bytes", "read_text", "write_bytes", "write_text"})


def audited_source(files):
    """Certify only reviewed source/dependencies whose external effects use Scout APIs."""
    import ast
    from pathlib import PurePosixPath

    def local(module):
        return module + ".py" in files or module + "/__init__.py" in files

    for name, contents in files.items():
        if not name.endswith(".py"):
            continue
        try:
            tree = ast.parse(contents, filename=name)
        except (SyntaxError, UnicodeError):
            return False
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                if any(alias.name.split(".")[0] not in _PURE_IMPORTS
                       and not local(alias.name.replace(".", "/")) for alias in node.names):
                    return False
            elif isinstance(node, ast.ImportFrom):
                base = PurePosixPath(name).parent if node.level else PurePosixPath(".")
                for _ in range(max(0, node.level - 1)):
                    base = base.parent
                module = str(base / (node.module or "").replace(".", "/"))
                if any(alias.name == "*" for alias in node.names):
                    return False
                if not node.level and (node.module or "").split(".")[0] in _PURE_IMPORTS:
                    continue
                if not local(module) and not all(local(str(PurePosixPath(module) / alias.name)) for alias in node.names):
                    return False
            elif isinstance(node, (ast.Name, ast.Attribute)):
                if getattr(node, "id", getattr(node, "attr", "")) in _UNTRACKED:
                    return False
    return True


def certify(metadata, outcome, events, *, last_seq):
    error = outcome.get("nexus_error") or {}
    blocker = error.get("account_blocker") or {}
    if (metadata.get("execution_kind") == "debug" or outcome.get("status") != "blocked"
            or outcome.get("reason_code") != "nexus_rejected" or error.get("capability_id") != "case.account"
            or blocker.get("dynamic_account_retry_candidate") is not True):
        return None
    closed = metadata.get("platform") != "web" or outcome.get("browser_closed") is True
    event_seq = [seq for seq, _, _ in events]
    complete = bool(event_seq) and len(event_seq) == last_seq and event_seq == list(range(1, len(event_seq) + 1))
    audited = any(kind == "run/admission" and data.get("passed") is True and data.get("requeue_audited_source") is True
                  for _, kind, data in events)
    safe = (complete and audited and not metadata.get("first_unknown_write")
            and outcome.get("execution_stopped") is True and closed
            and outcome.get("execution_started") in {"no", "yes"} and not outcome.get("resource_isolated"))
    if safe:
        for _, kind, data in events:
            if kind in _LOCAL:
                continue
            if kind == "tool/result" and data.get("capability_id") == "checkout" and data.get("executor_used") == "scout":
                continue
            if kind in {"tool/call", "tool/result"} and data.get("capability_id") in _READS:
                if kind != "tool/call" or data.get("effect_class") == "read":
                    continue
            safe = False
            break
    return {"contract": "dynamic_account_requeue_v1", "code": str(error.get("code") or ""),
            "external_write": "none" if safe else "unconfirmed"}
