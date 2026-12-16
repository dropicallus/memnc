# Benchmark reports

Canonical location for benchmark reports run from this repo. One file per
benchmark; add a row below for every new report. Dated evidence entries
still go in `docs/log/roadmap-log.md`.

## Reports

| Report | Roadmap ref | Status |
| --- | --- | --- |
| [swarm-vs-single.md](swarm-vs-single.md) | §14.15.9 / T3.8 | partial — arm A hard tier 31/32; arms B/C pending (T3.11) |
| [t3.11-rerun.md](t3.11-rerun.md) | T3.11 | deliverable written; execution parked (no live inference here) |

## Regenerating reports

- Harness: `src/memnc/bench/` — `python -m memnc.bench.runner --help`
  lists arms, tiers, reps and timeout options.
- Nightly runs: set `MEMNC_BENCH_NIGHTLY=1`; the backlog driver seeds and
  runs the bench entry automatically.
- Keep run artifacts under the bench work root; reruns reuse run ids
  (`{task.id}__{arm}{rep}`) so saved results can be resumed (T3.11).
