"""Token-total population in observation_from_snapshot (plan section 14.12)."""

from memnc.observations import observation_from_snapshot
from memnc.schema import TaskSnapshot, TaskState


class _TokenSnapshot(TaskSnapshot):
    """Snapshot shape carrying token counters.

    Subclassed instead of changing the schema: observation_from_snapshot
    must stay defensive (getattr-based) so it accepts any snapshot shape,
    including future ones that add prompt/completion counters.
    """

    prompt_tokens: int = 0
    completion_tokens: int = 0
    tokens: int = 0


def _snapshot(**kw: int) -> _TokenSnapshot:
    return _TokenSnapshot(
        task_id="t1",
        trace_id="tr1",
        task="write a function",
        state=TaskState.DONE,
        route={"coder": "n:llama"},
        **kw,
    )


class TestTokenPopulation:
    def test_prompt_and_completion_are_summed(self) -> None:
        obs = observation_from_snapshot(_snapshot(prompt_tokens=120, completion_tokens=45))
        assert obs is not None
        assert obs.tokens == 165

    def test_single_total_field_used_when_no_split_counters(self) -> None:
        obs = observation_from_snapshot(_snapshot(tokens=99))
        assert obs is not None
        assert obs.tokens == 99

    def test_split_counters_win_over_single_total(self) -> None:
        obs = observation_from_snapshot(
            _snapshot(prompt_tokens=10, completion_tokens=5, tokens=999)
        )
        assert obs is not None
        assert obs.tokens == 15

    def test_no_token_fields_yield_zero(self) -> None:
        """Base TaskSnapshot (no token fields at all) still deserializes."""
        snap = TaskSnapshot(
            task_id="t1",
            trace_id="tr1",
            task="write a function",
            state=TaskState.DONE,
            route={"coder": "n:llama"},
        )
        obs = observation_from_snapshot(snap)
        assert obs is not None
        assert obs.tokens == 0

    def test_partial_split_counters_tolerated(self) -> None:
        obs = observation_from_snapshot(_snapshot(prompt_tokens=7, completion_tokens=0))
        assert obs is not None
        assert obs.tokens == 7
