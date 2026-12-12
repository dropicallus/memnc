# Stage 1/2 confirmation and stage 3 gap analysis — swarm-vs-single benchmark (roadmap §14.15.9, T3.8)

Read-only pass. Sources verified against the current checkout: `docs/roadmap.md`
(board rows lines 26, 188–190; §14.15.9), `docs/log/roadmap-log.md` lines
1643–1709, `src/memnc/bench/runner.py`, `src/memnc/bench/checkers.py`,
`tests/test_bench_runner.py`, `docs/bench/README.md`,
`docs/bench/swarm-vs-single.md`, `src/memnc/backlog.py`, `src/memnc/cli.py`,
`scripts/backlog-driver.sh`.

## Stage 1 — confirmed done

- `src/memnc/bench/tasks.py`: 24 tasks (8 easy / 8 medium / 8 hard), stdlib-only,
  deterministic, no network; prompts name the produced file(s).
- `src/memnc/bench/checkers.py`: one deterministic checker per task, plain
  asserts, no LLM judge. Protocol `check_<task_id>(workdir) -> list[str]`,
  empty list = pass. `verify_task()` is the single runner entry point.
- `src/memnc/bench/solutions.py`: reference solutions; covered by
  `tests/test_bench.py`.

## Stage 2 — confirmed done

`src/memnc/bench/runner.py`:

- Constants: `MAX_REVISIONS = 3` (line 54), `REFLECTION_ROUNDS = 3` (line 55),
  `REP_TEMPERATURES = (0.0, 0.2, 0.4, 0.6, 0.8, 0.1, 0.3, 0.5)` — **8 entries**,
  seeded ladder, no RNG (line 60; applied via `rep_temperature(rep)` at line 76,
  `REP_TEMPERATURES[rep % len(...)]`).
- Arms: `ARMS = ("A", "B", "C", "D", "P")` (line 96) — single-shot A,
  self-reflect B (up to `REFLECTION_ROUNDS` rounds, line 395), mesh
  planner→coder→critic loop C (max `MAX_REVISIONS` revisions, line 547),
  adversarial arm D with evidence-gated verdicts, pheromone arm P.
- One inproc `BenchEngine` drives all arms through the memnc backends with
  identical role prompts; checkers are never shown to models and score the
  final workspace once.
- `build_suite()` crosses arms × tasks × reps and **raises** when
  `reps > len(REP_TEMPERATURES)` (lines 731–734) — it refuses to silently cap
  reps, so reps may go up to 8. CLI `--reps` defaults to 5 (line 963).
- Resumability: saved results are skipped on rerun (same run ids
  `{task.id}__{arm}{rep}`), covered by `tests/test_bench_runner.py`
  (19 test functions, FakeBackend scripted).
- Report: `write_report()` emits success rates, Wilson intervals, tokens and
  wallclock per arm.

## Stage 3 — what is still missing

### (a) Full seeded run with reps >= 5 — machinery ready, artifacts not persisted

- The machinery is complete: 8-entry ladder, `--reps` default 5, resume
  support (run-id reuse for T3.11).
- `docs/bench/` **does exist**: `README.md` (report index) and
  `swarm-vs-single.md` (90-line narrative). But the narrative report itself is
  **partial**: "arm A hard tier 31/32 over 32 runs, paused; arms B and C not
  run" (roadmap.md:188; swarm-vs-single.md lines 26–43). A `find` for bench
  JSONL / `bench-report*` artifacts returns nothing — no full reps>=5 run
  output is committed.
- Open P0 blockers above it: T3.11 (rerun arms B/C with one judge model and a
  non-ceiling task set, resuming saved results; roadmap.md:189) and T3.12
  (arm V verifier baseline; roadmap.md:190).
- Board reconciliation: the board table (roadmap.md:26) shows T3.8 as
  `WORKING`; the plan row (roadmap.md:188) is 🟡 partial and its stage-3
  scope line lists "reps>=5 seeded ladder, raised inference timeout, nightly
  backlog wiring, first report" — of these, the ladder, the timeout and the
  nightly wiring are already in code; what remains is the executed run,
  persisted artifacts and the finished report.
