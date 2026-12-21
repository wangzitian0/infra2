#!/usr/bin/env bash
# Install the host and container pressure reader as a systemd service (no root-only secrets needed).
set -euo pipefail

case "${1:---check}" in
  --check|--apply) MODE="${1:---check}" ;;
  *) echo "usage: $0 [--check|--apply]" >&2; exit 2 ;;
esac
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../../.." && pwd)"
READER="${REPO_ROOT}/tools/host_pressure_metrics.py"

python3 -m py_compile "${READER}"
# One read of every source, nothing sent: the six Postgres containers must be readable.
output="$(python3 "${READER}" --print 2>&1 >/dev/null || true)"
if [[ "${output}" == *"not-running"* || "${output}" == *"postgres"*":io"* || "${output}" == *"postgres"*":memory"* ]]; then
  echo "host pressure reader cannot read a Postgres container: ${output}" >&2
  exit 1
fi
if ! python3 "${READER}" --print 2>/dev/null | python3 -c 'import json,sys; d=json.load(sys.stdin); sys.exit(0 if d["resourceMetrics"] else 1)'; then
  echo "host pressure reader produced no metric" >&2
  exit 1
fi
if [[ "${MODE}" == "--check" ]]; then
  echo "Host pressure reader can read the host and the Postgres containers"
  exit 0
fi
if [[ "${EUID}" -ne 0 ]]; then
  echo "--apply requires root" >&2
  exit 1
fi

install -m 0755 "${READER}" /usr/local/sbin/infra2-host-pressure-metrics.py
install -m 0644 "${SCRIPT_DIR}/infra2-host-pressure.service" /etc/systemd/system/infra2-host-pressure.service
systemctl daemon-reload
systemctl enable --now infra2-host-pressure.service
systemctl is-active infra2-host-pressure.service
