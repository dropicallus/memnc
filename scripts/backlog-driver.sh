#!/usr/bin/env bash
# Backlog driver daemon launcher (ExecStart for the systemd user unit).
# Loop: claim one backlog entry -> submit claimable to the mesh -> watch
# the JetStream task events -> mark done/failed; sleeps when idle.
#
# Rules encoded here (see docs/roadmap.md 14.15):
# - never `source` .env (unquoted values with spaces abort the shell);
#   extract single vars with the plain-match awk pattern instead.
# - host-side clients need a loopback URL; the .env NATS_URL carries the
#   compose-internal hostname (`nats`), which does not resolve on the host.
# - never export an empty NATS_TOKEN (Authorization Violation looks like
#   wrong credentials); only export when non-empty.
# - strip PYTHONPATH: a leaked value from another env shadows the venv's
#   site-packages and produces misleading import errors.
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
MESHCTL="$REPO/.venv/bin/meshctl"

export NATS_URL="${NATS_URL:-nats://127.0.0.1:4222}"
# T11.12/T11.13: the shared NATS token is gone. Transport identity is the
# per-node NKey seed; Settings aborts on a leftover NATS_TOKEN, and .env still
# carries the retired key for compose, so drop it from the driver environment.
unset NATS_TOKEN

# H4: NKey mode — the server rejects the legacy shared token
# ('Authorization Violation'), which is what caused the intermittent
# `nats: no keys found` driver error. The driver acts as the operator
# identity (may publish mesh.task.submit, subscribe mesh.task.*.events).
if [ -z "${NATS_NKEYS_SEED:-}" ] && [ -f "$REPO/secrets/operator.nk" ]; then
  export NATS_NKEYS_SEED="$REPO/secrets/operator.nk"
fi

# Nightly bench gate (roadmap T3.8 / §14.15.9): opt-in via MEMNC_BENCH_NIGHTLY=1.
# Default is OFF so nightly driver runs stay cheap; when enabled, `backlog-run`
# seeds the bench entry hard-tier-only (prompt pins --tiers hard --reps 1), so
# no extra GPU cost beyond one hard-tier pass. Env var wins; otherwise fall
# back to the plain-match awk extraction from .env (never source .env).
bench_nightly="${MEMNC_BENCH_NIGHTLY:-}"
if [ -z "$bench_nightly" ] && [ -f "$REPO/.env" ]; then
  bench_nightly="$(awk -F= -v k=MEMNC_BENCH_NIGHTLY '$1 == k {sub(/^[^=]*=/,""); gsub(/^"|"$/,""); print; exit}' "$REPO/.env")"
fi
export MEMNC_BENCH_NIGHTLY="${bench_nightly:-0}"

exec env -u PYTHONPATH "$MESHCTL" backlog-run
