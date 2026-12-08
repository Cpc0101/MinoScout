# API discovery and service logs: 0.1.195 comparison

## Baseline and boundaries

Baseline: Scout `v0.1.195`, commit `45a4787`. The initial worktree HEAD was exactly this release. Nexus consumption was read from local source commit `d87ac5a`; no Nexus service was contacted. All executable fixtures use a fresh temporary development home, fake REGISTER transport and disposable subprocesses. No online nodes, installation, launchctl, privileged operations, Hi3d, historical operational logs, release or deployment were used.

## Root causes

* API explicitly declares `provides=()`, and rejects all action-router events (`supports=False`, `api_ui_forbidden`). HTTP requests, frozen responses and assertions are implemented in `runtime/api_testing.py` through `case.api`, not `ApiExecutor.execute`. Inventing action capabilities here would falsely advertise router support.
* API discovery is already carried by REGISTER's `runtime_capabilities` row `api.testing` v1, connected API device and available API executor. Nexus `core/api_contract.py:runtime_error` consumes these fields, not `provides`. The smoke intercepts the actual `_register` request before network I/O, serializes it and feeds its fields to the real Nexus admission function; positive and missing/invalid contract/unavailable executor negatives are covered.
* `_probe_executor` conflated an explicitly empty action list with an absent declaration. Heartbeat manifests probe executors repeatedly (default transport interval 15 seconds), repeating this false warning. It now warns only for a genuinely absent attribute, without inventing capabilities or hiding missing declarations.
* The sole `logging.StreamHandler()` defaulted to stderr, so INFO RESULT/PERF and ordinary activity went to the error file and stdout stayed empty. Logging and launchd had no file rotation.

## Changes

* DEBUG/INFO go exclusively to stdout; WARNING/ERROR/CRITICAL exclusively to stderr, retaining the existing sanitizer and formatter.
* The supervisor dispatch occurs before core/dependency initialization, so child import/startup tracebacks are captured too. A `service-run` supervisor captures raw stdout and stderr bytes separately, including prints, tracebacks and native writes. It forwards SIGTERM/SIGINT and preserves child failure status; a graceful stop exits successfully.
* launchd generation in both Python and installer now starts the supervisor. `KeepAlive.SuccessfulExit=false` restarts failed children propagated through the supervisor, but not a successful stop.
* New managed names are `scout.stdout.log` and `scout.stderr.log`. Each retains one active file plus three backups, each at most 8 MiB: **64 MiB total managed retention**. Fixed-size chunks and partial-write handling also cover huge newline-free output and arbitrary bytes. Parent launchd descriptors are redirected into the capture pipes to avoid holding unlinked rotated log inodes open. Logging storage failure terminates the child and reports through system logging rather than silently continuing without logs.
* Public log-path/tail reporting uses the new names. Legacy `scout.log` / `scout.err.log` are deliberately neither read, migrated nor deleted. The 64 MiB policy does not retroactively include or clean those historical files.
* The offline smoke is included in pull-request CI. No `tests/test_*.py` or pytest was added/used.

## Commands actually run

Using `/Users/changpengcheng/code/MinoScout/.venv/bin/python`:

```
python -B scripts/check_service_log_contract.py /Users/changpengcheng/code/MinoNexus
python -B scripts/check_environment_boundaries.py
python -B scripts/check_cli_dispatch.py
python -B scripts/check_probe_capabilities.py
bash -n packaging/install.sh
git diff --check
```

All passed. The new smoke covers actual REGISTER serialization, Nexus positive/negative admission, repeated API probes without false warnings, RESULT/PERF stream routing, warning/error preservation, native/invalid-UTF8 bytes, exit status, graceful signal forwarding, generated launchd paths, exact suffix retention and an 80 MiB stdout/stderr stress fixture whose retained files total at most 64 MiB. Existing CLI checks covered 64 development/production dispatch cases. These are offline development checks, not formal business/device test results.

## Not verified

No launchd job was registered or restarted; actual launchd lifecycle, packaged/frozen binary startup and production node discovery remain unverified. systemd continues using its existing journald lifecycle; Windows service integration is unchanged. The retention cap covers supervisor-managed files after supervisor startup, not pre-supervisor executable/import failure output, OS system logs or untouched legacy files. Hardware/permission/disk-full failures were not injected. No historical 400 MB log was inspected or modified.
