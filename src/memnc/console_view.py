"""View models for the live console.

Pure functions over the same dicts the mesh API already returns
(``task.list`` / ``node.list`` / ``task.detail``). No I/O, no NATS, so the
problem surface and the decomposition timeline are unit-testable and can be
reused by the Telegram observer.

Two ideas drive this module:

* **Problems, not dashboards.** A human should not have to diff timestamps to
  notice that a task is parked, a claim went stale or a node stopped
  heartbeating. ``collect_problems`` turns those states into one ranked list
  with a stable ``key`` (for notification de-duplication) and a ``notify``
  flag for the park-after-10-min rule.
* **A timeline is derived, not stored.** The orchestrator already records
  every state transition in ``history`` and every planner step in ``plan``;
  the console only needs to join them with phase durations.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

# Parked work is the operator's job: surface it immediately, escalate after
# this many seconds.
PARK_ALERT_AFTER_S = 600
# A node re-announces itself every few seconds; three minutes of silence is a
# real signal, not jitter.
SILENT_NODE_AFTER_S = 180
# Non-terminal task nobody is working on and that is not waiting for a worker.
STALL_AFTER_S = 300
# A claim held longer than this without any snapshot update smells like a
# dead worker (the reaper normally handles it, but the operator should see it).
STALE_CLAIM_AFTER_S = 1800
LOW_CREDIT = 0.25

_SEVERITY_RANK = {"bad": 0, "warn": 1, "info": 2}


def parse_ts(value: Any) -> float | None:
    """Parse an ISO-8601 timestamp (``Z`` or offset) into epoch seconds."""
    if isinstance(value, (int, float)):
        return float(value) or None
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def age_s(value: Any, now: float | None = None) -> float | None:
    """Seconds since ``value``; ``None`` when it cannot be parsed."""
    ts = parse_ts(value)
    if ts is None:
        return None
    return max(0.0, (time.time() if now is None else now) - ts)


def _brief(text: Any, limit: int = 240) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def state_of(task: dict[str, Any]) -> str:
    """Canonical upper-case state, tolerant of ``TaskState.DONE`` reprs."""
    raw = str(task.get("state") or "")
    return raw.rsplit(".", 1)[-1].upper()


def _terminal(task: dict[str, Any]) -> bool:
    return state_of(task) in {"DONE", "FAILED", "CANCELLED"}


def _parked_since(task: dict[str, Any]) -> Any:
    """The moment the task last became parked (falls back to updated_at)."""
    for entry in reversed(task.get("history") or []):
        if str(entry.get("state") or "").upper() == "WAIT_INPUT":
            return entry.get("at") or task.get("updated_at")
    return task.get("updated_at")


def _last_detail(task: dict[str, Any]) -> str:
    for entry in reversed(task.get("history") or []):
        if entry.get("detail"):
            return _brief(entry["detail"])
    return ""


def collect_problems(
    tasks: list[dict[str, Any]],
    nodes: list[dict[str, Any]],
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Rank everything that needs a human, worst first.

    Each problem: ``key`` (stable dedupe id), ``kind``, ``severity``
    (bad|warn|info), ``subject`` (task or node id), ``task_id``/``node``,
    ``title``, ``detail``, ``age_s``, ``notify``, ``action`` (suggested
    console action, if any).
    """
    now = time.time() if now is None else now
    out: list[dict[str, Any]] = []

    def add(**problem: Any) -> None:
        problem.setdefault("age_s", None)
        problem.setdefault("notify", False)
        problem.setdefault("action", "")
        problem.setdefault("detail", "")
        problem.setdefault("task_id", "")
        problem.setdefault("node", "")
        out.append(problem)

    for task in tasks:
        tid = str(task.get("task_id") or "")
        title = _brief(task.get("task"), 90)
        state = state_of(task)
        if task.get("needs_human") or state == "WAIT_INPUT":
            age = age_s(_parked_since(task), now)
            question = _brief(task.get("question"), 300)
            add(
                key=f"parked:{tid}",
                kind="parked",
                severity="warn" if (age or 0) < PARK_ALERT_AFTER_S else "bad",
                subject=tid,
                task_id=tid,
                title=f"parked: {title}",
                detail=question or _last_detail(task),
                age_s=age,
                notify=(age or 0) >= PARK_ALERT_AFTER_S,
                action="answer",
            )
        elif state == "FAILED":
            add(
                key=f"failed:{tid}",
                kind="failed",
                severity="bad",
                subject=tid,
                task_id=tid,
                title=f"failed: {title}",
                detail=_brief(task.get("error")) or _last_detail(task),
                age_s=age_s(task.get("updated_at"), now),
                notify=True,
                action="retry",
            )
        elif not _terminal(task):
            age = age_s(task.get("updated_at"), now)
            if not task.get("claimable") and (age or 0) > STALL_AFTER_S:
                add(
                    key=f"stalled:{tid}",
                    kind="stalled",
                    severity="warn",
                    subject=tid,
                    task_id=tid,
                    title=f"stalled: {title}",
                    detail=f"no update for {age:.0f}s in {state or '?'}"
                    + (f", next role {task['next_role']}" if task.get("next_role") else ""),
                    age_s=age,
                    action="retry",
                )
            max_rev = int(task.get("max_revisions") or 0)
            revisions = int(task.get("revisions") or 0)
            if max_rev and revisions >= max_rev:
                add(
                    key=f"revision_limit:{tid}",
                    kind="revision_limit",
                    severity="warn",
                    subject=tid,
                    task_id=tid,
                    title=f"revision limit reached: {title}",
                    detail=f"{revisions}/{max_rev} revisions — coder and critic disagree",
                    age_s=age,
                )
            if int(task.get("attempt") or 0) > 0:
                add(
                    key=f"retry:{tid}",
                    kind="retry",
                    severity="info",
                    subject=tid,
                    task_id=tid,
                    title=f"attempt {task['attempt']}: {title}",
                    detail=_brief(task.get("error")) if task.get("error") else "",
                    age_s=age,
                )
        # Claims are visible even for terminal tasks: a stale claim on a
        # cancelled task still points at a worker that never came back.
        claimed_at = task.get("claimed_at_epoch")
        if task.get("claimed_by") and claimed_at:
            held = max(0.0, now - float(claimed_at))
            if held > STALE_CLAIM_AFTER_S and not _terminal(task):
                add(
                    key=f"stale_claim:{tid}",
                    kind="stale_claim",
                    severity="warn",
                    subject=tid,
                    task_id=tid,
                    title=f"stale claim on {title}",
                    detail=f"{task['claimed_by']} holds the claim for {held:.0f}s",
                    age_s=held,
                    action="cancel",
                )

    for node in nodes:
        nid = str(node.get("node_id") or "")
        beat = age_s(node.get("updated_at"), now)
        if node.get("paused"):
            add(
                key=f"node_paused:{nid}",
                kind="node_paused",
                severity="warn",
                subject=nid,
                node=nid,
                title=f"node paused: {nid}",
                detail="no new claims until resumed",
                age_s=beat,
                action="resume_node",
            )
        if beat is not None and beat > SILENT_NODE_AFTER_S:
            add(
                key=f"node_silent:{nid}",
                kind="node_silent",
                severity="bad",
                subject=nid,
                node=nid,
                title=f"node silent: {nid}",
                detail=f"last heartbeat {beat:.0f}s ago (roles: {', '.join(node.get('roles') or []) or '-'})",
                age_s=beat,
            )

    out.sort(key=lambda p: (_SEVERITY_RANK.get(p["severity"], 9), -(p["age_s"] or 0)))
    return out


