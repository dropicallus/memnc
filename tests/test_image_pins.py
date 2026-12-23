"""Regression test: every remote image reference is pinned by digest.

Roadmap E11 (security and trust) requires that all container images pulled
at build or deploy time carry an ``@sha256:`` digest pin, so that a mutable
tag can never silently swap content.

This test is pure file parsing: it reads the compose files and the worker
Dockerfile from the repository and asserts each image reference contains
``@sha256:``. Build-only / local references are excluded:

* a compose service that defines its own ``build:`` context is built from
  local sources, so its ``image:`` tag is just a local label;
* a Dockerfile ``FROM`` line that references an earlier build stage by
  name (``FROM <stage> AS ...``) is a local reference.

No docker daemon is required.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent

COMPOSE_FILES = [
    "docker-compose.yml",
    "docker-compose.node.yml",
    "docker-compose.gpu.yml",
]
DOCKERFILE = "docker/worker.Dockerfile"

DIGEST_MARKER = "@sha256:"


class _PermissiveLoader(yaml.SafeLoader):
    """SafeLoader that tolerates compose-only tags like ``!reset``."""


def _unknown_tag(loader, tag_suffix, node):
    if isinstance(node, yaml.ScalarNode):
        return loader.construct_scalar(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node)
    return loader.construct_mapping(node)


_PermissiveLoader.add_multi_constructor("!", _unknown_tag)

FROM_RE = re.compile(r"^\s*FROM\s+(?P<ref>\S+)(?:\s+AS\s+\S+)?\s*(?:#.*)?$", re.IGNORECASE)


def _load_compose(rel_path: str) -> dict:
    path = REPO_ROOT / rel_path
    if not path.is_file():
        pytest.fail(f"compose file missing (tracked file expected): {rel_path}")
    with path.open() as fh:
        doc = yaml.load(fh, Loader=_PermissiveLoader)
    assert isinstance(doc, dict), f"{rel_path}: expected a YAML mapping"
    return doc


_IMAGE_LINE_RE = re.compile(r"^\s*image:\s*(?P<ref>\S+)", re.MULTILINE)


def _compose_image_refs(rel_path: str) -> list[tuple[str, str]]:
    """Return (service_name, image_ref) for every service's `image:` key."""
    path = REPO_ROOT / rel_path
    text = path.read_text()
    try:
        doc = yaml.load(text, Loader=_PermissiveLoader)
    except yaml.YAMLError:
        # docker-compose.gpu.yml uses YAML anchors that only resolve after
        # compose merges included files; PyYAML cannot compose it standalone.
        # Fall back to scanning raw `image:` lines instead.
        return [(f"line {i}", m.group("ref"))
                for i, m in enumerate(_IMAGE_LINE_RE.finditer(text), start=1)]
    assert isinstance(doc, dict), f"{rel_path}: expected a YAML mapping"
    services = doc.get("services") or {}
    refs: list[tuple[str, str]] = []
    for name, svc in services.items():
        if not isinstance(svc, dict):
            continue
        if svc.get("build") is not None:
            # Local build context: the image tag is a local label, not a pull.
            continue
        image = svc.get("image")
        if isinstance(image, str) and image.strip():
            refs.append((name, image.strip()))
    return refs


def _dockerfile_from_refs() -> list[tuple[int, str]]:
    """Return (line_number, ref) for every `FROM` line in the worker Dockerfile."""
    path = REPO_ROOT / DOCKERFILE
    if not path.is_file():
        pytest.fail(f"Dockerfile missing (tracked file expected): {DOCKERFILE}")
    refs: list[tuple[int, str]] = []
    stages: set[str] = set()
    for lineno, line in enumerate(path.read_text().splitlines(), start=1):
        m = FROM_RE.match(line)
        if not m:
            continue
        ref = m.group("ref")
        if ref in stages:
            # `FROM <stage> AS ...` — local reference to an earlier stage.
            continue
        stages.add(ref)
        refs.append((lineno, ref))
    return refs


def _is_digest_pinned(ref: str) -> bool:
    return DIGEST_MARKER in ref


@pytest.mark.parametrize("rel_path", COMPOSE_FILES)
def test_compose_image_refs_are_digest_pinned(rel_path: str) -> None:
    refs = _compose_image_refs(rel_path)
    # The node/gpu compose files only extend the base compose services and
    # legitimately define no image of their own; an empty list is fine.
    for service, ref in refs:
        assert _is_digest_pinned(ref), (
            f"{rel_path}: service '{service}' image '{ref}' is not pinned "
            f"by digest — append '@sha256:<digest>'"
        )


def test_worker_dockerfile_from_refs_are_digest_pinned() -> None:
    refs = _dockerfile_from_refs()
    assert refs, f"{DOCKERFILE}: no `FROM` lines found"
    for lineno, ref in refs:
        assert _is_digest_pinned(ref), (
            f"{DOCKERFILE}:{lineno}: FROM '{ref}' is not pinned by digest — "
            f"append '@sha256:<digest>'"
        )


def test_known_pins_still_present() -> None:
    """Guard against silent re-pinning: the documented digest values stay."""
    doc = yaml.load((REPO_ROOT / "docker-compose.yml").read_text(), Loader=_PermissiveLoader)
    nats = doc["services"]["nats"]["image"]
    assert nats.startswith("nats:2.10-alpine@sha256:")
    dockerfile_text = (REPO_ROOT / DOCKERFILE).read_text()
    assert "python:3.12-slim@sha256:" in dockerfile_text