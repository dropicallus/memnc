#!/usr/bin/env python3
"""Write a compact snapshot of FAILED mesh tasks for Hermes context injection.

Runs from `memnc-failed-snapshot.timer` (systemd --user) every 30 s. The
Hermes plugin `mesh-failed` only reads the JSON file, so a slow or hung NATS
server can never block an agent turn -- the agent always sees the most recent
successful snapshot plus its age.

The mesh is read with the operator NKey (no NATS_TOKEN), same as
`scripts/mesh_subscribe.py`.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

MEMNC = Path(os.environ.get("MEMNC_ROOT", Path.home() / "memnc"))
OUT = Path.home() / ".cache" / "memnc" / "failed-tasks.json"
KEEP = 8
TIMEOUT_S = 30


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != "NATS_TOKEN"}
    env.setdefault("NATS_URL", "nats://127.0.0.1:4222")
    env.setdefault("NATS_NKEYS_SEED", str(MEMNC / "secrets" / "operator.nk"))
    return env


def fetch_failed() -> list[dict]:
    proc = subprocess.run(
        [str(MEMNC / ".venv" / "bin" / "meshctl"), "tasks", "--json"],
        cwd=str(MEMNC),
        env=_env(),
        capture_output=True,
        text=True,
        timeout=TIMEOUT_S,
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout).strip()[:400] or "meshctl failed")
    rows = json.loads(proc.stdout or "[]")
    failed = [r for r in rows if str(r.get("state", "")).upper() == "FAILED"]
    failed.sort(key=lambda r: str(r.get("updated_at", "")), reverse=True)
    return failed


def _short(text: str, limit: int = 120) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def main() -> int:
    try:
        failed = fetch_failed()
    except Exception as exc:  # keep the previous snapshot intact
        print(f"snapshot failed: {exc}", file=sys.stderr)
        return 1

    cutoff = datetime.now(UTC).timestamp() - 24 * 3600
    recent = 0
    for r in failed:
        try:
            ts = datetime.fromisoformat(
                str(r.get("updated_at", "")).replace("Z", "+00:00")
            ).timestamp()
        except ValueError:
            continue
        if ts >= cutoff:
            recent += 1

    payload = {
        "generated_at": _now(),
        "count": len(failed),
        "recent_24h": recent,
        "tasks": [
            {
                "task_id": str(r.get("task_id", "")),
                "title": _short(r.get("task", "")),
                "updated_at": str(r.get("updated_at", "")),
                "claimed_by": str(r.get("claimed_by", "")),
                "parent_task_id": str(r.get("parent_task_id", "")),
            }
            for r in failed[:KEEP]
        ],
    }

    OUT.parent.mkdir(parents=True, exist_ok=True)
    tmp = OUT.with_name(OUT.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, OUT)
    print(f"wrote {OUT} ({payload['count']} failed)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
