# `meshctl` — CLI reference

`meshctl` is the single operator CLI for the memnc mesh. It is installed as
`.venv/bin/meshctl` (entry point into `src/memnc/cli.py`). This document lists
every subcommand and documents `harness-smoke` — the isolation probe that
measures a coder harness without the mesh — in detail.

## Subcommands

| Subcommand | Purpose |
|---|---|
| `meshctl submit "<task>"` | submit a task to the mesh |
| `meshctl tail <task-id>` | follow a task's event stream |
| `meshctl state <task-id>` | print a task snapshot |
| `meshctl trace <task-id>` | replay a task's coder/critic debate |
| `meshctl tasks` | list tasks |
| `meshctl doctor` | check connectivity and models |
| `meshctl roster` | list live node capabilities |
| `meshctl registry` | list advertised capability records |
| `meshctl ledger` | query the mesh ledger (registry + grants + trust + tasks) |
| `meshctl grant` | issue a capability grant (permission chain) |
| `meshctl grants` | list issued capability grants |
| `meshctl revoke` | revoke an agent's capability grant |
| `meshctl revoke-node` | revoke a whole node (roster cut, caps withdrawn) |
| `meshctl reinstate` | remove a node revocation tombstone |
| `meshctl revocations` | list revoked nodes |
| `meshctl gate` | approve/reject a task parked at the approval gate |
| `meshctl answer` | reply to a task parked in WAIT_INPUT |
| `meshctl pause` / `meshctl resume` | stop/let a node claim work |
| `meshctl mreqs` | list model requests (pending first) |
| `meshctl decide` | approve/reject a model request (human gate) |
| `meshctl update` | re-poll the newest memnc on the nodes over NATS |
| `meshctl backend <action>` | backend lifecycle: `list`, `status`, `start`, `stop`, `restart`, `logs` |
| `meshctl exp` | read the automated experience store |
| `meshctl dream` | nightly dreaming pass (dry-run default) |
| `meshctl obslast` | latest deposited task observations |
| `meshctl ask` | ask a natural-language question about the mesh |
| `meshctl pheromone` | pheromone routing field (ACO scores) |
| `meshctl synergy` | aggregated model-pair synergy |
| `meshctl similar` | rank past task observations against a query |
| `meshctl sim <action>` | self-improvement memory: `list`, `show`, `digest`, `evidence`, `sync`, `verdicts`, `record` |
| `meshctl backlog-add` | add a task to the backlog (optionally under a plan) |
| `meshctl backlog-list` | list backlog entries |
| `meshctl backlog-plan` | decompose a plan text into backlog tasks sharing a plan_id |
| `meshctl backlog-reset` | re-plan a backlog entry |
| `meshctl backlog-del` | delete a backlog entry (tombstone) |
| `meshctl backlog-run` | driver loop: claim → submit → watch → mark |
| `meshctl steer` | deterministic steering brief |
| `meshctl wol` | send one Wake-on-LAN magic packet |
| `meshctl roadmap-sync` | import the roadmap's open rows into the backlog |
| `meshctl board-feed` | bridge the roadmap board into the mesh pipeline |
| `meshctl backup` / `meshctl restore` | cold-standby backup/restore of durable KV buckets |
| `meshctl harness-smoke` | measure a coder harness in isolation (see below) |

## `meshctl revoke-node` / `reinstate`

`revoke-node` cuts a node out of the mesh in three places: it writes a
revocation tombstone (`REVOCATIONS_BUCKET`, history 10), withdraws every
capability the node holds, and deletes its roster entry. From that moment
`advertise_node`/`advertise_instance` refuse its heartbeats, so it cannot
rejoin by simply restarting.

Revocation is **not** a scheduler hint alone. Commands are broadcast on
`mesh.agent.<role>.cmd` and every worker filters for itself, so a revoked
node's container would keep executing work the roster no longer assigns to
it. A worker therefore checks its own tombstone before touching a task and
naks a revoked node's command, leaving it for a live node; if no live node
picks it up the command dead-letters with `node <id> is revoked` as the
reason. Stopping the container stays the belt-and-braces move: the gate
prevents execution, stopping the process also frees the GPU.

`reinstate` deletes the tombstone; the node rejoins on its next heartbeat.

## `meshctl harness-smoke`

Measures a coder harness **in isolation**: it runs one fixed smoke prompt
through the harness's normal `run` path against a throwaway workspace — no
mesh submission, no worker involved — so harnesses can be compared on equal
terms.

```bash
meshctl harness-smoke --harness <name> [--model <tag>] [--timeout <seconds>]
```

### Flags

| Flag | Required | Default | Meaning |
|---|---|---|---|
| `--harness <name>` | yes | — | registered harness name to measure (e.g. `inproc`, `discuss`, `pi`) |
| `--model <tag>` | no | `""` (configured default) | model tag propagated to the harness; if the harness rejects the kwarg the tag is echoed in the output instead |
| `--timeout <seconds>` | no | `300` | seconds before the run is killed; a timeout is reported as `ok=false` with `error="timeout after <n>s"` |

### Fixed smoke prompt

Every harness is measured with the same canonical prompt, defined once in
`src/memnc/cli.py` as `SMOKE_PROMPT`:

```text
Create hello.py that prints hello, run it, report the output
```

The prompt is fixed so results are comparable across harnesses; it is never
overridden by a flag.

### JSON output schema

The result is emitted as a single JSON object on stdout:

```json
{
  "harness": "discuss",
  "model": "qwen2.5-coder:7b",
  "ok": true,
  "tool_steps": 3,
  "duration_s": 42.7,
  "error": null
}
```

| Field | Type | Meaning |
|---|---|---|
| `harness` | string | the harness name passed to `--harness` |
| `model` | string | the model tag actually used (`""` when none was given) |
| `ok` | boolean | whether the harness reported success |
| `tool_steps` | integer | number of tool events the harness performed |
| `duration_s` | number | wall-clock seconds for the run, rounded to 3 decimals |
| `error` | string \| null | failure reason (`harness reported ok=false`, `timeout after <n>s`, or `ExcType: message`); `null` on success |

Exit code: `0` when `ok=true`, `1` on failure or timeout.

### Example

```bash
.venv/bin/meshctl harness-smoke --harness discuss --model qwen2.5-coder:7b --timeout 300
```
## consolidate

Consolidate a batch of finished worktree runs into one review artifact: a
deterministic JSON + markdown summary (per-run status, branch, diff stat,
conflicts, aggregate verdict) plus a suggested single squashed branch name,
written to `reports/consolidation/` by default. Read-only with respect to git;
no network.

```bash
meshctl consolidate --runs runs.json [--out-dir DIR] [--dry-run]
```

- `--runs`: path to a JSON file holding a list of run records (`run_id`,
  `branch`, `worktree`, `status`, optional `diff_stat`/`conflicts`).
- `--out-dir`: output directory (default `reports/consolidation/`).
- `--dry-run`: compute the summary without writing any artifact.

Prints the machine-readable result (verdict, per-run records, artifacts) as
JSON; exit code `0` when the batch verdict is not `needs_attention`.
