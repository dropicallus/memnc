"""Pure, LLM-free aggregation of bench run records into a behavior digest.

`behavior_digest(rows)` takes bench `RunResult`-shaped records (dicts or any
object exposing the same attribute names: `arm`, `prompt_version`,
`llm_calls`, `revisions`, `tokens_in`, `tokens_out`, `output_files`,
`issues`, `tier`, and optionally `success`/`solved`/`pass`) and aggregates
them per `(arm, prompt_version)`:

- median `llm_calls` per task
- median `revisions` per task
- sum of `tokens_in + tokens_out` over solved tasks only
- an issue-class histogram (issue class = first whitespace/colon-delimited
  token of each issue string, lowercased)
- solved count per tier

Solved/pass follows the bench runner convention (`src/memnc/bench/runner.py`):
a run is solved when it has no issues (and no error when the record carries
one) and produced at least one output file. An explicit `success`, `solved`
or `pass` field on the record wins when present.

The module is stdlib-only and duck-typed: it never imports LLM clients or
`memnc.bench.runner`, so it is safe to use from any layer. The returned dict
is JSON-serializable.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from statistics import median
from typing import Any

__all__ = ["behavior_digest", "issue_class", "is_solved"]

# Attribute names tried, in order, when reading a field from a record.
_FIELDS: dict[str, tuple[str, ...]] = {
    "arm": ("arm",),
    "prompt_version": ("prompt_version",),
    "llm_calls": ("llm_calls",),
    "revisions": ("revisions",),
    "tokens_in": ("tokens_in",),
    "tokens_out": ("tokens_out",),
    "output_files": ("output_files",),
    "issues": ("issues",),
    "tier": ("tier",),
    "error": ("error",),
    "success": ("success", "solved", "pass"),
}


def _get(row: Any, key: str, default: Any = None) -> Any:
    """Duck-typed field access: dicts by key, objects by attribute."""
    for name in _FIELDS[key]:
        if isinstance(row, Mapping):
            if name in row:
                return row[name]
        else:
            value = getattr(row, name, None)
            if value is not None:
                return value
    return default


def _as_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _as_list(value: Any) -> list:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def is_solved(row: Any) -> bool:
    """True when a bench row counts as solved.

    Mirrors the runner convention: no issues and no error, plus at least one
    output file (`output_files` may be a count or a list of file names).
    An explicit success/solved/pass flag on the record takes precedence.
    """
    explicit = _get(row, "success")
    if explicit is not None:
        return bool(explicit)
    issues = _as_list(_get(row, "issues"))
    error = _get(row, "error", "")
    output_files = _get(row, "output_files")
    if isinstance(output_files, (list, tuple, dict, str)):
        produced = len(output_files)
    else:
        produced = _as_int(output_files)
    return produced > 0 and not issues and not error


def issue_class(issue: str) -> str:
    """Class of an issue string: first whitespace/colon token, lowercased."""
    text = str(issue).strip()
    if not text:
        return "unknown"
    head = text.split(maxsplit=1)[0]
    return head.rstrip(":").lower() or "unknown"


def _digest_group(rows: list[Any]) -> dict[str, Any]:
    llm_calls: list[float] = []
    revisions: list[float] = []
    solved_tokens = 0
    solved = 0
    classes: Counter[str] = Counter()
    solved_by_tier: Counter[str] = Counter()

    for row in rows:
        llm_calls.append(float(_as_int(_get(row, "llm_calls"))))
        revisions.append(float(_as_int(_get(row, "revisions"))))
        for issue in _as_list(_get(row, "issues")):
            classes[issue_class(issue)] += 1
        if is_solved(row):
            solved += 1
            solved_tokens += (
                _as_int(_get(row, "tokens_in")) + _as_int(_get(row, "tokens_out"))
            )
            solved_by_tier[str(_get(row, "tier", "?"))] += 1

    return {
        "tasks": len(rows),
        "median_llm_calls": median(llm_calls) if llm_calls else 0.0,
        "median_revisions": median(revisions) if revisions else 0.0,
        "solved": solved,
        "solved_tokens": solved_tokens,
        "issue_classes": dict(sorted(classes.items())),
        "solved_by_tier": dict(sorted(solved_by_tier.items())),
    }


def behavior_digest(rows: Iterable[Any]) -> dict[str, Any]:
    """Aggregate bench rows into a JSON-serializable behavior digest.

    Groups rows by `(arm, prompt_version)` under the key
    `"<arm>|<prompt_version>"`. Returns `{"groups": {...}, "totals": {...}}`.
    """
    groups: dict[tuple[str, str], list[Any]] = defaultdict(list)
    for row in rows or ():
        arm = str(_get(row, "arm", "?"))
        prompt_version = str(_get(row, "prompt_version", "?"))
        groups[(arm, prompt_version)].append(row)

    out_groups: dict[str, Any] = {}
    for key in sorted(groups):
        arm, prompt_version = key
        digest = _digest_group(groups[key])
        digest = {"arm": arm, "prompt_version": prompt_version, **digest}
        out_groups[f"{arm}|{prompt_version}"] = digest

    all_rows = [row for rows_ in groups.values() for row in rows_]
    totals = _digest_group(all_rows) if all_rows else {
        "tasks": 0,
        "median_llm_calls": 0.0,
        "median_revisions": 0.0,
        "solved": 0,
        "solved_tokens": 0,
        "issue_classes": {},
        "solved_by_tier": {},
    }
    totals = {"groups": len(out_groups), **totals}

    return {"groups": out_groups, "totals": totals}
