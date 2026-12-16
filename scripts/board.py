"""Regenerate the board block at the top of a project roadmap (see memnc.board).

    python scripts/board.py                  rewrite memnc's block (docs/roadmap.md)
    python scripts/board.py --check           exit 1 if memnc's block is out of date
    python scripts/board.py --all            read-only union of every project
    python scripts/board.py --project theta  read-only rows of one project
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from memnc.board import ROADMAP, tasks, updated  # noqa: E402
from memnc.projects import load, missing, rows  # noqa: E402

__all__ = ["ROADMAP", "tasks", "updated", "main"]


def _table(items: list[dict], with_project: bool) -> str:
    head = "| Project | ID | Task | State | Priority |" if with_project else "| ID | Task | State | Priority |"
    rule = "|---|---|---|---|---|" if with_project else "|---|---|---|---|"
    lines = [head, rule]
    for row in items:
        title = row["title"] if len(row["title"]) <= 80 else row["title"][:77] + "..."
        cells = [row["id"], title, row["state"], row["priority"] or "-"]
        if with_project:
            cells.insert(0, row.get("project", ""))
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    projects = load()
    absent = missing(projects)
    if absent:
        print(f"missing roadmap: {', '.join(absent)}", file=sys.stderr)

    if "--all" in argv:
        from memnc.projects import union

        print(_table(union({n: p for n, p in projects.items() if p.roadmap.exists()}), True))
        return 0

    if "--project" in argv:
        name = argv[argv.index("--project") + 1]
        if name not in projects:
            print(f"unknown project {name!r}; known: {', '.join(projects)}", file=sys.stderr)
            return 2
        items = [{**row, "project": name} for row in rows(projects[name])]
        print(_table(items, True))
        return 0

    text = ROADMAP.read_text(encoding="utf-8")
    new = updated(text)
    if "--check" in argv:
        if new != text:
            print("docs/roadmap.md: board block is out of date; run scripts/board.py", file=sys.stderr)
            return 1
        return 0
    if new != text:
        ROADMAP.write_text(new, encoding="utf-8")
        print("board block updated")
    else:
        print("board block already up to date")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
