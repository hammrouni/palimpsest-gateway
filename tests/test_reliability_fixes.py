"""Regression tests for the storage, streaming and startup reliability fixes."""
from __future__ import annotations

import json
import time

import pytest
from fakeredis.aioredis import FakeRedis
from redis.exceptions import BusyLoadingError

from app.api.chat import _stream_chunks, _Turn
from app.config import get_settings
from app.main import _retry_while_loading
from app.pool.models import KeyCreate, Provider
from app.pool.registry import PoolRegistry
from app.provider.adapter import AttemptResult
from app.router.failover import AttemptRecord, FailoverTrace
from app.router.target import display_name
from app.session.policy import acquire_turn_lock
from app.session.store import SessionStore, fit_exchange
from app.settlement import SettlementInput, settle
from app.usage.store import drain

# -- storage bounds ------------------------------------------------------


def test_fit_exchange_bounds_bytes_and_keeps_the_newest_message():
    huge = "x" * 200_000
    messages = [
        {"role": "system", "content": "instructions"},
        {"role": "user", "content": huge},
        {"role": "assistant", "content": "ok"},
    ]
    exchange = fit_exchange(messages, "2026-01-01T00:00:00+00:00", 4096)

    encoded = len(json.dumps(exchange, ensure_ascii=False).encode())
    assert encoded <= 4096
    # The prompt survives (truncated) and the reply is still last.
    assert exchange["messages"][0]["role"] == "user"
    assert exchange["messages"][-1]["role"] == "assistant"


@pytest.mark.asyncio
async def test_append_exchange_stores_a_bounded_payload():
    redis = FakeRedis(decode_responses=True)
    store = SessionStore(redis, ttl_seconds=60, max_exchange_bytes=2048)
    await store.create_or_claim("acct", "s1")

    await store.append_exchange(
        "acct",
        "s1",
        [{"role": "user", "content": "y" * 100_000}],
    )

    stored = await redis.lindex(store._history_key("acct", "s1"), 0)
    assert len(stored.encode()) <= 2048


@pytest.mark.asyncio
async def test_legacy_set_index_is_migrated_into_the_activity_zset():
    redis = FakeRedis(decode_responses=True)
    store = SessionStore(redis, ttl_seconds=60)
    account = "legacy-acct"
    legacy = store._legacy_sessions_index_key(account)
    await redis.sadd(legacy, "old-a", "old-b")
    for sid in ("old-a", "old-b"):
        await redis.hset(
            store._session_key(account, sid),
            mapping={
                "id": sid,
                "created_at": "2026-01-01T00:00:00+00:00",
                "updated_at": "2026-01-01T00:00:00+00:00",
                "turn_count": "1",
            },
        )

    await store.create_or_claim(account, "new")

    index = store._sessions_index_key(account)
    members = set(await redis.zrange(index, 0, -1))
    assert {"new", "old-a", "old-b"} <= members
    assert await redis.scard(legacy) == 0


@pytest.mark.asyncio
async def test_looking_up_an_unknown_session_does_not_index_it():
    redis = FakeRedis(decode_responses=True)
    store = SessionStore(redis, ttl_seconds=60)

    assert await store.get_metadata("acct", "nope") is None
    assert await redis.zcard(store._sessions_index_key("acct")) == 0


# -- streaming durability ------------------------------------------------


class _StreamChoice:
    def __init__(self, content: str):
        self.delta = type("Delta", (), {"content": content, "tool_calls": None})()


class _StreamChunk:
    def __init__(self, content: str):
        self.choices = [_StreamChoice(content)]
        self.usage = None

    def model_dump(self) -> dict:
        return {
            "id": "chunk",
            "model": "m",
            "choices": [{"index": 0, "delta": {"content": self.choices[0].delta.content}}],
        }


async def _chunks():
    yield _StreamChunk("hello")
    yield _StreamChunk(" world")


def _turn(redis: FakeRedis, settle_id: str = "settle-stream") -> _Turn:
    return _Turn(
        account_id="acct",
        request_id="req-stream",
        settle_id=settle_id,
        model="m",
        stream=True,
        started=time.monotonic(),
        redis=redis,
        session_store=SessionStore(redis, ttl_seconds=60),
        session_id="s1",
    )


@pytest.mark.asyncio
async def test_stream_records_ttft_and_finishes_before_done():
    redis = FakeRedis(decode_responses=True)
    store = SessionStore(redis, ttl_seconds=60)
    await store.create_or_claim("acct", "s1")
    lock = await acquire_turn_lock(redis, "acct", "s1")
    turn = _turn(redis)

    events = [
        event
        async for event in _stream_chunks(
            turn,
            AttemptResult(ok=True, response=_chunks()),
            FailoverTrace(model="m", attempts=(), terminal="success", retry_count=0),
            [{"role": "user", "content": "hi"}],
            lock,
        )
    ]

    assert turn.first_chunk_ms is not None and turn.first_chunk_ms >= 0
    assert events[-1] == "data: [DONE]\n\n"
    # The exchange is persisted before [DONE], not after it.
    history = await store.read_recent("acct", "s1")
    assert history and history[-1]["messages"][-1]["content"] == "hello world"
    # The lock is released before the client is told the stream ended.
    assert await redis.exists(store._lock_key("acct", "s1")) == 0


