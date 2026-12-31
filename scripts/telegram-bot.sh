#!/usr/bin/env bash
# Telegram observer daemon launcher (ExecStart for memnc-telegram.service).
#
# Host-side observer: mirrors task events to the operator chat and handles the
# interactive branch-cap escalation cards (numbered buttons + free text).
#
# Rules encoded here (same constraints as backlog-driver.sh):
# - never `source` .env (unquoted values with spaces abort the shell);
#   extract single vars with the plain-match awk pattern instead.
# - host-side clients need a loopback URL; the .env NATS_URL carries the
#   compose-internal hostname (`nats`), which does not resolve on the host.
# - never export an empty NATS_TOKEN (Authorization Violation looks like
#   wrong credentials); the shared token is retired, Settings aborts on it.
# - strip PYTHONPATH: a leaked value from another env shadows the venv's
#   site-packages and produces misleading import errors.
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
LAUNCHER="$REPO/.venv/bin/memnc-telegram"

export NATS_URL="${NATS_URL:-nats://127.0.0.1:4222}"
unset NATS_TOKEN

# Per-node NKey identity: the telegram node role may subscribe mesh.task.>
# and mesh.control.branch_cap (see scripts/gen_nkeys.py).
if [ -z "${NATS_NKEYS_SEED:-}" ] && [ -f "$REPO/secrets/node-a-telegram.nk" ]; then
  export NATS_NKEYS_SEED="$REPO/secrets/node-a-telegram.nk"
fi
export NODE_NAME="${NODE_NAME:-node-a-telegram}"

# Pull only the Telegram knobs out of .env; never source the file.
for key in TELEGRAM_BOT_TOKEN TELEGRAM_ALLOW TELEGRAM_ALLOW_USERS TELEGRAM_POLL_S; do
  if [ -z "${!key:-}" ] && [ -f "$REPO/.env" ]; then
    val="$(awk -F= -v k="$key" '$1 == k {sub(/^[^=]*=/,""); gsub(/^"|"$/,""); print; exit}' "$REPO/.env")"
    if [ -n "$val" ]; then
      export "$key=$val"
    fi
  fi
done

exec env -u PYTHONPATH "$LAUNCHER"
