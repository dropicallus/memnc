"""Regression tests for plan §21.2 / T11.12: NATS auth and bind defaults.

Commit d65aebd changed the compose publish lines to use the
``${NATS_BIND:-127.0.0.1}`` default form. This test pins that behavior so a
future edit cannot silently republish NATS (client port 4222 and cluster
route port 6222) on all interfaces. It also pins the removal of the
shared-token fallback (T11.12): the NATS server requires ``NATS_CONF``.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
COMPOSE_FILE = REPO_ROOT / "docker-compose.yml"
NODE_COMPOSE_FILE = REPO_ROOT / "docker-compose.node.yml"

# The publish mapping must default to loopback: a bare container port
# ("4222:4222") would publish on 0.0.0.0.
LOOPBACK_DEFAULT = re.compile(r"^[-\s\"']*(\$\{NATS_BIND:-127\.0\.0\.1\}):(4222|6222):")


def test_compose_file_exists() -> None:
    assert COMPOSE_FILE.is_file(), f"missing {COMPOSE_FILE}"


def test_nats_client_port_binds_loopback_by_default() -> None:
    text = COMPOSE_FILE.read_text(encoding="utf-8")
    assert any(
        LOOPBACK_DEFAULT.match(line.strip())
        for line in text.splitlines()
        if line.strip().startswith("-")
    ), "docker-compose.yml must publish 4222 as '${NATS_BIND:-127.0.0.1}:4222:4222'"


def test_nats_cluster_port_binds_loopback_by_default() -> None:
    text = COMPOSE_FILE.read_text(encoding="utf-8")
    assert any(
        LOOPBACK_DEFAULT.match(line.strip())
        for line in text.splitlines()
        if line.strip().startswith("-")
    ), "docker-compose.yml must publish 6222 as '${NATS_BIND:-127.0.0.1}:6222:6222'"


def test_no_bare_nats_port_publishes() -> None:
    """Guard against a regression to all-interface publishing."""
    text = COMPOSE_FILE.read_text(encoding="utf-8")
    bad = [
        line.strip()
        for line in text.splitlines()
        if re.match(r"^\s*-\s*[\"']?(?:[0-9.]+:)?(?:4222|6222):(4222|6222)", line.strip())
        and "NATS_BIND" not in line
    ]
    assert not bad, f"NATS ports published without ${'{'}NATS_BIND:-127.0.0.1{'}'} default: {bad}"


def test_no_shared_token_mode_in_compose() -> None:
    """T11.12: compose must require NATS_CONF and carry no NATS_TOKEN branch."""
    for path in (COMPOSE_FILE, NODE_COMPOSE_FILE):
        text = path.read_text(encoding="utf-8")
        assert "NATS_TOKEN" not in text, f"{path.name} must not reference NATS_TOKEN"
    assert "NATS_CONF:?NATS_CONF" in COMPOSE_FILE.read_text(encoding="utf-8")
