# Webhook analysis: open issues → task list

As of 2026-12-16 · Source: `~/.hermes/state.db`, role `user`, subject `Webhook delivery: mesh-events`
Raw dump: `~/.hermes/cache/scratch/webhooks.jsonl` (1,588 messages, 4.6 million characters)

## Numbers

| Metric | Value |
|---|---|
| Webhook messages | 1,588 (11–16 Dec 2026) |
| of which "substantive" (excluding working-status) | 1,356 |
| distinct task IDs | 181 |
| deliveries per task (maximum) | 116 (`1a27f991305cce5144a98fa`) |
| reports about already-CANCELLED tasks | 468 |
| verdicts "ignore" / "retry" / "fix" | 484 / 98 / 4 |
| distribution | 11 Dec 113 · 12 Dec 879 · 13 Dec 362 · 14 Dec 41 · 16 Dec 193 |

Core finding: the volume is **not task volume** but a delivery problem. 1,588 messages
for 181 tasks means 8.8 deliveries per task; one individual task reported the same state
116 times. 468 messages (29 %) examined tasks that a human had deliberately cancelled —
the outcome was "ignore" in 484 cases. The agent therefore spent roughly a third of its webhook work
confirming that a manual cancel is not an incident.

## Failure patterns (extracted from the messages)

| Signature | Hits |
|---|---|
| `coder timed out after <n>s` | 41 |
| `backend returned an empty answer (finish_reason=…)` | 38 |
| `All connection attempts failed` | 19 + 7 (agent error) |
| `planner timed out after <n>s` | 15 |
| `ECONNREFUSED` / `ConnectionRefusedError` | 19 / 14 |
| `fanout: a subtask failed or was cancelled` | 4 |
| `nats: permissions violation for publish to …` | 6 |
| `nats: no servers available for connection` | 3 |
| `no VRAM is left for the expert cache` | 10 |
| `finish_reason=length` (reasoning budget exhausted) | 33 |
| `wait_input` | 130 |
| `backlog_exhausted` | 52 |

## Task list

### W-1 — Webhook deduplicates and filters events (P0)
**Finding:** 1,588 deliveries / 181 tasks, max. 116 per task; 468 reports about CANCELLED tasks.
**Fix:** the subscription only emits for `state ∈ {FAILED, STUCK}` or `WAIT_INPUT` older than
30 min. Dedupe key `task_id:state:error_class`, one delivery per key and 6 h. `CANCELLED`
(by human/operator) is only logged, never turned into a message.
**Acceptance:** replay the 1,588 messages through the filter → ≤ 60 deliveries, 0 for CANCELLED;
unit test for dedupe (two identical events within 10 s → one delivery).

### W-2 — Claim checks backend health, not only the roster (P0)
**Finding:** 45 messages with connection errors, 38 with "backend DOWN", even though the task
was claimed and started. The roster advertises lanes whose backend does not answer.
**Fix:** before claim, run `GET /v1/models` with a 1 s timeout against the lane; if it fails, the lane is
`blocked:lane` instead of "claimed". The roster advertises only models that are actually served,
not models that exist only on disk.
**Acceptance:** test with a dead backend → task remains `blocked:lane`, `attempt` unchanged
(consistent with T3.19); `roster` shows the lane as `unready` with a reason.

### W-3 — One VRAM slot, one MoE: arbiter instead of concurrency (P0)
**Finding:** `strata-qwen4` occupied 13.3 GB + 14.3 GB, `qwen36` no longer fit alongside it; the
start attempt at 18:24 died with `no VRAM is left for the expert cache` (10 hits). Two 35B MoE
models on 2×16 GB are structurally impossible.
**Fix:** one model-manager lock per GPU pair; starting a second backend waits (queue) or
evicts the first in an orderly way. The planner and coder routes must not demand two large
MoE models at the same time — the route is serialized, not "rotated".
**Acceptance:** two start requests in sequence → the second waits with reason `vram-slot-busy`, no OOM;
journal shows eviction → start → serve in that order.

