"""14.13 Steps 1-3: deposit -> trace query -> synergy aggregation round trip.

Covers the experience-graph read path end to end: an observation is
deposited into the experience store (step 1 producer API), read back
via trace_query (step 2), and aggregated into model-pair synergy
metrics (step 3). Includes the empty-store edge cases.
"""

from memnc.experience import aggregate_synergy, trace_query
from memnc.experience_store import ExperienceStore, record_observation
from memnc.observations import TaskObservation

ROUTE_AB = {"planner": "node1:alpha", "coder": "node2:beta"}
ROUTE_AA = {"planner": "node1:alpha", "coder": "node1:alpha"}


def _obs(
    task_id: str,
    task: str,
    outcome: str,
    route: dict[str, str],
    revisions: int = 0,
    error: str | None = None,
) -> TaskObservation:
    return TaskObservation(
        task_id=task_id,
        trace_id=f"tr-{task_id}",
        task=task,
        outcome=outcome,
        route=route,
        revisions=revisions,
        error=error,
    )


# -- step 1: deposit -------------------------------------------------------


def test_deposit_roundtrip_into_store(tmp_path):
    store = ExperienceStore(path=tmp_path / "exp.json")
    obs = _obs("task-alpha", "write a csv parser", "done", ROUTE_AB)
    texts = record_observation(store, obs)
    assert texts and "task-alpha"[:8] in texts[0]
    assert store.topic("success"), "done observations deposit to success topic"
    store.save()
    reloaded = ExperienceStore(path=tmp_path / "exp.json").load()
    assert reloaded.topic("success"), "deposit survives save/load round trip"


def test_failed_observation_deposits_to_failure_topic(tmp_path):
    store = ExperienceStore(path=tmp_path / "exp.json")
    obs = _obs("task-beta", "write a csv parser", "failed", ROUTE_AB, error="boom")
    record_observation(store, obs)
    assert store.topic("failure")
    assert not store.topic("success")


# -- step 2: trace query ---------------------------------------------------


def _ledger() -> list[TaskObservation]:
    return [
        _obs("t1", "write a csv parser", "done", ROUTE_AB),
        _obs("t2", "fix the login bug", "failed", ROUTE_AA, revisions=2),
        _obs("t3", "write a json parser", "done", ROUTE_AB),
    ]


def test_trace_query_filters_by_task_type():
    results = trace_query(_ledger(), task_type="csv parser")
    assert [o.task_id for o in results] == ["t1"]


def test_trace_query_filters_by_model():
    results = trace_query(_ledger(), model="alpha")
    assert {o.task_id for o in results} == {"t1", "t2", "t3"}
    results = trace_query(_ledger(), model="beta")
    assert {o.task_id for o in results} == {"t1", "t3"}


def test_trace_query_respects_limit_and_empty_ledger():
    assert trace_query([], task_type="anything") == []
    assert len(trace_query(_ledger(), limit=2)) == 2


# -- step 3: synergy aggregation -------------------------------------------


def test_aggregate_synergy_counts_pairs_and_revisions():
    metrics = aggregate_synergy(_ledger())
    # alpha|beta served t1 and t3 (both done). t2 ran alpha on both roles,
    # which yields no self-edge (§14.12), so it contributes to no pair.
    assert metrics["alpha|+|beta"]["total"] == 2
    assert metrics["alpha|+|beta"]["success_ratio"] == 1.0
    assert metrics["alpha|+|beta"]["mean_revisions"] == 0.0
    assert "alpha|+|alpha" not in metrics


def test_aggregate_synergy_no_self_edges():
    metrics = aggregate_synergy([_obs("t9", "solo task", "done", ROUTE_AA)])
    assert "alpha|+|alpha" not in metrics
    assert metrics == {}


def test_aggregate_synergy_empty_store():
    assert aggregate_synergy([]) == {}
