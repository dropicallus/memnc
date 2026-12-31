"""H4: per-node NKey identity — client fail-closed + generator + scopes."""

from __future__ import annotations

import stat
from pathlib import Path

import pytest

from memnc import cli
from memnc.bus import Bus
from memnc.config import Settings, require_nkeys_seed
from scripts.gen_nkeys import (
    _node_pubs,
    _node_subs,
    generate_config,
)


class TestFailClosedSeed:
    """NATS_NKEYS_SEED set but file missing -> must raise, never fall back."""

    def test_settings_has_nkeys_field(self):
        s = Settings(nats_nkeys_seed="/nonexistent/node-b.nk")
        assert s.nats_nkeys_seed == "/nonexistent/node-b.nk"

    def test_default_is_none_token_mode(self, monkeypatch):
        # The default is about the *code*, not the shell: a developer box with
        # NATS_NKEYS_SEED exported must not turn this into a false red.
        monkeypatch.delenv("NATS_NKEYS_SEED", raising=False)
        s = Settings(_env_file=None)
        assert s.nats_nkeys_seed is None


class TestClientsRequireSeed:
    """Removing the shared token must surface a clear config error, not an
    AttributeError or an unauthenticated fallback."""

    def _settings(self, monkeypatch, **kwargs) -> Settings:
        monkeypatch.delenv("NATS_TOKEN", raising=False)
        monkeypatch.delenv("NATS_NKEYS_SEED", raising=False)
        return Settings(_env_file=None, **kwargs)

    async def test_meshctl_connect_without_seed_fails_closed(self, monkeypatch):
        settings = self._settings(monkeypatch)
        with pytest.raises(RuntimeError, match="NATS_NKEYS_SEED is not set"):
            await cli._connect(settings)

    async def test_bus_connect_without_seed_fails_immediately(self, monkeypatch):
        settings = self._settings(monkeypatch)
        called = False

        async def fake_connect(*args, **kwargs):
            nonlocal called
            called = True
            raise AssertionError("nats.connect must not be attempted without a seed")

        monkeypatch.setattr("memnc.bus.nats.connect", fake_connect)
        with pytest.raises(RuntimeError, match="NATS_NKEYS_SEED is not set"):
            await Bus(settings).connect(attempts=3)
        assert not called

    async def test_meshctl_connect_passes_seed_and_no_token(self, monkeypatch, tmp_path):
        seed = tmp_path / "operator.nk"
        seed.write_text("SUfake\n", encoding="utf-8")
        settings = self._settings(monkeypatch, nats_nkeys_seed=str(seed))
        seen = {}

        async def fake_connect(*args, **kwargs):
            seen.update(kwargs)
            return object()

        monkeypatch.setattr("memnc.cli.nats.connect", fake_connect)
        await cli._connect(settings)
        assert seen["nkeys_seed"] == str(seed)
        assert "token" not in seen

    def test_missing_seed_file_names_the_path(self, monkeypatch, tmp_path):
        missing = tmp_path / "missing.nk"
        settings = self._settings(monkeypatch, nats_nkeys_seed=str(missing))
        with pytest.raises(RuntimeError, match="does not exist"):
            require_nkeys_seed(settings)


