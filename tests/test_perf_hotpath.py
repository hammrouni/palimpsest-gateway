"""Fewer Redis round trips per request, with the same answers."""
from __future__ import annotations

import pytest
from fakeredis.aioredis import FakeRedis

from app.core.crypto import hash_key
from app.pool.models import KeyCreate, Provider
from app.pool.registry import PoolRegistry
from app.session.store import SessionStore
from app.store.redis_store import RedisStore


def _forbid(redis: FakeRedis, *names: str) -> None:
    async def forbidden(*args, **kwargs):
        raise AssertionError("this read should not be issued")

    for name in names:
        setattr(redis, name, forbidden)


@pytest.mark.asyncio
async def test_auth_lookup_is_one_script_with_the_same_checks():
    redis = FakeRedis(decode_responses=True)
    store = RedisStore(redis)
    created = await store.create_account("a")
    raw = created["keys"][0]["key"]
    key_id = created["keys"][0]["id"]

    _forbid(redis, "get", "hgetall")
    account = await store.account_by_key_hash(hash_key(raw))
    assert account["id"] == created["id"] and account["key_id"] == key_id
    assert await store.account_by_key_hash("0" * 64) is None


@pytest.mark.asyncio
async def test_auth_refuses_revoked_keys_and_disabled_accounts():
    redis = FakeRedis(decode_responses=True)
    store = RedisStore(redis)
    created = await store.create_account("a")
    raw = created["keys"][0]["key"]
    await store.set_account_status(created["id"], "disabled")
    assert await store.account_by_key_hash(hash_key(raw)) is None
    await store.set_account_status(created["id"], "active")
    assert await store.account_by_key_hash(hash_key(raw)) is not None
    # A by-hash entry pointing at a malformed id never resolves.
    await redis.set("pgw:user:api_key:by_hash:feed", "by_hash:x")
    assert await store.account_by_key_hash("feed") is None


@pytest.mark.asyncio
async def test_provider_attempt_reads_the_key_record_once(monkeypatch):
    from app.provider import adapter

    redis = FakeRedis(decode_responses=True)
    registry = PoolRegistry(redis)
    record = await registry.create(
        KeyCreate(provider=Provider.OPENAI, models=["m"], key="sk-material")
    )
    seen = {}

    async def fake_acompletion(**kwargs):
        seen.update(kwargs)
        return type("R", (), {"_hidden_params": {}})()

    reads = {"n": 0}
    real_hgetall = redis.hgetall

    async def counting_hgetall(*args, **kwargs):
        reads["n"] += 1
        return await real_hgetall(*args, **kwargs)

    redis.hgetall = counting_hgetall
    monkeypatch.setattr(adapter, "acompletion", fake_acompletion)
    result = await adapter.attempt(registry, record.id, "m", [{"role": "user", "content": "x"}])
    assert result.ok and seen["api_key"] == "sk-material"
    assert reads["n"] == 1


@pytest.mark.asyncio
async def test_provider_attempt_on_a_removed_key_is_candidate_gone():
    from app.provider.adapter import CandidateGoneError, attempt

    redis = FakeRedis(decode_responses=True)
    registry = PoolRegistry(redis)
    record = await registry.create(KeyCreate(provider=Provider.OPENAI, models=["m"], key="k"))
    await registry.remove(record.id)
    with pytest.raises(CandidateGoneError):
        await attempt(registry, record.id, "m", [])


@pytest.mark.asyncio
async def test_session_reads_skip_the_sweep_marker_inside_the_interval():
    redis = FakeRedis(decode_responses=True)
    store = SessionStore(redis, ttl_seconds=60)
    await store.create_or_claim("acct", "s1")  # sweeps once

    calls = {"set": 0}
    real_set = redis.set

    async def counting_set(*args, **kwargs):
        calls["set"] += 1
        return await real_set(*args, **kwargs)

    redis.set = counting_set
    for _ in range(5):
        assert await store.get_metadata("acct", "s1") is not None
    assert calls["set"] == 0


@pytest.mark.asyncio
async def test_live_session_count_is_cached_between_scrapes(monkeypatch):
    from app.api import operator_ops

    redis = FakeRedis(decode_responses=True)
    store = SessionStore(redis, ttl_seconds=60)
    await store.create_or_claim("acct", "s1")
    monkeypatch.setattr(operator_ops, "_session_count_cache", None)
    assert await operator_ops._live_session_count(redis) == 1
    await store.create_or_claim("acct", "s2")
    assert await operator_ops._live_session_count(redis) == 1  # cached
    monkeypatch.setattr(operator_ops, "_session_count_cache", None)
    assert await operator_ops._live_session_count(redis) == 2


@pytest.mark.asyncio
async def test_low_water_aggregate_is_reused_within_a_second(monkeypatch):
    from app.settlement import admission

    redis = FakeRedis(decode_responses=True)
    calls = {"n": 0}

    async def aggregate(_redis):
        calls["n"] += 1
        return 100

    monkeypatch.setattr(admission, "_aggregate_remaining", aggregate)
    for _ in range(3):
        assert await admission._cached_aggregate_remaining(redis) == 100
    assert calls["n"] == 1
    setattr(redis, admission._AGGREGATE_CACHE_ATTR, (0.0, 5))  # long expired
    assert await admission._cached_aggregate_remaining(redis) == 100
    assert calls["n"] == 2


@pytest.mark.asyncio
async def test_live_watching_check_is_cached(monkeypatch):
    import app.api.chat as chat_module

    redis = FakeRedis(decode_responses=True)
    calls = {"n": 0}

    async def watching(_redis):
        calls["n"] += 1
        return True

    monkeypatch.setattr(chat_module.live_feed, "watching", watching)
    assert await chat_module._watching(redis) is True
    assert await chat_module._watching(redis) is True
    assert calls["n"] == 1


@pytest.mark.asyncio
async def test_settlement_uses_the_cached_pool_listing():
    import time

    from app.router.failover import AttemptRecord, FailoverTrace
    from app.settlement import SettlementInput, settle

    redis = FakeRedis(decode_responses=True)
    registry = PoolRegistry(redis)
    record = await registry.create(
        KeyCreate(provider=Provider.OPENAI, models=["m"], key="k", daily_cap=5)
    )
    await registry.list()  # what the router already read
    trace = FailoverTrace(
        model="m",
        attempts=(AttemptRecord(
            key_id=record.id, provider=Provider.OPENAI, classification=None,
            outcome="success", status_code=None, timestamp=time.monotonic(),
        ),),
        terminal="success", retry_count=0,
    )
    _forbid(redis, "hgetall")
    result = await settle(
        SettlementInput(
            request_id="perf-1", account_id="a", session_id=None, model="m", trace=trace,
            status_code=200, latency_ms=1, stream=False,
        ),
        redis=redis,
    )
    assert result.settled and result.new_used == 1 and not result.failed
