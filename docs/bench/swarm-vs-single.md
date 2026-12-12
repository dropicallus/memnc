# Swarm-vs-single benchmark report (roadmap §14.15.9 / T3.8)

Status: **partial** — arm A hard tier complete, arms B and C not run yet.
Roadmap row: T3.8 (`docs/roadmap.md`, Backlog and scheduling epic E3).
This is the first report in `docs/bench/`; see `README.md` for how to
regenerate and where future reports live.

## Benchmark setup

The harness lives in `src/memnc/bench/` (`runner.py`, `tasks.py`,
`verifier.py`, `checkers.py`) and drives the three arms defined in
roadmap §14.15.9:

- **Arm A — swarm.** The full multi-agent path: planner decomposes the
  task, coder/verifier roles run, the seeded pheromone field guides edge
  selection.
- **Arm B — single agent.** One agent solves the task alone, no
  decomposition, no swarm routing.
- **Arm C — pipeline/verifier baseline.** The structured pipeline path
  (related arm V, the verifier baseline every swarm arm must beat, is
  tracked separately under T3.12).

Determinism and fairness measures (stage 3):

- **Seeded temperature ladder.** One temperature per rep, identical
  across arms (`rep_temperature(rep)`); with reps >= 5 every
  (task, arm) cell is covered and reps beyond the ladder stay
  deterministic via modulo.
- **Raised inference timeout.** Hard-tier 32b runs need a much longer
  budget than the default `Settings.inference_timeout_s` (180 s);
  `resolve_inference_timeout()` applies the raised value for bench runs.
- **Nightly backlog wiring.** Opt-in via `MEMNC_BENCH_NIGHTLY=1`: the
  nightly bench entry is seeded into the backlog and the driver runs it,
  so results accumulate without manual invocation.
- **Run ids.** Each run is identified by `{task.id}__{arm}{rep}` and its
  artifacts are kept under the bench work root; reruns reuse the same run
  ids (required by T3.11 to resume saved results).

## Results so far

### Arm A (swarm), hard tier

**31 / 32 passed over 32 runs.** The arm is paused at this point pending
the T3.11 rerun; the single failure and the per-run detail are recorded
with the run results in the log (`docs/log/roadmap-log.md`, §14.15.9
slice entries) rather than duplicated here.

### Arms B and C

Not run yet. Until they are, no cross-arm comparison is possible and the
benchmark cannot conclude.

## Known caveats

- **Judges differ between arms (T3.11).** The judge model used for arm A
  is not the same one arms B and C would use, so scores across arms are
  not yet comparable. T3.11 is the prerequisite: rerun with **one judge
  model** for arms B and C, on a task set that is not at ceiling, while
  resuming the saved results (same run ids).
- **Ceiling effects.** The current task set saturates on arm A (31/32);
  the T3.11 task set must avoid ceiling so arm differences are visible.
- The benchmark is evidence for a go/no-go decision, not a ranking: it
  tells us whether the swarm path pays for itself on our own tasks.

## Go / no-go implication for E5 and E6 (§22)

T3.8 is the **P0** decision gate for the ELITE evolution (E5) and
routing-and-learning (E6) epics:

- **Go** requires arms A, B and C to be run with one judge model on a
  non-ceiling task set, plus the arm V verifier baseline (T3.12), and arm
  A to beat the single-agent and pipeline arms by a clear margin.
- **No-go** keeps E5 deferred and limits E6 to the rows already scheduled
  (T6.1, T6.7–T6.9); the ordering rule in §19.0 (P5/E4 before E5, E5
  before E6) stays binding either way.

Until T3.11 completes, the position is *no decision yet*: keep T3.8
`WORKING`, do not open E5/E6 work.

## Reproducing

```sh
# from the repo root, with the mesh runtime configured
python -m memnc.bench.runner --help   # arms, tiers, reps, timeout flags
```

Or let the nightly driver run it: set `MEMNC_BENCH_NIGHTLY=1` and let the
backlog driver pick up the seeded bench entry. New reports go in
`docs/bench/` with a one-line row in `docs/bench/README.md`; dated
evidence entries belong in `docs/log/roadmap-log.md`.
