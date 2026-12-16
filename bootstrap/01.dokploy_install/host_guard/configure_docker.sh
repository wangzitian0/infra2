#!/usr/bin/env bash
# Validate and install infra2's Docker defaults for Swarm-compatible log rotation.
set -euo pipefail

case "${1:---check}" in
  --check|--apply) MODE="${1:---check}" ;;
  *) echo "usage: $0 [--check|--apply]" >&2; exit 2 ;;
esac
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET="${INFRA2_DAEMON_JSON:-/etc/docker/daemon.json}"
CANDIDATE="$(mktemp)"
trap 'rm -f "${CANDIDATE}"' EXIT

python3 - "${TARGET}" "${SCRIPT_DIR}/daemon.json" "${CANDIDATE}" <<'PY'
import json
import pathlib
import sys

# Keys incompatible with Docker Swarm mode (dockerd aborts cold boot on reboot, #2478).
FORBIDDEN_SWARM_KEYS = frozenset({"live-restore", "cluster-store", "cluster-advertise"})

target, desired_path, output = map(pathlib.Path, sys.argv[1:])
current = json.loads(target.read_text()) if target.exists() else {}
if not isinstance(current, dict):
    raise SystemExit("existing Docker daemon config must be a JSON object")
desired = json.loads(desired_path.read_text())
if not isinstance(desired, dict):
    raise SystemExit("desired Docker daemon config must be a JSON object")
bad_desired = sorted(FORBIDDEN_SWARM_KEYS & set(desired))
if bad_desired:
    raise SystemExit(
        f"desired daemon.json declares Swarm-incompatible key(s): {', '.join(bad_desired)}"
    )
if current.get("log-driver", "json-file") != "json-file":
    raise SystemExit("existing Docker log driver is not json-file; manual review required")
opts = current.get("log-opts", {})
if not isinstance(opts, dict):
    raise SystemExit("existing Docker log-opts must be a JSON object")
current["log-opts"] = {**opts, **desired["log-opts"]}
current["log-driver"] = desired["log-driver"]
# Dokploy runs Docker Swarm mode, where `--live-restore` aborts dockerd startup on reboot.
for forbidden in FORBIDDEN_SWARM_KEYS:
    current.pop(forbidden, None)
output.write_text(json.dumps(current, indent=2, sort_keys=True) + "\n")
PY

dockerd --validate --config-file "${CANDIDATE}"
if [[ "${MODE}" == "--check" ]]; then
  echo "Docker daemon candidate validated; no host settings changed"
  exit 0
fi

if [[ "${EUID}" -ne 0 ]]; then
  echo "--apply requires root" >&2
  exit 1
fi
BACKUP=""
if [[ -f "${TARGET}" ]]; then
  BACKUP="${TARGET}.infra2-backup-$(date -u +%Y%m%dT%H%M%SZ)"
  cp -p "${TARGET}" "${BACKUP}"
fi
_apply_docker_config() {
  if systemctl is-active --quiet docker; then
    systemctl reload docker
  else
    systemctl reset-failed docker.socket docker.service 2>/dev/null || true
    systemctl start docker
  fi
}

mkdir -p "$(dirname "${TARGET}")"
install -m 0644 "${CANDIDATE}" "${TARGET}"
if ! _apply_docker_config || [[ "$(docker info --format '{{.LiveRestoreEnabled}}')" != "false" ]]; then
  echo "Docker apply or non-live-restore Swarm check failed; restoring prior config" >&2
  systemctl reset-failed docker.socket docker.service 2>/dev/null || true
  if [[ -n "${BACKUP}" ]]; then
    cp -p "${BACKUP}" "${TARGET}"
  else
    rm -f "${TARGET}"
  fi
  _apply_docker_config || true
  exit 1
fi
install -m 0644 "${CANDIDATE}" "${TARGET}.infra2-last-good"
echo "Docker daemon applied; live-restore is disabled (Swarm-safe). New-container log limits require a separate creation probe."
