"""E2E first test: real NATS -> real Bus.publish_model_intent -> real IntentListener.

handle_intent is stubbed to record the call (evidence, no real llauncher model
start). Proves: envelope encode/decode, node targeting, asyncio.to_thread
execution path, subscriber delivery.
"""
import asyncio
import sys

sys.path.insert(0, "/home/frank/memnc/src")

from memnc.bus import Bus
from memnc.config import Settings
from memnc.model_manager import IntentListener
from memnc.schema import ModelIntent, ModelIntentOp, SUBJECT_MODEL_INTENT


class RecordingManager:
    """Stands in for ModelManager: records handle_intent calls."""

    node = "node-a"

    def __init__(self, node: str = "node-a"):
        self.node = node
        self.calls = []

    def handle_intent(self, op, model=None, mcp=None, port=None, default_port=8080):
        self.calls.append((str(op), model))
        return {"ok": True, "op": str(op), "model": model}


async def main() -> int:
    settings = Settings(nats_url="nats://127.0.0.1:4223", nats_token="e2etesttoken")
    bus = Bus(settings)
    await bus.connect()

    manager = RecordingManager(node="node-a")
    listener = IntentListener(manager=manager, mcp=None, bus=bus, node="node-a")
    await listener.subscribe()
    assert listener.subscribed, "listener did not subscribe"

    # Delay so the async subscribe callback is wired on the real server.
    await asyncio.sleep(0.3)

    # Case 1: targeted at another node -> must be ignored.
    await bus.publish_model_intent(
        ModelIntent(op=ModelIntentOp.ENSURE, model="qwen36-a3b-32k", node="node-b")
    )
    await asyncio.sleep(0.5)
    assert not manager.calls, f"foreign-node intent should be ignored, got {manager.calls}"

    # Case 2: empty node -> this manager acts.
    await bus.publish_model_intent(
        ModelIntent(op=ModelIntentOp.ENSURE, model="qwen36-a3b-32k", node="")
    )
    await asyncio.sleep(0.5)
    assert manager.calls == [("ensure", "qwen36-a3b-32k")], manager.calls

    print(f"E2E OK: subject={SUBJECT_MODEL_INTENT} node-target=ignored "
          f"broadcast=delivered calls={manager.calls}")
    await bus.nc.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))