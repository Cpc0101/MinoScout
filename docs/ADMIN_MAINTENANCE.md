# Explicit administrator replacement

This is a new local maintenance command, not the ordinary node.update/resume API.
It requires explicit service-interruption permission, exact current node and clean build,
a fixed official release and a reference to the immutable original update operation.
It must run from an independently distributed stable helper outside the managed bin.
The installed 0.1.195 executable does not contain this command; do not hot-patch it.

```
/path/to/official-external-helper/mino-scout maintenance-replace \
  --maintenance-id <audited-maintenance-request> \
  --original-operation-id mino-scout-a71b7a2cf3fa92a6 \
  --node-id e22615fbbb917111 \
  --expected-running-build 0.1.195-45a478742cd5 \
  --build-id 0.1.196-c45bcaf3ea0b --release-tag v0.1.196 \
  --interrupt-service
```

The helper authenticates the fixed release origin, checks payload length/digest/build,
requires matching installed runtime/browser and no schema migration, stages a candidate
and validates an exact old-bin backup before interrupting service. It uses the shared
installation lock and actual singleton run lock, rechecks the loaded identity before
interruption, and refuses a competing supervisor before any bin rename. It never calls
script execution, changes task/resource state or rewrites the old update receipt.

The distinct admin-maintenance receipt records interruption and unknown effects; it is
not a new ordinary update operation or a fake never-attempted receipt. Repeat calls return
the original maintenance receipt without restarting service or replaying interrupted work.
Unfinished receipts require investigation, not automatic replay. The verified old tree is
retained. A failed target startup restores the unchanged previous bin and verifies service
and registration. Restoration errors remain needs_operator with both trees retained.

The manifest's automatic_rollback flag is recorded but never changed. This explicit
administrator transaction's restoration from its own exact no-migration backup is not a
claim that the published online updater supports automatic rollback.

## Isolated evidence and release boundary

Run scripts/check_admin_maintenance.py with the official v0.1.196 manifest and Darwin app
archive. It uses real disposable child processes and the real fixed app payload, but a
fixture runtime adapter, not a real Scout/Nexus connection. Covered: old-to-target tree
switch, target registration failure restoring old tree, supervisor winning before lock,
repeat call no restart, parameter conflict, node identity and byte-exact preservation of
configuration, original history and an unsynced receipt.

This does not validate LocalRuntime against production, kill all descendant processes,
provide a Nexus administrator fence, or prove prior interrupted task outcomes. Unknown
resource effects remain quarantined and old record outboxes remain on disk. Production
use requires review of the process adapter and a built/reviewed external helper artifact;
no such artifact exists in the fixed 0.1.195 or 0.1.196 release. Do not invoke source files
against the live installation to bootstrap this capability. This patch is not yet a
production maintenance path, and no live service interruption was performed.

## Review hardening

All locks and status roots must equal the explicit canonical home; CLI binds HOME before
any process operation. Process snapshots include PID, creation time and OS executable;
the fresh pre-interruption token must equal the preparation token, and stop revalidates
it before terminate/kill. Registered success requires a newly started process generation
and a registration after that start, not merely the transaction timestamp.

`maintenance-replace --recover` explicitly restores only validated old/current/backup
directories. It is separate from ordinary repeated invocation, which never replays work.
Eight SIGKILL injections cover before/after both forward renames and both restoration
renames, including a missing bin; fresh-process recovery restores old service and repeated
recovery is idempotent. A supervisor retaining an intact old process is reported unchanged
with observed registration, never a fabricated restored/registered=True result.

`check_admin_macos_runtime.py` additionally uses the actual macOS LocalRuntime and an
isolated, unique temporary LaunchAgent. It verifies both target and fallback process
creation times and rejects forged generation/executable tokens without signaling the
live fixture. The fixture writes registration sidecars; this is not a real Nexus test.

## Fixed full-tree administrator replacement

The administrator helper additionally accepts an official combined package when runtime changes.
It verifies the entire archive against the fixed platform item, requires declared runtime/app
layer consistency and matching preserved browser, then stages both runtime and app in a cloned
complete bin. The same complete-bin backup, process generation guards, atomic renames and verified
restoration apply; this does not enable or declare ordinary updater automatic rollback.
`--archive` selects a pre-staged local official combined file but does not bypass manifest origin,
size, digest or installed identity checks. No source overlays enter the managed Scout installation;
only the external helper contains administrator tooling.
`check_admin_fulltree197.py` executes both actual frozen 196 and 197 identity commands in temporary
installations, exercises successful full runtime/app replacement and forced target verification
failure restoring 196. Registration in that fixture is simulated, not real Nexus.
