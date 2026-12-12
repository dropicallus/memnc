"""Mesh impact ledger: what the mesh finished on its own vs what a human had to fix.

The question this answers, day over day, is *not* "are the tests green" but
"is the mesh carrying more of the work than last week, or is the human still
doing everything by hand".

    python scripts/mesh_ledger.py             # append a snapshot, rewrite today's note
    python scripts/mesh_ledger.py --dry-run   # print the numbers, write nothing

Data:
  * NATS KV  -> tasks (state, created_at/updated_at, revisions)
  * NATS KV  -> observations (outcome, error, route)

Written:
  data/ledger/snapshots.jsonl        one JSON line per run (append-only history)
  docs/ledger/YYYY-MM-DD.md          human-readable daily note (regenerated)

Human interventions live in docs/ledger/interventions.jsonl and are append-only:
    {"ts": "2026-11-27T09:10:00Z", "kind": "infra|code|ops|data",
     "area": "nats", "summary": "JetStream API wedged, restarted nats",
     "evidence": "jsz timeout 8s -> 200 in 0.8ms"}

`--intervene KIND AREA SUMMARY [EVIDENCE]` appends one entry, so the human side
of the ledger is as cheap to record as it is to do the work.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from memnc.bus import Bus  # noqa: E402
from memnc.config import Settings  # noqa: E402
from memnc.schema import TERMINAL_STATES, TaskState  # noqa: E402
from memnc.synergy import is_infra_error  # noqa: E402

SNAPSHOTS = ROOT / "data" / "ledger" / "snapshots.jsonl"
INTERVENTIONS = ROOT / "docs" / "ledger" / "interventions.jsonl"
NOTES = ROOT / "docs" / "ledger"


def now() -> datetime:
    return datetime.now(UTC)


def iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_ts(value: str) -> datetime | None:
    """snapshot timestamps are ISO-8601 with a Z; be lenient about naive values."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def load_lines(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows


def collect(tasks, observations) -> dict:
    """Turn raw mesh records into the numbers the ledger tracks."""
    states = Counter(t.state.value for t in tasks)
    done = [t for t in tasks if t.state is TaskState.DONE]
    failed = [t for t in tasks if t.state is TaskState.FAILED]
    active = [t for t in tasks if t.state not in TERMINAL_STATES]

    durations = []
    for t in done:
        start, end = parse_ts(t.created_at), parse_ts(t.updated_at)
        if start and end and end >= start:
            durations.append((end - start).total_seconds())

    infra = [o for o in observations if o.outcome != "done" and is_infra_error(o.error)]
    real_fail = [o for o in observations if o.outcome != "done" and not is_infra_error(o.error)]
    per_role: dict[str, dict[str, int]] = {}
    for o in observations:
        for role in o.route:
            slot = per_role.setdefault(role, {"n": 0, "done": 0})
            slot["n"] += 1
            slot["done"] += 1 if o.outcome == "done" else 0

    return {
        "captured_at": iso(now()),
        "tasks": {
            "total": len(tasks),
            "by_state": dict(sorted(states.items())),
            "done": len(done),
            "failed": len(failed),
            "active": len(active),
        },
        "attempts": {
            "revisions_total": sum(t.revisions for t in tasks),
            "reaps_total": sum(t.reaps for t in tasks),
        },
        "observations": {
            "total": len(observations),
            "done": sum(1 for o in observations if o.outcome == "done"),
            "failed_model": len(real_fail),
            "failed_infra": len(infra),
            "infra_share": round(len(infra) / len(observations), 3) if observations else 0.0,
        },
        "success_ratio": round(len(done) / (len(done) + len(failed)), 3) if (done or failed) else 0.0,
        "median_done_seconds": round(statistics.median(durations)) if durations else None,
        "per_role": {
            role: {"n": v["n"], "done": v["done"],
                   "ratio": round(v["done"] / v["n"], 2) if v["n"] else 0.0}
            for role, v in sorted(per_role.items())
        },
    }


def human_touches(interventions: list[dict], start: datetime, end: datetime) -> int:
    return sum(1 for i in interventions if (ts := parse_ts(i.get("ts", ""))) and start <= ts <= end)


