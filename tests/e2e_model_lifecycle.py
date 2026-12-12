"""E2E: model lifecycle through the real IntentListener (mesh.model.intent).

Regression test (marker: e2e) for model management against a real running
ModelManager process. The test publishes a ModelIntent (ensure) on NATS
mesh.model.intent, exactly like the orchestrator via
bus.publish_model_intent, and verifies through the manager's health loop
(NodeHealth on mesh.node.health.<node>, including the models dict) that the
model is loaded and stopped again after an unload intent.

Requirements (production setup):
  * memnc-model-manager.service is running (MCP + IntentListener + health loop)
  * NATS on nats://127.0.0.1:4222, client allowed to publish mesh.model.intent
    and subscribe mesh.node.health.<node>
  * NKey seed: secrets/<hostname>-gpu.nk (default) or $MEMNC_NKEYS_SEED

Nur wenn NATS_PUBLISH=1: echte Intents werden publiziert (Ausgangszustand
muss `stopped` sein). Modell per --model (default qwen38-27b-q4km,
FP4). Dauer: bis zu 2× --timeout.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import time

import pytest

from memnc.bus import Bus
from memnc.config import get_settings
from memnc.schema import (
    SUBJECT_HEALTH,
    ModelIntent,
    ModelIntentOp,
    NodeHealth,
)


class HealthWatcher:
    """Subscribe to the manager health loop and watch one model."""

    def __init__(self, bus: Bus, node: str, model: str):
        self.bus = bus
        self.node = node
        self.model = model
        self.state: str | None = None
        self.seen_health = asyncio.Event()
        self._sub = None

    async def start(self) -> None:
        async def cb(msg):
            try:
                env = json.loads(msg.data)
                health = NodeHealth(**env["payload"])
            except Exception:  # noqa: BLE001 - ignore malformed
                return
            # Health only publishes LOADED models: "stopped" means
            # "health seen and the model is absent from the dict", not loaded=False.
            self.state = (
                "loaded" if health.models.get(self.model) else "stopped"
            )
            self.seen_health.set()

        self._sub = await self.bus.nc.subscribe(
            SUBJECT_HEALTH.format(node=self.node), cb=cb
        )

    async def stop(self) -> None:
        if self._sub:
            await self._sub.unsubscribe()

    async def wait(self, want: str, timeout_s: float, label: str) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            print(f"  [{label}] {self.model}: {self.state!r} (wanted {want!r})")
            if self.state == want:
                return
            await asyncio.sleep(3)
        raise AssertionError(
            f"{self.model} not in {want!r} within {timeout_s}s (last state "
            f"{self.state!r})"
        )


async def _publish_intent(bus: Bus, op: ModelIntentOp, model: str, node: str) -> None:
    await bus.publish_model_intent(ModelIntent(op=op, model=model, node=node))
    print(f"  >> published {op.value} intent model={model} node={node!r}")


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default=os.environ.get("E2E_MODEL", "qwen38-27b-q4km"))
    ap.add_argument("--node", default=os.environ.get("E2E_NODE", "hermes-gpu"))
    ap.add_argument("--timeout", type=float, default=float(os.environ.get("E2E_TIMEOUT", "150")))
    args = ap.parse_args()

    publish = os.environ.get("NATS_PUBLISH", "0") == "1" or \
        os.environ.get("MIT_NATS_PUBLISH", "0") == "1"

    # Host-seitiger Client: loopback statt compose-interner Hostname, NKey-Seed.
    os.environ.setdefault("NATS_URL", "nats://127.0.0.1:4222")
    os.environ.setdefault(
        "NATS_NKEYS_SEED",
        os.environ.get(
            "MEMNC_NKEYS_SEED",
            f"{os.path.realpath(os.path.dirname(__file__))}/../secrets/orchestrator.nk",
        ),
    )
    s = get_settings()
    bus = Bus(s)
    await bus.connect()

    print(f"node={args.node} model={args.model} publish={publish} "
          f"nats={get_settings().nats_url}")

    watcher = HealthWatcher(bus, args.node, args.model)
    await watcher.start()
    try:
        # frei beobachten, um den Startzustand zu sehen
        await asyncio.sleep(3)
        print(f"  initial state: {watcher.state!r}")

        if not publish:
            print("[DRY] NATS_PUBLISH=1 not set, no intents published; "
                  f"model stayed {watcher.state!r}.")
            return 77  # yellow: setup fine, nothing published

        # 1) ensure -> Modell soll geladen werden
        await _publish_intent(bus, ModelIntentOp.ENSURE, args.model, args.node)
        await watcher.wait("loaded", args.timeout, "ensure")
        print(f"  [PASS] {args.model} geladen nach ensure-Intent")

        # 2) unload -> Modell soll gestoppt werden
        await _publish_intent(bus, ModelIntentOp.UNLOAD, args.model, args.node)
        await watcher.wait("stopped", args.timeout, "unload")
        print(f"  [PASS] {args.model} gestoppt nach unload-Intent")

        print(f"[PASS] Lifecycle {args.model}: stopped -> loaded -> stopped")
        return 0
    finally:
        await watcher.stop()
        await bus.close()


@pytest.mark.e2e
def test_model_lifecycle() -> None:
    """Run the lifecycle E2E under pytest. Hijacks sys.exit so the async
    entry point can be called directly; NATS_PUBLISH=1 is required."""
    import sys

    # Keep pytest's own argv (e.g. -q) out of main()'s argparse.
    saved = sys.argv
    sys.argv = [sys.argv[0]]
    try:
        raise SystemExit(asyncio.run(main()))
    except SystemExit as exc:
        if exc.code == 0:
            pass
        elif exc.code == 77:
            pytest.skip("NATS_PUBLISH=1 not set — no intents published")
        else:
            pytest.fail(f"E2E lifecycle failed (exit {exc.code})")
    finally:
        sys.argv = saved


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))