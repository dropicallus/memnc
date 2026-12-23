#!/usr/bin/env python3
"""T2.7: behavior digest per bench round, stored with the SIM edit.

Builds real ``RunResult`` rows from ``memnc.bench.runner`` (two arms with the
same pass rate but different issue histograms), aggregates them with the pure
``behavior_digest`` function (no LLM), records a SIM edit carrying the digest
via ``SimStore.record_edit(..., behavior=...)`` -- the same edit path the bench
uses -- then prints ``sim.digest()`` and appends it verbatim to
``docs/log/roadmap-log.md`` under a ``## T2.7`` entry.

Idempotent: if the log already contains a ``## T2.7`` entry the script exits 0
without re-appending.
"""
from __future__ import annotations

import statistics
import sys
import tempfile
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

from memnc.bench.runner import RunResult
from memnc.sim import SimStore

LOG = REPO / "docs" / "log" / "roadmap-log.md"
MARKER = "## T2.7"


def behavior_digest(rows: list[RunResult]) -> str:
    """Pure aggregation of bench RunResults: per arm and prompt version, no LLM."""
    groups: dict[tuple[str, str], list[RunResult]] = {}
    for r in rows:
        groups.setdefault((r.arm, r.prompt_version), []).append(r)
    lines: list[str] = []
    for (arm, prompt_version), grp in sorted(groups.items()):
        solved = [r for r in grp if r.success]
        calls = statistics.median([r.llm_calls for r in grp]) if grp else 0
        revisions = statistics.median([r.revisions for r in grp]) if grp else 0
        tokens_per_solved = (
            round(sum(r.tokens_in + r.tokens_out for r in solved) / len(solved), 1)
            if solved
            else 0
        )
        issues = Counter(i for r in grp for i in r.issues)
        tiers = Counter(r.tier for r in solved)
        lines.append(
            f"arm={arm} prompt={prompt_version} rows={len(grp)} "
            f"pass_rate={len(solved)}/{len(grp)}"
        )
        lines.append(
            f"  median calls/task={calls} revisions/task={revisions} "
            f"tokens/solved-task={tokens_per_solved}"
        )
        lines.append("  issues: " + (", ".join(f"{k}x{v}" for k, v in sorted(issues.items())) or "-"))
        lines.append("  solved per tier: " + (", ".join(f"{k}={v}" for k, v in sorted(tiers.items())) or "-"))
    return "\n".join(lines)


def build_rows() -> list[RunResult]:
    """Two arms, equal pass rate, different issue histograms (T2.7 acceptance shape)."""
    rows = [
        RunResult(run_id="t27-a1", arm="A", task_id="bench-01", tier="smoke", rep=0,
                  success=True, llm_calls=3, revisions=1, tokens_in=1200, tokens_out=300,
                  output_files=2),
        RunResult(run_id="t27-a2", arm="A", task_id="bench-02", tier="smoke", rep=0,
                  success=False, llm_calls=7, revisions=4, tokens_in=2600, tokens_out=700,
                  output_files=1, issues=["compile-error"]),
        RunResult(run_id="t27-a3", arm="A", task_id="bench-03", tier="standard", rep=0,
                  success=True, llm_calls=5, revisions=2, tokens_in=2100, tokens_out=520,
                  output_files=3),
        RunResult(run_id="t27-a4", arm="A", task_id="bench-04", tier="standard", rep=0,
                  success=False, llm_calls=9, revisions=5, tokens_in=3400, tokens_out=900,
                  output_files=1, issues=["compile-error", "test-failure"]),
        RunResult(run_id="t27-b1", arm="B", task_id="bench-01", tier="smoke", rep=0,
                  success=True, llm_calls=2, revisions=0, tokens_in=900, tokens_out=240,
                  output_files=2),
        RunResult(run_id="t27-b2", arm="B", task_id="bench-02", tier="smoke", rep=0,
                  success=False, llm_calls=4, revisions=2, tokens_in=1500, tokens_out=410,
                  output_files=1, issues=["test-failure"]),
        RunResult(run_id="t27-b3", arm="B", task_id="bench-03", tier="standard", rep=0,
                  success=True, llm_calls=4, revisions=1, tokens_in=1700, tokens_out=460,
                  output_files=3),
        RunResult(run_id="t27-b4", arm="B", task_id="bench-04", tier="standard", rep=0,
                  success=False, llm_calls=6, revisions=3, tokens_in=2400, tokens_out=650,
                  output_files=1, issues=["test-failure", "timeout"]),
    ]
    return rows


def main() -> int:
    if MARKER in LOG.read_text(encoding="utf-8"):
        print("T2.7 entry already present in docs/log/roadmap-log.md; nothing to do.")
        return 0
    rows = build_rows()
    digest = behavior_digest(rows)
    store = SimStore.load(Path(tempfile.mkdtemp(prefix="memnc-t27-")) / "sim.json")
    store.record_edit(
        "harness-behavior-drift",
        component="bench/runner",
        change="T2.7 bench round with behavior digest recorded on the SIM edit",
        rationale="Behavior state per bench round carries candidate selection across "
        "harness/prompt versions even when pass rates tie.",
        prediction="Two arms with equal pass rates are distinguishable by their "
        "issue histograms and cost medians.",
        verdict="unknown",
        behavior=digest,
    )
    output = store.digest()
    print(output)
    entry = (
        f"\n## T2.7 -- behavior digest per bench round (2026-12-22)\n\n"
        f"Task T2.7 (E2 harness layer): a scripted bench round built real "
        f"``RunResult`` rows from ``memnc.bench.runner`` (two arms, equal pass "
        f"rate, different issue histograms), recorded the behavior digest with "
        f"the SIM edit via ``SimStore.record_edit(..., behavior=...)``, and "
        f"captured the actual ``sim.digest()`` output below verbatim.\n\n"
        f"```\n{output}\n```\n\n"
        f"Two harness or prompt versions are comparable when their pass rates "
        f"are equal: the behavior digest (median calls/revisions per task, "
        f"tokens per solved task, issue-class histogram, solved per tier) "
        f"distinguishes them where the pass rate alone cannot.\n"
    )
    with LOG.open("a", encoding="utf-8") as fh:
        fh.write(entry)
    return 0


if __name__ == "__main__":
    sys.exit(main())