def summarize(problems: list[dict[str, Any]]) -> dict[str, int]:
    """Counts for the console header / Telegram digest."""
    summary = {"bad": 0, "warn": 0, "info": 0, "notify": 0, "total": len(problems)}
    for problem in problems:
        if problem.get("severity") in summary:
            summary[problem["severity"]] += 1
        if problem.get("notify"):
            summary["notify"] += 1
    return summary


def node_activity(
    tasks: list[dict[str, Any]],
    nodes: list[dict[str, Any]],
    now: float | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Per-node "what is it doing right now" rows.

    The orchestrator records the chosen ``route`` per role as
    ``node:model``; the currently running role is ``next_role``. Tasks that
    are claimed but not yet routed fall back to ``claimed_by``.
    """
    now = time.time() if now is None else now
    node_ids = [str(n.get("node_id") or "") for n in nodes]
    activity: dict[str, list[dict[str, Any]]] = {nid: [] for nid in node_ids}
    for task in tasks:
        if _terminal(task):
            continue
        role = str(task.get("next_role") or "")
        target = str((task.get("route") or {}).get(role) or "")
        nid, _, model = target.partition(":")
        if not nid:
            nid = str(task.get("claimed_by") or "")
        if not nid:
            continue
        match = next((known for known in node_ids if nid.startswith(known)), nid)
        if match not in activity:
            activity[match] = []
        activity[match].append(
            {
                "task_id": task.get("task_id", ""),
                "task": _brief(task.get("task"), 60),
                "state": state_of(task),
                "role": role or "?",
                "model": model or str(task.get("model_override") or ""),
                "age_s": age_s(task.get("updated_at"), now),
            }
        )
    return activity


def build_timeline(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Join planner DAG, subtasks and history into one ordered timeline.

    Works for a running task too: steps that have no result yet are reported
    with their persisted ``status`` (``pending``/``running``/...), so the
    view is honest about what is still open.
    """
    plan = snapshot.get("plan") or {}
    raw_steps = plan.get("plan") if isinstance(plan, dict) else None
    if raw_steps is None:
        raw_steps = snapshot.get("plan_steps") or []
    subtasks = snapshot.get("subtasks") or {}
    results = snapshot.get("step_results") or {}

    steps: list[dict[str, Any]] = []
    for index, step in enumerate(raw_steps or [], start=1):
        if not isinstance(step, dict):
            continue
        sid = str(step.get("id") or "")
        if not sid:
            sid = f"s{step.get('step') or index}"
        result = results.get(sid, "") or step.get("result") or ""
        status = str(step.get("status") or "")
        if not status:
            status = "done" if result else "pending"
        steps.append(
            {
                "id": sid,
                "step": step.get("step") or index,
                "description": _brief(step.get("description"), 300),
                "skills": step.get("skills") or [],
                "files": step.get("files") or [],
                "depends_on": step.get("depends_on") or [],
                "acceptance": _brief(
                    ", ".join(
                        f"{c.get('kind')}: {' '.join(c.get('args') or [])}"
                        if isinstance(c, dict)
                        else str(c)
                        for c in (step.get("acceptance") or [])
                    ),
                    200,
                ),
                "status": status,
                "worker": step.get("worker") or "",
                "attempts": step.get("attempts") or 0,
                "result": _brief(result, 400),
                "task_id": subtasks.get(sid) or "",
            }
        )

    events: list[dict[str, Any]] = []
    previous: float | None = None
    for entry in snapshot.get("history") or []:
        ts = parse_ts(entry.get("at"))
        events.append(
            {
                "at": entry.get("at", ""),
                "state": str(entry.get("state") or ""),
                "event": entry.get("event", ""),
                "detail": _brief(entry.get("detail"), 600),
                "dt_s": None if ts is None or previous is None else max(0.0, ts - previous),
            }
        )
        if ts is not None:
            previous = ts

    phase_s: dict[str, float] = {}
    for event in events:
        if event["dt_s"] is not None and event["state"]:
            phase_s[event["state"]] = round(phase_s.get(event["state"], 0.0) + event["dt_s"], 2)

    return {
        "task_id": snapshot.get("task_id", ""),
        "parent_task_id": snapshot.get("parent_task_id", ""),
        "depth": snapshot.get("depth", 0),
        "fanout": bool(snapshot.get("fanout")),
        "state": state_of(snapshot),
        "route": snapshot.get("route") or {},
        "attempt": snapshot.get("attempt", 0),
        "revisions": snapshot.get("revisions", 0),
        "max_revisions": snapshot.get("max_revisions", 0),
        "steps": steps,
        "subtasks": subtasks,
        "events": events,
        "phase_s": phase_s,
        "total_s": round(sum(phase_s.values()), 2),
        "attempt_journal": snapshot.get("attempt_journal") or [],
        "inflight": sorted((snapshot.get("inflight") or {}).keys()),
    }
