"""Staged evaluation: tier-stratified pre-screen, full run for the winner only.

Score every candidate on a fixed,
tier-stratified subset of the bench (2 easy + 2 medium + 2 hard = 6 of the
24 baseline tasks, seed recorded), keep only the subset winner, run the full
24 tasks on that winner, and write subset score, full score and their delta
into the SAME JSONL row. The delta per run is the calibration table: if it
drifts above the subset margin, the pre-screen is too small and the row says
so (``drift: true``).

Design notes:

* ``draw_subset`` is deterministic: it uses ``random.Random(seed)`` only, so
  the same seed always yields the same 6 task ids; different seeds may (and
  usually do) differ.
* ``run_staged`` wires subset -> winner -> full run and appends one JSONL row.
  The model is injected as a callable ``model(task_id, arm) -> score``; tests
  pass a fake so everything runs offline with no network.
* The CLI (``main``) accepts ``--screen N`` (default 6) and ``--arm`` for the
  screened arms A and V; ``N`` must be positive and divisible by the number
  of tiers (2 per tier).

Deliberately stdlib-only, mirroring ``memnc/bench.py``, so the module can be
imported without a live model or network.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

# Task tiers of the default 24-task baseline suite (8 tasks per tier).
TIERS: tuple[str, ...] = ("easy", "medium", "hard")

# Default pre-screen size: 6 of 24 tasks, 2 per tier.
SCREEN_SIZE: int = 6
FULL_SIZE: int = 24

# Arms accepted by --screen (arms A and V).
SCREEN_ARMS: tuple[str, ...] = ("A", "V")

# Model interface: (task_id, arm) -> score in [0.0, 1.0].
ModelFn = Callable[[str, str], float]

# Default margin above which a subset/full delta counts as drift.
DEFAULT_SUBSET_MARGIN: float = 0.15


def draw_subset(
    task_tiers: Mapping[str, str],
    seed: int,
    *,
    screen_size: int = SCREEN_SIZE,
) -> list[str]:
    """Deterministic tier-stratified draw of ``screen_size`` task ids.

    ``task_tiers`` maps task id -> tier name. The draw takes an equal slice
    per tier (``screen_size`` spread over the tiers present, by default 2
    easy / 2 medium / 2 hard) using ``random.Random(seed)``, so the same
    seed always yields the same ids and different seeds may differ.
    Raises ValueError on an unknown tier, a too-small task pool, or a
    ``screen_size`` that does not divide evenly over the tiers.
    """
    if screen_size <= 0:
        raise ValueError("screen_size must be positive")
    by_tier: dict[str, list[str]] = {tier: [] for tier in TIERS}
    for task_id, tier in task_tiers.items():
        if tier not in by_tier:
            raise ValueError(f"unknown tier {tier!r} for task {task_id!r}")
        by_tier[tier].append(task_id)
    for tier in by_tier:
        by_tier[tier].sort()  # stable pool before shuffling

    per_tier, remainder = divmod(screen_size, len(TIERS))
    if remainder:
        raise ValueError(f"screen_size {screen_size} does not divide over {len(TIERS)} tiers")
    rng = random.Random(seed)
    picked: list[str] = []
    for tier in TIERS:
        pool = by_tier[tier]
        if len(pool) < per_tier:
            raise ValueError(f"tier {tier!r} has only {len(pool)} tasks, need {per_tier}")
        chosen = rng.sample(sorted(pool), per_tier)
        picked.extend(sorted(chosen))
    return picked


def _mean(values: Iterable[float]) -> float:
    vals = list(values)
    if not vals:
        raise ValueError("cannot mean an empty sequence")
    return sum(vals) / len(vals)


def run_staged(
    task_tiers: Mapping[str, str],
    *,
    model: ModelFn,
    arm: str = "A",
    seed: int = 0,
    screen_size: int = SCREEN_SIZE,
    subset_margin: float = DEFAULT_SUBSET_MARGIN,
) -> dict[str, Any]:
    """Staged evaluation for one candidate arm; returns the JSONL row.

    1. Draw the deterministic subset (2/2/2 by default).
    2. Score the subset for the candidate (the subset pass; the winner of a
       multi-candidate screen is simply the arm with the best subset score,
       see ``promote``).
    3. Run the FULL suite on the winner only, then emit one row carrying
       ``subset_score``, ``full_score``, ``delta`` and the ``drift`` flag
       (set when the delta exceeds ``subset_margin``).
    """
    if arm not in SCREEN_ARMS:
        raise ValueError(f"arm {arm!r} is not screenable (expected one of {SCREEN_ARMS})")
    subset_ids = draw_subset(task_tiers, seed, screen_size=screen_size)
    subset_scores = [float(model(tid, arm)) for tid in subset_ids]
    full_ids = sorted(task_tiers)
    if len(full_ids) < len(subset_ids):
        raise ValueError("task pool smaller than the pre-screen subset")
    full_scores = [float(model(tid, arm)) for tid in full_ids]

    subset_score = _mean(subset_scores)
    full_score = _mean(full_scores)
    delta = full_score - subset_score
    return {
        "arm": arm,
        "seed": int(seed),
        "screen_size": int(screen_size),
        "subset_ids": subset_ids,
        "subset_score": subset_score,
        "full_score": full_score,
        "delta": delta,
        "subset_margin": float(subset_margin),
        "drift": abs(delta) > float(subset_margin),
    }


def promote(
    task_tiers: Mapping[str, str],
    *,
    model: ModelFn,
    candidates: Iterable[str],
    seed: int = 0,
    screen_size: int = SCREEN_SIZE,
    subset_margin: float = DEFAULT_SUBSET_MARGIN,
) -> dict[str, Any]:
    """Screen every candidate on the subset; only the winner gets the full run.

    Returns the winner's staged row (same shape as ``run_staged``) plus
    ``candidates`` and ``subset_scores`` so the promotion decision is
    auditable. Only the subset winner is passed to the full suite.
    """
    names = list(candidates)
    if not names:
        raise ValueError("no candidates to screen")
    unknown = [a for a in names if a not in SCREEN_ARMS]
    if unknown:
        raise ValueError(f"candidates {unknown} are not screenable (expected {SCREEN_ARMS})")
    subset_ids = draw_subset(task_tiers, seed, screen_size=screen_size)
    subset_scores = {
        arm: _mean(float(model(tid, arm)) for tid in subset_ids) for arm in names
    }
    winner = max(names, key=lambda a: subset_scores[a])
    row = run_staged(
        task_tiers,
        model=model,
        arm=winner,
        seed=seed,
        screen_size=screen_size,
        subset_margin=subset_margin,
    )
    row["candidates"] = names
    row["subset_scores"] = subset_scores
    return row


def append_jsonl(path: Path, row: Mapping[str, Any]) -> None:
    """Append one result row to the JSONL calibration file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(dict(row), sort_keys=True) + "\n")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="memnc-bench-screen", description=__doc__)
    parser.add_argument("--screen", type=int, default=SCREEN_SIZE,
                        help="pre-screen size (default 6; 2 per tier)")
    parser.add_argument("--arm", default="A", choices=SCREEN_ARMS,
                        help="candidate arm to screen (A or V)")
    parser.add_argument("--candidates", default="",
                        help="comma-separated arms to screen against (A,V); "
                        "only the subset winner runs the full suite")
    parser.add_argument("--seed", type=int, default=0, help="subset draw seed")
    parser.add_argument("--subset-margin", type=float, default=DEFAULT_SUBSET_MARGIN,
                        help="delta above this counts as drift")
    parser.add_argument("--out", default="bench-screen.jsonl",
                        help="JSONL file the staged row is appended to")
    return parser


