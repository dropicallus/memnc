"""Slice B: instance identity (host, role, model, harness) as the claim key.

An *instance* is the unit that actually claims tasks; one host runs several
instances. The instance id is ``host~role~model~harness`` — ``~``-joined
because model names contain ``:`` (``hf.co/x:latest``) while the legacy
``node:role`` claim id also uses ``:``.
"""

from __future__ import annotations

import asyncio

from test_m11_claim import FakeKV, _snapshot
from test_m14 import SilentBus

from memnc.config import Settings
from memnc.schema import Envelope, InstanceInfo, NodeInfo, Role, TaskState
from memnc.worker import Worker


def _worker(role: Role, bus: SilentBus) -> Worker:
    settings = Settings(
        role=role.value,
        mesh_claim=True,
        self_pipeline=True,
        apply_artifacts=False,
    )
    return Worker(settings, bus=bus)


def test_instance_id_joins_host_role_model_harness():
    bus = SilentBus(Settings())
    w = _worker(Role.CODER, bus)

    iid = w._instance_id()
    parts = iid.split("~")

    assert len(parts) == 4
    assert parts[0] == w.settings.node_name
    assert parts[1] == "coder"
    assert parts[2] == w.settings.model_for(Role.CODER)
    assert parts[3] == w.settings.harness_coder
    # The join must survive model names that themselves contain ':'.
    assert w.settings.harness_coder not in ("", "~")


def test_claim_with_instance_id_and_explicit_node_role():
    bus = SilentBus(Settings())
    asyncio.run(
        bus.put_snapshot(
            _snapshot(
                "t-inst-1",
                state=TaskState.RECEIVED,
                claimable=True,
                next_role="coder",
            )
        )
    )
    w = _worker(Role.CODER, bus)
    iid = w._instance_id()

    claimed = asyncio.run(
        bus.try_claim(
            "t-inst-1",
            iid,
            role="coder",
            node=w.settings.node_name,
        )
    )
    assert claimed is not None
    assert claimed.claimed_by == iid


def test_two_instances_of_same_node_role_are_distinct_claimants():
    """A second instance (different model/harness) cannot steal the claim."""
    bus = SilentBus(Settings())
    asyncio.run(
        bus.put_snapshot(
            _snapshot(
                "t-inst-2",
                state=TaskState.RECEIVED,
                claimable=True,
                next_role="critic",
            )
        )
    )
    w1 = _worker(Role.CRITIC, bus)
    iid1 = w1._instance_id()
    iid2 = iid1.replace(w1.settings.harness_coder, "other-harness", 1)

    claimed = asyncio.run(
        bus.try_claim(
            "t-inst-2",
            iid1,
            role="critic",
            node=w1.settings.node_name,
        )
    )
    assert claimed is not None and claimed.claimed_by == iid1
    # CAS: already claimed, nobody else gets it — not even a sibling instance.
    stolen = asyncio.run(
        bus.try_claim(
            "t-inst-2",
            iid2,
            role="critic",
            node=w1.settings.node_name,
        )
    )
    assert stolen is None


class CaptureBus(SilentBus):
    """SilentBus plus a fake NATS connection capturing heartbeat publishes."""

    def __init__(self, settings: Settings):
        super().__init__(settings)
        self.published: list[tuple[str, bytes]] = []
        self.advertised: list[NodeInfo] = []
        self.instances: list[InstanceInfo] = []

        class _NC:
            def __init__(self, sink: CaptureBus):
                self._sink = sink

            async def publish(self, subject: str, data: bytes) -> None:
                self._sink.published.append((subject, data))

        self.nc = _NC(self)  # type: ignore[assignment]

    async def advertise_node(self, info: NodeInfo) -> None:  # type: ignore[override]
        self.advertised.append(info)

    async def advertise_instance(  # type: ignore[override]
        self, info: InstanceInfo
    ) -> None:
        self.instances.append(info)


def test_heartbeat_payload_and_roster_carry_harness():
    bus = CaptureBus(Settings())
    w = _worker(Role.CODER, bus)
    w._heartbeat_loops = 1  # skip the disk/loaded-model refresh branch

    async def beat_once() -> None:
        await w._heartbeat_loop()

    try:
        asyncio.run(asyncio.wait_for(beat_once(), timeout=0.5))
    except TimeoutError:
        pass  # the loop sleeps until stopped; one beat already went out

    assert bus.published, "heartbeat never published"
    envelope = Envelope.model_validate_json(bus.published[0][1].decode())
    assert envelope.payload is not None
    assert envelope.payload["harness"] == w.settings.harness_coder

    assert bus.advertised, "roster entry never advertised"
    assert bus.advertised[0].harness == w.settings.harness_coder

    assert bus.instances, "instance roster entry never advertised"
    assert bus.instances[0].instance_id == w._instance_id()
    assert bus.instances[0].harness == w.settings.harness_coder


def test_instance_roster_roundtrip_and_listing():
    """The instance roster is a KV entry per instance; several fit per host."""
    bus = SilentBus(Settings())  # real KV writes; CaptureBus would swallow them
    bus._roster = FakeKV()  # type: ignore[assignment]  # SilentBus has no NATS
    w = _worker(Role.CODER, bus)
    iid = w._instance_id()

    info = InstanceInfo(
        instance_id=iid,
        node_id=w.settings.node_name,
        role="coder",
        model="qwen36-a3b-32k:latest",
        harness="inproc",
        busy=True,
        task_id="t-42",
    )
    asyncio.run(bus.advertise_instance(info))

    got = asyncio.run(bus.get_instance(iid))
    assert got is not None
    assert got.instance_id == iid
    assert got.node_id == w.settings.node_name
    assert got.harness == "inproc"
    assert got.busy is True and got.task_id == "t-42"

    # Sibling instances of the same node+role are independently listed.
    for model in ("m1", "m2"):
        asyncio.run(
            bus.advertise_instance(
                InstanceInfo(
                    instance_id=f"n~coder~{model}~inproc",
                    node_id="n",
                    role="coder",
                    model=model,
                    harness="inproc",
                )
            )
        )
    listed = asyncio.run(bus.list_instances())
    ids = {i.instance_id for i in listed}
    assert iid in ids
    assert {"n~coder~m1~inproc", "n~coder~m2~inproc"} <= ids
