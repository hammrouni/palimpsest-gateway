"""Hot-path reliability: stream cleanup and deadline, Redis pool, bounded
bookkeeping, lock backoff, alert retry, call-history pruning and status records."""
from __future__ import annotations

import asyncio
import json
import logging
import time

import pytest
from fakeredis.aioredis import FakeRedis
from httpx import ASGITransport, AsyncClient
from redis.exceptions import ConnectionError as RedisConnectionError

from app.api.chat import _stream_chunks, _Turn
from app.config import get_settings
from app.provider.adapter import AttemptResult
from app.router.failover import FailoverTrace
from app.session.policy import LockWaitAbandoned, SessionBusy, acquire_turn_lock
from app.session.store import SessionStore
from app.store.redis_store import RedisStore
from app.usage import store as usage_store
from app.usage.store import drain


@pytest.fixture
def setting():
    """Set settings on the cached instance for one test, then restore them."""
    settings = get_settings()
    saved: dict[str, object] = {}

    def apply(**values: object) -> None:
        for name, value in values.items():
            saved.setdefault(name, getattr(settings, name))
            setattr(settings, name, value)

    yield apply
    for name, value in saved.items():
        setattr(settings, name, value)


# -- provider stream cleanup and deadline -------------------------------------


class _Chunk:
    def __init__(self, content: str):
        self.choices = [type("C", (), {"delta": type("D", (), {"content": content, "tool_calls": None})()})()]
        self.usage = None

    def model_dump(self) -> dict:
        return {"id": "x", "model": "m", "choices": [{"index": 0, "delta": {"content": "x"}}]}


class _ProviderStream:
    """An async generator stand-in that records whether it was closed."""

    def __init__(self, chunks: int = 3, stall: float = 0.0):
        self.closed = False
        self._chunks = chunks
        self._stall = stall
        self._sent = 0

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._sent >= self._chunks:
            if self._stall:
                await asyncio.sleep(self._stall)
            raise StopAsyncIteration
        self._sent += 1
        return _Chunk("hi")

    async def aclose(self) -> None:
        self.closed = True


def _turn(redis: FakeRedis, settle_id: str) -> _Turn:
    return _Turn(
        account_id="acct",
        request_id="req-hot",
        settle_id=settle_id,
        model="m",
        stream=True,
        started=time.monotonic(),
        redis=redis,
        session_store=SessionStore(redis, ttl_seconds=60),
        session_id="s1",
    )


_TRACE = FailoverTrace(model="m", attempts=(), terminal="success", retry_count=0)


async def _locked(redis: FakeRedis):
    store = SessionStore(redis, ttl_seconds=60)
    await store.create_or_claim("acct", "s1")
    return store, await acquire_turn_lock(redis, "acct", "s1")


@pytest.mark.asyncio
async def test_client_disconnect_closes_the_provider_stream():
    redis = FakeRedis(decode_responses=True)
    store, lock = await _locked(redis)
    provider = _ProviderStream(chunks=5)
    body = _stream_chunks(
        _turn(redis, "settle-close"), AttemptResult(ok=True, response=provider),
        _TRACE, [{"role": "user", "content": "hi"}], lock,
    )
    await body.__anext__()
    await body.aclose()  # the client went away mid-reply

    assert provider.closed
    assert await redis.exists(store._lock_key("acct", "s1")) == 0


@pytest.mark.asyncio
async def test_completed_stream_releases_the_lock_once_and_closes_the_stream(monkeypatch):
    import app.api.chat as chat_module

    redis = FakeRedis(decode_responses=True)
    _store, lock = await _locked(redis)
    releases = []
    real_release = chat_module.release_turn_lock

    async def counting_release(turn_lock):
        releases.append(turn_lock)
        await real_release(turn_lock)

    monkeypatch.setattr(chat_module, "release_turn_lock", counting_release)
    provider = _ProviderStream(chunks=2)
    events = [
        e async for e in _stream_chunks(
            _turn(redis, "settle-once"), AttemptResult(ok=True, response=provider),
            _TRACE, [{"role": "user", "content": "hi"}], lock,
        )
    ]
    assert events[-1] == "data: [DONE]\n\n"
    assert len(releases) == 1
    assert provider.closed


