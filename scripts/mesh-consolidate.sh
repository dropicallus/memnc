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
git -C "$REPO" rev-parse --verify --quiet "$MAIN_REF" >/dev/null || die "base ref $MAIN_REF not found (set MAIN_REF or fetch $REMOTE)"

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

# --- stack each branch onto the integration branch --------------------------
# Stacking primitive: cherry-pick the branch's commits that are ahead of
# $MAIN_REF onto the consolidation branch (which starts at $MAIN_REF). That
# puts each mem-* branch's changes on top of main and on top of the previous
# branch, without checking out the mem-* branch itself.
rc=0
landed=()
blocked=()
PREV=$(git -C "$WT" rev-parse HEAD)
for b in "${BRANCHES[@]}"; do
  echo "== $b"
  mapfile -t commits < <(git -C "$REPO" rev-list --reverse "$MAIN_REF..$b" 2>/dev/null)
  if [ ${#commits[@]} -eq 0 ]; then
    echo "   skipped: no commits ahead of $MAIN_REF"
    continue
  fi
  if ! git -C "$WT" cherry-pick -x "${commits[@]}" >/dev/null 2>&1; then
    if [ -n "${REPAIR_CMD:-}" ]; then
      echo "   conflict: one repair attempt via REPAIR_CMD"
      ( cd "$WT" && $REPAIR_CMD ) && git -C "$WT" cherry-pick --continue >/dev/null 2>&1 || true
    fi
    if git -C "$WT" rev-parse -q --verify CHERRY_PICK_HEAD >/dev/null 2>&1; then
      git -C "$WT" cherry-pick --abort >/dev/null 2>&1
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

# --- publish: one branch, one PR, ledger, cleanup -----------------------------
if [ ${#landed[@]} -gt 0 ]; then
  if git -C "$WT" push -u "$REMOTE" "$BATCH" >/dev/null 2>&1; then
    base=${MAIN_REF#"$REMOTE"/}
    if command -v gh >/dev/null 2>&1; then
      gh pr create --repo "$(git -C "$REPO" remote get-url "$REMOTE" 2>/dev/null || echo "")" \
        --base "$base" --head "$BATCH" \
        --title "consolidation: ${#landed[@]} mem-* branch(es)" \
        --body "Single-flight consolidation of: ${landed[*]}. Gates: ruff/ty/pytest. Critic keep/drop/split applies to this PR review; main stays branch-protected." \
        || { echo "gh pr create failed; open the PR manually: base $base, head $BATCH" >&2; rc=1; }
    else
      echo "gh not found: open one PR manually — base $base, head $BATCH (one PR per batch)" >&2
    fi
    for b in "${landed[@]}"; do echo "$b" >> "$LEDGER"; done
    git -C "$REPO" worktree remove --force "$WT" >/dev/null 2>&1 || true
  else
    echo "push $BATCH failed; keeping worktree $WT for retry" >&2
    rc=1
  fi
fi

if [ ${#blocked[@]} -gt 0 ]; then
  echo "blocked branches (parked, retry after repair): ${blocked[*]}" >&2
fi
exit $rc
