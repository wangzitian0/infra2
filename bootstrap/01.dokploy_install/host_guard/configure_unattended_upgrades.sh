#!/usr/bin/env bash
# Prevent unattended-upgrades from triggering unscheduled host reboots on single-VPS nodes (#2486).
set -euo pipefail

case "${1:---check}" in
  --check|--apply) MODE="${1:---check}" ;;
  *) echo "usage: $0 [--check|--apply]" >&2; exit 2 ;;
esac

CONF="${INFRA2_APT_NORESTART_CONF:-/etc/apt/apt.conf.d/52infra2-unattended-reboot}"
EXPECTED='Unattended-Upgrade::Automatic-Reboot "false";'

if [[ "${MODE}" == "--check" ]]; then
  if [[ -f "${CONF}" ]] && grep -Fxq "${EXPECTED}" "${CONF}"; then
    echo "unattended-upgrades auto-reboot guard present at ${CONF}"
    exit 0
  fi
  echo "missing or drifted ${CONF}; expected ${EXPECTED}" >&2
  exit 1
fi

if [[ "${CONF}" == /etc/* && "${EUID}" -ne 0 ]]; then
  echo "--apply on ${CONF} requires root" >&2
  exit 1
fi

mkdir -p "$(dirname "${CONF}")"
printf '%s\n' "${EXPECTED}" > "${CONF}"
chmod 0644 "${CONF}"
echo "wrote ${CONF} disabling unattended automatic reboot"
