"""Guard the opt-in container hardening override (plan §21.4 item 3, roadmap E11).

docker-compose.hardened.yml layers read-only rootfs, tmpfs /tmp, dropped
capabilities and no-new-privileges onto the base compose files. It must
parse as YAML and must never redefine base service definitions (no
``ports``, ``image``, ``volumes``, ... keys), so applying it can only
harden, not replace, what the base compose declares.

No docker daemon is required: the checks are pure YAML inspection.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
HARDENED_COMPOSE = REPO_ROOT / "docker-compose.hardened.yml"

# Hardening keys this override is allowed to define. Anything else (ports,
# image, volumes, environment, build, command, entrypoint, ...) would
# replace or add to the base service definition and is forbidden.
ALLOWED_HARDENING_KEYS = {"read_only", "cap_drop", "security_opt", "tmpfs"}

FORBIDDEN_BASE_KEYS = {
    "ports",
    "image",
    "build",
    "volumes",
    "environment",
    "env_file",
    "command",
    "entrypoint",
    "container_name",
    "restart",
    "networks",
    "depends_on",
    "deploy",
    "profiles",
}


class _PermissiveLoader(yaml.SafeLoader):
    """SafeLoader that tolerates compose-only tags like ``!override``."""


_PermissiveLoader.add_multi_constructor(
    "!",
    lambda loader, suffix, node: loader.construct_mapping(node, deep=True),
)


def _load_compose(path: Path) -> dict:
    if not path.is_file():
        pytest.fail(f"compose file missing: {path}")
    loaded = yaml.load(path.read_text(), Loader=_PermissiveLoader)
    if not isinstance(loaded, dict):
        pytest.fail(f"{path.name} did not parse as a mapping")
    return loaded


def test_hardened_compose_parses_with_services():
    doc = _load_compose(HARDENED_COMPOSE)

    services = doc.get("services")
    assert isinstance(services, dict), "top-level 'services' mapping missing"
    assert services, "override declares no services"


@pytest.mark.parametrize("service", sorted(
    (_load_compose(HARDENED_COMPOSE).get("services") or {}).keys()
))
def test_every_service_is_hardened(service):
    services = _load_compose(HARDENED_COMPOSE)["services"]
    spec = services[service]
    assert isinstance(spec, dict), f"service {service!r} is not a mapping"

    assert spec.get("read_only") is True, f"{service}: read_only not true"

    cap_drop = spec.get("cap_drop")
    assert isinstance(cap_drop, list), f"{service}: cap_drop missing"
    assert "ALL" in [str(entry).upper() for entry in cap_drop], (
        f"{service}: cap_drop must contain ALL"
    )

    security_opt = spec.get("security_opt")
    assert isinstance(security_opt, list), f"{service}: security_opt missing"
    assert any(
        str(entry).strip() == "no-new-privileges:true" for entry in security_opt
    ), f"{service}: security_opt must contain no-new-privileges:true"


def test_override_only_adds_hardening_keys():
    services = _load_compose(HARDENED_COMPOSE)["services"]

    for name, spec in services.items():
        keys = set(spec or {})
        unexpected = keys - ALLOWED_HARDENING_KEYS
        assert not unexpected, (
            f"service {name!r} redefines base keys {sorted(unexpected)}; "
            "the override may only add hardening keys"
        )
        forbidden = keys & FORBIDDEN_BASE_KEYS
        assert not forbidden, (
            f"service {name!r} carries forbidden base-definition key(s) "
            f"{sorted(forbidden)}"
        )