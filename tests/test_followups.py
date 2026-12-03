"""Per-key pause clear, key ids on request records, first-chunk timeout, auth cache."""
import asyncio

import pytest
from fakeredis.aioredis import FakeRedis
from httpx import AsyncClient

from app.config import get_settings
from app.core.crypto import hash_key
from app.pool.models import KeyCreate, Provider
from app.pool.registry import PoolRegistry
from app.provider.adapter import AttemptResult
from app.router.failover import _prime_stream
from app.store.operator import OperatorStore
from app.store.redis_store import RedisStore
from app.usage.store import UsageStore
from tests.conftest import _FakeChunk

# -- clear a paused model on one key only ------------------------------------------


@pytest.fixture
async def operator_headers(fake_redis: FakeRedis) -> dict[str, str]:
    result = await OperatorStore(fake_redis).create_key()
    return {"Authorization": f"Bearer {result['key']}"}


@pytest.mark.asyncio
async def test_clear_pause_on_one_key_leaves_the_others(
    async_client: AsyncClient, operator_headers, fake_redis
):
    registry = PoolRegistry(fake_redis)
    one = await registry.create(KeyCreate(provider=Provider.OPENAI, models=["m"], key="sk-one"))
    two = await registry.create(KeyCreate(provider=Provider.OPENAI, models=["m"], key="sk-two"))
    for key in (one, two):
        await registry.mark_cooldown(key.id, model="m", seconds=600)

    resp = await async_client.post(
        "/v1/operator/pool/unavailable-models/clear", headers=operator_headers,
        json={"model": "m", "key_id": one.id},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["cleared"] == 1
    paused = await registry.model_paused_many([(one.id, "m"), (two.id, "m")])
    assert paused == {(two.id, "m")}

    missing = await async_client.post(
        "/v1/operator/pool/unavailable-models/clear", headers=operator_headers,
        json={"model": "m", "key_id": "no-such-key"},
    )
    assert missing.status_code == 404


# -- request records name the key that served them ----------------------------------


@pytest.mark.asyncio
async def test_recent_request_records_the_serving_key():
    store = UsageStore(FakeRedis(decode_responses=True))
    await store.record_request(
        account_id="acct", request_id="r1", session_id="s", model="m", status_code=200,
        outcome="success", latency_ms=5, stream=False, attempts=1, prompt_tokens=1,
        completion_tokens=1, provider="openai", key_id="key-1",
    )
    (row,) = await store.recent(10, None)
    assert row["key_id"] == "key-1"


# -- a stream that never sends a byte fails over ------------------------------------


class _SilentStream:
    def __init__(self, chunks=(), delay: float = 10.0):
        self.chunks = list(chunks)
        self.delay = delay
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self.chunks:
            await asyncio.sleep(self.delay)
            raise StopAsyncIteration
        return self.chunks.pop(0)

    async def aclose(self):
        self.closed = True


@pytest.mark.asyncio
async def test_silent_stream_is_a_failed_attempt(monkeypatch):
    monkeypatch.setattr(get_settings(), "stream_first_chunk_timeout", 0.05)
    stream = _SilentStream()
    result = await _prime_stream(AttemptResult(ok=True, response=stream), Provider.OPENAI)
    assert not result.ok
    assert result.error.status_code is None  # transient: the loop moves on
    assert "timed out" in result.error.message
    assert stream.closed


@pytest.mark.asyncio
async def test_a_stream_that_started_is_not_cut(monkeypatch):
    monkeypatch.setattr(get_settings(), "stream_first_chunk_timeout", 0.05)
    # First a role-only chunk quickly, then content after longer than the first wait.
    chunks = [_FakeChunk(role="assistant"), _FakeChunk(content="hello")]

    class _SlowAfterFirst(_SilentStream):
        async def __anext__(self):
            if len(self.chunks) == 1:
                await asyncio.sleep(0.15)
            return await super().__anext__()

    stream = _SlowAfterFirst(chunks)
    result = await _prime_stream(AttemptResult(ok=True, response=stream), Provider.OPENAI)
    assert result.ok
    got = [chunk async for chunk in result.response]
    assert [c.choices[0].delta.content for c in got] == [None, "hello"]


# -- optional in-process auth cache ----------------------------------------------


@pytest.mark.asyncio
async def test_auth_cache_is_off_by_default_and_forgets_on_revoke(monkeypatch):
    redis = FakeRedis(decode_responses=True)
    store = RedisStore(redis)
    created = await store.create_account("a")
    raw, key_id = created["keys"][0]["key"], created["keys"][0]["id"]
    digest = hash_key(raw)

    assert get_settings().auth_cache_seconds == 0
    assert await store.account_by_key_hash(digest) is not None
    assert store._auth_cache == {}

    monkeypatch.setattr(get_settings(), "auth_cache_seconds", 30)
    assert await store.account_by_key_hash(digest) is not None
    assert digest in store._auth_cache

    assert await store.revoke_key(key_id, created["id"])
    assert await store.account_by_key_hash(digest) is None
