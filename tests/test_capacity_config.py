"""Settings knobs for the capacity profile (plan §6.5, roadmap E6)."""

import pytest
from pydantic import ValidationError

from memnc import capacity
from memnc.config import Settings


def test_defaults():
    s = Settings(node_name="test")
    assert s.capacity_probation_tasks == 20
    assert s.capacity_wilson_z == 1.96
    assert s.capacity_half_life_days == 30.0


@pytest.mark.parametrize("value", [0, -1, 10001])
def test_invalid_probation_tasks(value):
    with pytest.raises(ValidationError):
        Settings(node_name="test", capacity_probation_tasks=value)


@pytest.mark.parametrize("value", [0.0, -1.0, 10.5])
def test_invalid_wilson_z(value):
    with pytest.raises(ValidationError):
        Settings(node_name="test", capacity_wilson_z=value)


@pytest.mark.parametrize("value", [0.0, -30.0, 4000.0])
def test_invalid_half_life_days(value):
    with pytest.raises(ValidationError):
        Settings(node_name="test", capacity_half_life_days=value)


def test_resolver_falls_back_to_module_defaults():
    assert capacity.resolve_thresholds(None) == (
        capacity.PROBATION_TRIALS,
        capacity.Z_95,
        float(capacity.DEFAULT_HALF_LIFE_S),
    )


def test_resolver_reads_settings():
    s = Settings(
        node_name="test",
        capacity_probation_tasks=7,
        capacity_wilson_z=2.5,
        capacity_half_life_days=14.0,
    )
    tasks, z, half_life_s = capacity.resolve_thresholds(s)
    assert tasks == 7
    assert z == 2.5
    assert half_life_s == 14.0 * 86400.0


def test_resolver_default_settings_match_module_behaviour():
    s = Settings(node_name="test")
    tasks, z, half_life_s = capacity.resolve_thresholds(s)
    assert tasks == 20
    assert z == 1.96
    assert half_life_s == 30.0 * 86400.0
