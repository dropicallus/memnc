# Worktrees: one per task, not one per lane

Every local worker container mounts the **same** host checkout at `/workspace`
(`${MEMNC_REPO_ROOT:-/home/frank/memnc}:/workspace` in `docker-compose.yml`).
That is intentional — the mesh transfers *file contents*, not working trees — so
the old layout with per-node worktrees (`/home/frank/memnc-work/node-a|b`,
branches `mesh/node-a|b`) was dropped. Those directories were stale copies left
behind by the abandoned lane design and have been removed; `scripts/mesh-worktree.sh`
only remains useful on a host that wants its own clone per mesh node.

## What happens per claim

`WORKTREE_REPO_ROOT=/workspace` plus `WORKTREE_SANDBOX=true` makes the worker
create a throwaway worktree for the task:

1. Under `WORKTREE_ROOT` (default in compose: `/workspace/.worktrees`, ignored by
   git) a throwaway directory is created and
   `git worktree add -b mem-<full task id> <root>/mtree-<rand>/mem-<task id> HEAD`
   runs. The shared root matters: every local container mounts the same
   `/workspace` but has its own `/tmp`, and `worktree prune` in one container
   would otherwise drop the admin record of a worktree another container is
   still using.
2. The harness runs with that directory as its repo root.
3. The worker harvests the changed files, commits on `mem-<full task id>`, and
   removes the worktree — **including the `mtree-*` wrapper**, which is owned by
   the worker because it created it.
4. On startup the worker runs `git worktree prune --expire=now`. A container
   restart that wiped a checkout would otherwise leave a dangling record for
   every in-flight task, and `git worktree list` would accumulate them forever.

## How code crosses nodes

Nothing is rsynced and no worktree is shipped. Each host has its own clone, so
git refs never leave the machine. What travels is the **changed file content** of
a task revision:

1. After a coder harvests, it publishes `{task_id, rev, files, meta}` as
   `task/<task_id>/rev-<nnnn>.json` into the NATS object store
   (`publish_artifacts`, capped at 8 MB per revision). `meta` carries the node
   name and the first 12 chars of the local commit — informational only.
2. Before any role reads the workspace, the worker calls `import_artifacts`:
   it fetches the newest revision and writes each file atomically into its own
   checkout at the same relative path (identical bytes are skipped, unsafe
   paths are rejected). Re-importing is idempotent.
3. The commit itself stays local. It exists on that node's branch, and only
   the hash is visible to the rest of the mesh; merging into `main` remains a
   manual step on whichever host holds the branch.

So: not worktrees, not commits — file contents over NATS, one revision at a
time. The practical consequence is that git history is per-host and the object
store is the only shared truth about *what the code looked like* for a task.

## Inspecting the current state

```bash
git worktree list                 # only main when idle; task worktrees while a coder runs
git branch --list 'mem-*'         # per-task branches; delete merged ones
scripts/mesh-worktree.sh list     # legacy lane helper (no-op here today)
```

Unmerged `mem-<task8>` branches belong to failed or abandoned tasks. They are
the only copy of that work, so keep them until the task is re-run or its diff
has been reviewed.

## Harness sandbox (`WORKTREE_SANDBOX`)

When the coder harness runs in a throwaway worktree, the layout note in the
prompt must name **that** directory, not `workspace_root`. The file is only
harvested from the worktree, so a model told "/workspace is the repo root"
writes into the shared mount and the step dies with
`ship-gate #116: coder reported no artifacts`. `_run_harness` therefore builds
the note after `WorktreeTask.open()`, with the checkout path.

## Consolidation

Finished `mem-<task8>` branches do not merge themselves. The consolidation
step (roadmap T5.7) sits **after coder harvest / revision publish** — the
worker pushes `mem-<task8>` and never merges — and **before the manual merge
into `main`**: it turns the collected branches into one reviewed PR on
upstream.

Run it from the host with `scripts/mesh-consolidate.sh`:

```bash
scripts/mesh-consolidate.sh --dry-run        # preview the next batch
scripts/mesh-consolidate.sh                  # collect all pending mem-* branches
scripts/mesh-consolidate.sh mem-<task8> ...  # or name the branches explicitly
```

- **Batch.** The script collects finished per-task branches (oldest first,
  cap `CONSOLIDATE_MAX`, default 8), skips anything already merged into
  `main` or already landed (ledger `.worktrees/consolidation/landed.txt`),
  and stacks them cherry-pick-style onto one branch
  `consolidate/<YYYYMMDD>-...` created from `origin/main`. Single-flight:
  a `flock` guard prevents a second run.
- **Gate.** After each branch lands on the integration branch, `ruff`,
  `ty` and `pytest -x -q` run in a throwaway worktree; a red gate parks the
  branch and exits non-zero. On a conflict there is exactly **one**
  coder-repair attempt (`REPAIR_CMD`); if it fails, the branch is parked
  `BLOCKED` and the run exits non-zero — other branches are unaffected.
- **One PR per batch.** The integration branch is pushed once and
  `gh pr create` opens a single PR against upstream (`gh` missing → the
  command prints base/head so the PR can be opened manually). The PR is
  reviewed with the critic **keep/drop/split** decision; drops are reported,
  never silently discarded. `main` stays branch-protected — only a human
  merges.
- **Shared truth stays NATS.** The object store remains the authority on
  *what the code looked like* per task revision; consolidation is about the
  git side (branches → one reviewed PR), and the shared `/workspace` mount is
  treated read-only — all git surgery happens in the throwaway worktree.

## Rules

- **One worktree per claim.** Never mount the same worktree into two coder
  containers; that reintroduces the race with extra steps.
- **Worktrees start at `HEAD`.** Uncommitted WIP on `main` is not in them; if a
  task must see WIP, commit it on `main` first (or cherry-pick into the lane).
- **`data/` and `secrets/` are shared** — a worktree never isolates state, only
  source files.
- Recreating a worker container while it runs a task kills that task (the E3
  failure mode). Switch mounts between claims, not mid-run.
