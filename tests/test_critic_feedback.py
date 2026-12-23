"""Critic feedback must not discipline the critic for rejecting the coder.

Regression coverage for the retirement-proposal storm: a single model that
served as both coder and critic had its consecutive-rejection streak wiped by
a second reputation write, while a phantom critic streak grew on every normal
rejection and triggered repeated retire proposals.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from memnc.bus import Bus
from memnc.config import Settings
from memnc.schema import ModelReputation, reputation_key
from memnc.worker import Worker as RealWorker


class FakeKV:
    def __init__(self) -> None:
        self.store: dict[str, bytes] = {}

    async def get(self, key: str):
        return SimpleNamespace(value=self.store[key])

    async def put(self, key: str, value: bytes) -> None:
        self.store[key] = value


def _bus() -> Bus:
    bus = Bus(Settings(_env_file=None))
    bus.kv = FakeKV()
    return bus


class TestCriticFeedback:
    def test_same_model_rejection_keeps_coder_streak(self):
        bus = _bus()

        coder, critic = asyncio.run(
            bus.record_critic_feedback("m", "m", approved=False)
        )

        assert coder is critic
        assert coder.rejections == 1
        assert coder.consecutive_rejections == 1
        stored = asyncio.run(bus.get_reputation("m"))
        assert stored.rejections == 1
        assert stored.consecutive_rejections == 1
        assert stored.critic_streak == 0
        assert stored.unreliable == 0

    def test_same_model_approval_clears_rejection_streak(self):
        bus = _bus()
        asyncio.run(bus.record_critic_feedback("m", "m", approved=False))
        asyncio.run(bus.record_critic_feedback("m", "m", approved=False))
        coder, _ = asyncio.run(
            bus.record_critic_feedback("m", "m", approved=True)
        )
        assert coder.approvals == 1
        assert coder.consecutive_rejections == 0
        assert coder.rejections == 2

    def test_normal_rejection_does_not_blame_separate_critic(self):
        bus = _bus()
        asyncio.run(bus.record_critic_feedback("coder", "critic", approved=False))
        critic = asyncio.run(bus.get_reputation("critic"))
        assert critic.rejections == 0
        assert critic.critic_streak == 0
        assert critic.unreliable == 0
        coder = asyncio.run(bus.get_reputation("coder"))
        assert coder.rejections == 1
        assert coder.consecutive_rejections == 1

    def test_only_overturned_verdict_blames_critic(self):
        bus = _bus()
        coder, critic = asyncio.run(
            bus.record_critic_feedback(
                "coder", "critic", approved=False, critic_overturned=True
            )
        )
        assert critic.critic_streak == 1
        assert critic.unreliable == 1
        assert critic.rejections == 1
        assert coder.rejections == 1
        assert coder.critic_streak == 0

    def test_same_model_overturn_counts_rejection_once(self):
        bus = _bus()
        coder, critic = asyncio.run(
            bus.record_critic_feedback(
                "m", "m", approved=False, critic_overturned=True
            )
        )
        assert coder is critic
        assert coder.rejections == 1
        assert coder.consecutive_rejections == 1
        assert coder.critic_streak == 1
        assert coder.unreliable == 1

    def test_existing_phantom_streak_is_cleared_on_next_outcome(self):
        bus = _bus()
        rep = ModelReputation(model="m", rejections=87, critic_streak=87, unreliable=87)
        asyncio.run(bus.kv.put(reputation_key("m"), rep.model_dump_json().encode()))

        coder, _ = asyncio.run(
            bus.record_critic_feedback("m", "m", approved=False)
        )

        stored = asyncio.run(bus.get_reputation("m"))
        assert stored.critic_streak == 0
        assert stored.rejections == 88
        assert stored.consecutive_rejections == 1
        assert coder.critic_streak == 0


class FakeRequestBus:
    def __init__(self, requests):
        self.requests = requests
        self.put_requests = []

    async def list_model_requests(self):
        return self.requests

    async def put_model_request(self, request):
        self.put_requests.append(request)


def _worker_with_requests(requests) -> tuple[RealWorker, FakeRequestBus]:
    fake_bus = FakeRequestBus(requests)
    worker = RealWorker(Settings(_env_file=None), bus=fake_bus)
    return worker, fake_bus


class TestRetirementProposalDedupe:
    rep = SimpleNamespace(
        consecutive_rejections=3, rejections=4, approvals=0, model="m"
    )

    def test_skips_when_same_model_retire_is_pending(self):
        worker, bus = _worker_with_requests(
            [
                SimpleNamespace(
                    model="m", action="retire", status="pending", request_id="r1"
                )
            ]
        )
        asyncio.run(worker._propose_retirement("m", self.rep))
        assert bus.put_requests == []

    def test_other_models_or_decided_requests_do_not_block(self):
        worker, bus = _worker_with_requests(
            [
                SimpleNamespace(
                    model="other", action="retire", status="pending", request_id="r1"
                ),
                SimpleNamespace(
                    model="m", action="retire", status="rejected", request_id="r2"
                ),
                SimpleNamespace(
                    model="m", action="load", status="pending", request_id="r3"
                ),
            ]
        )
        asyncio.run(worker._propose_retirement("m", self.rep))
        assert len(bus.put_requests) == 1
        request = bus.put_requests[0]
        assert request.action == "retire"
        assert request.model == "m"
        assert "3 consecutive critic rejections" in request.reason
        assert "4 total, 0 approvals" in request.reason
