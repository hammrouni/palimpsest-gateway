"""Circuit breaker behaviour against a fake Redis."""
from __future__ import annotations

import pytest
from fakeredis.aioredis import FakeRedis

from app.audit import recent_audit
from app.pool.models import Provider
from app.router.breaker import ProviderBreaker


@pytest.fixture
async def breaker(fake_redis: FakeRedis) -> ProviderBreaker:
    return ProviderBreaker(fake_redis)


async def test_closed_allows_and_reports_unknown(breaker: ProviderBreaker):
    assert (await breaker.breaker_state(Provider.OPENAI))["state"] == "closed"
    assert await breaker.is_open(Provider.OPENAI) is False


async def test_opens_after_threshold_failures(breaker: ProviderBreaker):
    for _ in range(4):
        await breaker.record_failure(Provider.OPENAI)
    assert await breaker.is_open(Provider.OPENAI) is False
    await breaker.record_failure(Provider.OPENAI)
    assert await breaker.is_open(Provider.OPENAI) is True
    state = await breaker.breaker_state(Provider.OPENAI)
    assert state["state"] == "open"


async def test_success_while_open_does_not_close(breaker: ProviderBreaker):
    """A straggler success must not resurrect a provider that is still open."""
    for _ in range(5):
        await breaker.record_failure(Provider.OPENAI)
    assert await breaker.is_open(Provider.OPENAI) is True
    await breaker.record_success(Provider.OPENAI)
    assert await breaker.is_open(Provider.OPENAI) is True


async def test_half_open_is_single_flight_and_probe_closes(
    breaker: ProviderBreaker, fake_redis: FakeRedis
):
    """One probe is allowed; everyone else stays blocked until it succeeds."""
    import time

    for _ in range(5):
        await breaker.record_failure(Provider.OPENAI)
    # Age the open window so the next caller wins the probe.
    await fake_redis.hset(
        "pgw:provider:breaker:openai", "opened_at", time.time() - 3600
    )
    assert await breaker.is_open(Provider.OPENAI) is False  # the probe
    assert await breaker.is_open(Provider.OPENAI) is True  # everyone else
    await breaker.record_success(Provider.OPENAI)
    assert await breaker.is_open(Provider.OPENAI) is False


async def test_fail_open_on_redis_error_with_audit(fake_redis: FakeRedis):
    real = fake_redis.hgetall
    async def flaky(*a, **k):
        raise RuntimeError("redis down")

    fake_redis.hgetall = flaky  # type: ignore[method-assign]
    b = ProviderBreaker(fake_redis)
    assert await b.is_open(Provider.OPENAI) is False
    rows = await recent_audit(fake_redis, 10, action="breaker_fail_open")
    assert len(rows) == 1
    fake_redis.hgetall = real  # type: ignore[method-assign]


async def test_sources_behind_symbols(fake_redis: FakeRedis, breaker: ProviderBreaker):
    for _ in range(5):
        await breaker.record_failure(Provider.ANTHROPIC)
    assert await breaker.is_open(Provider.ANTHROPIC) is True
    assert await breaker.is_open(Provider.OPENAI) is False
