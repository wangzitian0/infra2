#!/usr/bin/env bash
set -euo pipefail

# Remote IaC Runner bootstrap deploy and public /health wait loop.
# Called by reconcile-iac-inputs.yml (Wave 0); shared with deploy.yml (bootstrap) separately.

key_path="${INFRA2_WATCHDOG_SSH_KEY_PATH:-}"
if [[ -z "$key_path" && -z "${INFRA2_WATCHDOG_SSH_PRIVATE_KEY:-}" ]]; then
  echo "::error::INFRA2_WATCHDOG_SSH_KEY_PATH or INFRA2_WATCHDOG_SSH_PRIVATE_KEY is required."
  exit 1
fi
if [[ -z "${INFRA2_WATCHDOG_SSH_HOST:-}" ]]; then
  echo "::error::INFRA2_WATCHDOG_SSH_HOST is required."
  exit 1
fi
if [[ -z "${INFRA2_WATCHDOG_SSH_USER:-}" ]]; then
  echo "::error::INFRA2_WATCHDOG_SSH_USER is required."
  exit 1
fi
if [[ -z "${INFRA2_DEPLOY_SHA:-}" ]]; then
  echo "::error::INFRA2_DEPLOY_SHA is required."
  exit 1
fi
if [[ -z "${IAC_RUNNER_URL:-}" ]]; then
  echo "::error::IAC_RUNNER_URL is required."
  exit 1
fi

if [[ -z "$key_path" ]]; then
  install -m 700 -d ~/.ssh
  key_path="$HOME/.ssh/infra2_bootstrap"
  printf '%s\n' "$INFRA2_WATCHDOG_SSH_PRIVATE_KEY" > "$key_path"
  chmod 600 "$key_path"
fi

ssh_port_args=()
if [[ -n "${INFRA2_WATCHDOG_SSH_PORT:-}" ]]; then
  ssh_port_args=(-p "$INFRA2_WATCHDOG_SSH_PORT")
fi

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
remote_env="INFRA2_DEPLOY_SHA='${INFRA2_DEPLOY_SHA}'"
if [[ -n "${IAC_RUNNER_TARGET_ENV:-}" ]]; then
  remote_env="${remote_env} IAC_RUNNER_TARGET_ENV='${IAC_RUNNER_TARGET_ENV}'"
fi
if [[ -n "${RUNNER_INPUT_SHA256:-}" ]]; then
  remote_env="${remote_env} RUNNER_INPUT_SHA256='${RUNNER_INPUT_SHA256}'"
fi
# The 1Password vault id has one source: OP_VAULT_ID in common/security/backends.py.
# Read it as text: this job has no Python environment with the package's dependencies.
backends_file="${repo_root}/common/security/backends.py"
if [[ -f "$backends_file" ]]; then
  op_vault_id="$(sed -n 's/^OP_VAULT_ID = "\([a-z0-9]\{26\}\)"$/\1/p' "$backends_file")"
  if [[ -z "$op_vault_id" ]]; then
    echo "OP_VAULT_ID not found in common/security/backends.py" >&2
    exit 1
  fi
  remote_env="${remote_env} INFRA2_OP_VAULT_ID='${op_vault_id}'"
fi
policy_file="${repo_root}/bootstrap/06.iac_runner/vault-policy.hcl"
if [[ -f "$policy_file" ]]; then
  policy_b64="$(base64 < "$policy_file" | tr -d '\n')"
  remote_env="${remote_env} IAC_RUNNER_VAULT_POLICY_B64='${policy_b64}'"
fi

ssh \
  -i "$key_path" \
  "${ssh_port_args[@]}" \
  -o StrictHostKeyChecking=no \
  -o UserKnownHostsFile=/dev/null \
  "${INFRA2_WATCHDOG_SSH_USER}@${INFRA2_WATCHDOG_SSH_HOST}" \
  "${remote_env} bash -s" \
  < "${repo_root}/scripts/deploy_iac_runner_bootstrap.sh"

echo "Check IaC Runner health..."
health_url="${IAC_RUNNER_URL%/}/health"
body="$(mktemp)"
last_status=""
healthy="false"
for attempt in $(seq 1 12); do
  : > "$body"
  status="$(curl -sS -o "$body" -w "%{http_code}" \
    --connect-timeout 10 \
    --max-time 20 \
    "$health_url" || true)"
  last_status="$status"
  echo "IaC Runner public health attempt ${attempt}/12: url=$health_url status=$status"
  if [[ -s "$body" ]]; then
    sed 's/^/  /' "$body" || true
  else
    echo "  <empty body>"
  fi
  if [[ "$status" == "200" ]]; then
    rm -f "$body"
    healthy="true"
    break
  fi
  sleep 10
done
if [[ "$healthy" != "true" ]]; then
  rm -f "$body"
  echo "::error::IaC Runner public health stayed unhealthy after 12 attempts. Last HTTP status: $last_status. Check Traefik/Dokploy routing, Cloudflare propagation, Vault AppRole (VAULT_ROLE_ID/VAULT_SECRET_ID), and iac-runner container health."
  exit 1
fi