def render(snap: dict, previous: dict | None, interventions: list[dict]) -> str:
    """The daily note: mesh numbers on the left, human work on the right."""
    captured = parse_ts(snap["captured_at"]) or now()
    day = captured.strftime("%Y-%m-%d")
    tasks, obs = snap["tasks"], snap["observations"]

    def delta(key: str, sub: str | None = None) -> str:
        if not previous:
            return ""
        old = previous["tasks"].get(key) if sub is None else previous["tasks"].get(sub, {}).get(key)
        new = tasks.get(key) if sub is None else tasks.get(sub, {}).get(key)
        if old is None or new is None:
            return ""
        diff = new - old
        return f" ({diff:+d})" if diff else " (±0)"

    day_start = captured.replace(hour=0, minute=0, second=0, microsecond=0)
    today_done = [t for t in snap.get("_done_tasks", []) if (ts := parse_ts(t)) and ts >= day_start]
    touches_today = human_touches(interventions, day_start, captured)
    touches_7d = human_touches(interventions, captured - timedelta(days=7), captured)

    ratio = snap["success_ratio"]
    infra_share = obs["infra_share"]
    verdict = "mesh carries itself" if ratio >= 0.6 and infra_share < 0.2 else "mesh depends on infra/humans"

    lines = [
        f"# Mesh ledger {day}",
        "",
        f"State {snap['captured_at']}: **{verdict}**",
        "",
        "## What the mesh did on its own",
        "",
        f"- Tasks total: **{tasks['total']}**{delta('total')}",
        f"- DONE: **{tasks['done']}**{delta('done')} · FAILED: **{tasks['failed']}**{delta('failed')} · active: **{tasks['active']}**{delta('active')}",
        f"- Success rate (DONE / DONE+FAILED): **{ratio:.0%}**",
        f"- Observations: {obs['total']} · model failures: {obs['failed_model']} · infra failures: {obs['failed_infra']} (**{infra_share:.0%}** of attempts)",
        f"- Median time to DONE: {snap['median_done_seconds']}s" if snap["median_done_seconds"] else "- Median time to DONE: n/a",
        f"- Revisions: {snap['attempts']['revisions_total']} · reaps (worker died): {snap['attempts']['reaps_total']}",
        f"- Completed today: {len(today_done)}",
        "",
        "### Per role",
        "",
    ]
    for role, row in snap["per_role"].items():
        lines.append(f"- **{role}**: {row['done']}/{row['n']} successful ({row['ratio']:.0%})")
    if not snap["per_role"]:
        lines.append("- no observations")

    lines += [
        "",
        "## What the human had to do",
        "",
        f"- Interventions today: **{touches_today}** · last 7 days: **{touches_7d}**",
        "",
    ]
    for entry in [i for i in interventions if (ts := parse_ts(i.get("ts", ""))) and ts >= day_start][-12:]:
        evidence = f" — {entry['evidence']}" if entry.get("evidence") else ""
        lines.append(f"- `{entry['ts'][11:16]}` **{entry['kind']}/{entry['area']}**: {entry['summary']}{evidence}")
    if not touches_today:
        lines.append("- none")

    if previous:
        lines += [
            "",
            "## Trend vs. previous snapshot",
            "",
            f"- before: DONE {previous['tasks']['done']} / FAILED {previous['tasks']['failed']} / active {previous['tasks']['active']}"
            f" · rate {previous['success_ratio']:.0%} · infra {previous['observations']['infra_share']:.0%}",
            f"- now:    DONE {tasks['done']} / FAILED {tasks['failed']} / active {tasks['active']}"
            f" · rate {ratio:.0%} · infra {infra_share:.0%}",
        ]

    lines += [
        "",
        "## How to read this",
        "",
        "`infra failures` are NATS/server outages, not model quality. When their share",
        "grows, the success rate drops for a reason the mesh does not own: fix the infra",
        "before touching prompts or routing.",
        "",
    ]
    return "\n".join(lines)


async def snapshot() -> tuple[dict, list[dict]]:
    settings = Settings()
    bus = Bus(settings)
    await bus.connect()
    try:
        tasks = await bus.list_tasks()
        observations = await bus.list_observations()
    finally:
        await bus.close()
    snap = collect(tasks, observations)
    snap["_done_tasks"] = [t.updated_at for t in tasks if t.state is TaskState.DONE]
    return snap, []


def append(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--intervene", nargs="+", metavar="ARG",
                        help="KIND AREA SUMMARY [EVIDENCE] — append one human intervention")
    args = parser.parse_args(argv)

    if args.intervene:
        if len(args.intervene) < 3:
            parser.error("--intervene braucht KIND AREA SUMMARY [EVIDENCE]")
        kind, area, summary, *rest = args.intervene
        entry = {"ts": iso(now()), "kind": kind, "area": area, "summary": summary,
                 "evidence": rest[0] if rest else ""}
        if not args.dry_run:
            append(INTERVENTIONS, entry)
        print(json.dumps(entry, ensure_ascii=False))
        return 0

    snap, _ = asyncio.run(snapshot())
    history = load_lines(SNAPSHOTS)
    previous = history[-1] if history else None
    interventions = load_lines(INTERVENTIONS)
    note = render(snap, previous, interventions)

    print(note)
    if not args.dry_run:
        append(SNAPSHOTS, {k: v for k, v in snap.items() if not k.startswith("_")})
        day = snap["captured_at"][:10]
        NOTES.mkdir(parents=True, exist_ok=True)
        (NOTES / f"{day}.md").write_text(note, encoding="utf-8")
        print(f"\n[ledger] snapshot -> {SNAPSHOTS}\n[ledger] note     -> {NOTES / f'{day}.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