def main(argv: list[str] | None = None, *, model: ModelFn | None = None) -> int:
    """CLI entry point. ``model`` is injectable for tests (default: stub)."""
    args = build_parser().parse_args(argv)
    if args.screen <= 0:
        raise SystemExit("--screen must be a positive integer")
    if args.screen % len(TIERS):
        raise SystemExit(f"--screen must be divisible by {len(TIERS)} (tiers)")
    candidates = [a.strip().upper() for a in args.candidates.split(",") if a.strip()]
    model = model or _stub_model
    try:
        from memnc.bench.tasks import load_tasks

        tasks = load_tasks()
        task_tiers = {t.id: t.tier for t in tasks}
    except ImportError:  # standalone script use: fall back to a synthetic pool
        task_tiers = {f"task-{i}": TIERS[i % len(TIERS)] for i in range(FULL_SIZE)}
    if candidates:
        row = promote(task_tiers, model=model, candidates=candidates,
                      seed=args.seed, screen_size=args.screen,
                      subset_margin=args.subset_margin)
    else:
        row = run_staged(task_tiers, model=model, arm=args.arm, seed=args.seed,
                         screen_size=args.screen, subset_margin=args.subset_margin)
    print(json.dumps(row, indent=2, sort_keys=True))
    try:
        append_jsonl(Path(args.out), row)
    except OSError as exc:  # read-only checkout / sandbox: row still printed
        print(f"warning: could not write {args.out!r}: {exc}", file=sys.stderr)
    return 0


def _stub_model(task_id: str, arm: str) -> float:
    """Deterministic offline stub score (no network), like bench_runner's judge."""
    import hashlib

    blob = f"stub|{arm}|{task_id}".encode()
    return (int(hashlib.sha256(blob).hexdigest()[:8], 16) % 1000) / 1000.0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