@pytest.mark.asyncio
async def test_stream_past_its_deadline_ends_settled_logged_and_unlocked(setting, caplog):
    setting(stream_max_seconds=0.2)
    redis = FakeRedis(decode_responses=True)
    store, lock = await _locked(redis)
    provider = _ProviderStream(chunks=1, stall=30)
    turn = _turn(redis, "settle-deadline")

    started = time.monotonic()
    with caplog.at_level(logging.INFO):
        events = [
            e async for e in _stream_chunks(
                turn, AttemptResult(ok=True, response=provider),
                _TRACE, [{"role": "user", "content": "hi"}], lock,
            )
        ]
    assert time.monotonic() - started < 5

    error = json.loads(events[-1].removeprefix("data: "))
    assert error["error"]["code"] == "stream_deadline_exceeded"
    assert "data: [DONE]\n\n" not in events
    assert turn.stream_error == "stream:deadline"
    assert provider.closed
    assert await redis.exists(store._lock_key("acct", "s1")) == 0
    event = json.loads(await redis.hget("pgw:ops:request:settle-deadline", "event"))
    assert event["status_code"] == 504
    records = [json.loads(r.message) for r in caplog.records if r.name == "palimpsest.requests"]
    assert [r["outcome"] for r in records] == ["stream_interrupted"]


# -- Redis connection pool ----------------------------------------------------


def test_redis_client_uses_a_bounded_blocking_pool(setting):
    from redis.asyncio import BlockingConnectionPool

    from app.main import build_redis_client

    setting(redis_max_connections=7, redis_pool_timeout=1.5, redis_socket_timeout=4.0,
            redis_socket_connect_timeout=1.0, redis_health_check_interval=15)
    client = build_redis_client(get_settings())
    pool = client.connection_pool
    assert isinstance(pool, BlockingConnectionPool)
    assert pool.max_connections == 7 and pool.timeout == 1.5
    kwargs = pool.connection_kwargs
    assert kwargs["socket_timeout"] == 4.0
    assert kwargs["socket_connect_timeout"] == 1.0
    assert kwargs["health_check_interval"] == 15


@pytest.mark.asyncio
async def test_a_full_pool_waits_for_a_connection_then_times_out():
    from redis.asyncio import BlockingConnectionPool

    pool = BlockingConnectionPool(max_connections=1, timeout=0.3)

    async def connected(_connection):  # no server needed: skip the socket
        return None

    pool.ensure_connection = connected
    first = await pool.get_connection()

    async def give_back():
        await asyncio.sleep(0.05)
        await pool.release(first)

    releaser = asyncio.create_task(give_back())
    second = await pool.get_connection()  # waited for the release, did not raise
    await releaser
    assert second is first

    with pytest.raises(RedisConnectionError):
        await pool.get_connection()  # nobody gives it back: bounded wait


# -- bounded fire-and-forget bookkeeping --------------------------------------


@pytest.mark.asyncio
async def test_track_drops_records_past_the_in_flight_cap(setting):
    setting(usage_max_pending=3)
    gate = asyncio.Event()
    ran: list[int] = []

    async def write(n: int) -> None:
        await gate.wait()
        ran.append(n)

    before = usage_store.dropped_count()
    for n in range(5):
        usage_store.track(write(n))
    assert usage_store.dropped_count() - before == 2
    gate.set()
    await drain()
    assert sorted(ran) == [0, 1, 2]


# -- session lock wait ---------------------------------------------------------


@pytest.mark.asyncio
async def test_lock_wait_backs_off_exponentially_with_a_cap(monkeypatch):
    import app.session.policy as policy

    redis = FakeRedis(decode_responses=True)
    await redis.set("pgw:user:a:session:s:lock", "someone-else", px=60_000)
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    calls = {"n": 0}

    async def gone_after_ten() -> bool:
        calls["n"] += 1
        return calls["n"] > 10

    monkeypatch.setattr(policy.asyncio, "sleep", fake_sleep)
    with pytest.raises(LockWaitAbandoned):
        await acquire_turn_lock(
            redis, "a", "s", wait_ms=600_000, poll_ms=50, is_disconnected=gone_after_ten
        )

    assert len(sleeps) == 10
    for index, slept in enumerate(sleeps):
        ceiling = min(0.05 * 2**index, 1.0)
        assert ceiling * 0.5 - 1e-9 <= slept <= ceiling + 1e-9
    assert max(sleeps) <= 1.0 and sleeps[-1] >= 0.5


@pytest.mark.asyncio
async def test_lock_wait_stops_when_the_client_disconnects():
    redis = FakeRedis(decode_responses=True)
    await redis.set("pgw:user:a:session:s:lock", "someone-else", px=60_000)

    async def gone() -> bool:
        return True

    started = time.monotonic()
    with pytest.raises(LockWaitAbandoned):
        await acquire_turn_lock(redis, "a", "s", wait_ms=60_000, poll_ms=50, is_disconnected=gone)
    assert time.monotonic() - started < 1


@pytest.mark.asyncio
async def test_lock_attempt_is_one_round_trip_and_still_reentrant():
    from app.session.locks import SessionLock

    redis = FakeRedis(decode_responses=True)
    lock = SessionLock(redis, lock_ttl_ms=10_000)

    async def no_plain_set(*args, **kwargs):
        raise AssertionError("acquire must not issue a separate SET")

    redis.set = no_plain_set
    ok, token = await lock.acquire("k")
    assert ok
    again, _ = await lock.acquire("k", token)  # re-entrant: extends
    other, _ = await lock.acquire("k", "other-token")
    assert again and not other


