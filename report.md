# Stage 1/2 confirmation and stage 3 gap analysis — swarm-vs-single benchmark (roadmap §14.15.9, T3.8)

Read-only pass. Sources: `docs/roadmap.md` (board row T3.8, line 188; §14.15.9),
`docs/log/roadmap-log.md` lines 1643–1707 plus later entries (lines ~1862, ~2035, ~2137),
`src/memnc/bench/runner.py`, `src/memnc/bench/checkers.py`, `tests/test_bench_runner.py`,
`src/memnc/backlog.py`, `src/memnc/cli.py`, `src/memnc/config.py`, `src/memnc/backends/__init__.py`,
`scripts/backlog-driver.sh`.

## Stage 1 — confirmed done

- `src/memnc/bench/tasks.py` (334 lines): 24 tasks, 8 easy / 8 medium / 8 hard, stdlib-only,
  deterministic, no network; prompts name the produced file(s).
- `src/memnc/bench/checkers.py` (613 lines): one deterministic checker per task, plain asserts,
  no LLM judge. Protocol `check_<task_id>(workdir) -> list[str]`, empty list = pass.
  Optional sandboxed execution via `run_isolated()` (checkers.py:44) with a per-checker
  subprocess timeout (`timeout_s=60`, killed on expiry, checkers.py:74–75).
- `src/memnc/bench/solutions.py`: reference solutions; `verify_task()` is the single runner
  entry point. Covered by `tests/test_bench.py`.

## Stage 2 — confirmed done

`src/memnc/bench/runner.py` (932 lines):

- Constants: `MAX_REVISIONS = 3` (line 53), `REFLECTION_ROUNDS = 3` (line 54),
  `REP_TEMPERATURES = (0.0, 0.2, 0.4, 0.6, 0.8)` — 5 entries, seeded ladder, no RNG
  (line 56; applied at line 301 `REP_TEMPERATURES[rep % len(...)]`).
- Arms: `ARMS = ("A", "B", "C", "D", "P")` (line 58) — single-shot, self-reflect
  (up to `REFLECTION_ROUNDS` rounds, line 349), mesh planner→coder→critic loop
  (max `MAX_REVISIONS` revisions, line 501), adversarial arm D with evidence-gated
  verdicts (`adversarial_verdict_is_evidenced`, line 90), pheromone arm P
  (`_run_pheromone_arm`, line 378).
- One inproc `BenchEngine` (line 206) drives all arms through `make_backend(settings)`
  with identical role prompts; checkers never shown to models, scored once at the end.
- `build_suite()` (line 666) crosses arms × tasks × reps, capping reps at
  `len(REP_TEMPERATURES)` = 5 (line 674). CLI `--reps` defaults to 5 (line 887).
- Resumability: `_load_done()` (line 808) skips already-succeeded runs, retries runs
  that recorded an error (tests at tests/test_bench_runner.py:312, 324).
- Report: `write_report()` (line 691) emits success rates, Wilson intervals
  (`wilson_interval`, line 679), tokens, wallclock per arm.
- Tests: `tests/test_bench_runner.py` has 18 test functions covering arms A/B/C/D,
  report rows, resume semantics, model override.

## Stage 3 — what is still missing

### (a) Full seeded run with reps >= 5 — no persisted evidence in this checkout

- The machinery supports it (5-entry ladder, `--reps` default 5, resume support), but
  `docs/bench/` does not exist in this working tree (`ls docs/` shows no bench dir;
  `find` for `*report-full*` returns nothing). The log (lines ~1862, ~2035) claims a
  completed full seeded hard-tier run with `docs/bench/report-full-*.md`, but that
  artifact is absent here, so nothing is verifiable/persisted.
- Roadmap board still shows T3.8 as 🟡 partial (roadmap.md:188), and open P0 tasks
  T3.11 (rerun with one judge model + non-ceiling task set, resume saved results)
  and T3.12 (arm V) sit above it.
- Gap: execute and commit a full seeded run (`--reps 5` across the ladder, all arms,
  hard tier at minimum) and persist the JSONL + `bench-report.md` under `docs/bench/`,
  citing it in `docs/log/roadmap-log.md`. Proposed change point: run
  `python -m memnc.bench.runner --reps 5 --tiers hard` and commit outputs; no code
  change strictly required, only artifacts + log entry.

### (b) Raised inference timeout for long bench runs — no bench-side mechanism

- `Settings.inference_timeout_s = 180.0` (src/memnc/config.py:382) is passed straight
  into every backend by `make_backend()` (src/memnc/backends/__init__.py:96, 105).
- `BenchEngine.__init__` (runner.py:209–225) just does `settings or Settings()` and
  `make_backend(self.settings)`; there is no bench-specific timeout raise and no CLI
  flag (runner.py:874+ argparse has no timeout option). Because `Settings` has no
  `env_prefix`, the only lever is the ambient `INFERENCE_TIMEOUT_S` env var, which
  affects the whole node, not just bench runs.
- Gap: give the runner a way to raise the inference timeout for long bench runs, e.g.
  a `--timeout` CLI flag in `main()` (runner.py:874) that overrides
  `settings.inference_timeout_s` before `make_backend()` (runner.py:225), or a dedicated
  `bench_inference_timeout_s` setting. Proposed change points: `src/memnc/bench/runner.py`
  (`main`, `BenchEngine.__init__`), optionally `src/memnc/config.py`.

### (c) Nightly backlog integration — plumbing exists, but untested and rep-inconsistent

- Present: `src/memnc/backlog.py:40–54` defines `BENCH_NIGHTLY_ENV = "MEMNC_BENCH_NIGHTLY"`,
  `NIGHTLY_BENCH_TITLE`, `NIGHTLY_BENCH_PROMPT`, `bench_nightly_enabled()`;
  `src/memnc/cli.py:1788–1806` (`_ensure_nightly_bench`, called from `cmd_backlog_run`)
  seeds a deduplicated hard-tier-only bench entry when the flag is set;
  `scripts/backlog-driver.sh:34–40` reads the flag from env or `.env`.
- Gaps:
  1. The seeded prompt (backlog.py:45–51) pins `--arms A,B --reps 1 --tiers hard`.
     That is deliberate (cheap nightly) but contradicts the stage 3 goal of reps >= 5;
     decide explicitly whether nightly stays reps 1 or gets a weekly full-rep variant.
  2. No test coverage: `grep bench_nightly|NIGHTLY_BENCH tests/` returns nothing —
     `bench_nightly_enabled()` and `_ensure_nightly_bench()` are untested.
  3. The nightly entry is only seeded by `backlog-run`; nothing schedules the driver
     itself with the flag in a unit/timer beyond the shell script gate.
- Proposed change points: `src/memnc/backlog.py` (prompt/rep policy), new tests in
  `tests/` for the flag + seeding dedup, optionally `scripts/backlog-driver.sh`.

## Summary

Stage 1 and stage 2 are fully implemented and tested (18 bench-runner tests green per
the test file). Stage 3 lacks: (a) a committed full seeded reps>=5 run with artifacts
under `docs/bench/`, (b) a bench-scoped raised inference timeout (currently only the
node-wide 180 s default via `Settings.inference_timeout_s`), and (c) hardened nightly
integration (tests, and a decision on the reps=1 nightly prompt vs. the reps>=5 goal).
