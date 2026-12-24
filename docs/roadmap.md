# memnc Roadmap

One document, one part. This file is the **plan**: chapters are epics, each
epic owns tasks. The `Log` column points into `docs/log/roadmap-log.md`
(`§19.2`, `§14.15.10`, …) — the chronological log (evidence, measurements,
design notes) lives there, split out of this file on 2026-11-28 to keep the
plan readable. The full pre-split file is archived at
`docs/log/_archive/roadmap-full-20261128.md`.

Status: `✅` built and verified · `🟡` partial / running · `☐` open · `⏸` deferred · `🗑` dropped

<!-- board:start -->

## Board

Generated from the Part I tables by `scripts/board.py`. Edit the rows, not this block.

- `SUBMITTED` planned · `WORKING` in progress · `COMPLETED` done and verified
- `CANCELED` dropped · `DEFERRED` kept, not scheduled (no A2A equivalent)

### P0 — now (11)

| ID | Task | State |
|---|---|---|
| T1.4 | node-c (192.168.8.180) back on the bus and on mesh HEAD | WORKING |
| T3.8 | Swarm-vs-single benchmark | WORKING |
| T3.11 | Benchmark rerun with one judge model for arms B and C, and a task set that is not at ce... | SUBMITTED |
| T3.12 | Arm V: verifier baseline (one model, deterministic checks, one repair round) | SUBMITTED |
| T11.2 | Heartbeat grants take the node from the subject; revoked nodes skipped | WORKING |
| T11.3 | Trust credit on claim only for ids that hold a grant | WORKING |
| T11.4 | Done-gate decides the outcome before observations and pheromones are deposited | WORKING |
| T11.5 | Commands for finished or cancelled tasks are acknowledged, not run | WORKING |
| T11.6 | Experience store writes hold an advisory lock per load-modify-save | WORKING |
| T11.7 | VRAM reservation released when the task is terminal | WORKING |
| T11.20 | Live verification of #47 on both nodes (T11.1–T11.7) and the history rewrite (owner for... | WORKING |

### P1 — next (15)

