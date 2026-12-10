#!/usr/bin/env bash
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
image="mino-wave2-systemd-gate:run-$$"
container=""
cleanup() {
  if [[ -n "$container" ]]; then docker rm --force "$container" >/dev/null; fi
  docker image rm "$image" >/dev/null || true
}
trap cleanup EXIT
docker build --quiet -t "$image" - <<'DOCKER'
FROM debian:bookworm-slim
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends systemd dbus python3 python3-psutil
DOCKER
# The private cgroup mount must be remountable under the runner Docker profile.
container=$(docker run --detach --network=none --cgroupns=private --cap-add=SYS_ADMIN --security-opt apparmor=unconfined --tmpfs /run \
  -v "$root/mino_scout:/src/mino_scout:ro" -v "$root/scripts:/src/scripts:ro" -w /src "$image" \
  sh -ec 'mount -o remount,rw /sys/fs/cgroup; exec /lib/systemd/systemd --system --unit=basic.target')
for _ in {1..20}; do
  if docker exec "$container" systemctl show-environment >/dev/null 2>&1; then
    docker exec -e TMPDIR=/var/tmp "$container" python3 scripts/check_managed_crash_rollback.py
    exit
  fi
  if [[ $(docker inspect -f '{{.State.Running}}' "$container") != true ]]; then break; fi
  sleep .5
done
docker logs "$container" >&2
echo "Disposable systemd did not start" >&2
exit 1
