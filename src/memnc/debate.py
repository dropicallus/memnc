"""T3.13 wiring: turn a critique round into verifiable evidence facts.

``schema.should_stop``/``stop_trigger`` are the rule; this module produces their
inputs from what a round actually *did*: which checks failed, which defect ids
the critic named, and whether the diff changed. All three are observations about
artifacts, never about what a model said — approval and agreement stay out.

The worker calls :func:`next_round` after its gates ran, stamps the result on the
snapshot, and records exactly one ``debate.stop`` event when the rule fires.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from .schema import (
    CoderOutput,
    CriticOutput,
    EvidenceDelta,
    stop_trigger,
)

_ISSUE_TEXT_LIMIT = 200


@dataclass(frozen=True)
class DebateRound:
    """Evidence-shaped state carried from one critic round to the next."""

    issue_ids: tuple[str, ...] = ()
    code_fingerprint: str = ""
    check_ids: tuple[str, ...] = ()
    fruitless_rounds: int = 0


def issue_ids(critique: CriticOutput | None) -> tuple[str, ...]:
    """Stable identity per defect the critic named.

    ``file``/``line`` plus the issue text, so the same defect restated in other
    words but at the same place still counts as new — the text is the id, not a
    similarity score. Order-independent: two rounds naming the same defects in
    another order are equal.
    """
    if critique is None:
        return ()
    found = []
    for issue in critique.issues or []:
        text = " ".join((issue.issue or "").split())[:_ISSUE_TEXT_LIMIT]
        found.append(f"{issue.file or ''}:{issue.line if issue.line is not None else ''}:{text}")
    return tuple(sorted(set(found)))


def code_fingerprint(code: CoderOutput | None) -> str:
    """Digest of the written artifacts, order-independent.

    A revision that rewrites the same bytes is not a changed hunk; a revision
    that touches any file is.
    """
    if code is None or not code.files:
        return ""
    digest = hashlib.sha256()
    for artifact in sorted(code.files, key=lambda f: f.path):
        digest.update(artifact.path.encode("utf-8", "replace"))
        digest.update(b"\0")
        digest.update((artifact.content or "").encode("utf-8", "replace"))
        digest.update(b"\0")
    return digest.hexdigest()


def new_failing_checks(previous: DebateRound, checks: tuple[str, ...]) -> tuple[str, ...]:
    """Checks failing now that were not failing in the previous round."""
    seen = set(previous.check_ids)
    return tuple(sorted({c for c in checks if c not in seen}))


def next_round(
    previous: DebateRound,
    critique: CriticOutput | None,
    code: CoderOutput | None,
    checks: tuple[str, ...] = (),
) -> tuple[DebateRound, EvidenceDelta]:
    """Fold one critic round into the running fruitless counter."""
    ids = issue_ids(critique)
    fingerprint = code_fingerprint(code)
    fresh_checks = new_failing_checks(previous, checks)
    delta = EvidenceDelta(
        new_failing_check=bool(fresh_checks),
        new_defect_id=any(i not in previous.issue_ids for i in ids),
        changed_diff_hunk=bool(fingerprint) and fingerprint != previous.code_fingerprint,
    )
    fruitless = 0 if delta.has_evidence else previous.fruitless_rounds + 1
    return (
        DebateRound(
            issue_ids=ids,
            code_fingerprint=fingerprint,
            check_ids=tuple(sorted(set(checks))),
            fruitless_rounds=fruitless,
        ),
        delta,
    )


def round_and_trigger(
    previous: DebateRound,
    critique: CriticOutput | None,
    code: CoderOutput | None,
    checks: tuple[str, ...] = (),
    *,
    cap: int = 0,
    budget: int = 1,
) -> tuple[DebateRound, EvidenceDelta, str | None]:
    """``next_round`` plus the ``debate.stop`` trigger for this round, if any."""
    current, delta = next_round(previous, critique, code, checks)
    trigger = stop_trigger(current.fruitless_rounds, delta, cap, budget)
    return current, delta, trigger