| ID | Task | State |
|---|---|---|
| T1.7 | Complexity hotspots: split the largest functions so each change is testable. Done: fsm.... | WORKING |
| T3.15 | Staged evaluation: tier-stratified 6-task pre-screen, full 24 only for the winner | WORKING |
| T3.17 | Feeder honours a machine-readable dependency gate before submit | WORKING |
| T3.18 | DONE is not COMPLETED: the feeder requires recorded acceptance evidence | WORKING |
| T3.19 | A transport failure spends the task's retries, not the lane's | WORKING |
| T3.20 | A watch timeout is not a task failure | SUBMITTED |
| T4.2 | Mid-turn suspension: AWAITING_HUMAN + continuation cursor | SUBMITTED |
| T6.7 | Capacity profile per node:model: candidate probation (20 tasks), Wilson-bound promotion... | WORKING |
| T6.9 | Score panel: independent blind judges, log-odds pooling, ledger weights | SUBMITTED |
| T11.13 | NATS bind address: plan §21.2 says loopback by default, compose publishes 4222 and 6222... | WORKING |
| T11.18 | Zero trust: signed messages checked against roster keys; per-node subject scopes; no sh... | WORKING |
| T11.21 | Watch timeout must not start a second run while the first is still alive: cancel the me... | SUBMITTED |
| T11.24 | Presence and discovery use the NATS micro-service API ($SRV, service endpoints). NATS i... | WORKING |
| T11.25 | Workload identity: short-lived, attestable SPIFFE-compatible identities issued at enrol... | WORKING |
| T11.27 | Observability follows the OpenTelemetry GenAI semantic conventions (agent spans, token ... | WORKING |

### P2 — later (5)

| ID | Task | State |
|---|---|---|
| T3.14 | Ablation: arm V vs judge panel vs debate on one task set | SUBMITTED |
| T9.6 | LAN model sharing and demand planning | SUBMITTED |
| T9.8 | Twin collected by the orchestrator; mesh.resources.view request/reply endpoint (MM2) | WORKING |
| T9.10 | Serving and control adapters: llauncher, Ollama, docker, llama-server (MM4, memnc.control) | WORKING |
| T10.2 | Distribution and deployment | SUBMITTED |

### Unranked (0)

None.

### Deferred (19)

| ID | Task | State |
|---|---|---|
| T3.10 | Swarm-to-human legibility (discussion first) | DEFERRED |
| T5.1 | meshctl evolve + evolution ledger (m_t) | DEFERRED |
| T5.3 | Deterministic gates G_exp / G_acc (zero LLM calls) | DEFERRED |
| T5.4 | Synthesis prompt: classify children, reimplement Δ_int | DEFERRED |
| T5.5 | Per-generation observability, /approve_promote before hot-reload | DEFERRED |
| T5.6 | First real run: 10 generations, width 7, idle window | DEFERRED |
| T6.2 | Heterogeneous observation graph + link predictor (RGCN/GraphSAGE) | DEFERRED |
| T6.3 | Cold start W_proj from frozen LLM hidden states | DEFERRED |
| T6.4 | MODEL_WORLD role (Qwen-AgentWorld-35B-A3B), surprise signal | DEFERRED |
| T6.5 | Probes: THEORIZE → PROBE → VERIFY, <2 s, no side effects | DEFERRED |
| T6.6 | Role LoRAs: trajectory export, training, Fisher-Merge, pinning | DEFERRED |
| T7.4 | Parametric memory: LoRA + EWC, trajectory export per role | DEFERRED |
| T7.5 | Parametric-memory counter-position (MAAI C2 critique) | DEFERRED |
| T9.11 | Cost model from measured load times (MM5) | DEFERRED |
| T10.4 | AutoSwarm outlook (heterogeneous harnesses under one roof) | DEFERRED |
| T11.16 | Per-task subject isolation (NATS accounts) — plan §21.4 item 4 | DEFERRED |
| T11.26 | Cross-vendor agent handoff through an A2A v1.0 gateway at the edge. A2A is hosted by th... | DEFERRED |
| T11.31 | Research harness (kind = "research"): no worktree, run one command on a named node, rec... | DEFERRED |
| T11.33 | Workflow executor: one workflow run becomes mesh tasks, one job per task, and the job's... | DEFERRED |

### Completed (73)

T1.1, T1.2, T1.3, T1.5, T1.6, T2.1, T2.2, T2.3, T2.4, T2.5, T2.6, T2.7, T2.8, T3.1, T3.2, T3.3, T3.4, T3.5, T3.6, T3.7, T3.13, T3.16, T3.9, T3.21, T4.1, T4.3, T4.4, T4.5, T4.6, T4.8, T4.9, T5.2, T5.7, T6.1, T6.8, T7.1, T7.3, T8.1, T8.2, T8.3, T8.4, T8.5, T8.6, T8.7, T8.8, T8.9, T9.1, T9.2, T9.3, T9.4, T9.5, T9.7, T9.9, T10.1, T10.3, T10.6, T10.7, T11.1, T11.8, T11.9, T11.10, T11.11, T11.12, T11.14, T11.15, T11.17, T11.19, T11.22, T11.28, T11.23, T11.29, T11.30, T11.32

### Canceled (2)

T7.2, T10.5

<!-- board:end -->

## Contents

**Part I — Plan**

| Epic | Title | Tasks | Open |
|---|---|---|---|
| [E1](#e1-substrate-and-mesh-core) | Substrate and mesh core | T1.1–T1.7 | 4 |
| [E2](#e2-harness-layer) | Harness layer | T2.1–T2.6 | 1 |
| [E3](#e3-backlog-and-scheduling) | Backlog and scheduling | T3.1–T3.11 | 3 |
| [E4](#e4-task-safety-and-human-in-the-loop) | Task safety and human-in-the-loop (P5) | T4.1–T4.8 | 7 |
| [E5](#e5-elite-evolution) | ELITE evolution (P6) | T5.1–T5.6 | 0 |
| [E6](#e6-routing-and-learning) | Routing and learning (P7) | T6.1–T6.8 | 3 |
| [E7](#e7-model-intelligence) | Model intelligence | T7.1–T7.5 | 0 |
| [E8](#e8-operator-surfaces) | Operator surfaces | T8.1–T8.8 | 1 |
| [E9](#e9-fleet-and-model-serving) | Fleet and model serving | T9.1–T9.11 | 7 |
| [E10](#e10-distribution-and-docs) | Distribution and docs | T10.1–T10.7 | 1 |
| [E11](#e11-security-and-trust) | Security and trust, and standards alignment (release review, plan §21) | T11.1–T11.28 | 22 |

**Log** — live in `docs/log/roadmap-log.md` (split out 2026-11-28; the plan
references its section numbers, e.g. `§19.2`, `§14.15.10`). The pre-split
single file is archived at `docs/log/_archive/roadmap-full-20261128.md`.

- Built · 14. Milestones · 14.2–14.15 · 15. Research evidence · 16. Docs cleanup
- 17. M11d · 18. Throughput · 19. Issue intake (19.0–19.6) · 20. Research-informed
  priorities · 21. Reconciliation · 22. Architect assessment

**Ordering rule (binding, §19.0):** P5/E4 before E5, E5 before E6. Nothing in
E5/E6 starts until the #35 acceptance criteria 1–3 pass on the live two-node
mesh. Deterministic checks run before model judgement everywhere.

**Next up (P0):** T3.8 benchmark and the T11.20 live checks. Then E4 (T4.1 → T4.4) and the standards rows T11.24–T11.25. See [Sequencing](#sequencing) and [§22](#22-architect-assessment-and-reprioritization-2026-11-26).

---

## Plan (Epics E1–E11)
## E1 Substrate and mesh core

Bus, FSM, attribution, node membership.

| ID | Task | Status | Evidence / log |
|---|---|---|---|
| T1.1 | JetStream task subjects, snapshots, terminal events | ✅ | M8 clearance, §P0 |
| T1.2 | Attribution entries and grants (single-writer `mesh.control`). Entries are recorded, not signed; signatures are T11.18 | ✅ | §14.4, §14.14 |
| T1.3 | M14/M15/M16 live tests on both nodes | ✅ | §P2a |
| T1.4 | node-c (192.168.8.180) back on the bus and on mesh HEAD | 🟡 | **P0** · §15.4.2; mesh task `1a212915d13e…` |
| T1.5 | Durable tasks instead of one-shot (retry, error-aware) | ✅ | **P2** · §15.4.3 — slice 1 shipped (error-aware retry, failure classification, model rotation: `src/memnc/failclass.py`, `Orchestrator._maybe_rotate_model`); slice 2 shipped: durable task records survive restarts, bounded retry with exponential backoff + jitter, error-aware retry vs. fail-fast (`src/memnc/durable_tasks.py`, `tests/test_durable_tasks.py`, `tests/test_durable_retry.py`) |
| T1.6 | VRAM as a schedulable resource on the admission path | ✅ | **P2** · §15.4.6; `Allocator` reserves VRAM before routing, denies with a typed reason, releases on terminal; `tests/test_alloc_vram.py` + alloc/gate/capacity/vram suites 25 passed |
| T1.7 | Complexity hotspots: split the largest functions so each change is testable. Done: `fsm.transition`, result intake (`results.py`), `_apply` actions. Open: `agent.run_agent`, worker run path, `orchestrator._on_control` | 🟡 | **P1** · log §24, §25; each step checked by a differential run against HEAD. Differential at `b6a501d` (`python -m pytest tests/ -q`): 15 failed / 1761 passed / 7 skipped — same behaviour before/after, identical across repeated runs; the 15 failures are host-dependent harness tests (`tests/test_harnesses.py` pi/opencode binaries, `tests/test_model_manager_check.py`), not T1.7 hotspots |

## E2 Harness layer

One worker, several harnesses; per-task selection.

| ID | Task | Status | Evidence / log |
|---|---|---|---|
| T2.1 | Harness abstraction, pi as first harness | ✅ | §14.14 |
| T2.2 | `ToolLoopHarness` (in-proc reference implementation) | ✅ | §14.14 |
| T2.3 | Per-task harness selection (slice 3) | ✅ | §14.14 |
| T2.4 | OpenCode harness, also inside the worker container | ✅ | §15.4, §15.4.1 |
| T2.5 | Discuss harness with tests | ✅ | §16.5 |
| T2.6 | Foreign-harness tool/approval routing over NATS | ✅ | P5.5 (§19.2) · **P1**: foreign agents join through the standards in T11.24 and T11.26 |
| T2.7 | Behavior digest per bench round, stored with the SIM edit | ✅ | **P1** · **Done 2026-12-22:** `behavior.py`, `tests/test_behavior.py`, digest stored on the SIM edit and printed by `sim.digest()`; output in log. HarnessWorld (arXiv 2612.15249): the behavior state, not the lookahead, carries candidate selection (63.6 → 49.7 without it). The bench already emits the raw material: `RunResult` in `src/memnc/bench/runner.py` carries `llm_calls`, `revisions`, `tokens_in/out`, `output_files`, `issues`, `tier`. Add a pure `behavior_digest(rows)` (no LLM) aggregating per arm and prompt version — median calls and revisions per task, tokens per solved task, issue-class histogram, solved per tier — store it on the SIM edit (`sim.record_edit(..., behavior=...)`) and print it in `sim.digest()`. Then two harness or prompt versions are comparable when their pass rate is equal. Acceptance: tests for two arms with the same pass rate but different issue histograms, one real `sim digest` output cited in the log |
| T2.8 | Tool output that hits the transcript cap must stay parseable and pageable | ✅ | **P1** · **Done 2026-12-24:** `tests/test_tools.py` covers caps as valid JSON (`count`, `truncated`), `read_file(offset,limit)` paging, and the `offset=` mark; targeted suite green. Two planner tasks parked in `WAIT_INPUT` after reading a listing as "empty" and the roadmap as cut off. Measured today: `list_dir("")` returns 200 entries and 5 543 chars for this repo, `MAX_TOOL_OUTPUT_CHARS` is 6 000 (`agent.py:58`) — one untracked artifact file more and the JSON array is cut mid-entry: no `count`, no `truncated` flag, invalid JSON, and the model reads it as "the directory has almost nothing". `read_file` (`mcp/tools_fs.py:21`) has a 200 000-byte limit but no `offset`/`limit`, while the truncation mark (`agent.py:60`) tells the model to "narrow the call instead (search_text, offset/limit)" — advice for arguments `read_file` does not accept. Fix: make tools cap themselves and return valid JSON with `count` and `truncated: true` (`list_dir`, `search_text`), add `offset`/`limit` to `read_file`, and have the transcript mark name the exact next call (`read_file(path, offset=N)`). Acceptance: `tests/test_tools.py` covers (1) `list_dir` on a 400-entry dir returns valid JSON with `count=400`, `truncated: true` and never more than the cap, (2) `read_file(offset=N, limit=M)` pages a file and the concatenation equals the original, (3) the mark contains `offset=`; `pytest tests/test_tools.py -q` green. Log: T2.8 |

## E3 Backlog and scheduling

Plan-level queue, claims, routing by evidence.

| ID | Task | Status | Evidence / log |
|---|---|---|---|
| T3.1 | Backlog queue with atomic claim | ✅ | §14.15 |
| T3.2 | Plan-decomposition helper `backlog-plan` | ✅ | §14.15.1 |
| T3.3 | Weak→strong routing via backlog attempts | ✅ | §14.15.3 |
| T3.4 | Failed-chain semantics | ✅ | §14.15.5 |
| T3.5 | Daemonized backlog driver | ✅ | §14.15.4 |
| T3.6 | Wake-on-backlog / WOL | ✅ | §14.15.8 |
| T3.7 | Cross-task dependency resolution | ✅ | §14.15.12 |
| T3.8 | Swarm-vs-single benchmark | 🟡 | §14.15.9 · **P0**: decides whether E5 and E6 go ahead (§22). Partial: arm A hard tier 31/32 over 32 runs, paused; arms B and C not run; judges differ between arms (see T3.11). stage-3 (2026-12-11): reps>=5 seeded ladder, raised inference timeout, nightly backlog wiring, first report |
| T3.11 | Benchmark rerun with one judge model for arms B and C, and a task set that is not at ceiling | ☐ | **P0** · needed before T3.8 can conclude; resume the saved results (same run ids) |
| T3.12 | Arm V: verifier baseline (one model, deterministic checks, one repair round) | ☐ | **P0** · `src/memnc/bench/runner.py`: add arm `V` to `ARMS` and `_produce_files`. One solution pass, run the task's deterministic checkers on the files, feed only the failing checker output back in exactly one repair round, verify again; record tokens and rounds. No critic, no second model, no debate. `--arms V` must work and the report must list V like any other arm. Acceptance: `pytest tests/test_bench_runner.py -q` green with tests for first-pass green, repaired, still failing; one real `--arms V --reps 1 --limit 3` run whose JSONL is cited in the log. Why: the verifier, not the second model round, carries the gain (Huang, ICLR 2024: self-correction without external feedback drops GSM8K 95.5 → 89.0; Two Calls 2607.26922: 86.2 % comes from the checker). Log: 2026-12-11 |
| T3.13 | Stop debates on evidence delta, never on agreement | ✅ | **P1** · pure `should_stop(rounds)` beside the critic loop (grep `critic_streak`), counting rounds since the last new verifiable evidence: a new failing check, a new defect id, a changed diff hunk. Approval, agreement and the critic score must not be inputs. Stop after `R=2` fruitless rounds, still honouring cap and budget. One ledger event `debate.stop` with trigger `evidence_delta_zero` or `budget`/`cap`. Acceptance: tests for (1) unchanged diff plus repeated approval stops only at R and names `evidence_delta_zero`, (2) a new failing check resets the counter, (3) budget and cap still win; `pytest -q` green. Wired 2026-12-12: `worker._debate_round` runs after the three gates and stamps the snapshot, `fsm._verdict` refuses the revision on the stamp; evidence `tests/test_debate_wiring.py`. Why: agreement is anti-correlated with correctness (Cost of Consensus: 90.1 % consensus at lower accuracy). Log: 2026-12-11, 2026-12-12 |
| T3.14 | Ablation: arm V vs judge panel vs debate on one task set | ☐ | **P2** · `after:T3.12,T6.9` · gated: start only when T3.12 (arm V) and T6.9 (panel) are on `main`; if either is missing, park and report, do not substitute. Run arms A, V, V plus panel and the T3.13 debate arm on the same tasks, reps and temperature ladder with one judge model for all arms. Report accuracy, tokens in/out, wall-clock and cost per solved task in the JSONL, the report and one dated log entry. The panel becomes default only if it beats arm V at equal or lower cost; on a tie keep arm V and say so. Log: 2026-12-11 |
| T3.15 | Staged evaluation: tier-stratified 6-task pre-screen, full 24 only for the winner | 🟡 | **P1** · Cuts candidate cost without a learned predictor. HarnessWorld (arXiv 2612.15249) saved by running 3,234 instead of 8,634 evaluations, not by forecasting better: its selector has 8.4 pp MAE and ρ = 0.22, while one memnc task is 4.2 pp — a world model cannot resolve that. `src/memnc/bench/runner.py` plus the GEPA loop: score every candidate on a fixed, tier-stratified 6-of-24 subset (2 easy, 2 medium, 2 hard, seed recorded), keep only the winner, run the full 24 on it, and write subset score, full score and their delta into the same JSONL row. The delta per run is the calibration table — if it drifts above the subset margin, the pre-screen is too small and the row says so. Acceptance: `--screen 6` works for arms A and V, the JSONL carries both scores, tests cover the deterministic subset draw and the promotion rule, one real run cited in the log |
| T3.16 | One owner per board row: a row the feeder owns never enters the backlog | ✅ | **P0** · **Done 2026-12-24:** `cmd_roadmap_sync` is report-only by default, `--mirror-board-rows` keeps the old path, `_roadmap_claim_block` blocks WORKING with `roadmap WORKING`; `tests/test_roadmap_sync.py` + `tests/test_backlog_gate.py` green. Two dispatchers send the same row into the mesh: `board_feed.BoardFeeder.fill` submits an open row and stamps WORKING (`board_feed.py:223`), while `cmd_roadmap_sync` (`cli.py:1701`) copies every open row into `memnc-backlog` and `_driver_cycle` submits that copy too. `_roadmap_claim_block` (`cli.py:1482`) returns None for WORKING (`cli.py:1505`), so an in-flight row stays claimable. Fix at the source and at the gate: `cmd_roadmap_sync` becomes report-only by default — it lists the open rows and prints that the feeder dispatches them, adds nothing; `--mirror-board-rows` keeps today's behaviour and prints in the same run that it creates a second dispatcher. `_roadmap_claim_block` blocks WORKING with reason `roadmap WORKING`. Acceptance: `tests/test_backlog_gate.py` expects `roadmap WORKING` (the `test_in_progress_row_is_not_gated` case flips), a new `tests/test_roadmap_sync.py` asserts 0 additions for ☐/🟡 rows, that the default run prints the report and leaves the store untouched, and that `--mirror-board-rows` still adds; `pytest -q` green. Log: T3.16 |
| T3.17 | Feeder honours a machine-readable dependency gate before submit | 🟡 | **P1** · **Partial 2026-12-24:** feeder gate `dependency_claim_block`, strict `after:` token (T3.14 annotated) and 4 tests in `tests/test_board_feed.py` are in; the backlog `claim_block` still does not delegate the dependency check. The driver has a gate (`_roadmap_claim_block`, `cli.py:1482`), the feeder has none: `BoardFeeder.fill` (`board_feed.py:223`) submits on priority and state alone, so a row whose evidence says "gated: start only when T3.12 and T6.9 are on `main`" (T3.14) is dispatched immediately. Move the gate next to the board reader as `board.claim_block(text, task_id)` so both dispatchers run one implementation, and add one strict token to the evidence cell: `after:T3.12,T6.9` — a row whose references are not all COMPLETED is skipped with reason `blocked:T3.12` and listed in `TickResult.blocked`, never submitted and never stamped WORKING. A malformed `after:` token blocks the row (fail closed) with reason `blocked:parse`. Acceptance: `tests/test_board_feed.py` covers (1) `after:` with an open reference → no submit, no WORKING, `blocked` names the id, (2) all references COMPLETED → submit, (3) malformed token → blocked, (4) DEFERRED row → no submit; `pytest -q` green. Log: T3.17 |
| T3.18 | DONE is not COMPLETED: the feeder requires recorded acceptance evidence | 🟡 | **P1** · **Partial 2026-12-24:** `has_acceptance_evidence` + reconcile gate, tests in `tests/test_board_feed_acceptance.py`; one live tick is still missing. `BoardFeeder.reconcile` stamps COMPLETED on any DONE snapshot (`board_feed.py:206`) and ignores `TaskSnapshot.acceptance` (`schema.py:1025`), which the worker fills with the acceptance report (`worker.py:2660`, `acceptance.py`). Gate: COMPLETED only when `acceptance` contains `[PASS]` and no `[FAIL]`; a DONE without that evidence goes back through the existing `_requeue` with reason `no-acceptance` (attempt++, DEFERRED at `max_attempts`), so a task that claims success without a check cannot close the row. Acceptance: `tests/test_board_feed.py` covers (1) DONE with `[PASS]` → COMPLETED, (2) DONE with empty acceptance → SUBMITTED plus one attempt, (3) `[FAIL]` present → requeued, (4) third failure → DEFERRED; one live tick cited in the log. Log: T3.18 |
| T3.19 | A transport failure spends the task's retries, not the lane's | 🟡 | **P1** · **Partial 2026-12-24:** `blocked:lane` wait state in `fsm.py`, `_retry_or_fail` and `test_error_retry.py` are in; the required `tests/test_transport_retry.py` (healthy candidate, backoff cap, route rotation event) is still missing. `failclass.classify_failure` already returns `server` for connection errors and the module calls it rotation-worthy, but `fsm._retry_or_fail` (`fsm.py:86`) increments `attempt` on every `failure`/`timeout` event and turns the task FAILED at `max_attempts`. So today's four failures (`ECONNREFUSED 172.17.0.1:8084`, `All connection attempts failed`) were charged to the task while the cause was the stopped backend, and every retry re-picked the same lane: 14 of 646 FAILED in 24 h are this pattern. Fix: carry the `FailureClass` into the snapshot, add `blocked:lane` as a non-terminal wait state for `server`/`rate_limit` with exponential backoff (30 s → 5 min, cap 30 min) and `attempt_delta=0`, end the wait as soon as `roster` reports a healthy candidate for the role, and record `route.rotate` when the lane changes. Acceptance: new `tests/test_transport_retry.py` covers (1) `server` failure → `blocked:lane`, attempt unchanged, (2) a healthy candidate ends the wait without a new failure, (3) after three consecutive `server` failures the route is rotated and the event is on the snapshot, (4) `invalid_output` still charges an attempt; `pytest -q` green. Log: T3.19 |
| T3.20 | A watch timeout is not a task failure | ☐ | **P1** · `_backlog_drive_once` marks the entry `failed` whenever `_backlog_watch` hits `BACKLOG_WATCH_TIMEOUT_S` (1800 s) (`cli.py:1617-1632`), without asking the mesh for the task's real state — so a slow-but-alive task is recorded as FAILED and a retry budget is spent. Today's four T11.x failures in the driver log (`b-1edeec5b`, `b-c2fff242`, `b-28440cbb`, plus `b-329db96a`) are exactly this path, and `b-1edeec5b`'s mesh task `1a27fb4d75a5` was still parked in WAIT_INPUT (waiting for a human answer) when its 1800 s ran out — the task was not failed, only unwatched. Fix: on timeout call `_backlog_watch` once more via a direct `meshctl task`-equivalent state read; terminal state → record it, non-terminal → mark `stalled` (a state that keeps the mesh id, does not spend an attempt, and is re-watched on the next tick), and only `failed` when the mesh reports FAILED or the task id is unknown. Log the observed state on every tick. Acceptance: extend `tests/test_backlog_watch.py` to cover (1) timeout + mesh state RUNNING → `stalled`, attempts unchanged, (2) timeout + mesh state FAILED → `failed`, (3) timeout + unknown id → `failed`, (4) a `stalled` entry is re-watched instead of resubmitted; `pytest tests/test_backlog_watch.py tests/test_backlog_daemon.py -q` green. Recorded 2026-12-24: a backlog watch timeout is no longer a task failure — on `BACKLOG_WATCH_TIMEOUT_S` the driver reads the mesh task state directly (terminal state recorded as-is, non-terminal state recorded as stalled and re-watched, unknown task id failed); see the T3.20 log note at the end of this file and `docs/log/roadmap-log.md`. Log: T3.20 |
| T3.9 | Pheromone routing: init, selection, worker honouring, decay | ✅ | **P2** · §14.15.10 — `pheromone.py` (ACO score τ^α·η^β, seeded from the rescue matrix), selection via `route_strategy`, terminal-state deposits, periodic decay loop in the orchestrator |
| T3.10 | Swarm-to-human legibility (discussion first) | ⏸ | §14.15.11 · deferred, roadmap §22 |
| T3.21 | Roadmap ↔ Hermes-kanban sync: every memnc kanban task names its roadmap row (`Roadmap: T…`), files ad-hoc work (`Roadmap: new`), or marks pure operations with a reason (`Roadmap: none — <why>`); an audit reports drift and CI keeps board block and index current | ✅ | **P1** · **Done 2026-12-24:** `src/memnc/roadmap_kanban.py`, `scripts/roadmap_kanban.py --check`, 11 tests in `tests/test_roadmap_kanban.py`; `tests/test_roadmap_index.py` fails on a stale index; coder prompt acceptance and critic prompt DOCUMENTATION/ROADMAP CHECK (`PROMPT_VERSION` 1.4, `tests/test_role_prompts.py`); convention logged in `docs/log/roadmap-log.md` |

## E4 Task safety and human-in-the-loop

Phase 1. The safety valve for everything after it (issue #35, #37 Phase 1B).

| ID | Task | Status | Evidence / log |
|---|---|---|---|
| T4.1 | Lease by liveness: heartbeat-age reap, explicit requeue event, DLQ | ✅ | **P1** · P5.1 (§19.2); `tests/test_p51_liveness.py` + `tests/test_reaper_hardening.py` → 21 passed (heartbeat-age reap, requeue event, DLQ) |
| T4.2 | Mid-turn suspension: `AWAITING_HUMAN` + continuation cursor | ☐ | **P1** · P5.2 (§19.2) |
| T4.3 | Pre-act guard: per-role tool allowlists, destructive-command cards | ✅ | **P1** · P5.3 (§19.2); `tests/test_safety_guard.py` + `tests/test_tool_scope.py` → 18 passed (allowlists, card, approve/deny, ledger) |
| T4.4 | Blinded critic JSON gate, duplicate-diff escalation | ✅ | **P1** · P5.4 (§19.2); `tests/test_critic_gate.py` → 20 passed (blinded prompt, JSON gate + retry, duplicate-diff escalation) |
| T4.5 | Confidence-triggered ask (deterministic triggers only in v1) | ✅ | **P1** · P5.6 (§19.2); `tests/test_clarify.py` + `tests/test_clarify_sweep.py` → 20 passed (deterministic triggers, ask path, sweep) |
| T4.6 | `WAIT_INPUT` ask/answer, clarify-before-human, `meshctl answer` | ✅ | §19.1 (built, but slot-parking) |
| T4.7 | Typed budget failures: turn limit, step limit, timeout and empty answer are distinct failure kinds, and a retry gets one bounded budget extension | ✅ SHIPPED | **P1** · extends `failclass.py`; the extension comes from the route profile (T6.7, T6.8) · `src/memnc/failclass.py`, `src/memnc/confidence.py`, `tests/test_failclass_budget.py` |
| T4.8 | Stuck work escalates through the existing ask/consult path and the review ladder (plan §6.4), not a silent retry; the critic-coder deadlock streak uses the same path | ✅ | **P1** · plan §6.4; `tests/test_escalation.py` → 7 passed (reuse of `clarify.py` (M16) ask/consult path, `critic_streak` deadlock escalation, cloud only at the last ladder rung) |
| T4.9 | Answering a parked task must not require registry-write authority | ✅ | **P2** · **Done 2026-12-24:** `check_control` + capability sets, `meshctl grant --caps`; `tests/test_acl_control.py`, `tests/test_acl.py`, `tests/test_control.py` green; no code-level unblock needed. `_on_control` (`orchestrator.py:538`) sends every control action through `check_registry_write(grant, agent_id)`, `answer` included, so an agent that only needs to answer a `WAIT_INPUT` question needs a full CHAIN grant — `--by hermes` is denied and the working call is `--by meshctl`. `GrantLevel` (`schema.py:541`) knows only `root`/`chain`/`auto`, all-or-nothing. Split the gate into `check_control(grant, agent_id, action)`: `answer` and `retry` need `mesh.answer`/`mesh.retry`, while `submit`, `cancel`, `shutdown`, `stop_worker` keep CHAIN; a CHAIN grant implies every capability, so no identity loses access. `meshctl grant <agent> --caps answer,retry` stores and prints the set. Acceptance: `tests/test_acl.py` covers (1) an answer-only grant answers and is denied for `submit` and `shutdown`, (2) a CHAIN grant does both, (3) no grant → denied with the missing capability named, (4) the handler passes `action` into the check; `pytest tests/test_acl.py tests/test_control.py -q` green. Unblock without code: `meshctl grant hermes --level chain`. Log: T4.9 |

*Note (T4.1 ✅ built and verified):* leases are held by liveness, not just claim age — a worker whose
heartbeat goes silent past the TTL is reaped immediately (`leases.py`,
orchestrator), so a dead worker's in-flight task is not lost. Reaping publishes
an explicit `mesh.task.<id>.requeue` event with a reason, so schedulers and
backlog state converge instead of relying on timeouts, and one `claim.reaped`
ledger entry records it. Tasks that exhaust their requeue/lease budget land in
the dead-letter queue (DLQ) for human review rather than silent redelivery.

**Exit criteria:** kill -9 a coder mid-task → exactly one `claim.reaped`, one
completion, no duplicate DONE; park mid-tool-loop, answer 30 min later, no
repeated side effects; no destructive shell command without a human approval
event in the ledger.

## E5 ELITE evolution

*Proposal (issue #36), not specification. The plan does not describe it.*

Issue #36, on the existing planner→coder→critic pools. No new roles.

| ID | Task | Status | Evidence / log |
|---|---|---|---|
| T5.1 | `meshctl evolve` + evolution ledger (`m_t`) | ⏸ | P6.1 (§19.3) · deferred, roadmap §22 |
| T5.2 | Worktree sandboxing, one tree per hypothesis | ✅ | P6.2 · deferred, roadmap §22 |
| T5.3 | Deterministic gates `G_exp` / `G_acc` (zero LLM calls) | ⏸ | P6.3 · deferred, roadmap §22 |
| T5.4 | Synthesis prompt: classify children, reimplement `Δ_int` | ⏸ | P6.4 · deferred, roadmap §22 |
| T5.5 | Per-generation observability, `/approve_promote` before hot-reload | ⏸ | P6.5 · deferred, roadmap §22 |
| T5.6 | First real run: 10 generations, width 7, idle window | ⏸ | P6.6 · deferred, roadmap §22 |
| T5.7 | Consolidation step: finished worktree runs become one reviewed PR on upstream | ✅ | **P1** · single-flight rebase onto `origin/main`, one coder conflict repair, `ruff`/`ty`/`pytest`, critic keep/drop/split, one PR per batch; `main` stays branch-protected. Implemented as `scripts/mesh-consolidate.sh`; design + implementation notes: log 2026-12-10, 2026-12-12. Usage: docs/mesh-worktrees.md §Consolidation |

## E6 Routing and learning

Issue #37 Phase 2. Start with deterministic pheromone thresholds; the GNN only
once the ledger holds enough tasks to train on.

| ID | Task | Status | Evidence / log |
|---|---|---|---|
| T6.1 | Experience graph: deposit wiring, trace query, synergy aggregation | ✅ | **P2** · §14.12, §14.13 Steps 1–3; substrate exists (`observations`, `experience`, `synergy`) — deposit wiring, trace query, and synergy aggregation complete and verified |
| T6.2 | Heterogeneous observation graph + link predictor (RGCN/GraphSAGE) | ⏸ | P7.1 (§19.4) · deferred, roadmap §22 |
| T6.3 | Cold start `W_proj` from frozen LLM hidden states | ⏸ | P7.2 · deferred, roadmap §22 |
| T6.4 | `MODEL_WORLD` role (`Qwen-AgentWorld-35B-A3B`), surprise signal | ⏸ | P7.3 — only item allowed to add hardware · deferred, roadmap §22 |
| T6.5 | Probes: `THEORIZE → PROBE → VERIFY`, `<2 s`, no side effects | ⏸ | P7.4 · deferred, roadmap §22 |
| T6.6 | Role LoRAs: trajectory export, training, Fisher-Merge, pinning | ⏸ | P7.5 · deferred, roadmap §22 |
| T6.7 | Capacity profile per node:model: candidate probation (20 tasks), Wilson-bound promotion, half-life decay | 🟡 | **P1** · plan §6.5; `capacity.py` and 7 tests; not yet read by the roster (T6.8) |
| T6.8 | Roster and budgets read the profile: Thompson selection over proven routes, 5 % candidate share, per-route step and timeout budgets; per-role budgets become the prior | ✅ | **P1** · plan §6.5 and §6.4; roster/budgets read the capacity profile with Thompson selection, 5 % candidate share, per-route budgets; replaces the unwired `adaptive.py` learner |
| T6.9 | Score panel: independent blind judges, log-odds pooling, ledger weights | ☐ | **P1** · the judge panel replaces the critic as quality gate; T4.4 stays the risk gate. 2–3 judges score the same artifact blind and return strict JSON (per-criterion scores plus defect list, no prose), pooled as log-odds; weights come from each model's verified ledger hit rate with half-life decay (reuse T6.7 math), never self-reported confidence. Flag `judge.panel` default off. Acceptance: unit tests for pooling, decay and the one-judge fallback; a run over 3 stored artifacts; no credits and no QV (rejected 2026-12-11: it aggregates preference intensity, not correctness). Do not start before T3.12 lands. Log: 2026-12-11 |

## E7 Model intelligence

Prompt- and weight-level learning that is already measured.

| ID | Task | Status | Evidence / log |
|---|---|---|---|
| T7.1 | GEPA prompt evolution (mutation + Pareto crossover, live driver) | ✅ | §15.3 item 4 — frontier covers 3/3 seed failures; multi-rep validation open |
| T7.2 | Arm D adversarial refinement mesh | 🗑 | §15.3 item 3 — 33/40 @ ~4800 tok, fails the cost gate; mesh stays supervisor-of-one |
| T7.3 | ACE experience store (append-only bullets, guarded merge) | ✅ | §15.3 item 5 |
| T7.4 | Parametric memory: LoRA + EWC, trajectory export per role | ⏸ | §19.1, P2b — external training repository · deferred, roadmap §22 |
| T7.5 | Parametric-memory counter-position (MAAI C2 critique) | ⏸ | §P2b counter-position |

## E8 Operator surfaces

Telegram, console, Hermes plugin.

| ID | Task | Status | Evidence / log |
|---|---|---|---|
| T8.1 | Inline keyboards for gates and control actions | ✅ | §14.11 P0.1 |
| T8.2 | Short task IDs (unambiguous prefixes) | ✅ | §14.11 P0.2 |
| T8.3 | `/status` one-shot digest | ✅ | §14.11 P0.3 |
| T8.4 | Failure-first notifications with cause + retry buttons | ✅ | §14.11 P0.4 |
| T8.5 | Quiet event stream, verbose override | ✅ | §14.11 P1.8 |
| T8.6 | Model-suggestion flow on failure | ✅ | §14.11 P2.9 |
| T8.7 | Console v2: live view + problem surface | ✅ | **P2** · §14.10 (shipped 2026-11-27) |
| T8.8 | Hermes plugin as second approval surface | ✅ | §14.9 · **P2**: first check the Hermes agent that already exists in the Synadia agents project (T11.24) |
| T8.9 | Telegram write commands need an allow-listed sender (`TELEGRAM_ALLOW_USERS`) | ✅ | PR #42 merged; unit tests in CI; live check: set your user id, confirm a non-listed member is refused |

## E9 Fleet and model serving

Per-node llauncher, monitors, the model index.

| ID | Task | Status | Evidence / log |
|---|---|---|---|
| T9.1 | Per-node llauncher instead of Ollama-in-Docker | ✅ | §15.4.4, §18.3 |
| T9.2 | Monitor MCP tools | ✅ | §18.1 |
| T9.3 | Throughput verdict | ✅ | §18.2 |
| T9.4 | Model/server index (host file, not in the repo) | ✅ | **P2** · created; node-c entry [x] done (2026-12-11; mesh task `1a212916ac96…`) |
| T9.5 | node-c: update to HEAD + Inkling-2-Mini iGPU evaluation | ✅ | **P2** · done via mesh tasks `1a212915d13e…`, `1a2129169b3b…`, `1a2662b83db612fb47c891e` (step s4); evidence in docs/log/roadmap-log.md |
| T9.6 | LAN model sharing and demand planning | ☐ | **P2** · §14.7 |
| T9.7 | Model-management twin: health announce and capability matrix (MM1) | ✅ | **P2** · COMPLETED: MM1 closed — `mesh.node.health` now carries the full capability matrix fields; MM2–MM5 remain open (docs/model-management.md) |
| T9.8 | Twin collected by the orchestrator; `mesh.resources.view` request/reply endpoint (MM2) | 🟡 | **P2** · collection is built (`_on_health`); the endpoint does not exist |
| T9.9 | Planner allocation as structured output, executed by the orchestrator (MM3) | ✅ | **P2** · planner view permission on the model-management twin granted; structured allocation output parsed and executed by the orchestrator |
| T9.10 | Serving and control adapters: llauncher, Ollama, docker, llama-server (MM4, `memnc.control`) | 🟡 | **P2** · adapters and tests exist; not verified on the fleet; drain intents are in the code |
| T9.11 | Cost model from measured load times (MM5) | ⏸ | not built · deferred, roadmap §22 |

## E10 Distribution and docs

| ID | Task | Status | Evidence / log |
|---|---|---|---|
| T10.1 | Ship-gate V2 | ✅ | §16.2 |
| T10.2 | Distribution and deployment | ☐ | **P2** · §14.8 |
| T10.3 | Docs cleanup, design notes absorbed | ✅ | §16 |
| T10.4 | AutoSwarm outlook (heterogeneous harnesses under one roof) | ⏸ | §14.5 |
| T10.5 | Not-pursuing list | 🗑 | §"Not pursuing" |
| T10.6 | Release workflow: read-only default, tag-to-version check, publish after build | ✅ | PR #40 merged; actionlint in CI |
| T10.7 | Docs and tracked content: English, no personal names or dates, existing links | ✅ | PRs #40, #43 merged; decisions in §16 log |

## E11 Security and trust

Release-review findings and the open items of plan §21. Plan §21 holds the
reasoning; this table is the tracker. Status `🟡` on the #47 rows means: built,
covered by CI, **not yet run on the live two-node mesh**.

| ID | Task | Status | Evidence / log |
|---|---|---|---|
| T11.1 | Node users cannot write `mesh_grants` / `mesh_revocations` or reshape streams (deny list in `gen_nkeys`) | ✅ | **P0** · PR #47; live check pending (T11.20): node-user `put` to `mesh_grants` refused, orchestrator unaffected |
| T11.2 | Heartbeat grants take the node from the subject; revoked nodes skipped | 🟡 | **P0** · PR #47; live check: a forged `node` in a heartbeat payload grants nothing |
| T11.3 | Trust credit on claim only for ids that hold a grant | 🟡 | **P0** · PR #47; CI tests the claim path with stand-ins |
| T11.4 | Done-gate decides the outcome before observations and pheromones are deposited | 🟡 | **P0** · PR #47 |
| T11.5 | Commands for finished or cancelled tasks are acknowledged, not run | 🟡 | **P0** · PR #47 |
| T11.6 | Experience store writes hold an advisory lock per load-modify-save | 🟡 | **P0** · PR #47; per-host lock, not cross-host |
| T11.7 | VRAM reservation released when the task is terminal | 🟡 | **P0** · PR #47 |
| T11.8 | Model-transport names are one safe path component | ✅ | PR #41 merged; unit test in CI |
| T11.9 | Approve/reject model requests: exact id or unique prefix of 6+ characters | ✅ | PR #41 merged; unit test in CI |
| T11.10 | Bounded submission size, depth and revisions; submit failures reported | ✅ | PR #46 merged; unit tests in CI |
| T11.11 | Harness children get the allow-listed environment (`OPENCODE_ENV_PASS`, `PI_ENV_PASS`) | ✅ | PR #41 merged |
| T11.12 | Token-mode branch removed from compose (`NATS_CONF:?` only) — plan §21.4 item 1 | ✅ | **P1** · done: compose requires `NATS_CONF`, the `NATS_TOKEN` branch and env are gone from both compose files, and `tests/test_nats_bind_default.py` guards against reintroducing token mode |
| T11.13 | NATS bind address: plan §21.2 says loopback by default, compose publishes 4222 and 6222 on all interfaces | 🟡 | **P1** · `NATS_BIND` defaults to 127.0.0.1 (commit d65aebd); a multi-host hub must set it; live check on the owner's hub open |
| T11.14 | Image pins by digest (`nats`, `python`) and `pip-audit` / `trivy` in CI — plan §21.4 item 2 | ✅ | **P2** · **Done 2026-12-24:** `nats:2.10-alpine@sha256:b83efabe…` and worker `python@sha256` pinned, `Makefile audit` present, `.github/workflows/security-audit.yml` tracked; `tests/test_image_pins.py` green |
| T11.15 | Container hardening profile as an opt-in override — plan §21.4 item 3 | ✅ | **P2** · **Done 2026-12-24:** `docker-compose.hardened.yml` (read-only root, dropped caps, no-new-privileges) as an override; `tests/test_compose_hardening.py` green; base compose unchanged |
| T11.16 | Per-task subject isolation (NATS accounts) — plan §21.4 item 4 | ⏸ | only if untrusted nodes ever join |
| T11.17 | SSH broker: workers never hold keys; each use needs human approval (Telegram or CLI). Also drops the `~/.ssh` and opencode-config mounts from worker containers (review F4) | ✅ | **P1** · **Done 2026-12-24:** `ssh_broker.py` (single-use approvals, TTL/deny, audit), CLI + Telegram callbacks; `tests/test_ssh_broker.py` and `tests/test_ssh_cli.py` green; compose mounts no `~/.ssh` or opencode config |
| T11.18 | Zero trust: signed messages checked against roster keys; per-node subject scopes; no shared token in the trust model | 🟡 | **P1** · **Partial 2026-12-24:** `trust.py`/`spiffe.py` and their test suites exist; per-node NATS subject scopes and the shared-token removal are the open half |
| T11.19 | Snapshot and backlog compare-and-swap with a defined retry rule; command matching against the current attempt; `workflow_state` pruning | ✅ | **P1** · **Done 2026-12-24:** CAS `expected_revision`, retry rule, attempt-matched command handling and `prune_workflow_state` companion-key cleanup; `tests/test_bus_cas.py` and `tests/test_command_finished_task.py` green |
| T11.20 | Live verification of #47 on both nodes (T11.1–T11.7) and the history rewrite (owner force-push of `main`) | 🟡 | **P0** · **Partial 2026-12-24:** `scripts/verify_t11_live.sh` + report exist; the run recorded 14/14 `BLOCKED` (no node URLs configured), so zero probes PASS and the owner force-push is still pending |
| T11.21 | Watch timeout must not start a second run while the first is still alive: cancel the mesh task or wait for its terminal state (review F6) | ☐ | **P1** · the timeout itself is fixed; the cancel subject needs a decision |
| T11.22 | Pin the opencode installer by version and checksum in the worker image (review F10) | ✅ | `OPENCODE_VERSION` + `OPENCODE_INSTALL_SHA256` in `docker/worker.Dockerfile`; a wrong digest fails the build; base image is digest-pinned (T11.14) |
| T11.24 | Presence and discovery use the NATS micro-service API ($SRV, service endpoints). NATS is CNCF graduated and runs NVIDIA's AI-factory event bus (DSX Exchange). The Synadia Agent Protocol draft is an optional interop profile, not a dependency. The roster KV stays as the cache | 🟡 | **P1** · **Partial 2026-12-24:** NATS service endpoints and `tests/test_presence_discovery_nats.py` exist; one live node-to-node discovery run is missing | standard (NATS; plan D2, D7) |
| T11.25 | Workload identity: short-lived, attestable SPIFFE-compatible identities issued at enrollment. NATS credentials stay NKey-based. Replaces the "no CA" rule (plan §21.1 rule 3, D4, D7) | 🟡 | **P1** · **Partial 2026-12-24:** SPIFFE identities + enrollment code, `tests/test_spiffe.py` and `tests/test_trust.py` exist; no live expiry/rotation run | standard. Enrollment stays one command |
| T11.26 | Cross-vendor agent handoff through an A2A v1.0 gateway at the edge. A2A is hosted by the Agentic AI Foundation, which AWS, Google, Microsoft, OpenAI and Anthropic belong to. MCP stays the tool surface (plan D6, D7) | ⏸ | **P1** · evidence: `docs/a2a-gateway.md` — design note is delivered there; implementation is deferred until the P0 live checks (T11.20) close |
| T11.27 | Observability follows the OpenTelemetry GenAI semantic conventions (agent spans, token and cost metrics). Adopted by Google Cloud, AWS, Azure and Datadog. Telemetry is logs and monitoring tools today | 🟡 | **P1** · **Partial 2026-12-24:** `observability.py` + `tests/test_observability.py` exist; spans and metrics are not wired into the orchestrator/worker and there is no live export | standard (CNCF; plan D7) |
| T11.28 | Per-role tool scope: planner and critic get read-only tools, coder keeps write and shell. Enforced in the list offered to the model and at dispatch (AGENTS.md: tool scope is per role) | ✅ | **P0** · PR #49 merged (33a1ad9); CI green; tests in `tests/test_tool_scope.py` |
| T11.23 | Pheromone slug migration: entries keyed before the `_SLUG_BAD` change are orphaned (review F11) | ✅ | **P2** · decided 2026-12-16: **drop, no re-key**. Live check (`mesh_pheromones`, orchestrator NKey): 13 cells, all task-class slugs (`test/generic/docs/feature/fix/infra/research/bench` + seed edges A/B/C), zero legacy prompt-prefix keys. `memnc learn rebuild` folds the observation log and `replace_all()` deletes every key not in the fold, so a leftover orphan dies on the next rebuild. Re-keying was wrong anyway: the old prefix keys gave one cell per task (n=1) — the reason `taskclass.task_class` exists |
| T11.29 | Project dimension: `projects.toml` registry (name, roadmap, kind, repo_root, bucket), per-project row readers (`board.rows` for code, `projects.research_rows` for checkbox roadmaps), read-only union view. The board stays one renderer; a project is a column, not a second board | ✅ | **P1** · `src/memnc/projects.py`, `scripts/board.py --all` / `--project`; 6 tests in `tests/test_projects.py` |
| T11.30 | Per-project execution routing, decided at claim: the task carries its project and runner labels, the node compares them against what it advertised (bucket, repository, labels), and only a matching instance claims. Needs `Project.bucket` to reach the task, `BacklogStore(bucket=)` instead of the module constant, and a project label in the claim predicate | ✅ | **P1** · `BoardTask.project/kind` from the union view → `Submission(text, project, kind, bucket, labels)` (`board_feed.py`) → `TaskNeeds.labels` at submit (`cli.py`); `Project.labels` from `projects.toml` (`theta` requires `theta`), `BacklogStore(bucket=)`; `satisfies()` already gates on labels before the role check, so a code node cannot claim a research row. 3 tests in `tests/test_board_feed.py`. Not exercised live: no node advertises `theta` yet, so theta rows stay unclaimed by design |
| T11.31 | Research harness (`kind = "research"`): no worktree, run one command on a named node, record seed, GPU and artifact paths as JSONL, and point the board row's evidence at the artifact. Acceptance: TH-02 runs end to end from a board row and the artifact survives a worker restart | ⏸ | **P1** · DEFERRED until T11.30; theta runs stay manual |
| T11.32 | Workflow files: CI shape (`jobs`, `needs`, `runs-on`, `steps` as `run` or local `uses:`), validated before dispatch. `runs-on` compiles into the task's claim predicate (the node matches it against its own labels at claim time, no routing table), `environment:` is a human gate, an unknown key or a marketplace action is an error. `workflows/coding.yml`, `workflows/research.yml`, composite actions in `.memnc/actions/` | ✅ | **P1** · `src/memnc/workflow.py`, `scripts/workflow.py lint/plan`, 12 tests in `tests/test_workflow.py`; lint reports `research.yml: 5 jobs, 7 steps, 1 gate, 2 local actions, labels gpu:amd, self-hosted` |
| T11.33 | Workflow executor: one workflow run becomes mesh tasks, one job per task, and the job's `runs-on` labels travel with the task so a node decides at claim (`try_claim` → `satisfies`) whether it may take it. A gate job parks as `WAIT_INPUT`, every step's output and artifact path lands in the run record. A planner authors the file and uses the validator's message as its repair signal | ⏸ | **P1** · DEFERRED: `src/memnc/executor.py` dispatches jobs in `needs` order with labels in `needs.labels`, gate jobs at `gate="always"`, `${{ needs.x.outputs.y }}` resolution and a per-run JSON record; `scripts/workflow.py run [--dry-run]`. Dry run verified against `coding.yml`. Missing: the live path returns only a task id, so a later job's `needs` outputs stay unresolved until the mesh result is fed back (poll or `JobResult` from the caller); no live run yet, mesh is off |

**Exit criteria:** every 🟡 row above has a live check recorded in
`docs/log/roadmap-log.md`; T11.12 and T11.13 have a decision recorded in plan
§21; no open security item lives only in the plan.

## Sequencing

**Priorities** (a status change, not a removal; every row stays in its table):

- **P0 — decides the direction:** T3.8 benchmark (single agent vs pipeline on our own tasks);
  T3.11 rerun (one judge, no ceiling); T3.12 arm V, the verifier baseline every swarm arm must beat;
  T11.20 live checks of PR #47 on two nodes; T1.4 node-c back on the bus.
- **P1 — next:** E4 (T4.1–T4.8, safety); E6 T6.7–T6.9 (capacity profile, probation, judge panel, plan §6.5); T3.13 evidence-delta stop; standards T11.24 (presence) and T11.25 (workload
  identity); T11.17 SSH broker; T11.18 signed messages; T2.6 foreign-agent routing through the standards; T11.26 A2A gateway and T11.27 OpenTelemetry (both raised from P2).
- **P2 — later:** T3.14 ablation of arm V vs panel (gated by T3.12 and T6.9), T8.7 console, T8.8 Hermes through the standards, T9.4–T9.10 fleet work,
  T10.2 distribution, T11.14 digest pins, T11.15 hardening profile.
- **⏸ deferred (kept, not removed):** E5 (ELITE), E6 except T6.1, T6.7, T6.8, T6.9, T7.4 (LoRA memory),
  T9.11 (cost model), T3.10 (swarm-to-human legibility). They resume after P0 gives evidence.

The earlier ordering is kept below for reference.

1. **E4** — T4.1, T4.2, T4.3, T4.4 in that order; each ships ledger event +
   Telegram card + console rendering + one kill-surviving test (§19.5).
2. **E5** — only after #35 criteria 1–3 pass live. T5.1 and T5.2 first; T5.6 is
   the acceptance run.
3. **E6** — T6.1 close-out, then T6.2 only when the ledger holds enough tasks;
   T6.4 decides node placement before any timeline is promised.
4. **Parallel, cheap:** T9.4/T9.5 (fleet bookkeeping), T8.7, T1.6.
5. **E11 live checks first:** T11.1–T11.7 need a two-node run before the next
   security change. T11.17 and T11.18 each start as their own design note.

---

## Log note — T3.20: a watch timeout is not a task failure (2026-12-24)

A backlog watch timeout no longer fails the task. On `BACKLOG_WATCH_TIMEOUT_S` the driver reads
the mesh task state directly instead of marking the entry failed. One-line summary: terminal
state recorded as-is, non-terminal state stalled and re-watched, unknown id failed (an unknown
task id is recorded as failed). Dated entry: `docs/log/roadmap-log.md` → "T3.20 — a watch
timeout is not a task failure (2026-12-24)".
