"""mino-scout 命令行。

    mino-scout                                 服务在跑 → 公开 status；否则尝试拉起服务
    mino-scout run                             常驻（launchd / systemd 用）
    mino-scout probe                           只探测 manifest，不连 Nexus
    mino-scout status | stop | start
    mino-scout configure nexus-url <origin>    只改 Nexus 地址（token 由 Nexus REGISTER 下发）

`probe` 子命令是部署新节点时的第一步（docs/DEVICE_SETUP.md §7）。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import signal
import sys

from mino_scout.tools.keep_alive.log import SLog
from mino_scout.service import (
    clear_pid,
    cmd_public_status,
    collect_status,
    request_stop,
    try_start_service,
)

TAG = "CLI"


def build_core() -> ScoutCore:
    from mino_scout.core import ScoutCore
    """按本机实际情况装配 executor。"""
    from mino_scout.executors.api_executor import ApiExecutor
    executors: dict = {"api": ApiExecutor()}

    from mino_scout.executors.adb_executor import AdbExecutor

    executors["adb"] = AdbExecutor()

    try:
        from mino_scout.executors.playwright_executor import PlaywrightExecutor

        executors["playwright"] = PlaywrightExecutor()
    except ImportError as exc:
        SLog.w(TAG, f"playwright executor 未装载: {exc}")

    from mino_scout.executors.desktop import DesktopExecutor
    native = DesktopExecutor()
    if native.id in {"mac", "win"}:
        executors[native.id] = native
    from mino_scout.executors.wda_executor import WdaExecutor
    executors["ios_wda"] = WdaExecutor()
    return ScoutCore(executors)


def cmd_probe(core: ScoutCore) -> int:
    from mino_scout.core import SCOUT_VERSION
    execs, devices = core.manifest()
    out = {
        "scout_id": core.scout_id,
        "node_id": core.node_id,
        "scout_version": SCOUT_VERSION,
        "executors": [
            {"id": e.id, "available": e.available, "provides": list(e.provides), "reason": e.reason}
            for e in execs
        ],
        "devices": [
            __import__("dataclasses").asdict(d)
            for d in devices
        ],
    }
    payload = json.dumps(out, ensure_ascii=True, indent=2)
    try:
        sys.stdout.write(payload + "\n")
        sys.stdout.flush()
    except Exception:
        sys.stdout.buffer.write((payload + "\n").encode("ascii"))
        sys.stdout.buffer.flush()
    if not any(e.available for e in execs):
        print("\n没有任何可用 executor —— 这台机器现在不能作为执行节点。", file=sys.stderr)
        return 1
    if not devices:
        print("\n没发现任何设备。", file=sys.stderr)
    return 0


def cmd_status() -> int:
    st = collect_status()
    print(json.dumps(st, ensure_ascii=False, indent=2))
    return 0 if st.get("running") else 1


def cmd_stop() -> int:
    st = request_stop()
    print(json.dumps(st, ensure_ascii=False, indent=2))
    return 0 if st.get("ok") else 1


def cmd_heavy_deps() -> int:
    from mino_scout.tools.update.heavy_deps import install_heavy_deps

    core = build_core()
    try:
        out = install_heavy_deps(adb_hook=core.ensure_android_adb_keyboard_on_startup)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if out.get("ok") else 1




def cmd_update(argv: list[str]) -> int:
    from mino_scout.tools.update.fixed_update import submit
    ap = argparse.ArgumentParser(prog="mino-scout update")
    ap.add_argument("--build-id", required=True)
    ap.add_argument("--release-tag", required=True)
    ap.add_argument("--operation-id", required=True)
    ap.add_argument("--rollback-of", default="")
    ns = ap.parse_args(argv)
    try:
        out = submit(ns.operation_id, ns.build_id, release_tag=ns.release_tag, action="rollback" if ns.rollback_of else "update", rollback_of=ns.rollback_of)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


def cmd_update_check(argv: list[str]) -> int:
    from mino_scout.tools.update.self_update import check_update

    ap = argparse.ArgumentParser(prog="mino-scout update-check")
    ap.add_argument("--manifest-url", default="")
    ns = ap.parse_args(argv)
    try:
        out = check_update(manifest_url=ns.manifest_url)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_configure(argv: list[str]) -> int:
    if len(argv) == 2 and argv[0] == "source-root":
        from pathlib import Path
        from mino_scout.config import load_config, save_config
        root = Path(argv[1]).expanduser().resolve(strict=True)
        if not root.is_dir():
            print("来源根路径必须是目录", file=sys.stderr)
            return 2
        configuration = load_config()
        configuration["case_source_roots"] = sorted(set(configuration.get("case_source_roots", [])) | {str(root)})
        save_config(configuration)
        print(json.dumps({"ok": True, "source_root": str(root)}, ensure_ascii=False))
        return 0
    if not argv or argv[0] != "nexus-url":
        print("用法: mino-scout configure nexus-url <https://nexus-public-host>（开发入口仅用 http://127.0.0.1:50101）", file=sys.stderr)
        return 2
    if len(argv) < 2 or not str(argv[1]).strip():
        print("缺少 Nexus 地址", file=sys.stderr)
        return 2
    from mino_scout.config import set_nexus_url

    path = set_nexus_url(argv[1])
    print(json.dumps({"ok": True, "config": str(path), "nexus_url": str(argv[1]).strip()}, ensure_ascii=False))
    return 0


def cmd_default() -> int:
    st = collect_status()
    if st.get("running"):
        return cmd_public_status()
    from mino_scout.config import config_path, resolve_runtime

    _, token = resolve_runtime()
    if not token:
        print(
            f"未配置 token。请在 Workbench 的 Scout 节点页复制安装命令，或在 {config_path()} 写入 token。",
            file=sys.stderr,
        )
        return 2
    return try_start_service()


def cmd_run() -> int:
    from mino_scout.tools.update.fixed_update import startup_allowed
    if not startup_allowed():
        print("有未完成的更新维护操作，请使用 update-status 查询并从保留目录恢复", file=sys.stderr)
        return 3
    from mino_scout.config import config_path, resolve_runtime
    from mino_scout.platform.web.playwright_hub import apply_browsers_path, install_playwright_closed_quiet
    from mino_scout.tools.update.stale_process import ensure_process_matches_app_layer

    nexus, token = resolve_runtime()
    if not token:
        print(f"需要开发或正式环境对应的 token：{config_path()}", file=sys.stderr)
        return 2

    if ensure_process_matches_app_layer(log_tag=TAG):
        return 0

    apply_browsers_path()
    install_playwright_closed_quiet()

    core = build_core()

    from mino_scout.service import daemon_run_lock
    from mino_scout.server_comm.transport.node import NodeTransport

    with daemon_run_lock() as sole:
        if not sole:
            return 0
        from mino_scout.runtime.slot import clear_drain_on_startup
        clear_drain_on_startup()

        transport = NodeTransport(core, nexus_url=nexus, token=token)
        _install_signals(transport)
        try:
            asyncio.run(transport.run_forever())
        except KeyboardInterrupt:
            transport.request_shutdown()
            SLog.i(TAG, "收到 Ctrl-C，退出")
        finally:
            try:
                core.shutdown()
            except Exception:
                pass
            from mino_scout.tools.keep_alive.power import get_guard

            get_guard().sync([])
            clear_pid(only_if=_os_getpid())
    return 0


def _install_signals(transport) -> None:
    def _handle(_signum, _frame):
        transport.request_shutdown()

    signal.signal(signal.SIGTERM, _handle)
    signal.signal(signal.SIGINT, _handle)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, _handle)


def _os_getpid() -> int:
    import os

    return os.getpid()


def cmd_check(argv: list[str]) -> int:
    """Statically check source and dependencies; errors and actionable warnings return 1."""
    from pathlib import Path

    from mino_scout.runtime.script_check import check_repo

    ap = argparse.ArgumentParser(prog="mino-scout check")
    ap.add_argument("path", nargs="?", default=".")
    ap.add_argument("--require-cases", action="store_true", help="Require at least one test script when checking a deliverable")
    ns = ap.parse_args(argv)
    root = Path(ns.path).expanduser()
    if not root.is_dir():
        print(f"Not a directory: {root}", file=sys.stderr)
        return 2
    hints = check_repo(root, require_cases=ns.require_cases)
    for hint in hints:
        print(hint)
    errors = sum(hint.severity == "error" for hint in hints)
    warnings = sum(hint.severity == "warning" for hint in hints)
    infos = sum(hint.severity == "info" for hint in hints)
    runtime_note = "app behavior, page locators, and remote-source coverage still require runtime verification"
    if errors or warnings:
        print(f"Static checks need fixes: {errors} error(s), {warnings} actionable warning(s), {infos} informational item(s); {runtime_note}")
        return 1
    print(f"Static checks passed: 0 error(s), 0 actionable warning(s), {infos} informational item(s); {runtime_note}")
    return 0


def cmd_slot(argv: list[str]) -> int:
    from pathlib import Path
    from mino_scout.runtime.slot import activate_slot, read_slot_status, resume_slot, stop_slot

    parser = argparse.ArgumentParser(prog="mino-scout slot")
    parser.add_argument("operation", choices=["status", "activate", "stop", "resume"])
    parser.add_argument("--records-root", default="")
    parser.add_argument("--account-profile", default="")
    parser.add_argument("--generation", type=int, default=0)
    parser.add_argument("--timeout", type=float, default=45.0)
    parser.add_argument("--drain-request-id", default="")
    parser.add_argument("--json", action="store_true", dest="as_json")
    ns = parser.parse_args(argv)
    try:
        if ns.operation == "status":
            root = Path(ns.records_root).expanduser().absolute() if ns.records_root else None
            result = read_slot_status(records_root=root, account_profile=ns.account_profile)
        elif ns.operation == "activate":
            result = activate_slot(generation=ns.generation, timeout_sec=ns.timeout)
        elif ns.operation == "stop":
            result = stop_slot(timeout_sec=ns.timeout, drain_request_id=ns.drain_request_id)
        else:
            result = resume_slot(drain_request_id=ns.drain_request_id, timeout_sec=ns.timeout)
        print(json.dumps(result, ensure_ascii=False, indent=None if ns.as_json else 2))
        return 0 if result.get("ok") else 1
    except (OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


def cmd_drain(argv: list[str]) -> int:
    from mino_scout.runtime.slot import request_drain, resume_slot, wait_for_drain

    parser = argparse.ArgumentParser(prog="mino-scout drain")
    parser.add_argument("--wait", action="store_true", help="Wait until running Scout reports drained with 0 active tasks")
    parser.add_argument("--cancel", action="store_true", help="Cancel an active drain on the current host instance")
    parser.add_argument("--drain-request-id", default="")
    parser.add_argument("--timeout", type=float, default=900.0, help="Wait timeout in seconds (default 900)")
    parser.add_argument("--reason", default="host_handoff")
    parser.add_argument("--json", action="store_true", dest="as_json")
    ns = parser.parse_args(argv)
    try:
        if ns.cancel:
            result = resume_slot(drain_request_id=ns.drain_request_id, timeout_sec=ns.timeout)
        elif ns.wait:
            result = wait_for_drain(timeout_sec=ns.timeout, drain_request_id=ns.drain_request_id, reason=ns.reason)
        else:
            req = request_drain(reason=ns.reason, drain_request_id=ns.drain_request_id)
            result = {"ok": True, "drained": False, "state": "draining", **req}
        print(json.dumps(result, ensure_ascii=False, indent=None if ns.as_json else 2))
        return 0 if result.get("ok") else 1
    except (OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


def cmd_records(argv: list[str]) -> int:
    import tarfile
    import re
    import sqlite3
    from pathlib import Path
    from mino_scout.config import config_dir
    from mino_scout.runtime.record_export import export_database
    from mino_scout.runtime.slot_records import (
        DEFAULT_MAX_BYTES,
        DEFAULT_RETENTION_DAYS,
        records_import_verify,
        records_manifest,
        records_pack_delta,
        records_prune,
        resolve_records_root,
    )

    if argv and argv[0] in {"manifest", "pack-delta", "import-verify", "prune"}:
        parser = argparse.ArgumentParser(prog=f"mino-scout records {argv[0]}")
        op = argv[0]
        source = parser.add_mutually_exclusive_group(required=False)
        source.add_argument("--account-profile", default="")
        source.add_argument("--records-root", default="")
        parser.add_argument("--json", action="store_true", dest="as_json")
        if op == "pack-delta":
            parser.add_argument("--exclude-manifest", default="")
            parser.add_argument("--out-dir", required=True)
            parser.add_argument("--retention-days", type=float, default=DEFAULT_RETENTION_DAYS)
            parser.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES)
        elif op == "import-verify":
            parser.add_argument("--in-dir", required=True)
        elif op == "prune":
            parser.add_argument("--retention-days", type=float, default=DEFAULT_RETENTION_DAYS)
            parser.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES)
        ns = parser.parse_args(argv[1:])
        try:
            root, profile = resolve_records_root(
                records_root=ns.records_root,
                account_profile=ns.account_profile,
                allow_missing=True,
            )
            if op == "manifest":
                result = records_manifest(root, account_profile=profile)
            elif op == "pack-delta":
                exclude = Path(ns.exclude_manifest).expanduser().resolve() if ns.exclude_manifest else None
                result = records_pack_delta(
                    root,
                    out_dir=Path(ns.out_dir),
                    exclude_manifest_path=exclude,
                    retention_days=ns.retention_days,
                    max_bytes=ns.max_bytes,
                    account_profile=profile,
                )
            elif op == "import-verify":
                result = records_import_verify(
                    root,
                    in_dir=Path(ns.in_dir),
                    account_profile=profile,
                )
            else:
                result = records_prune(
                    root,
                    retention_days=ns.retention_days,
                    max_bytes=ns.max_bytes,
                )
            print(json.dumps(result, ensure_ascii=False))
            return 0 if result.get("ok") else 1
        except (OSError, ValueError, sqlite3.Error, tarfile.TarError, EOFError) as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 1

    parser = argparse.ArgumentParser(prog="mino-scout records")
    parser.add_argument("operation", choices=["export", "dead-letters", "redrive"])
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--account-profile", help="Account namespace from the Scout record receipt (64 hex characters)")
    source.add_argument("--records-root", help="Exact records/execution root from a Scout receipt")
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--output", help="Required for export")
    parser.add_argument("--attempt-id", help="Exact rejected attempt for redrive")
    parser.add_argument("--version", type=int, help="Exact rejected summary version for redrive")
    ns = parser.parse_args(argv)
    if ns.operation == "export" and not ns.output:
        parser.error("export requires --output")
    if ns.operation == "redrive" and (not ns.attempt_id or not ns.version):
        parser.error("redrive requires --attempt-id and --version")
    if ns.account_profile and not re.fullmatch(r"[0-9a-f]{64}", ns.account_profile):
        parser.error("--account-profile must be 64 lowercase hex characters")
    try:
        target = Path(ns.output).expanduser().absolute() if ns.output else None
        legacy = None
        if ns.records_root:
            root = Path(ns.records_root).expanduser().absolute()
            if root.name not in {"records", "execution"} or any(p.is_symlink() for p in (root,*root.parents)):
                raise ValueError("record_path_invalid")
        else:
            base = config_dir().resolve()
            account = base / "accounts" / ns.account_profile
            if any(p.is_symlink() for p in (base / "accounts", account, account / "workspaces")):
                raise ValueError("record_path_invalid")
            root = account / "workspaces" / "execution"
            if ns.operation == "export" and not root.is_dir():
                root = account / "records"
            elif ns.operation != "export":
                legacy = account / "records"
                if legacy.is_symlink():
                    raise ValueError("record_path_invalid")
            if target and target.parent.resolve().is_relative_to(base):
                raise ValueError("record_export_destination_invalid")
            if root.is_symlink() or root.resolve().is_relative_to(base) is not True:
                raise ValueError("record_path_invalid")
        if ns.operation == "export":
            result = export_database(root, ns.task_id, target)
        else:
            if not root.is_dir():
                if legacy is not None and legacy.is_dir():
                    root, legacy = legacy, None
                else:
                    raise ValueError("record_path_invalid")
            from mino_scout.runtime.records import RecordStore
            from mino_scout.runtime.record_dead_letters import list_rejected, requeue
            store = RecordStore(root, legacy_root=legacy)
            result = ({"task_id": ns.task_id, "dead_letters": list_rejected(store, ns.task_id)}
                      if ns.operation == "dead-letters" else requeue(store, ns.task_id, ns.attempt_id, ns.version))
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(json.dumps({"ok": False, "reason": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> int:
    import multiprocessing
    multiprocessing.freeze_support()
    raw = list(argv) if argv is not None else sys.argv[1:]
    if raw and raw[0] == "service-restart":
        parser = argparse.ArgumentParser(prog="mino-scout service-restart")
        parser.add_argument("owner")
        parser.add_argument("pid", type=int)
        parser.add_argument("created_at", type=float)
        parser.add_argument("delay", type=float)
        try:
            args = parser.parse_args(raw[1:])
        except SystemExit as exc:
            return int(exc.code)
        from mino_scout.tools.update.reexec_spawn import restart_service
        return restart_service(args.owner, args.pid, args.created_at, args.delay)
    if raw and raw[0] == "service-run":
        parser = argparse.ArgumentParser(prog="mino-scout service-run")
        try:
            parser.parse_args(raw[1:])
        except SystemExit as exc:
            return int(exc.code)
        from mino_scout.runtime.service_logs import supervise
        from mino_scout.config import config_dir
        from mino_scout.tools.keep_alive.process_control import run_argv
        from mino_scout.tools.update.fixed_update import startup_allowed
        if not startup_allowed():
            # A managed crash-loop must not contend with the fixed helper.
            return 0
        code = supervise(run_argv(), config_dir() / "logs", capture_parent=True)
        return 0 if code == 3 and not startup_allowed() else code
    from mino_scout.config import configure_proxy_bypass
    from mino_scout.runtime.startup import configure_tls_environment

    try:
        configure_tls_environment()
    except Exception as exc:
        SLog.w(TAG, f"certifi CA 初始化失败: {exc}")
    configure_proxy_bypass()

    raw = list(argv) if argv is not None else sys.argv[1:]
    # Parse zero-argument commands before any lifecycle dispatch or environment gate.
    if raw and raw[0] in {'identity', 'status', 'stop', 'heavy-deps', 'run', 'start', 'probe', 'worker-check', 'service-run'}:
        parser = argparse.ArgumentParser(prog=f"mino-scout {raw[0]}")
        try:
            parser.parse_args(raw[1:])
        except SystemExit as exc:
            return int(exc.code)
    from mino_scout.config import development
    if development():
        if not raw:
            raw = ["run"]
        if raw[0] in {"start", "update", "update-helper", "update-recover", "heavy-deps"}:
            print("源码开发使用 run 前台启动和源码更新，不操作正式后台服务", file=sys.stderr)
            return 2
    if not raw:
        return cmd_default()
    if raw[0] in ("-h", "--help"):
        return _legacy_argparse_entry(raw)

    sub = raw[0]
    if sub == "slot":
        return cmd_slot(raw[1:])
    if sub == "drain":
        return cmd_drain(raw[1:])
    if sub == "records":
        return cmd_records(raw[1:])
    if sub == "mobile-network-sdk":
        parser = argparse.ArgumentParser(prog="mino-scout mobile-network-sdk")
        parser.add_argument("operation", choices=["export"])
        parser.add_argument("--platform", required=True, choices=["android", "ios"])
        parser.add_argument("--destination", required=True)
        ns = parser.parse_args(raw[1:])
        from mino_scout.runtime.mobile_network_sdk import export
        try:
            print(json.dumps(export(ns.platform, ns.destination), ensure_ascii=False))
            return 0
        except (ValueError, OSError) as exc:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 1
    if sub == "report-runtime":
        parser = argparse.ArgumentParser(prog="mino-scout report-runtime")
        parser.add_argument("operation", choices=["status", "install"])
        ns = parser.parse_args(raw[1:])
        from mino_scout.runtime.allure_reports import AllureReports, ALLURE_VERSION
        try:
            result = AllureReports.install_renderer() if ns.operation == "install" else {
                "allure_version": ALLURE_VERSION, "command": AllureReports.renderer_command()}
            print(json.dumps(result, ensure_ascii=False))
            return 0 if result.get("command") else 1
        except (ValueError, OSError) as exc:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 1
    if sub == "configure-development":
        from mino_scout.config import development, load_config, resolve_runtime, save_config
        if not development():
            print("开发接入仅限源码 Scout，禁止修改正式安装", file=sys.stderr)
            return 2
        ap = argparse.ArgumentParser(prog="mino-scout configure-development")
        ap.add_argument("--nexus-url", required=True)
        ap.add_argument("--install-token", required=True)
        ns = ap.parse_args(raw[1:])
        try:
            resolve_runtime(nexus=ns.nexus_url, config={})
            if not ns.install_token.strip():
                raise ValueError("开发接入凭证不能为空")
            cfg = load_config()
            if cfg.get("token") or cfg.get("pending_install_token"):
                raise ValueError("开发目录已有接入凭证；请通过原账号处理绑定，拒绝覆盖")
            cfg.update(pending_nexus_url=ns.nexus_url, pending_install_token=ns.install_token)
            save_config(cfg)
            print("开发接入配置已写入独立目录；运行 python -m mino_scout.cli run 启动开发节点")
            return 0
        except Exception as exc:
            print(str(exc), file=sys.stderr)
            return 2
    if sub == "worker-check":
        from mino_scout.runtime.worker_probe import run
        return run()
    if sub == "check":
        return cmd_check(raw[1:])
    if sub == "sync-repo-apps":
        from mino_scout.runtime.repo_apps_sync import command as sync_repo_apps_cmd
        return sync_repo_apps_cmd(raw[1:])
    if sub == "reuse-plan":
        from mino_scout.runtime.reuse_plan import command as reuse_plan
        return reuse_plan(raw[1:])
    if sub == "identity":
        from mino_scout.config import runtime_identity
        print(json.dumps(runtime_identity(), ensure_ascii=False, indent=2))
        return 0
    if sub == "configure":
        return cmd_configure(raw[1:])
    if sub == "status":
        return cmd_status()
    if sub == "stop":
        return cmd_stop()
    if sub == "update":
        return cmd_update(raw[1:])
    if sub == "update-check":
        return cmd_update_check(raw[1:])
    if sub == "update-helper" and len(raw) == 2:
        from mino_scout.tools.update.fixed_update import helper
        return helper(raw[1])
    if sub == "update-recover" and len(raw) == 2:
        from mino_scout.tools.update.fixed_update import helper
        return helper(raw[1], recover=True)
    if sub == "update-status" and len(raw) == 2:
        from mino_scout.tools.update.fixed_update import status
        print(json.dumps(status(raw[1]), ensure_ascii=False, indent=2))
        return 0
    if sub == "heavy-deps":
        return cmd_heavy_deps()
    if sub in ("run", "start"):
        if sub == "start" and not raw[1:]:
            st = collect_status()
            if not st.get("running"):
                return try_start_service()
            return cmd_public_status()
        if sub == "start":
            print("start 仅用于拉起后台服务；前台常驻请用 mino-scout run", file=sys.stderr)
            return 2
        return cmd_run()
    if sub == "probe":
        return cmd_probe(build_core())

    print(f"未知命令: {sub}（可用: run start probe status stop check sync-repo-apps reuse-plan update update-check heavy-deps configure）", file=sys.stderr)
    return 2


def _legacy_argparse_entry(argv: list[str] | None = None) -> int:
    """保留 --help 文案。"""
    from mino_scout.config import config_path

    ap = argparse.ArgumentParser(
        prog="mino-scout",
        description="Mino Scout 执行器",
        epilog=f"无子命令时：服务已运行则公开 status，否则尝试启动服务。配置见 {config_path()}。",
    )
    ap.parse_args(argv)
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 2 and sys.argv[1] in ("-h", "--help"):
        sys.exit(_legacy_argparse_entry(sys.argv[1:]))
    sys.exit(main())
