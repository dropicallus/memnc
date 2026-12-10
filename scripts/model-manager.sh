#!/usr/bin/env bash
# model_manager daemon launcher (ExecStart for the systemd user unit, T8).
# Runs `python -m memnc.model_manager` on one node: health publishing loop
# plus intent server (load/unload/drain/ensure) via the llauncher MCP.
#
# Subcommands:
#   (none)   run the daemon (unchanged default; ExecStart compatibility)
#   check-models
#            machine check: for each configured node, diff the advertised
#            model names against the models the node's backend actually
#            reports (GET <base>/api/tags, or `ollama list` when the base
#            URL is local). Prints `MISMATCH node=<n> advertised=<m>
#            backend=<url>` per unservable model and exits 1; exits 0 when
#            every advertised model is served. Operators/CI can run this
#            standalone instead of relying on review.
#
# Rules encoded here (same as backlog-driver.sh):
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

nats_token="$(awk -F= -v k=NATS_TOKEN '$1 == k {sub(/^[^=]*=/,""); gsub(/^"|"$/,""); print; exit}' "$REPO/.env")"
export NATS_URL="${NATS_URL:-nats://127.0.0.1:4222}"
if [ -n "$nats_token" ]; then
  export NATS_TOKEN="$nats_token"
fi
# NKey seed: the node's transport identity (T8). Default: this host's gpu
# identity; override per node with MEMNC_NKEYS_SEED.
export NATS_NKEYS_SEED="${MEMNC_NKEYS_SEED:-$REPO/secrets/$(hostname)-gpu.nk}"
export NODE_NAME="${MEMNC_NODE_NAME:-$(hostname)-gpu}"
# Host-side process: container URL (host.docker.internal) is unreachable from
# the host; loopback always works here. MEMNC_INFERENCE_BASE_URL overrides.
export INFERENCE_BASE_URL="${MEMNC_INFERENCE_BASE_URL:-http://127.0.0.1:11434}"

# --- check-models: advertised vs backend-reported models -------------------
#
# Advertised model names (assumption, stated per plan): the same per-node
# config the roster publisher reads — Settings.model_planner/model_coder/
# model_critic, i.e. the MODEL_PLANNER / MODEL_CODER / MODEL_CRITIC entries
# in .env (pydantic Settings is case-insensitive). There is no dedicated
# MEMNC_ADVERTISED_MODELS var in this repo, so we derive the advertised set
# from those three role models.
#
# Backend truth: GET <base>/api/tags (the same endpoint worker.fetch_disk_models
# uses). When the base URL points at this host (127.0.0.1/localhost), prefer
# `ollama list` if the binary exists — that is the on-node truth; otherwise
# fall back to the HTTP call. Parsing is awk/grep only (no jq dependency).

# Extract one var from .env with the plain-match awk pattern (never source it).
env_var() {
  awk -F= -v k="$1" '$1 == k {sub(/^[^=]*=/,""); gsub(/^"|"$/,""); print; exit}' "$REPO/.env" 2>/dev/null || true
}

# Print the models the backend at $1 can serve, one per line.
backend_models() {
  local base="$1" host part
  host="${base#*://}"; host="${host%%/*}"
  case "$host" in
    127.0.0.1|localhost|::1)
      if command -v ollama >/dev/null 2>&1; then
        # `ollama list` columns: NAME ID SIZE MODIFIED — take column 1, skip header.
        ollama list 2>/dev/null | awk 'NR>1 && NF {print $1}'
        return 0
      fi
      ;;
  esac
  part="$(curl -s --max-time 5 "${base%/}/api/tags" 2>/dev/null || true)"
  [ -n "$part" ] || return 0
  printf '%s\n' "$part" \
    | grep -o '"name"[[:space:]]*:[[:space:]]*"[^"]*"' \
    | sed 's/.*:[[:space:]]*"//; s/"$//'
}

check_models() {
  local advertised models planner_base critic_base node base m rc=0
  advertised="$(env_var MODEL_PLANNER) $(env_var MODEL_CODER) $(env_var MODEL_CRITIC)"
  advertised="${advertised//,/ }"
  advertised="$(printf '%s\n' $advertised | awk 'NF' | sort -u)"
  if [ -z "$advertised" ]; then
    echo "check-models: no advertised models configured (MODEL_PLANNER/MODEL_CODER/MODEL_CRITIC); nothing to check"
    return 0
  fi
  # Per-role backend overrides (present in this deployment's .env); default
  # to the node's own INFERENCE_BASE_URL.
  planner_base="$(env_var PLANNER_INFERENCE_BASE_URL)"
  critic_base="$(env_var CRITIC_INFERENCE_BASE_URL)"
  node="${NODE_NAME:-$(hostname)-gpu}"

  # Node 1: this node's own backend serves the role models it advertises.
  for m in $advertised; do
    if ! backend_models "$INFERENCE_BASE_URL" | grep -Fxq -- "$m"; then
      echo "MISMATCH node=$node advertised=$m backend=$INFERENCE_BASE_URL"
      rc=1
    fi
  done
  # Node 2 (optional): a separately-addressed planner backend, when configured.
  if [ -n "$planner_base" ] && [ "$planner_base" != "$INFERENCE_BASE_URL" ]; then
    for m in $advertised; do
      if ! backend_models "$planner_base" | grep -Fxq -- "$m"; then
        echo "MISMATCH node=${node}-planner advertised=$m backend=$planner_base"
        rc=1
      fi
    done
  fi
  # Node 3 (optional): a separately-addressed critic backend, when configured.
  if [ -n "$critic_base" ] && [ "$critic_base" != "$INFERENCE_BASE_URL" ] && [ "$critic_base" != "$planner_base" ]; then
    for m in $advertised; do
      if ! backend_models "$critic_base" | grep -Fxq -- "$m"; then
        echo "MISMATCH node=${node}-critic advertised=$m backend=$critic_base"
        rc=1
      fi
    done
  fi
  if [ "$rc" -eq 0 ]; then
    echo "check-models: OK (all advertised models served)"
  fi
  return "$rc"
}

case "${1:-run}" in
  check-models)
    check_models
    ;;
  run)
    exec env -u PYTHONPATH "$REPO/.venv/bin/python" -m memnc.model_manager
    ;;
  *)
    echo "usage: $0 [check-models]" >&2
    exit 2
    ;;
esac