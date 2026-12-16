#!/usr/bin/env bash
# Install two independent systemd timers after their root-only URLs exist.
set -euo pipefail

case "${1:---check}" in
  --check|--apply) MODE="${1:---check}" ;;
  *) echo "usage: $0 [--check|--apply]" >&2; exit 2 ;;
esac
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../../.." && pwd)"
ENV_FILE="${INFRA2_HOST_GUARD_ENV:-/etc/infra2/host-guard.env}"
if [[ "${MODE}" == "--apply" && "${ENV_FILE}" != "/etc/infra2/host-guard.env" ]]; then
  echo "--apply must validate the same /etc/infra2/host-guard.env that systemd reads" >&2
  exit 1
fi

for script in disk_guardian.sh host_heartbeat.sh; do
  bash -n "${REPO_ROOT}/tools/${script}"
done
for script in docker_recover.sh configure_unattended_upgrades.sh; do
  bash -n "${SCRIPT_DIR}/${script}"
done
if [[ ! -f "${ENV_FILE}" ]]; then
  echo "missing root-only host guard environment file: ${ENV_FILE}" >&2
  exit 1
fi
if [[ "$(stat -c '%a:%u:%g' "${ENV_FILE}")" != "600:0:0" ]]; then
  echo "${ENV_FILE} must be root:root with mode 0600" >&2
  exit 1
fi
declare -A ping_urls=()
while IFS= read -r line || [[ -n "${line}" ]]; do
  if [[ "${line}" =~ ^[[:space:]]*(#|$) ]]; then continue; fi
  if [[ ! "${line}" =~ ^(HOST_HEARTBEAT_PING_URL|DISK_GUARDIAN_WARNING_PING_URL|DISK_GUARDIAN_PING_URL)=(https://hc-ping\.com/[A-Za-z0-9/_-]+)$ ]]; then
    echo "${ENV_FILE} accepts only literal Healthchecks.io URL assignments" >&2
    exit 1
  fi
  key="${BASH_REMATCH[1]}"
  if [[ -n "${ping_urls[${key}]+set}" ]]; then
    echo "${ENV_FILE} contains duplicate ${key}" >&2
    exit 1
  fi
  ping_urls["${key}"]="${BASH_REMATCH[2]}"
done < "${ENV_FILE}"
urls=("${ping_urls[HOST_HEARTBEAT_PING_URL]:-}" "${ping_urls[DISK_GUARDIAN_WARNING_PING_URL]:-}" "${ping_urls[DISK_GUARDIAN_PING_URL]:-}")
for url in "${urls[@]}"; do
  if [[ ! "${url}" =~ ^https://hc-ping\.com/[A-Za-z0-9/_-]+$ ]] || [[ "${url}" == *replace-with* ]]; then
    echo "host guard requires three real Healthchecks.io ping URLs" >&2
    exit 1
  fi
done
if [[ "${urls[0]}" == "${urls[1]}" || "${urls[0]}" == "${urls[2]}" || "${urls[1]}" == "${urls[2]}" ]]; then
  echo "host guard ping URLs must be distinct" >&2
  exit 1
fi
if [[ "${MODE}" == "--check" ]]; then
  echo "Host guard scripts and root-only environment file are ready"
  exit 0
fi
if [[ "${EUID}" -ne 0 ]]; then
  echo "--apply requires root" >&2
  exit 1
fi

mkdir -p /etc/infra2 /etc/systemd/system/docker.service.d
install -m 0755 "${REPO_ROOT}/tools/disk_guardian.sh" /usr/local/sbin/infra2-disk-guardian.sh
install -m 0755 "${REPO_ROOT}/tools/host_heartbeat.sh" /usr/local/sbin/infra2-host-heartbeat.sh
install -m 0755 "${SCRIPT_DIR}/docker_recover.sh" /usr/local/sbin/infra2-docker-recover.sh
install -m 0644 "${SCRIPT_DIR}/daemon.json" /etc/infra2/docker-daemon.fallback.json
for unit in infra2-disk-guardian.service infra2-disk-guardian.timer infra2-host-heartbeat.service infra2-host-heartbeat.timer infra2-docker-recover.service; do
  install -m 0644 "${SCRIPT_DIR}/${unit}" "/etc/systemd/system/${unit}"
done
install -m 0644 "${SCRIPT_DIR}/docker-service-onfailure.conf" /etc/systemd/system/docker.service.d/infra2-onfailure.conf
"${SCRIPT_DIR}/configure_unattended_upgrades.sh" --apply
systemctl daemon-reload
systemctl enable --now infra2-disk-guardian.timer infra2-host-heartbeat.timer
systemctl list-timers --no-pager infra2-disk-guardian.timer infra2-host-heartbeat.timer
