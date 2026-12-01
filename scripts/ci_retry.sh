#!/usr/bin/env bash
# Run one idempotent install command. Make at most 3 attempts (#2166).
#
# The release-asset CDN sometimes answers with an error page in place of the
# infra2-sdk wheel. uv then stops with "Encountered an unexpected header".
# The next attempt gets the wheel. Do not use this for a command that changes
# a remote system: a second attempt repeats the change.
#
# Usage: scripts/ci_retry.sh [--delay SECONDS] <command> [argument ...]
set -u

attempts=3
delay=5
usage() {
  echo "usage: scripts/ci_retry.sh [--delay SECONDS] <command> [argument ...]" >&2
  exit 2
}
if [ "${1:-}" = "--delay" ]; then
  # SECONDS is a whole number: the script uses it in shell arithmetic.
  case "${2:-}" in
    "" | *[!0-9]*) usage ;;
  esac
  delay=$((10#$2)) # base 10: a leading zero is not an octal number
  shift 2
fi
[ "$#" -gt 0 ] || usage

attempt=1
while true; do
  "$@" && exit 0
  status=$?
  if [ "$attempt" -ge "$attempts" ]; then
    echo "::error::attempt ${attempt} of ${attempts} failed with exit ${status}: $*" >&2
    exit "$status"
  fi
  echo "::warning::attempt ${attempt} of ${attempts} failed with exit ${status}; the next attempt starts in $((attempt * delay)) s: $*" >&2
  sleep $((attempt * delay))
  attempt=$((attempt + 1))
  # pip keeps an HTTP cache. A later attempt must not read a cached error page.
  export PIP_NO_CACHE_DIR=1
done