### W-4 — No auto-restart by event agents (P0)
**Finding:** `strata-qwen4` was started at 17:10, 18:04 and 18:24 by the mesh-events agent
after it saw FAILED tasks; the third start died 48 s later due to VRAM. The agent therefore
produced the next failure wave itself.
**Fix:** the event agent has no permission to start backends. Backend starts only through LLauncher with
a VRAM precondition; a failed start is reported as `blocked:backend` and not retried.
**Acceptance:** FAILED event on a dead backend → 0 start attempts in the journal, one report.

### W-5 — Timeout is a stall, not a failure (P1)
**Finding:** 41 coder and 15 planner timeouts (including `coder timed out after 2430s`); each
consumes an attempt even though the process kept running.
**Fix:** progress heartbeat per tool step; if it is missing for N minutes → `stalled` (no attempt
consumed, claim stays, watch continues). Only a confirmed process death is `FAILED`.
Also covers T3.20 and extends it to coder/planner runs.
**Acceptance:** simulated run without output → `stalled`, `attempt` unchanged; after resumption
the same claim continues.

### W-6 — An empty answer is a routing error (P1)
**Finding:** 38 × `backend returned an empty answer`, of which 33 × `finish_reason=length` — the
budget (8,192 completion tokens) went entirely into reasoning (Fact #356). The route
`node-c-coder:qwen36-a3b-32k` is unusable for long tasks.
**Fix:** limit the reasoning budget per step (or stream with step cancellation), and hand an empty
answer as `invalid_output` **to a different lane** instead of consuming the task's attempts.
**Acceptance:** test with a backend that only returns `finish_reason=length` → route switches,
`attempt` remains untouched for the first failure; no task ends with "empty answer".

### W-7 — Fanout isolates sub-task failures (P1)
**Finding:** both coder subtasks died identically with `worktree sandbox failed`, while the parent
reported only `fanout: a subtask failed`.
**Fix:** worktree preflight before fanout (branch exists, repo clean, path writable);
one failed subtree must not abort the others; the parent receives the subtask's error class.
**Acceptance:** fanout with one deliberately broken worktree → other subtasks finish DONE,
parent error names `worktree`, not `fanout`.

### W-8 — NATS publish permissions and reconnect (P1)
**Finding:** `nats: permissions violation for publish to …` (6), `no servers available` (3) —
events are lost before the webhook sees them.
**Fix:** check subject permissions for the publisher (allow-list instead of deny), reconnect with backoff
and an outbox so that a publish during a NATS outage is delivered later.
**Acceptance:** test with stopped NATS → event arrives at the webhook exactly once after restart;
publish to a foreign subject is rejected with a clear error.

### W-9 — Reset `backlog_exhausted` after infrastructure failures (P2)
**Finding:** 52 mentions; entries remain permanently exhausted after backend outages even though the
error was not in the task.
**Fix:** an entry whose error class is `server`/`rate_limit` does not count against the
retry budget; after lane health becomes `ready` it automatically returns to `planned` (not manually).
**Acceptance:** test: 5 × `server` failure → entry remains `planned`; 5 × `invalid_output` →
`exhausted`.

### W-10 — Tool output stays parseable (P0, in progress)
**Finding:** 90 messages referencing truncation, 130 `wait_input`; `list_dir("")` returns
5,543 characters under the 6,000-character cap.
**Status:** T2.8 in the working tree (paging, `count`, `truncated`, `_fit_matches`), tests pending.

## Order

1. **W-1** (immediate, purely local, ends the message flood)
2. **W-10** (file tools, makes planner output interpretable)
3. **W-2 + W-4** (claim gate and start prohibition, prevents the next outage wave)
4. **W-3** (VRAM arbiter, structural cause)
5. **W-5 + W-6** (timeouts and empty answers)
6. **W-7, W-8, W-9** (isolation, event loss, retry accounting)

## Deliberately not included

- `--by hermes` ACL deny: intentional (deny-by-default); the agent should get its own identity —
  a design decision, not a bug fix.
- `task not found` (11): consequence of deleted/cancelled tasks; disappears with W-1.
- Working-status messages (223): pure progress display, not an issue.
