"""The provider base pi receives must carry the API version path."""

from __future__ import annotations

import json

from memnc.harnesses.pi import _api_base, ensure_models_config


def test_api_base_adds_v1_to_a_bare_host():
    assert _api_base("http://host.docker.internal:8084") == (
        "http://host.docker.internal:8084/v1"
    )
    assert _api_base("http://host.docker.internal:8084/") == (
        "http://host.docker.internal:8084/v1"
    )


def test_api_base_keeps_an_existing_path():
    assert _api_base("http://host:8084/v1") == "http://host:8084/v1"
    assert _api_base("http://host:8084/v1/") == "http://host:8084/v1"
    assert _api_base("https://api.example.com/openai") == (
        "https://api.example.com/openai"
    )


def test_ensure_models_config_rewrites_to_a_versioned_base(tmp_path, monkeypatch):
    template = tmp_path / "models.json"
    template.write_text(
        json.dumps(
            {
                "providers": {
                    "strata": {
                        "api": "openai-completions",
                        "baseUrl": "http://127.0.0.1:9999/v1",
                        "apiKey": "local",
                        "models": [{"id": "m", "name": "m"}],
                    }
                }
            }
        )
    )
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("PI_MODELS_FILE", str(template))
    monkeypatch.setenv("PI_BASE_URL", "http://host.docker.internal:8084")
    monkeypatch.setenv("HOME", str(home))

    dst = ensure_models_config()

    assert dst is not None
    assert dst == home / ".pi" / "agent" / "models.json"
    data = json.loads(dst.read_text())
    # pi appends /chat/completions; without /v1 the backend answers
    # 404 {"message": "not found"}.
    assert data["providers"]["strata"]["baseUrl"] == (
        "http://host.docker.internal:8084/v1"
    )
