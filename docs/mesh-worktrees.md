# Per-node worktrees (coder isolation)

node-a and node-b run on the same host, so before this change both coder lanes
wrote into the same `/workspace` (`memnc/workspace`, an untracked copy of the
tree). Two lanes editing one file is a silent data race: the second writer wins,
the first lane's task still reports success.

Now every node owns a branch and a worktree:

| node | worktree | branch | mounted at |
|---|---|---|---|
| node-a | `/home/frank/memnc-work/node-a` | `mesh/node-a` | `/workspace` in `worker-{planner,coder,critic}` |
| node-b | `/home/frank/memnc-work/node-b` | `mesh/node-b` | `/workspace` in `worker-*-b` |
| node-c (180) | `~/memnc` clone | `mesh/node-c` | its own `./workspace` |

`data/` stays shared (one backlog/KV mirror) and `~/ai_models` is still mounted
read-only over `/workspace/ai_models`.

## How code crosses nodes

Nothing is rsynced and no worktree is shipped. Each host has its own clone plus
one worktree per lane, so git refs never leave the machine. What travels is the
**changed file content** of a task revision:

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

## Day-to-day

```bash
scripts/mesh-worktree.sh list      # worktrees + branches
scripts/mesh-worktree.sh status    # uncommitted work per lane
scripts/mesh-worktree.sh diff      # diffstat per lane
scripts/mesh-worktree.sh merge     # merge mesh/node-a and mesh/node-b into main
scripts/mesh-worktree.sh create node-x
```

The lanes never merge themselves: a coder writes and (optionally) commits on its
own branch, the critic reviews that branch's worktree, and merging into `main`
is an explicit step — conflicts go to the normal resolver, not to a silent
last-writer-wins.

## Harness sandbox (`WORKTREE_SANDBOX`)

When the coder harness runs in a throwaway worktree, the layout note in the
prompt must name **that** directory, not `workspace_root`. The file is only
harvested from the worktree, so a model told "/workspace is the repo root"
writes into the shared mount and the step dies with
`ship-gate #116: coder reported no artifacts`. `_run_harness` therefore builds
the note after `WorktreeTask.open()`, with the checkout path.

## Rules

- **One lane per worktree.** Never mount the same worktree into two coder
  containers; that reintroduces the race with extra steps.
- **Worktrees start at `HEAD`.** Uncommitted WIP on `main` is not in them; if a
  task must see WIP, commit it on `main` first (or cherry-pick into the lane).
- **`data/` and `secrets/` are shared** — a worktree never isolates state, only
  source files.
- Recreating a worker container while it runs a task kills that task (the E3
  failure mode). Switch mounts between claims, not mid-run.
