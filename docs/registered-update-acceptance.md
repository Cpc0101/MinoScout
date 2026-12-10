# Fixed-build update and crash rollback gates

**The supervisor gate is not a release-pair receipt.** CI runs
`scripts/check_managed_crash_rollback.py` on macOS and
`scripts/check_linux_managed_crash.sh` in a private systemd cgroup. It starts
a distinct service name and executable, exercises helper survival, stock
stop/reload commands, retained-tree restoration, and checks the final managed
PID. It does not authenticate a real Scout with Nexus.

For the full gate, use a disposable macOS login/VM and Linux systemd host or
container, not the operator's installed Scout. Each starts with an immutable
**packaged, clean** baseline, a unique node ID and authenticated registration
with an isolated TLS staging Nexus. Launchd must have loaded the corrected
plist before the first operation; replacing a file alone does not reload it.
The stable helper is copied from the *previous* build. Bootstrap a corrected
baseline via the service installer rather than assuming an older helper already
has the fix.

Use a dedicated non-production Nexus hostname with an explicit `staging` DNS label.
Use an independent GitHub Releases staging source configured in that node.
No local file manifests, mutable tags, unstaged source-mode workers, or
production Nexus endpoints. Prepare the clean healthy target package and a
distinct staging-only startup-crash target package that starts under the real
supervisor and exits non-zero after writing its own PID but before registration.
The latter staging manifest must authorize that exact previous build in
`rollback_build_ids` and `automatic_rollback`; do not fabricate compatibility
attestations or publish the crash package as a production release.

On each node, set the marker `.wave2-test-node.json` in its **isolated** Scout
home to the actual `node_id` and `nexus_origin` from its registered identity
(e.g. `{"node_id":"dedicatednodeid","nexus_origin":"wss://scout.staging.example.org"}`).
Use these commands with the actual build IDs, source commits, release tags and
paths:

```sh
python scripts/verify_registered_update.py begin --stage-home "$STAGE_HOME" \
  --release-manifest "$HEALTHY_MANIFEST" --target-build "$HEALTHY_BUILD" --target-commit "$HEALTHY_COMMIT" --tag "$HEALTHY_TAG" \
  --expect succeeded --binding "$EVIDENCE/healthy-binding.json"
```

Send its printed arguments **once** via the staging Nexus's native
`scout_update` MCP tool. Poll `scout_update_status` using that exact operation
and node ID. Save the original terminal MCP tools/call response (or its native
text body) without editing or rebuilding fields. No receipt means no pass.

```sh
python scripts/verify_registered_update.py finish --binding "$EVIDENCE/healthy-binding.json" \
  --mcp-receipt "$EVIDENCE/healthy-mcp.json" > "$EVIDENCE/healthy-verification.json"
python scripts/verify_registered_update.py begin --stage-home "$STAGE_HOME" \
  --release-manifest "$CRASH_MANIFEST" --target-build "$CRASH_BUILD" --target-commit "$CRASH_COMMIT" --tag "$CRASH_TAG" \
  --expect rolled_back --binding "$EVIDENCE/crash-binding.json"
```

Submit and poll this **second** fixed operation the same way; do not run
`update-recover`, stop the node, or manually change bin during the drill.

```sh
python scripts/verify_registered_update.py finish --binding "$EVIDENCE/crash-binding.json" \
  --mcp-receipt "$EVIDENCE/crash-mcp.json" > "$EVIDENCE/crash-verification.json"
```

Supply the actual immutable GitHub release manifest files for those targets, not hand-written snapshots.
The verifier pins the canonical JSON digest before dispatch, rechecks the retained manifest
and independently hashes the retained installation archives and checks their byte lengths.
The verifier binds the baseline before dispatch and checks the real local CLI,
live managed PID and registered build on both sides. It also checks that config
bytes are unchanged, Nexus released its hold, and, for rollback, the helper
actually observed the candidate exit before stopping the service and retained
that exact candidate's clean BUILD identity. Preparation failures, copied stale
registrations, and acceptance without runtime evidence are not passes. Keep
the MCP responses, bindings, verifier results and supervisor logs for the same
operation together. A successful drill on one platform does not certify
another platform or another source commit. Promotion accepts `rollback_evidence_json` only
for a fully exercised pair; the manifest generator also requires evidence for Windows
when shipping Windows. Never supply the supervisor-only fixtures as release evidence.
