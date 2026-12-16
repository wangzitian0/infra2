#!/usr/bin/env bash
# Auto-recover docker.service on Swarm cold-boot config failure (#2478, #2486).
set -euo pipefail

case "${1:---recover}" in
  --check|--recover) MODE="${1:---recover}" ;;
  *) echo "usage: $0 [--check|--recover]" >&2; exit 2 ;;
esac

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET="${INFRA2_DAEMON_JSON:-/etc/docker/daemon.json}"
LAST_GOOD="${TARGET}.infra2-last-good"
HOST_GUARD_ENV="${INFRA2_HOST_GUARD_ENV:-/etc/infra2/host-guard.env}"
FALLBACK_CANDIDATES=(
  "${INFRA2_FALLBACK_DAEMON_JSON:-}"
  "${SCRIPT_DIR}/daemon.json"
  "/etc/infra2/docker-daemon.fallback.json"
)

FALLBACK=""
for candidate in "${FALLBACK_CANDIDATES[@]}"; do
  if [[ -n "${candidate}" && -f "${candidate}" ]]; then
    FALLBACK="${candidate}"
    break
  fi
done
if [[ -z "${FALLBACK}" ]]; then
  echo "docker_recover: no fallback daemon.json found" >&2
  exit 1
fi

_sanitize_json() {
  local src="$1"
  local dst="$2"
  python3 - "${src}" "${dst}" <<'PY'
import json
import pathlib
import sys

FORBIDDEN_SWARM_KEYS = frozenset({"live-restore", "cluster-store", "cluster-advertise"})
src, dst = map(pathlib.Path, sys.argv[1:])
data = json.loads(src.read_text(encoding="utf-8"))
if not isinstance(data, dict):
    raise SystemExit(f"daemon config {src} must be a JSON object")
for key in FORBIDDEN_SWARM_KEYS:
    data.pop(key, None)
dst.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
PY
}

_configs_equal() {
  local lhs="$1"
  local rhs="$2"
  python3 - "${lhs}" "${rhs}" <<'PY'
import json
import pathlib
import sys

lhs, rhs = map(pathlib.Path, sys.argv[1:])
try:
    a = json.loads(lhs.read_text(encoding="utf-8"))
    b = json.loads(rhs.read_text(encoding="utf-8"))
except (OSError, ValueError):
    raise SystemExit(1)
raise SystemExit(0 if a == b else 1)
PY
}

_notify_external_fail() {
  if [[ ! -r "${HOST_GUARD_ENV}" ]]; then
    return 0
  fi
  local line url=""
  while IFS= read -r line || [[ -n "${line}" ]]; do
    if [[ "${line}" =~ ^[[:space:]]*(#|$) ]]; then
      continue
    fi
    if [[ "${line}" =~ ^HOST_HEARTBEAT_PING_URL=(https://hc-ping\.com/[A-Za-z0-9/_-]+)$ ]]; then
      url="${BASH_REMATCH[1]}"
      break
    fi
  done < "${HOST_GUARD_ENV}"
  if [[ -n "${url}" ]]; then
    curl --fail --silent --connect-timeout 3 --max-time 8 \
      --output /dev/null "${url}/fail" 2>/dev/null || true
  fi
}

CANDIDATE="$(mktemp)"
trap 'rm -f "${CANDIDATE}"' EXIT

SOURCE_JSON="${FALLBACK}"
if [[ -f "${LAST_GOOD}" ]] \
  && _sanitize_json "${LAST_GOOD}" "${CANDIDATE}" 2>/dev/null \
  && dockerd --validate --config-file "${CANDIDATE}" >/dev/null 2>&1; then
  SOURCE_JSON="${LAST_GOOD}"
else
  _sanitize_json "${FALLBACK}" "${CANDIDATE}"
  dockerd --validate --config-file "${CANDIDATE}"
fi

if [[ "${MODE}" == "--check" ]]; then
  echo "docker_recover validated fallback config (${SOURCE_JSON}); no host changes"
  exit 0
fi

if [[ "${TARGET}" == "/etc/docker/daemon.json" && "${EUID}" -ne 0 ]]; then
  echo "docker_recover --recover on ${TARGET} requires root" >&2
  exit 1
fi

if [[ -f "${TARGET}" ]] && _configs_equal "${TARGET}" "${CANDIDATE}"; then
  # Break infinite OnFailure= restart loops when failure is caused by disk/storage rather than daemon.json.
  _notify_external_fail
  echo "docker_recover: ${TARGET} already matches recovered Swarm-safe config; halting retry loop" >&2
  exit 1
fi

mkdir -p "$(dirname "${TARGET}")"
if [[ -f "${TARGET}" ]]; then
  FAILED_COPY="${TARGET}.failed-$(date -u +%Y%m%dT%H%M%SZ)"
  cp -p "${TARGET}" "${FAILED_COPY}"
  chmod 0644 "${FAILED_COPY}" || true
fi
install -m 0644 "${CANDIDATE}" "${TARGET}"
systemctl reset-failed docker.socket docker.service 2>/dev/null || true
if ! systemctl start docker.service || ! systemctl is-active --quiet docker; then
  _notify_external_fail
  echo "docker_recover: docker.service failed to start even after config recovery" >&2
  exit 1
fi
if [[ "$(docker info --format '{{.LiveRestoreEnabled}}')" != "false" ]]; then
  _notify_external_fail
  echo "docker_recover: recovered dockerd still reports LiveRestoreEnabled != false" >&2
  exit 1
fi
_notify_external_fail
echo "docker_recover: quarantined bad daemon.json and restarted docker.service cleanly"
