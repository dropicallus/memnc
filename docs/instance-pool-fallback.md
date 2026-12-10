# Instance Pool + Fallback-by-Rotation (roadmap: Fallback)

**Status.** Slices A + B + C-prep implemented (2026-11-30); design +
decision log `docs/log/roadmap-log.md`. Slice C selection + D pending.
**Related.** plan §0 §14.2–14.7, `roster.py`, `pick_model_for_role`, M14 self-pipeline,
roadmap T6.7/T6.8 (capacity profile, Thompson selection).
**Problem it closes.** A dead or degraded model fails the task instead of rotating
it to the remaining live instances; the worker-driven claim path bypasses the
roster selection that the orchestrator path already has.

---

## 1. Problem

Observed (worker-driven path, verified in code 2026-11-30):

1. Model goes down (HTTP 404 / connection refused) or degrades qualitatively.
2. `_command_model` (worker.py:801) returns a single hard value —
   `model_override or settings.model_for(role)` — no alternative.
3. `run_agent` raises; `_run_impl` returns `ResultPayload(ok=False, …)`.
4. `_advance` (worker.py:1354) transitions the task toward `FAILED` — **terminal**.
5. The task dies. No re-claim, no rotation, no fallback.

Meanwhile `roster.pick_model_for_role` (reputation-weighted model selection with
escalation ladder **larger model → cloud → discuss**) already exists — but it is
only wired into the **orchestrator** advisory path (`model.suggest`, `pheromone`).
The **worker-driven self-pipeline** (M14) bypasses it entirely.

Second gap: the roster selects **models**, not **instances**. An *instance* is
the unit that can actually do work — a `(host, role, model, harness)` combo.
One physical machine runs several instances. Today the claim identity is
`node:role` (worker.py:1193 `worker_id = f"{node_name}:{role.value}"`) and a
single model is bound per option.

---

## 2. Target architecture (Frank, decided)

**Node ≠ machine.** A *node* is an **instance** = `(host, role, model, harness)`.
A host may run several instances in parallel, each with its own
(role, model, harness) and each **claiming its own tasks**.

**Claim = application (Bewerbung).** There is a **pool of instances**. There is
no fixed `(node:role) → task` mapping. Any instance may **apply (bid)** — with
its role X — for task y. Selection among the applying instances picks the winner.

**Fallback = selection among remaining instances.** Both failure classes route
through the pool:

- **Hard:** model unreachable (404 / transport error / timeout) → instance is
  removed as an applicant; the task goes **back into the pool** (re-claimable,
  not FAILED); the remaining instances re-apply; the best-rated / best-fitting
  one takes it.
- **Qualitative:** degraded model (reputation / acceptance drift) → same path,
  driven by reputation so the bad instance stops winning while it degrades.

A task **never dies** on a dead model — it rotates.

---

## 3. Design decisions

| # | Decision | Consequence |
|---|---|---|
| D1 | Instance identity replaces `node:role` as the claim key. | `InstanceId = host:role:model:harness`; a host runs several. Registries/roster key on instances. String form is `~`-joined (`host~role~model~harness`): model names contain `:` (`hf.co/x:latest`) and the legacy claim id also uses `:`. |
| D2 | Claim becomes an application (bid) against the pool, not a fixed role→task grab. | `try_claim` semantics extended or a new `apply` verb; winner picked among applicants. |
| D3 | Fallback operates on instances, not models. | `pick_model_for_role` generalised to instances; harness joins the selection dimensions. |
| D4 | Both hard and qualitative failure recycle the task into the pool. | Worker classifies the failure; terminal FAILED only when the pool is exhausted or the task is genuinely un-solvable. |
| D5 | Retirement stays human-gated (§18, `ModelReputation.retired`). | Rotation/fallback is automatic; *permanent* removal of a model still needs a human. |
| D6 | Keep the escalation ladder (larger local → cloud → discuss) as the pool-exhaustion path. | Reuses existing `esc` logic. |

Scope guard: `SELF_PIPELINE` (default on) makes the claiming worker run the
whole pipeline. The re-claim/re-apply happens at the *step* boundary inside
`_self_pipeline`, so a failed step on instance A cycles back and a peer
instance picks it up — not necessarily on the same host.

---

## 4. Implementation slices

Ordered so each slice is independently shippable and testable.

### Slice A — recycle, not FAIL (vertical, ~small) — IMPLEMENTED 2026-11-30
- `is_model_fault(exc)` (worker.py): classifies a hard model fault —
  `httpx.TransportError` / `TimeoutException` / `HTTPStatusError`, or the
  `RuntimeError("HTTP <code> from <url>: …")` `request_json` raises after
  retries. Context-overflow 5xx is deliberately excluded (`run_agent`
  already refits for it; recycling would just bounce the task).
- `ResultPayload.fault` (schema.py): `""` = no model fault, `"model"` = hard
  fault. Set by `_run_impl`, `_run_consult` and the `_self_pipeline`
  wrapper (incl. `worker timed out`).
- On a **hard fault** (`fault == "model"` + `model_fault_recycle=True`,
  default): `_model_fault_recycle` releases the claim via the existing
  `bus.release_claim` (bus.py:1043, P5.1) — the task goes back into the pool
  as `claimable` for the same `next_role`, `reaps += 1`, `attempt`
  untouched. **Not FAILED.**
- **Depool briefly:** `_model_fault_until` (`model_fault_cooldown_s`, default
  120 s) — the worker's claim loop skips while set, so the failed instance
  does not immediately re-win its own task.
- Test: `tests/test_model_fault_recycle.py` — model-mock that 404s/5xxes →
  task survives, reaps=1, claimable again; content failures keep the FSM
  path (reaps=0).