class TestGenerator:
    def test_generate_config_creates_seed_pub_conf(self, tmp_path: Path):
        out = generate_config("alpha", ["node-b"], tmp_path)
        assert out == tmp_path / "nats.conf"
        assert (tmp_path / "alpha.nk").exists()
        assert (tmp_path / "node-b.nk").exists()
        pub = (tmp_path / "node-b.nk.pub").read_text().strip()
        assert pub.startswith("U") and len(pub) == 56  # nkey user public: 'U' + 55
        seed = (tmp_path / "node-b.nk").read_bytes().decode().strip()
        assert seed.startswith("SU") and len(seed) == 58

    def test_seed_mode_0600(self, tmp_path: Path):
        generate_config("alpha", ["node-b"], tmp_path)
        mode = stat.S_IMODE((tmp_path / "node-b.nk").stat().st_mode)
        assert mode == 0o600

    def test_regenerate_keeps_existing_seeds(self, tmp_path: Path):
        generate_config("alpha", ["node-b"], tmp_path)
        first = (tmp_path / "node-b.nk").read_bytes()
        generate_config("alpha", ["node-b"], tmp_path)
        assert (tmp_path / "node-b.nk").read_bytes() == first

    def test_rotate_replaces_seed(self, tmp_path: Path):
        generate_config("alpha", ["node-b"], tmp_path)
        first = (tmp_path / "node-b.nk").read_bytes()
        generate_config("alpha", ["node-b"], tmp_path, rotate=True)
        assert (tmp_path / "node-b.nk").read_bytes() != first

    def test_conf_has_one_entry_per_user(self, tmp_path: Path):
        generate_config("alpha", ["node-b", "node-c"], tmp_path)
        conf = (tmp_path / "nats.conf").read_text()
        # orchestrator + operator + 2 nodes
        assert conf.count("nkey:") == 4

    def test_operator_user_scopes(self, tmp_path: Path):
        generate_config("alpha", ["node-b"], tmp_path)
        conf = (tmp_path / "nats.conf").read_text()
        # operator block: sits between orchestrator (1st) and node (3rd)
        op_part = conf.split("nkey:")[2].split("nkey:")[0]
        assert "mesh.task.submit" in op_part
        assert "mesh.control" in op_part
        # the backlog driver (operator identity) publishes branch-cap cards
        assert "mesh.control.>" in op_part
        # operator must NOT get the blanket control plane
        assert "mesh.>'" not in op_part
        assert '"mesh.>"' not in op_part

    def test_only_telegram_nodes_read_branch_cap_events(self, tmp_path: Path) -> None:
        generate_config("alpha", ["node-b", "node-b-telegram"], tmp_path)
        assert "mesh.control.branch_cap" not in _node_subs("node-b")
        assert "mesh.control.branch_cap" in _node_subs("node-b-telegram")
        conf = (tmp_path / "nats.conf").read_text()
        telegram_part = conf.split("nkey:")[4].split("nkey:")[0]
        assert "mesh.control.branch_cap" in telegram_part

    def test_node_scopes_match_schema_subjects(self, tmp_path: Path):
        """Worker egress must cover the subjects schema.py actually uses."""
        pubs = _node_pubs("node-b")
        subs = _node_subs("node-b")
        # own heartbeat only — never another node's
        assert "mesh.node.node-b.>" in pubs
        assert "mesh.node.node-c.>" not in pubs
        # worker egress per schema.py
        for needed in (
            "mesh.task.*.events",
            # P1.2: the step heartbeat travels on mesh.step.{task_id}; without
            # this publish right NATS drops the beat silently and every slow
            # claim looks stalled.
            "mesh.step.*",
            "mesh.task.submit.>",
            "mesh.agent.*.result",
            "mesh.bid.*.*",
            "mesh.dlq",
            "mesh.ledger",
        ):
            assert needed in pubs
        # worker ingress: tasks/cmds/auction fan-out
        for needed in ("mesh.task.>", "mesh.agent.*.cmd", "mesh.auction.*.*"):
            assert needed in subs
        # deny-by-default: no blanket mesh.> for workers
        assert "mesh.>" not in pubs
        assert "mesh.>" not in subs

    def test_orchestrator_gets_control_plane(self, tmp_path: Path):
        generate_config("alpha", ["node-b"], tmp_path)
        conf = (tmp_path / "nats.conf").read_text()
        # orchestrator block precedes the first node block and has mesh.>
        orch_part = conf.split("nkey:")[1].split("nkey:")[0]
        assert "mesh.>" in orch_part


class TestNodeDenyList:
    def test_each_node_denies_authorization_buckets_and_stream_admin(self, tmp_path: Path):
        text = generate_config("alpha", ["node-b", "node-c"], tmp_path).read_text()
        assert text.count("deny: [") == 2
        assert text.count("'$KV.mesh_grants.>'") == 2
        assert text.count("'$KV.mesh_revocations.>'") == 2
        assert text.count("'$JS.API.STREAM.CREATE.>'") == 2
        assert text.count("'$JS.API.STREAM.UPDATE.>'") == 2
        assert text.count("'$JS.API.STREAM.PURGE.>'") == 2
        assert text.count("'$JS.API.STREAM.DELETE.>'") == 2

    def test_orchestrator_has_no_deny_list(self, tmp_path: Path):
        text = generate_config("alpha", ["node-b"], tmp_path).read_text()
        orch = text[: text.index("nkey:", text.index("nkey:") + 1)]
        assert "deny: [" not in orch
        assert text.count("deny: [") == 1
