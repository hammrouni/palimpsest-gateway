"""Breaker and concurrency gate inside the failover loop."""
import os

import pytest
from fakeredis.aioredis import FakeRedis

import app.router.failover as failover_module
from app.pool.models import KeyCreate, Provider
from app.pool.registry import PoolRegistry
from app.provider.adapter import AttemptResult, ProviderAttemptError
from app.router.breaker import ProviderBreaker
from app.router.failover import execute_with_failover
from app.router.provider_gate import ProviderGate

MESSAGES = [{"role": "user", "content": "hi"}]


@pytest.fixture(autouse=True)
def _master_key():
    if not os.environ.get("PALIMPSEST_GATE_MASTER_KEY"):
        from cryptography.fernet import Fernet

        os.environ["PALIMPSEST_GATE_MASTER_KEY"] = Fernet.generate_key().decode()


@pytest.fixture
async def registry():
    return PoolRegistry(FakeRedis())


async def _key(registry: PoolRegistry, key: str, provider: Provider, cap: float) -> str:
    record = await registry.create(
        KeyCreate(provider=provider, models=["gpt-4o-mini"], key=key, daily_cap=cap)
    )
    return record.id


class _Resp:
    id = "x"


def _script(monkeypatch, by_provider: dict):
    calls: list[Provider] = []

    async def fake(registry, key_id, model, messages, **params):
        record = await registry.get(key_id)
        calls.append(record.provider)
        return by_provider[record.provider]

    monkeypatch.setattr(failover_module, "adapter_attempt", fake)
    return calls


@pytest.mark.asyncio
async def test_open_breaker_skips_provider(registry, monkeypatch):
    await _key(registry, "a", Provider.OPENAI, 1000)
    await _key(registry, "b", Provider.ANTHROPIC, 10)
    breaker = ProviderBreaker(registry.redis)
    for _ in range(5):
        await breaker.record_failure(Provider.OPENAI)
    calls = _script(monkeypatch, {
        Provider.OPENAI: AttemptResult(ok=True, response=_Resp()),
        Provider.ANTHROPIC: AttemptResult(ok=True, response=_Resp()),
    })

    result, trace = await execute_with_failover(registry, "gpt-4o-mini", MESSAGES)

    assert result.ok
    assert calls == [Provider.ANTHROPIC]
    assert trace.retry_count == 0


@pytest.mark.asyncio
async def test_provider_5xx_opens_breaker(registry, monkeypatch):
    await _key(registry, "a", Provider.OPENAI, 1000)
    err = ProviderAttemptError(503, "x", "unavailable", Provider.OPENAI)
    _script(monkeypatch, {Provider.OPENAI: AttemptResult(ok=False, error=err)})
    breaker = ProviderBreaker(registry.redis)

    for _ in range(5):
        try:
            await execute_with_failover(registry, "gpt-4o-mini", MESSAGES)
        except Exception:
            pass
        # transient pauses the key for the model; clear so the next call retries
        await registry.redis.delete(*[k async for k in registry.redis.scan_iter("pgw:pool:state:*:model:*")] or ["_"])

    assert (await breaker.breaker_state(Provider.OPENAI))["state"] == "open"


@pytest.mark.asyncio
async def test_key_level_429_does_not_count(registry, monkeypatch):
    await _key(registry, "a", Provider.OPENAI, 1000)
    err = ProviderAttemptError(429, "x", "rate limit reached", Provider.OPENAI)
    _script(monkeypatch, {Provider.OPENAI: AttemptResult(ok=False, error=err)})
    try:
        await execute_with_failover(registry, "gpt-4o-mini", MESSAGES)
    except Exception:
        pass
    state = await ProviderBreaker(registry.redis).breaker_state(Provider.OPENAI)
    assert state["failures"] == 0


@pytest.mark.asyncio
async def test_gate_at_cap_diverts_and_slot_released(registry, monkeypatch):
    from app.config import get_settings

    await _key(registry, "a", Provider.OPENAI, 1000)
    await _key(registry, "b", Provider.ANTHROPIC, 10)
    cap = get_settings().provider_max_concurrent
    gate = ProviderGate(registry.redis)
    for i in range(cap):
        assert await gate.acquire(Provider.OPENAI, f"held{i}", cap=cap, ttl_seconds=60)
    calls = _script(monkeypatch, {
        Provider.OPENAI: AttemptResult(ok=True, response=_Resp()),
        Provider.ANTHROPIC: AttemptResult(ok=True, response=_Resp()),
    })

    result, _ = await execute_with_failover(registry, "gpt-4o-mini", MESSAGES)

    assert result.ok and calls == [Provider.ANTHROPIC]
    assert await gate.count(Provider.OPENAI) == cap
    assert await gate.count(Provider.ANTHROPIC) == 0  # released after the attempt
