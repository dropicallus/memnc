#!/usr/bin/env bash
# Consolidation step (roadmap T5.7): finished per-task `mem-<task8>` branches
# become ONE reviewed PR on upstream.
#
# Lifecycle position: after coder harvest / revision publish (the worker pushes
# `mem-<task8>` and never merges — see docs/mesh-worktrees.md), before the
# human merges the PR into `main`. The shared checkout is treated read-only:
# all git surgery happens in a throwaway integration worktree under ROOT.
#
# usage: mesh-consolidate.sh [--dry-run] [--max N] [mem-<task8> ...]
#
# env:
#   REPO           repo checkout (default: current git toplevel)
#   ROOT           scratch dir for the integration worktree + ledger
#                  (default: $REPO/.worktrees/consolidation, gitignored)
#   REMOTE         landing remote (default: origin)
#   MAIN_REF       base ref to rebase onto (default: $REMOTE/main)
#   CONSOLIDATE_MAX  branch cap per batch (default: 8)
#   REPAIR_CMD     optional command run once on a conflicted rebase
#                  (the single coder conflict-repair attempt); without it a
#                  conflict parks the branch and the run exits non-zero
#
# exits non-zero when a branch could not be repaired or a gate is red.
set -euo pipefail

REPO=${REPO:-$(git rev-parse --show-toplevel 2>/dev/null || echo .)}
ROOT=${ROOT:-$REPO/.worktrees/consolidation}
REMOTE=${REMOTE:-origin}
MAIN_REF=${MAIN_REF:-$REMOTE/main}
MAX=${CONSOLIDATE_MAX:-8}
DRY=0
BRANCHES=()

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY=1 ;;
    --max) MAX=${2:?--max needs a number}; shift ;;
    -h|--help) sed -n '2,26p' "$0"; exit 0 ;;
    *) BRANCHES+=("$1") ;;
  esac
  shift
done

die() { echo "mesh-consolidate: $*" >&2; exit 1; }
[ -d "$REPO/.git" ] || [ -f "$REPO/.git" ] || die "not a git checkout: $REPO"
mkdir -p "$ROOT"

# --- single-flight lock -----------------------------------------------------
LOCK=$ROOT/consolidate.lock
exec 9>"$LOCK"
flock -n 9 || die "another consolidation run holds $LOCK"

# --- collect candidate branches ---------------------------------------------
LEDGER=$ROOT/landed.txt
touch "$LEDGER"
if [ ${#BRANCHES[@]} -eq 0 ]; then
  # oldest first; skip branches already merged into main or already landed
  mapfile -t BRANCHES < <(
    git -C "$REPO" for-each-ref --sort=committerdate --format='%(refname:short)' 'refs/heads/mem-*' |
      while read -r b; do
        grep -qxF "$b" "$LEDGER" && continue
        git -C "$REPO" merge-base --is-ancestor "$b" "$MAIN_REF" 2>/dev/null && continue
        echo "$b"
      done
  )
fi
[ ${#BRANCHES[@]} -gt $MAX ] && BRANCHES=("${BRANCHES[@]:0:$MAX}")
[ ${#BRANCHES[@]} -gt 0 ] || { echo "nothing to consolidate"; exit 0; }

git -C "$REPO" fetch "$REMOTE" --quiet 2>/dev/null || echo "warning: fetch $REMOTE failed; using local refs" >&2

BATCH="consolidate/$(date -u +%Y%m%d)-$(( $(wc -l < "$LEDGER") / 1000 + 1 ))"
echo "batch $BATCH: ${BRANCHES[*]}"
if [ "$DRY" = 1 ]; then
  echo "dry-run: would rebase onto $MAIN_REF, gate (ruff/ty/pytest), push and open one PR"
  exit 0
fi

# --- integration worktree ----------------------------------------------------
WT=$ROOT/integration
git -C "$REPO" worktree remove --force "$WT" 2>/dev/null || true
git -C "$REPO" worktree add -B "$BATCH" "$WT" "$MAIN_REF" >/dev/null

# --- gates -------------------------------------------------------------------
gate_fail=0
run_gates() {
  local t
  for t in ruff ty; do
    if command -v "$t" >/dev/null 2>&1; then
      ( cd "$WT" && "$t" check . ) || { echo "gate $t: RED" >&2; gate_fail=1; }
    else
      echo "gate $t: not installed, skipped"
    fi
  done
  if command -v pytest >/dev/null 2>&1; then
    ( cd "$WT" && pytest -x -q ) || { echo "gate pytest: RED" >&2; gate_fail=1; }
  else
    echo "gate pytest: not installed, skipped"
  fi
  return 0
}

# --- rebase each branch, one repair attempt, park on failure -----------------
rc=0
landed=()
blocked=()
PREV=$(git -C "$WT" rev-parse HEAD)
for b in "${BRANCHES[@]}"; do
  echo "== $b"
  if ! git -C "$WT" rebase "$b" >/dev/null 2>&1; then
    if [ -n "${REPAIR_CMD:-}" ]; then
      echo "   conflict: one repair attempt via REPAIR_CMD"
      ( cd "$WT" && $REPAIR_CMD ) && git -C "$WT" rebase --continue >/dev/null 2>&1 || true
    fi
    if [ -d "$WT/.git" ] && [ -f "$WT/.git/rebase-merge" -o -f "$WT/.git/rebase-apply" ]; then
      git -C "$WT" rebase --abort
      echo "   parked (BLOCKED): conflict not repaired" >&2
      blocked+=("$b"); rc=1; continue
    fi
  fi
  run_gates
  if [ "$gate_fail" = 1 ]; then
    git -C "$WT" reset --hard "$PREV" >/dev/null
    echo "   parked (BLOCKED): gate red" >&2
    blocked+=("$b"); rc=1; gate_fail=0; continue
  fi
  landed+=("$b")
  PREV=$(git -C "$WT" rev-parse HEAD)
done