### Slice B — instance identity + pool — IMPLEMENTED 2026-11-30
- `InstanceId` entity; worker registers `(host, role, model, harness)` into the
  roster/registry on start (heartbeat already carries role+model — add harness).
  `Worker._instance_id()` (worker.py) renders
  `host~role~model~harness` (`~`-join, see D1); `Settings.harness_coder` is the
  node-default harness, per-task override stays possible via
  `TaskSubmission.harness`.
- `worker_id` becomes instance-scoped; claims carry the instance id:
  `_claim_loop` claims with its instance id and passes `node` + `role`
  explicitly to `bus.try_claim`, which no longer parses the claim id for
  node/role (legacy `node:role` ids still parse as a fallback — all pre-Slice-B
  callers/tests keep working unchanged). `claimed_by` and the trust ledger
  therefore distinguish two instances of the same `node:role`.
- Heartbeat carries the harness (`payload["harness"]`) and `NodeInfo` gained a
  `harness` field, so the roster/registry knows the (host, role, model, harness)
  tuple per worker.
- Test: `tests/test_instance_identity.py` — id format/round-trip, claim by
  instance id, sibling-instance CAS conflict, harness in heartbeat + roster.

### Slice B2 — parallel slots per process (`MAX_CONCURRENCY`) — 2026-12-10
- The serving layer is not the bottleneck any more: strata/llama-server runs
  `parallel 4`, so one worker process that runs one task at a time idles three
  slots. `Settings.max_concurrency` (1–16, env `MAX_CONCURRENCY`, default 1)
  lets one process hold up to N tasks at once.
- Implementation: `Worker._start(task_id, coro)` wraps every command/self-pipeline
  run in `asyncio.create_task` bounded by `asyncio.Semaphore(max_concurrency)`.
  `_active` (tasks) + `_active_ids` (task → id) feed the legacy `_busy` /
  `_current_task` fields, so roster, heartbeat and status code are unchanged;
  `_current_task` reports the newest running id.
- Claim loops poll `_at_capacity()` and stop claiming while full; shutdown
  cancels in-flight tasks so a redeploy does not leave half-written worktrees.
- Capacity rule: the SUM of `MAX_CONCURRENCY` over all containers of a role
  must stay ≤ the backend's `parallel` slots. Either 4×1 (four instances) or
  1×4 (one instance, four tasks) — both fill strata; mixing them oversubscribes.
- Test: `tests/test_worker_concurrency.py`.

### Slice B3 — harness choice belongs to the caller — 2026-12-10
- The image ships `inproc`, `discuss`, `opencode` and `pi` (node 22 + npm global
  install). `HARNESS_CODER` is only the node default; every submission can
  override it via `TaskSubmission.harness` (carried into the envelope and read
  in `Worker._handle`), so users pick their harness per task, not per image.
- `pi` reads `PI_MODELS_FILE` (template mounted from the host) and rewrites the
  provider base URL to `PI_BASE_URL`, so one template serves every node.

### Slice C — bid/apply selection over the pool
**Prep implemented 2026-11-30** (`c6ddb6d`): per-instance roster entries —
every worker advertises `InstanceInfo` (`instance.{instance_id}` in the same
KV bucket, 60 s TTL), `bus.advertise_instance/get_instance/list_instances`
added, revoked nodes' instances refused (M7 gate). The pool can now
enumerate instances, not just nodes.

**Graphify finding 2026-11-30** (query/explain over `graphify-out/`, code-only
graph, 5,421 nodes): `roster.pick_model_for_role` (roster.py:48) has **zero
production callers** — only `tests/test_pick_model.py` reaches it. The real
selection path is the orchestrator's T6.8 `_select_model` (orchestrator.py:1190,
called from `_dispatch`:1467) → `_capacity_model(role, proven_only=True)`
(capacity.py, serving-twin gate orchestrator.py:181), which stamps
`model_overrides[role]` + `selected_roles` + a `model.select` record. The
worker-driven M14 self-pipeline bypasses both and uses a hard
`settings.model_for(role)` (worker.py:801 `_command_model`).

Consequence for the remaining work:
1. Generalise **both** selectors over instances — or unify: the capacity
   path (proven_only) is the live one on orchestrator-dispatched tasks; the
   roster selector is the rotated-fallback one for M14 re-claims
   (`_model_fault_recycle` is the natural hook, worker.py:1417).
2. Harness joins the selection dimensions (D3); a bid is an `InstanceInfo`.
3. A `reaps` cap still belongs here (open Q §5): a permanently dead pool
   member bounces forever without one.

### Slice D — qualitative rotation wiring
- Feed reputation/acceptance drift into the pool so degraded instances
  stop winning; task recycles on drift (same recycle path as Slice A).

Explicitly deferred: HITL task-gate and cancel-all/approve-all broadcast — those
are separate roadmap items, this doc covers fallback-by-rotation only.

---

## 5. Open questions (before Slice B)

- **Re-arm pacing:** backoff/re-attempt budget on the re-claimed task, or
  unbounded rotate? Resolved for Slice A: model-faults do NOT consume the
  task-attempt budget (`release_claim` touches `reaps`, not `attempt`);
  content/analysis failures keep consuming it as before. Still open: a
  `reaps` cap overall, since a permanently dead pool member now bounces the
  task forever instead of FAILing it (by design, until a human fixes the
  model).
- **Instance ↔ host affinity:** does a re-claimed task prefer another host, or
  accept the best-fit instance regardless of host (D3 says regardless)?
- **Harness config per instance:** how are a host's instances declared — one
  .env per instance, a multi-instance config block, or self-registration over
  NATS? (Roadmap "Self-registration — a node joins, advertises, starts
  receiving work".)

Nothing here implies changing the model-serving layer: **the mesh only
connects, it never serves** (backends/__init__.py). A node that serves several
models just advertises several instances.