@pytest.mark.asyncio
async def test_lock_wait_still_returns_busy_after_wait_ms():
    redis = FakeRedis(decode_responses=True)
    await redis.set("pgw:user:a:session:s:lock", "someone-else", px=60_000)
    with pytest.raises(SessionBusy) as busy:
        await acquire_turn_lock(redis, "a", "s", wait_ms=120, poll_ms=20)
    assert busy.value.retry_after_ms > 1000


# -- alert delivery retry -------------------------------------------------------


@pytest.mark.asyncio
async def test_failed_webhook_post_clears_the_sent_marker(monkeypatch):
    import app.alerts as alerts

    redis = FakeRedis(decode_responses=True)
    outcome = {"fail": True}

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, json):
            if outcome["fail"]:
                raise alerts.httpx.ConnectError("down")
            return type("R", (), {"raise_for_status": lambda self: None})()

    monkeypatch.setattr(alerts.httpx, "AsyncClient", _Client)
    rules = alerts.AlertRules(webhook_url="https://hooks.example.com/x")
    alert = [{"id": "pool-low", "severity": "warning", "title": "t", "detail": "d"}]

    with pytest.raises(alerts.httpx.ConnectError):
        await alerts.deliver(redis, alert, rules)
    assert await redis.exists("pgw:alerts:sent:pool-low") == 0  # will be retried

    outcome["fail"] = False
    assert await alerts.deliver(redis, alert, rules) == 1
    assert await redis.exists("pgw:alerts:sent:pool-low") == 1
    assert await alerts.deliver(redis, alert, rules) == 0  # muted once delivered


# -- call history pruning ---------------------------------------------------------


@pytest.mark.asyncio
async def test_call_history_prunes_expired_records_atomically():
    from app.usage import calls

    redis = FakeRedis(decode_responses=True)
    old = int((time.time() - 30 * 86400) * 1000)
    for n in range(3):  # the expired tail
        await redis.rpush("usage:calls", json.dumps({"rid": f"old{n}", "t1": old}))

    now = int(time.time() * 1000)
    await asyncio.gather(*(
        calls.record(redis, {"rid": f"new{n}", "t1": now, "attempts": [{}], "outcome": "success"})
        for n in range(10)
    ))
    rids = [json.loads(item)["rid"] for item in await redis.lrange("usage:calls", 0, -1)]
    assert sorted(rids) == sorted(f"new{n}" for n in range(10))


@pytest.mark.asyncio
async def test_call_history_prune_stops_at_an_unreadable_record():
    from app.usage import calls

    redis = FakeRedis(decode_responses=True)
    old = int((time.time() - 30 * 86400) * 1000)
    await redis.rpush("usage:calls", "not json", json.dumps({"rid": "old", "t1": old}))
    assert await calls._drop_expired(redis, 7) == 1
    assert await redis.lrange("usage:calls", 0, -1) == ["not json"]


# -- chat route: status recorded, Redis down before admission ----------------------


@pytest.fixture
async def chat_client():
    from app.main import app

    redis = FakeRedis()
    app.state.store = RedisStore(redis)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, redis


@pytest.mark.asyncio
async def test_capacity_refusal_records_the_status_it_returned(chat_client, monkeypatch, caplog):
    import app.api.chat as chat_module
    from app.errors import GatewayError

    client, redis = chat_client

    class _Refusal:
        trace = None

    async def refuse(*args, **kwargs):
        return _Refusal()

    def as_503(refusal, model):
        return GatewayError(
            message="no", status_code=503, error_type="api_error", code="provider_unavailable"
        )

    monkeypatch.setattr(chat_module, "capacity_refusal", refuse)
    monkeypatch.setattr(chat_module, "render_exhausted", as_503)
    key = (await client.post("/v1/accounts", json={})).json()["keys"][0]["key"]
    with caplog.at_level(logging.INFO):
        response = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {key}"},
            json={"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]},
        )
    assert response.status_code == 503
    records = [json.loads(r.message) for r in caplog.records if r.name == "palimpsest.requests"]
    assert [(r["status_code"], r["outcome"]) for r in records] == [(503, "exhausted_503")]


@pytest.mark.asyncio
async def test_redis_fault_before_admission_is_a_503(chat_client, monkeypatch):
    import app.api.chat as chat_module

    client, redis = chat_client

    async def redis_down(*args, **kwargs):
        raise RedisConnectionError("connection refused")

    key = (await client.post("/v1/accounts", json={})).json()["keys"][0]["key"]
    monkeypatch.setattr(chat_module, "effective_model", redis_down)
    response = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "service_unavailable"
    assert response.headers.get("x-request-id")
