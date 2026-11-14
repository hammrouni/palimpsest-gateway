"""Anti-thundering-herd gate against a fake Redis."""
from __future__ import annotations

import pytest
from fakeredis.aioredis import FakeRedis

from app.pool.models import Provider
from app.router.provider_gate import ProviderGate


@pytest.fixture
async def gate(fake_redis: FakeRedis) -> ProviderGate:
    return ProviderGate(fake_redis)


async def test_cap_enforced(gate: ProviderGate):
    results = [await gate.acquire(Provider.OPENAI, f"t{i}", cap=2, ttl_seconds=30) for i in range(3)]
    assert results == [True, True, False]
    assert await gate.count(Provider.OPENAI) == 2


async def test_release_frees_a_slot(gate: ProviderGate):
    assert await gate.acquire(Provider.OPENAI, "a", cap=1, ttl_seconds=30)
    assert await gate.acquire(Provider.OPENAI, "b", cap=1, ttl_seconds=30) is False
    await gate.release(Provider.OPENAI, "a")
    assert await gate.acquire(Provider.OPENAI, "b", cap=1, ttl_seconds=30)


async def test_leaked_slot_self_clears(fake_redis: FakeRedis):
    gate = ProviderGate(fake_redis)
    assert await gate.acquire(Provider.OPENAI, "leak", cap=1, ttl_seconds=0.01)
    import asyncio

    await asyncio.sleep(0.02)
    assert await gate.acquire(Provider.OPENAI, "live", cap=1, ttl_seconds=30)


async def test_per_provider_isolation(gate: ProviderGate):
    assert await gate.acquire(Provider.OPENAI, "a", cap=1, ttl_seconds=30)
    assert await gate.acquire(Provider.ANTHROPIC, "a", cap=1, ttl_seconds=30)


async def test_fail_open_on_redis_error(fake_redis: FakeRedis):
    async def down(*a, **k):
        raise RuntimeError("redis down")

    fake_redis.eval = down  # type: ignore[method-assign]
    gate = ProviderGate(fake_redis)
    assert await gate.acquire(Provider.OPENAI, "x", cap=1, ttl_seconds=30) is True
    assert await gate.count(Provider.OPENAI) is None
