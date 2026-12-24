"""Cross-check the roadmap against Hermes kanban tasks for one repo.

The roadmap is the durable plan and record; the kanban board is the execution
queue.  A task may be planned there before a roadmap row exists, so every task
carries one explicit link in its body:

    Roadmap: T3.19          existing row
    Roadmap: new            ad-hoc work; file a roadmap row before closing
    Roadmap: none — <why>   pure operations, no durable row needed

The audit only reads both sides; it never edits a task or a roadmap row.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

from . import board

MARKER = re.compile(r"(?im)^\s*roadmap\s*:\s*(T\d+\.\d+|new|none)\b[ \t]*(?:[—–-]\s*(.*?))?\s*$")
KANBAN_REF = re.compile(r"\bkanban:\s*(t_[0-9a-f]+)", re.I)


@dataclass(frozen=True)
class Link:
    kind: str  # "row", "new", "none" or "invalid"
    target: str = ""
    reason: str = ""


@dataclass(frozen=True)
class Finding:
    task_id: str
    kind: str
    detail: str
    title: str = ""

    def as_dict(self) -> dict:
        return {
            "task_id": self.task_id,
            "kind": self.kind,
            "detail": self.detail,
            "title": self.title,
        }


def parse_link(body: str | None) -> Link | None:
    """Return the task's roadmap marker, or None when it has none."""
    matches = list(MARKER.finditer(body or ""))
    if not matches:
        return None
    values = {m.group(1).casefold() for m in matches}
    if len(values) > 1:
        return Link("invalid", reason="multiple conflicting Roadmap: markers")
    match = matches[-1]
    marker = match.group(1)
    reason = (match.group(2) or "").strip()
    if marker.casefold() == "new":
        return Link("new", reason=reason)
    if marker.casefold() == "none":
        return Link("none", reason=reason)
    return Link("row", target=marker)


def _same_path(left: str | None, right: str | None) -> bool:
    if not left or not right:
        return False
    return os.path.normpath(os.path.expanduser(left)) == os.path.normpath(os.path.expanduser(right))


def audit(tasks: list[dict], roadmap_text: str, workspace: str) -> list[Finding]:
    """Every mismatch between kanban tasks for `workspace` and the roadmap."""
    rows = {row["id"]: row for row in board.rows(roadmap_text)}
    by_id = {str(task.get("id")): task for task in tasks if task.get("id") is not None}
    findings: list[Finding] = []

    for task in tasks:
        if not _same_path(task.get("workspace_path"), workspace):
            continue
        if task.get("status") == "archived":
            continue
        task_id = str(task.get("id") or "?")
        title = str(task.get("title") or "")
        link = parse_link(task.get("body"))
        if link is None:
            findings.append(
                Finding(task_id, "missing_link", "body has no 'Roadmap:' marker", title)
            )
            continue
        if link.kind == "invalid":
            findings.append(Finding(task_id, "invalid_link", link.reason, title))
            continue
        if link.kind == "none":
            if not link.reason:
                findings.append(
                    Finding(
                        task_id,
                        "missing_reason",
                        "'Roadmap: none' needs a short reason after '—'",
                        title,
                    )
                )
            continue
        if link.kind == "new":
            if task.get("status") == "done":
                findings.append(
                    Finding(
                        task_id,
                        "new_not_filed",
                        "ad-hoc task is done but no roadmap row was filed",
                        title,
                    )
                )
            continue
        row = rows.get(link.target)
        if row is None:
            findings.append(
                Finding(
                    task_id,
                    "unknown_row",
                    f"cites {link.target}, which is not a roadmap row",
                    title,
                )
            )
        elif task.get("status") == "done" and row["state"] == "SUBMITTED":
            findings.append(
                Finding(
                    task_id,
                    "done_but_row_open",
                    f"task is done but {link.target} is still ☐",
                    title,
                )
            )

    for row in rows.values():
        for ref in KANBAN_REF.findall(row.get("evidence", "")):
            if ref not in by_id:
                findings.append(
                    Finding(
                        ref,
                        "unknown_kanban_ref",
                        f"roadmap {row['id']} cites this task, which is not on the board",
                        row["title"],
                    )
                )
    return findings
