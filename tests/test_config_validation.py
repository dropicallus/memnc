"""Settings rejects values the mesh cannot run with (one valid, one invalid each)."""

from __future__ import annotations

import logging
from typing import get_args

import pytest
from pydantic import ValidationError

from memnc.config import Settings, secret_text
from memnc.harnesses import _REGISTRY, known_harnesses


def test_kv_replicas_accepts_1_and_3_and_rejects_2():
    assert Settings(nats_kv_replicas=1).nats_kv_replicas == 1
    assert Settings(nats_kv_replicas=3).nats_kv_replicas == 3
    with pytest.raises(ValidationError):
        Settings(nats_kv_replicas=2)


def test_kv_replicas_from_environment_string(monkeypatch):
    monkeypatch.setenv("NATS_KV_REPLICAS", "3")
    assert Settings().nats_kv_replicas == 3


def test_claim_poll_must_be_positive():
    assert Settings(claim_poll_s=0.5).claim_poll_s == 0.5
    with pytest.raises(ValidationError):
        Settings(claim_poll_s=0)


def test_node_labels_split_on_commas_and_spaces():
    assert Settings(node_labels="gpu:amd,self-hosted").label_list == [
        "gpu:amd",
        "self-hosted",
    ]
    assert Settings(node_labels="").label_list == []
    # duplicates collapse, order stays as written
    assert Settings(node_labels="a, a  b,a").label_list == ["a", "b"]


def test_claim_synergy_min_ratio_is_a_fraction():
    assert Settings(claim_synergy_min_ratio=0.5).claim_synergy_min_ratio == 0.5
    with pytest.raises(ValidationError):
        Settings(claim_synergy_min_ratio=1.5)


def test_log_level_is_a_standard_name_and_case_insensitive():
    assert Settings(log_level="debug").log_level == "DEBUG"
    with pytest.raises(ValidationError):
        Settings(log_level="LOUD")


def test_harness_coder_accepts_a_registered_name():
    assert Settings(harness_coder="pi").harness_coder == "pi"
    with pytest.raises(ValidationError):
        Settings(harness_coder="no-such-harness")


def test_harness_coder_choices_match_the_registry():
    choices = get_args(Settings.model_fields["harness_coder"].annotation)
    known_harnesses()  # imports the built-in harness modules, which register
    # Other tests register fake harnesses at runtime; only built-ins count here.
    builtin = {
        name for name, cls in _REGISTRY.items() if cls.__module__.startswith("memnc.harnesses.")
    }
    assert set(choices) == builtin


def test_claim_ttl_must_outlive_a_critic_step_plus_grace():
    settings = Settings(claim_ttl_s=300, critic_timeout_s=180, orchestrator_grace_s=30)
    assert settings.claim_ttl_s == 300
    with pytest.raises(ValidationError):
        Settings(claim_ttl_s=210, critic_timeout_s=180, orchestrator_grace_s=30)


def test_default_claim_ttl_satisfies_the_invariant():
    settings = Settings()
    assert settings.claim_ttl_s > settings.critic_timeout_s + settings.orchestrator_grace_s


def test_log_level_accepts_the_stdlib_names_including_aliases():
    # WARN and FATAL were accepted by setup_logging before the Literal existed.
    for name in ("WARN", "FATAL", "NOTSET"):
        assert Settings(log_level=name).log_level == name
    assert set(get_args(Settings.model_fields["log_level"].annotation)) == set(
        logging.getLevelNamesMapping()
    )


def test_unknown_settings_keyword_is_rejected() -> None:
    # A misspelled field name used to be dropped, leaving the default in
    # place while the caller believed it had configured something.
    with pytest.raises(ValidationError):
        Settings(data_dir="/tmp/scratch")


def test_env_file_may_carry_keys_the_model_does_not_own(tmp_path) -> None:
    # docker-compose reads the same file and owns keys such as NATS_BIND.
    env = tmp_path / ".env"
    env.write_text("NATS_BIND=127.0.0.1\nNATS_URL=nats://example:4222\n", encoding="utf-8")
    assert Settings(_env_file=env).nats_url == "nats://example:4222"



def test_secrets_are_masked_in_repr_and_unwrapped_on_purpose() -> None:
    settings = Settings(telegram_bot_token="bot-secret-value")
    assert "bot-secret-value" not in repr(settings)
    assert secret_text(settings.telegram_bot_token) == "bot-secret-value"
    assert secret_text(None) is None


def test_removed_shared_nats_token_is_rejected_loudly(monkeypatch) -> None:
    with pytest.raises(RuntimeError, match="shared NATS token"):
        Settings(nats_token="nats-secret-value")
    monkeypatch.setenv("NATS_TOKEN", "from-env")
    with pytest.raises(RuntimeError, match="NATS_TOKEN is set"):
        Settings()