@pytest.mark.asyncio
async def test_stream_disconnect_mid_reply_settles_and_releases_the_lock():
    redis = FakeRedis(decode_responses=True)
    store = SessionStore(redis, ttl_seconds=60)
    await store.create_or_claim("acct", "s1")
    lock = await acquire_turn_lock(redis, "acct", "s1")
    turn = _turn(redis, settle_id="settle-disconnect")
    trace = FailoverTrace(model="m", attempts=(), terminal="success", retry_count=0)

    body = _stream_chunks(
        turn,
        AttemptResult(ok=True, response=_chunks()),
        trace,
        [{"role": "user", "content": "hi"}],
        lock,
    )
    await body.__anext__()  # one chunk reached the client
    await body.aclose()  # then the client goes away

    await drain()
    assert await redis.exists(store._lock_key("acct", "s1")) == 0
    assert await redis.exists("pgw:ops:request:settle-disconnect") == 1


# -- provider naming -----------------------------------------------------


@pytest.mark.asyncio
async def test_display_name_keeps_a_model_that_starts_with_a_provider_name():
    redis = FakeRedis(decode_responses=True)
    registry = PoolRegistry(redis)
    await registry.create(
        KeyCreate(provider=Provider.GROQ, models=["openai/gpt-oss-120b"], key="k1")
    )
    await registry.create(
        KeyCreate(
            provider=Provider.CUSTOM, models=["openai/gpt-oss-120b"], key="k2",
            base_url="https://llm.example.com/v1",
        )
    )
    await registry.create(
        KeyCreate(provider=Provider.OPENROUTER, models=["openrouter/auto"], key="k3")
    )
    # Served as-is: never cut, even though "openai/" and "openrouter/" are providers.
    assert await display_name(registry, "openai/gpt-oss-120b") == "openai/gpt-oss-120b"
    assert await display_name(registry, "openrouter/auto") == "openrouter/auto"
    # A real provider pin is dropped.
    assert (
        await display_name(registry, "groq/openai/gpt-oss-120b") == "openai/gpt-oss-120b"
    )
    assert await display_name(registry, "gpt-4o-mini") == "gpt-4o-mini"


# -- startup and readiness ----------------------------------------------


@pytest.mark.asyncio
async def test_retry_while_loading_waits_for_redis():
    calls = {"n": 0}

    async def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise BusyLoadingError("Redis is loading the dataset in memory")
        return "ok"

    assert await _retry_while_loading(flaky, attempts=5, delay=0) == "ok"
    assert calls["n"] == 3


@pytest.mark.asyncio
async def test_readyz_reports_redis_failure(async_client, app):
    async def down():
        raise RuntimeError("redis down")

    app.state.store.redis.ping = down
    response = await async_client.get("/readyz")
    assert response.status_code == 503
    assert response.json()["redis"] == "unreachable"


# -- settlement ----------------------------------------------------------


@pytest.mark.asyncio
async def test_settlement_never_counts_past_the_key_cap():
    redis = FakeRedis(decode_responses=True)
    registry = PoolRegistry(redis)
    record = await registry.create(
        KeyCreate(provider=Provider.OPENAI, models=["m"], key="k", daily_cap=1)
    )
    trace = FailoverTrace(
        model="m",
        attempts=(
            AttemptRecord(
                key_id=record.id,
                provider=Provider.OPENAI,
                classification=None,
                outcome="success",
                status_code=None,
                timestamp=time.monotonic(),
            ),
        ),
        terminal="success",
        retry_count=0,
    )

    await settle(
        SettlementInput(
            request_id="req-cap",
            account_id="acct",
            session_id=None,
            model="m",
            trace=trace,
            status_code=200,
            latency_ms=1,
            stream=False,
            reported_cost=100,
        ),
        redis=redis,
    )

    assert int(await redis.get(f"pgw:pool:key:{record.id}:used")) == 1


@pytest.mark.asyncio
async def test_turn_settle_reports_a_failed_settlement(monkeypatch):
    from app.api import chat as chat_module
    from app.settlement import SettlementResult

    redis = FakeRedis(decode_responses=True)
    turn = _turn(redis)

    async def failed(*args, **kwargs):
        return SettlementResult(
            settled_key=None, settled=False, event_key="k", new_used=None, failed=True
        )

    async def no_op(*args, **kwargs):
        # Cap guard, duplicate or no key served: nothing moved, nothing broke.
        return SettlementResult(
            settled_key=None, settled=False, event_key="k", new_used=None
        )

    trace = FailoverTrace(model="m", attempts=(), terminal="success", retry_count=0)
    monkeypatch.setattr(chat_module, "settle", failed)
    assert await turn.settle(trace, 200, quiet=True) is False
    monkeypatch.setattr(chat_module, "settle", no_op)
    assert await turn.settle(trace, 200, quiet=True) is True


# -- settings sanity -----------------------------------------------------


def test_session_bounds_are_configured():
    settings = get_settings()
    assert 1 <= settings.session_ttl_hours <= 720
    assert 1 <= settings.session_max_exchanges <= 1000
    assert 1024 <= settings.session_max_exchange_bytes <= 1048576
