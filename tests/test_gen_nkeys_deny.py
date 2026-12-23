"""T11.1: node users must be denied mesh_grants / mesh_revocations writes
and stream reshape/delete/purge/config-rewrite subjects.

The deny list lives in scripts/gen_nkeys.py (_NODE_DENY) and is rendered into
the per-node user block of the generated nats.conf. NATS evaluates deny
before allow, so these refusals hold even where a wide wildcard would allow
the subject. Orchestrator-identity writes pass unchanged.
"""

from __future__ import annotations

from pathlib import Path

from scripts.gen_nkeys import _NODE_DENY, generate_config

_NODE_DENIED_SUBJECTS = (
    "$KV.mesh_grants.>",
    "$kv.mesh_grants.>",
    "$KV.mesh_revocations.>",
    "$kv.mesh_revocations.>",
    "$JS.API.STREAM.DELETE.>",
    "$JS.API.STREAM.PURGE.>",
    "$JS.API.STREAM.CREATE.>",
    "$JS.API.STREAM.UPDATE.>",
)


class TestNodeDenyList:
    def test_node_block_denies_auth_buckets_and_stream_admin(self, tmp_path: Path):
        generate_config("alpha", ["node-a"], tmp_path)
        conf = (tmp_path / "nats.conf").read_text()
        node_part = conf.split("nkey:")[3].split("nkey:")[0]  # orch, op, node-a
        assert "deny: [" in node_part
        for subject in _NODE_DENIED_SUBJECTS:
            assert f"'{subject}'" in node_part, subject
            assert subject in _NODE_DENY, subject

    def test_every_node_user_gets_the_deny_list(self, tmp_path: Path):
        generate_config("alpha", ["node-a", "node-b"], tmp_path)
        conf = (tmp_path / "nats.conf").read_text()
        # orchestrator + operator + 2 nodes; deny renders once per node user.
        assert conf.count("deny: [") == 2
        assert conf.count("'$KV.mesh_grants.>'") == 2
        assert conf.count("'$KV.mesh_revocations.>'") == 2
        assert conf.count("'$JS.API.STREAM.DELETE.>'") == 2
        assert conf.count("'$JS.API.STREAM.PURGE.>'") == 2
        assert conf.count("'$JS.API.STREAM.CREATE.>'") == 2
        assert conf.count("'$JS.API.STREAM.UPDATE.>'") == 2


class TestOrchestratorUnchanged:
    def test_orchestrator_has_no_deny_list(self, tmp_path: Path):
        generate_config("alpha", ["node-a"], tmp_path)
        conf = (tmp_path / "nats.conf").read_text()
        orch_part = conf.split("nkey:")[1].split("nkey:")[0]
        assert "deny: [" not in orch_part
        assert "mesh.>" in orch_part  # control plane still passes through


class TestSeedStability:
    def test_regenerate_keeps_existing_seeds(self, tmp_path: Path):
        generate_config("alpha", ["node-a"], tmp_path)
        first = (tmp_path / "node-a.nk").read_bytes()
        generate_config("alpha", ["node-a"], tmp_path)
        assert (tmp_path / "node-a.nk").read_bytes() == first