- Gap: execute a full seeded run (`--reps 5`, all arms, hard tier at minimum),
  persist the JSONL + report under `docs/bench/`, cite in
  `docs/log/roadmap-log.md`. No code change strictly required; T3.11's
  single-judge/non-ceiling decision may need to land first.

### (b) Raised inference timeout — ALREADY IMPLEMENTED (correction to prior draft)

- `DEFAULT_INFERENCE_TIMEOUT_S = 900.0` (runner.py:70) vs the mesh-wide
  `Settings.inference_timeout_s = 180.0`; override chain via
  `resolve_inference_timeout()` (runner.py:79–94): `--timeout` CLI flag
  (line 974) wins, then `MEMNC_BENCH_TIMEOUT_S` (`BENCH_TIMEOUT_ENV`, line 71,
  validated: invalid/non-positive values logged and ignored), then the 900 s
  default.
- `BenchEngine.__init__` accepts `inference_timeout_s` and applies it via a
  per-engine `model_copy(update=...)` — never a shared Settings mutation
  (runner.py:~250–260); wired at lines 913 and 1010.
- Documented in `docs/bench/swarm-vs-single.md` lines 29–31.
- Remaining gap: **no test coverage** — `grep -n timeout
  tests/test_bench_runner.py` returns nothing; `resolve_inference_timeout()`
  precedence (flag > env > default, invalid-env fallback) is untested.
  Secondary question: whether 900 s suffices for hard-tier 32b runs is an
  empirical question answered only by the (a) run.

### (c) Nightly backlog integration — plumbing exists, untested and rep-inconsistent

- Present: `src/memnc/backlog.py:40–55` — `BENCH_NIGHTLY_ENV =
  "MEMNC_BENCH_NIGHTLY"` (opt-in, off by default), `NIGHTLY_BENCH_TITLE`,
  `NIGHTLY_BENCH_PROMPT`, `bench_nightly_enabled()`; `src/memnc/cli.py:1788`
  `_ensure_nightly_bench()` (called from `cmd_backlog_run`) seeds a
  deduplicated hard-tier entry; `scripts/backlog-driver.sh` reads the flag
  from env or `.env`; `docs/bench/README.md` documents the workflow.
- Gaps:
  1. The seeded prompt (backlog.py:45–50) pins `--arms A,B --reps 1 --tiers
     hard` ("must stay cheap"). That is a deliberate policy but contradicts
     the stage-3 reps>=5 goal; decide explicitly whether nightly stays reps 1
     or a weekly full-rep variant is added. The prompt also does not pass
     `--timeout`, relying on the 900 s default — acceptable but worth
     stating.
  2. No test coverage: `grep -rn "bench_nightly\|NIGHTLY_BENCH" tests/`
     returns nothing — `bench_nightly_enabled()` and `_ensure_nightly_bench()`
     (including dedup) are untested.
  3. Scheduling is only the shell-script env gate; nothing schedules the
     driver itself with the flag beyond that.
- Proposed change points: `src/memnc/backlog.py` (rep policy), new tests in
  `tests/` for flag gating + seeding dedup + timeout resolution.

## Summary

Stage 1 and stage 2 are fully implemented and tested. Of the stage-3 scope
(reps>=5 ladder, raised timeout, nightly wiring, first report): the 8-entry
seeded ladder, the 900 s bench timeout mechanism (`--timeout` /
`MEMNC_BENCH_TIMEOUT_S` / `resolve_inference_timeout()`) and the nightly
backlog plumbing all exist in code. What remains: (a) an executed full seeded
reps>=5 run with persisted artifacts under `docs/bench/` (currently the
committed report is partial — arm A hard 31/32, arms B/C pending, blocked by
P0 T3.11/T3.12), (b) tests for the timeout resolution chain, and (c) tests
for the nightly flag/seeding plus an explicit decision on the reps=1 nightly
prompt vs. the reps>=5 goal.