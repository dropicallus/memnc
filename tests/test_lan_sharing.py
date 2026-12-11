"""LAN model sharing tests: no real network, HTTP helpers are monkeypatched."""

from __future__ import annotations

import urllib.error

import pytest

from memnc import lan_sharing
from memnc.lan_sharing import LANModelSharing, ServedModel


class FakeClock:
    def __init__(self, start: float = 1000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def local():
    return LANModelSharing(
        "local-node",
        [ServedModel(name="alpha", endpoint="http://local:8080/v1", context=8192)],
        peer_urls=["http://peer-a:9000", "http://peer-b:9000"],
        base_url="http://local:8080",
        clock=None,
    )


MANIFEST_A = {
    "node": "peer-a",
    "base_url": "http://peer-a:9000",
    "models": [
        {"name": "beta", "endpoint": "http://peer-a:9000/v1", "context": 4096},
        {"name": "alpha", "endpoint": "http://peer-a:9000/v1", "context": 4096},
    ],
}
MANIFEST_B = {
    "node": "peer-b",
    "base_url": "http://peer-b:9000",
    "models": [{"name": "alpha", "endpoint": "http://peer-b:9000/v1", "context": 2048}],
}


def _patch_http(monkeypatch, get_map=None, fail_get=None, fail_post=None):
    """Install fake _http_get_json / _http_post_json helpers."""
    calls: dict[str, list] = {"get": [], "post": []}
    get_map = get_map or {}
    fail_get = fail_get or set()
    fail_post = fail_post or set()

    def fake_get(url, timeout=lan_sharing.DEFAULT_TIMEOUT_S):
        calls["get"].append(url)
        if url in fail_get:
            raise urllib.error.URLError("boom")
        if url not in get_map:
            raise ValueError("invalid json")
        return get_map[url]

    def fake_post(url, payload, timeout=lan_sharing.DEFAULT_TIMEOUT_S):
        calls["post"].append((url, payload))
        if url in fail_post:
            raise urllib.error.URLError("boom")
        return {"ok": True}

    monkeypatch.setattr(lan_sharing, "_http_get_json", fake_get)
    monkeypatch.setattr(lan_sharing, "_http_post_json", fake_post)
    return calls


def test_local_manifest_shape(local):
    manifest = local.local_manifest()
    assert manifest["node"] == "local-node"
    assert manifest["base_url"] == "http://local:8080"
    assert manifest["models"] == [
        {"name": "alpha", "endpoint": "http://local:8080/v1", "context": 8192}
    ]


def test_publish_sends_manifest_to_each_peer(local, monkeypatch):
    calls = _patch_http(monkeypatch)
    assert local.publish() == 2
    urls = [url for url, _ in calls["post"]]
    assert urls == [
        "http://peer-a:9000/memnc/manifest",
        "http://peer-b:9000/memnc/manifest",
    ]
    assert calls["post"][0][1]["node"] == "local-node"


def test_publish_tolerates_failures(local, monkeypatch):
    _patch_http(monkeypatch, fail_post={"http://peer-a:9000/memnc/manifest"})
    assert local.publish() == 1


def test_refresh_peers_tracks_hosts(local, monkeypatch):
    calls = _patch_http(
        monkeypatch,
        get_map={
            "http://peer-a:9000/memnc/manifest": MANIFEST_A,
            "http://peer-b:9000/memnc/manifest": MANIFEST_B,
        },
    )
    assert local.refresh_peers() == 2
    assert local.hosts_for_model("alpha") == ["peer-a", "peer-b"]
    assert local.hosts_for_model("beta") == ["peer-a"]
    assert local.hosts_for_model("gamma") == []
    assert set(calls["get"]) == {
        "http://peer-a:9000/memnc/manifest",
        "http://peer-b:9000/memnc/manifest",
    }


def test_find_model_returns_hosts_with_endpoints(local, monkeypatch):
    _patch_http(
        monkeypatch,
        get_map={
            "http://peer-a:9000/memnc/manifest": MANIFEST_A,
            "http://peer-b:9000/memnc/manifest": MANIFEST_B,
        },
    )
    local.refresh_peers()
    hosts = local.find_model("alpha")
    assert {h.node_id for h in hosts} == {"peer-a", "peer-b"}
    assert all(h.model.context >= 2048 for h in hosts)


def test_refresh_tolerates_http_errors(local, monkeypatch):
    _patch_http(
        monkeypatch,
        get_map={"http://peer-b:9000/memnc/manifest": MANIFEST_B},
        fail_get={"http://peer-a:9000/memnc/manifest"},
    )
    assert local.refresh_peers() == 1
    assert local.hosts_for_model("alpha") == ["peer-b"]


def test_refresh_tolerates_invalid_manifest_shape(local, monkeypatch):
    _patch_http(
        monkeypatch,
        get_map={
            "http://peer-a:9000/memnc/manifest": {"models": "nope"},
            "http://peer-b:9000/memnc/manifest": ["not", "a", "manifest"],
        },
    )
    assert local.refresh_peers() == 0
    assert local.find_model("alpha") == []


def test_stale_peers_drop_from_lookup(local, monkeypatch, clock):
    local = LANModelSharing(
        "local-node",
        [ServedModel(name="alpha", endpoint="http://local:8080/v1")],
        peer_urls=["http://peer-a:9000"],
        stale_after_s=100.0,
        clock=clock,
    )
    _patch_http(
        monkeypatch,
        get_map={"http://peer-a:9000/memnc/manifest": MANIFEST_A},
    )
    assert local.refresh_peers() == 1
    assert local.hosts_for_model("alpha") == ["peer-a"]
    clock.now += 101.0
    assert local.hosts_for_model("alpha") == []
    assert local.known_models == {"alpha": []}


def test_refresh_all_publishes_and_refreshes(local, monkeypatch):
    calls = _patch_http(
        monkeypatch,
        get_map={
            "http://peer-a:9000/memnc/manifest": MANIFEST_A,
            "http://peer-b:9000/memnc/manifest": MANIFEST_B,
        },
    )
    assert local.refresh_all() == 2
    assert len(calls["post"]) == 2
    assert len(calls["get"]) == 2


def test_empty_peer_list(local, monkeypatch):
    local.peer_urls = []
    calls = _patch_http(monkeypatch)
    assert local.publish() == 0
    assert local.refresh_peers() == 0
    assert local.refresh_all() == 0
    assert calls == {"get": [], "post": []}
    assert local.hosts_for_model("alpha") == []
    assert local.is_model_local("alpha") is True
    assert local.is_model_local("beta") is False


def test_known_models_maps_names_to_nodes(local, monkeypatch):
    _patch_http(
        monkeypatch,
        get_map={
            "http://peer-a:9000/memnc/manifest": MANIFEST_A,
            "http://peer-b:9000/memnc/manifest": MANIFEST_B,
        },
    )
    local.refresh_peers()
    assert local.known_models == {
        "beta": ["peer-a"],
        "alpha": ["peer-a", "peer-b"],
    }
