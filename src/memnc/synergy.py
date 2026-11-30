"""14.13 step 3: team-synergy aggregation (measurement only).

Pure computation over deposited observations: which model pairs served
together, how often, with what success ratio and revision cost. No
routing decisions derive from these numbers yet -- measure first, act
later (plan 14.13 rule of thumb).
"""

from __future__ import annotations

from datetime import UTC, datetime

from memnc.observations import TaskObservation


def compute_synergy_metrics(observations: list[TaskObservation]) -> dict[str, dict]:
    """Aggregate per model-pair: total, successes, ratio, mean revisions.

    Pairs come from TaskObservation.synergy_pairs() (unordered, no
    self-edges). Failed and cancelled tasks count in the total but not
    as successes. Result is sorted by success ratio (desc), then pair id.
    """
    stats: dict[str, dict] = {}
    for obs in observations:
        success = 1 if obs.outcome == "done" else 0
        for pair in obs.synergy_pairs():
            entry = stats.setdefault(
                pair,
                {"total": 0, "successes": 0, "revisions": 0},
            )
            entry["total"] += 1
            entry["successes"] += success
            entry["revisions"] += obs.revisions
    out: dict[str, dict] = {}
    for pair, entry in stats.items():
        total = entry["total"]
        out[pair] = {
            "total": total,
            "successes": entry["successes"],
            "success_ratio": entry["successes"] / total,
            "mean_revisions": entry["revisions"] / total,
        }
    return dict(sorted(out.items(), key=lambda kv: (-kv[1]["success_ratio"], kv[0])))


def format_synergy(metrics: dict[str, dict], limit: int = 10) -> str:
    """Human-readable table for the synergy metrics (meshctl stats)."""
    if not metrics:
        return "no model pairs observed yet"
    lines = ["pair | n | success | ratio | mean_rev"]
    for pair, m in list(metrics.items())[:limit]:
        a, b = pair.split("|+|")
        lines.append(
            f"{a} + {b} | {m['total']} | {m['successes']} "
            f"| {m['success_ratio']:.2f} | {m['mean_revisions']:.2f}"
        )
    return "\n".join(lines)


# Substrings that mark a failure as a transport/back-end problem rather
# than evidence about model quality. Counting these benched a perfectly
# good planner after its llama-server ran out of KV cache (HTTP 500).
INFRA_ERROR_MARKERS = (
    "http 5",
    "context size has been exceeded",
    "cannot send a request",
    "connection",
    "connect error",
    "all connection attempts failed",
    "timed out",
    "timeout",
)


def is_infra_error(error: str | None) -> bool:
    """True when a failure says nothing about the model's own quality."""
    if not error:
        return False
    low = error.lower()
    return any(marker in low for marker in INFRA_ERROR_MARKERS)


def _newest(observations: list[TaskObservation], window: int) -> list[TaskObservation]:
    """The ``window`` most recent observations; all of them when window <= 0."""
    if window <= 0:
        return observations
    return sorted(observations, key=lambda o: o.observed_at)[-window:]


def last_server_seen_at(observations: list[TaskObservation], server: str) -> str | None:
    """Newest ``observed_at`` among observations whose route includes ``server``."""
    seen = [o.observed_at for o in observations if server in o.route.values()]
    return max(seen) if seen else None


def compute_server_success(
    observations: list[TaskObservation], window: int = 0
) -> dict[str, dict]:
    """14.13 step 5 (read side): per-server track record.

    A "server" is one route value, i.e. "node-role:model" as recorded on
    the snapshot (e.g. "node-a-planner:qwen2.5:7b"). Aggregates total,
    successes (outcome "done") and the success ratio per server, over the
    newest ``window`` observations (all of them when window <= 0). This is
    the per-executor cut of the same observations the pair-level
    compute_synergy_metrics() aggregates — same KV, different grouping.

    Only the most recent ``window`` observations per server count. Without
    that bound a server benched on old failures could never rebuild a
    track record (no claims -> no new observations), so a bad streak would
    bench it permanently. ``window <= 0`` means "all observations".

    Infra failures (a 5xx from the model server, a dead socket, a timeout)
    are skipped entirely: they say nothing about the model's own quality,
    and counting them could bench a good server after its llama-server ran
    out of KV cache.
    """
    per_server: dict[str, list[int]] = {}
    for obs in _newest(observations, window):
        if obs.outcome == "done":
            success = 1
        elif is_infra_error(obs.error):
            # A 5xx from the model server or a dead socket is not a
            # quality signal: skip it so a broken back-end cannot bench
            # a server, and so the evidence stays about the model.
            continue
        else:
            success = 0
        for server in obs.route.values():
            per_server.setdefault(server, []).append(success)
    out: dict[str, dict] = {}
    for server, results in per_server.items():
        recent = results[-window:] if window > 0 else results
        total = len(recent)
        out[server] = {
            "total": total,
            "successes": sum(recent),
            "success_ratio": sum(recent) / total,
        }
    return out


def should_withdraw(
    server_stats: dict[str, dict],
    server: str,
    min_samples: int = 3,
    min_ratio: float = 0.3,
    last_seen_at: str | None = None,
    cooldown_s: int = 0,
    now: datetime | None = None,
) -> bool:
    """14.13 step 5 (decide side): should this server withdraw from claiming?

    Self-organized claim gate: a server whose own track record is below
    min_ratio (with at least min_samples of evidence) stops claiming that
    role, leaving work to servers with a better history. Fail-closed to
    False (no withdrawal) when evidence is thin — measurement first, and
    a single unlucky failure never benches a server.

    This is experience-driven routing feedback (human-gated via config:
    the gate is a setting, and withdrawal is visible in the claim logs).

    Cooldown: when ``cooldown_s`` is set and the server's newest evidence
    (``last_seen_at``, from last_server_seen_at) is older than that, the
    evidence is stale and the server is not withdrawn. Old failures do not
    keep a server benched once it has stopped serving. The rule is a design
    choice; the owner confirms it in the log.
    """
    entry = server_stats.get(server)
    if entry is None:
        return False
    if entry["total"] < min_samples:
        return False
    if cooldown_s > 0 and last_seen_at is not None:
        current = now or datetime.now(UTC)
        try:
            seen = datetime.fromisoformat(last_seen_at.replace("Z", "+00:00"))
        except ValueError:
            # Unparseable stamp: treat as stale so a malformed record cannot
            # keep a server benched forever.
            return entry["success_ratio"] < min_ratio
        if (current - seen).total_seconds() > cooldown_s:
            return False
    return entry["success_ratio"] < min_ratio