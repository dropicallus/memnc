"""LAN model sharing: advertise and discover locally served models (plan §14.7, task T9.6).

Nodes on the same LAN publish a JSON manifest describing which models they
serve and fetch the manifests of their configured peers. The result is an
in-memory registry mapping model names to the nodes hosting them, with
lookup APIs the router can use to send a request to a capable peer.

Pure stdlib (``urllib``); no new dependencies. All HTTP access goes through
``_http_get_json`` / ``_http_post_json`` so tests can monkeypatch them and
never touch the network.
"""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger(__name__)

MANIFEST_PATH = "/memnc/manifest"
DEFAULT_TIMEOUT_S = 2.0
STALE_AFTER_S = 300.0


def _http_get_json(url: str, timeout: float = DEFAULT_TIMEOUT_S) -> Any:
    """GET ``url`` and decode a JSON body. Raises on transport/HTTP errors."""
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _http_post_json(url: str, payload: dict[str, Any], timeout: float = DEFAULT_TIMEOUT_S) -> Any:
    """POST ``payload`` as JSON to ``url``. Raises on transport/HTTP errors."""
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, method="POST", headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    return json.loads(raw.decode("utf-8")) if raw else None


@dataclass(frozen=True)
class ServedModel:
    name: str
    endpoint: str
    context: int = 0


@dataclass
class PeerEntry:
    node_id: str
    base_url: str
    models: list[ServedModel] = field(default_factory=list)
    last_seen: float = 0.0


@dataclass(frozen=True)
class ModelHost:
    node_id: str
    base_url: str
    model: ServedModel


class LANModelSharing:
    """Publish the local manifest and poll peers; keep a model -> host registry."""

    def __init__(
        self,
        node_id: str,
        models: list[ServedModel],
        peer_urls: list[str] | None = None,
        *,
        base_url: str = "",
        timeout_s: float = DEFAULT_TIMEOUT_S,
        stale_after_s: float = STALE_AFTER_S,
        clock: Any = None,
    ) -> None:
        self.node_id = node_id
        self.models = list(models)
        self.peer_urls = list(peer_urls or [])
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s
        self.stale_after_s = stale_after_s
        self._clock = clock or time.time
        self._peers: dict[str, PeerEntry] = {}

    # -- manifest ----------------------------------------------------------

    def local_manifest(self) -> dict[str, Any]:
        """JSON manifest describing this node and its served models."""
        return {
            "node": self.node_id,
            "base_url": self.base_url,
            "models": [
                {"name": m.name, "endpoint": m.endpoint, "context": m.context}
                for m in self.models
            ],
        }

    def publish(self) -> bool:
        """Push the local manifest to every configured peer. Returns successes."""
        ok = 0
        for peer in self.peer_urls:
            url = peer.rstrip("/") + MANIFEST_PATH
            try:
                _http_post_json(url, self.local_manifest(), timeout=self.timeout_s)
                ok += 1
            except (urllib.error.URLError, OSError, ValueError) as exc:
                log.warning("publish manifest to %s failed: %s", peer, exc)
        return ok

    # -- discovery ---------------------------------------------------------

    def refresh_peers(self) -> int:
        """Fetch and parse every peer manifest. Returns number of peers seen."""
        seen = 0
        now = self._clock()
        for peer in self.peer_urls:
            url = peer.rstrip("/") + MANIFEST_PATH
            try:
                manifest = _http_get_json(url, timeout=self.timeout_s)
            except (urllib.error.URLError, OSError, ValueError) as exc:
                log.warning("refresh manifest from %s failed: %s", peer, exc)
                continue
            entry = self._adopt_manifest(manifest, peer, now)
            if entry is not None:
                seen += 1
        return seen

    def refresh_all(self) -> int:
        """Publish locally and then refresh peers. Returns peers seen."""
        self.publish()
        return self.refresh_peers()

    def _adopt_manifest(self, manifest: Any, peer: str, now: float) -> PeerEntry | None:
        if not isinstance(manifest, dict):
            log.warning("peer %s returned a non-object manifest", peer)
            return None
        node_id = manifest.get("node")
        if not isinstance(node_id, str) or not node_id:
            log.warning("peer %s manifest has no node id", peer)
            return None
        models: list[ServedModel] = []
        for raw in manifest.get("models") or []:
            if not isinstance(raw, dict):
                continue
            name = raw.get("name")
            endpoint = raw.get("endpoint")
            if not isinstance(name, str) or not isinstance(endpoint, str):
                continue
            context = raw.get("context") or 0
            models.append(ServedModel(name=name, endpoint=endpoint, context=int(context)))
        peer_base = str(manifest.get("base_url") or peer).rstrip("/")
        entry = PeerEntry(node_id=node_id, base_url=peer_base, models=models, last_seen=now)
        self._peers[node_id] = entry
        return entry

    # -- lookup ------------------------------------------------------------

    def find_model(self, model_name: str) -> list[ModelHost]:
        """All peers currently hosting ``model_name``."""
        return [h for h in self._fresh_hosts() if h.model.name == model_name]

    def _fresh_hosts(self) -> list[ModelHost]:
        out: list[ModelHost] = []
        for entry in self._peers.values():
            if self._is_stale(entry):
                continue
            for model in entry.models:
                out.append(ModelHost(node_id=entry.node_id, base_url=entry.base_url, model=model))
        return out

    def _is_stale(self, entry: PeerEntry) -> bool:
        if self.stale_after_s <= 0:
            return False
        return (self._clock() - entry.last_seen) > self.stale_after_s

    def hosts_for_model(self, model_name: str) -> list[str]:
        """Node ids hosting ``model_name`` (empty list when unknown)."""
        return [h.node_id for h in self.find_model(model_name)]

    def is_model_local(self, model_name: str) -> bool:
        """Whether this node serves ``model_name``."""
        return any(m.name == model_name for m in self.models)

    @property
    def known_models(self) -> dict[str, list[str]]:
        """Snapshot: model name -> hosting node ids (peers plus local node)."""
        out: dict[str, list[str]] = {}
        for host in self._fresh_hosts():
            out.setdefault(host.model.name, []).append(host.node_id)
        for model in self.models:
            out.setdefault(model.name, [])
        return out
