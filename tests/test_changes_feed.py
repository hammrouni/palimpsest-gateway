"""The operator change feed and the per-key filters the dashboard's key drawer reads."""
from __future__ import annotations

import json

import pytest
from fakeredis.aioredis import FakeRedis
from httpx import AsyncClient

from app.audit import CHANGES_STREAM, audit
from app.pool.events import append_failover_event, build_failover_event
from app.store.operator import OperatorStore
from app.store.redis_store import RedisStore


@pytest.fixture
async def op(fake_redis: FakeRedis) -> dict[str, str]:
    key = (await OperatorStore(fake_redis).create_key())["key"]
    return {"Authorization": f"Bearer {key}"}


@pytest.mark.asyncio
async def test_audit_also_feeds_the_change_stream(fake_redis: FakeRedis):
    await audit(fake_redis, "op-1", "pool_key.update", "key-1", {"fields": ["models"]})

    entries = await fake_redis.xrange(CHANGES_STREAM)
    assert len(entries) == 1
    fields = entries[0][1]
    assert fields["action"] == "pool_key.update"
    assert fields["target"] == "key-1"
    assert fields["ts"]
    # Only the action, target and time travel: never the detail.
    assert set(fields) == {"action", "target", "ts"}


@pytest.mark.asyncio
async def test_a_broken_change_stream_never_breaks_the_audited_action(fake_redis: FakeRedis, monkeypatch):
    async def boom(*args, **kwargs):
        raise RuntimeError("stream down")

    monkeypatch.setattr(fake_redis, "xadd", boom)
    await audit(fake_redis, "op-1", "config.update", None)  # must not raise

    assert await fake_redis.llen("pgw:audit") == 1


@pytest.mark.asyncio
async def test_changes_without_a_cursor_returns_only_the_current_cursor(
    async_client: AsyncClient, op, fake_redis: FakeRedis
):
    empty = await async_client.get("/operator/v1/changes", headers=op)
    assert empty.status_code == 200
    assert empty.json() == {"cursor": "0-0", "changes": []}

    await audit(fake_redis, "op-1", "account.disable", "acc-1")
    body = (await async_client.get("/operator/v1/changes", headers=op)).json()
    assert body["changes"] == []
    assert body["cursor"] != "0-0"


@pytest.mark.asyncio
async def test_changes_after_a_cursor_are_new_ones_only(
    async_client: AsyncClient, op, fake_redis: FakeRedis
):
    await audit(fake_redis, "op-1", "pool_key.add", "key-old")
    cursor = (await async_client.get("/operator/v1/changes", headers=op)).json()["cursor"]

    await audit(fake_redis, "op-1", "pool_key.suspend", "key-1")
    await audit(fake_redis, "op-1", "config.update", None)
    body = (await async_client.get("/operator/v1/changes", params={"after": cursor}, headers=op)).json()

    assert [(c["action"], c["target"]) for c in body["changes"]] == [
        ("pool_key.suspend", "key-1"),
        ("config.update", None),
    ]
    assert body["cursor"] == body["changes"][-1]["id"]

    again = (await async_client.get("/operator/v1/changes", params={"after": body["cursor"]}, headers=op)).json()
    assert again == {"cursor": body["cursor"], "changes": []}


@pytest.mark.asyncio
async def test_changes_needs_an_operator_key_and_a_well_formed_cursor(
    async_client: AsyncClient, op, fake_redis: FakeRedis
):
    assert (await async_client.get("/operator/v1/changes")).status_code == 401
    user = (await RedisStore(fake_redis).create_account("u"))["keys"][0]["key"]
    denied = await async_client.get("/operator/v1/changes", headers={"Authorization": f"Bearer {user}"})
    assert denied.status_code == 403
    bad = await async_client.get("/operator/v1/changes", params={"after": "nope"}, headers=op)
    assert bad.status_code == 422


@pytest.mark.asyncio
async def test_a_real_operator_action_shows_up_in_the_feed(async_client: AsyncClient, op):
    cursor = (await async_client.get("/operator/v1/changes", headers=op)).json()["cursor"]
    created = await async_client.post(
        "/v1/operator/pool/keys",
        headers=op,
        json={"provider": "openai", "models": ["gpt-4o"], "key": "sk-test-change-feed-0001"},
    )
    assert created.status_code == 201

    body = (await async_client.get("/operator/v1/changes", params={"after": cursor}, headers=op)).json()
    assert [(c["action"], c["target"]) for c in body["changes"]] == [("pool_key.add", created.json()["id"])]
    assert "sk-test" not in json.dumps(body)


# -- per-key filters -------------------------------------------------------------


def _event(rid: str, chain: list[str]) -> dict:
    return build_failover_event(
        request_id=rid, account_id="acc", session_id=None, model="m",
        chain=chain, status_code=200, latency_ms=5, terminal="success",
    )


@pytest.mark.asyncio
async def test_failover_events_filter_by_key(async_client: AsyncClient, op, fake_redis: FakeRedis):
    for rid, chain in [("r1", ["a", "b"]), ("r2", ["c", "d"]), ("r3", ["b", "c"]), ("r4", ["a"])]:
        await append_failover_event(_event(rid, chain), redis=fake_redis, max_size=100)

    def ids(response):
        assert response.status_code == 200, response.text
        return [event["request_id"] for event in response.json()["events"]]

    path = "/v1/operator/pool/failover-events"
    assert ids(await async_client.get(path, params={"key_id": "b"}, headers=op)) == ["r3", "r1"]
    assert ids(await async_client.get(path, params={"key_id": "c"}, headers=op)) == ["r3", "r2"]
    assert ids(await async_client.get(path, params={"key_id": "zzz"}, headers=op)) == []

    first = await async_client.get(path, params={"key_id": "a", "limit": 1}, headers=op)
    assert ids(first) == ["r4"]
    rest = await async_client.get(
        path, params={"key_id": "a", "limit": 1, "before": first.json()["next_before"]}, headers=op
    )
    assert ids(rest) == ["r1"]

    bad = await async_client.get(path, params={"key_id": "bad id!"}, headers=op)
    assert bad.status_code == 422


@pytest.mark.asyncio
async def test_calls_filter_by_key(async_client: AsyncClient, op, fake_redis: FakeRedis):
    def call(rid, keys):
        return json.dumps({
            "rid": rid, "t0": 1, "t1": 2, "account_id": "acc", "status_code": 200,
            "attempts": [{"key_id": key, "ok": True} for key in keys],
        })

    for rid, keys in [("c1", ["k1"]), ("c2", ["k2", "k1"]), ("c3", ["k2"])]:
        await fake_redis.lpush("usage:calls", call(rid, keys))

    def rids(response):
        assert response.status_code == 200, response.text
        return [entry["rid"] for entry in response.json()["data"]]

    assert rids(await async_client.get("/operator/v1/calls", params={"key_id": "k1"}, headers=op)) == ["c2", "c1"]
    assert rids(await async_client.get("/operator/v1/calls", params={"key_id": "k2", "limit": 1}, headers=op)) == ["c3"]
    assert rids(await async_client.get("/operator/v1/calls", headers=op)) == ["c3", "c2", "c1"]
    assert (await async_client.get("/operator/v1/calls", params={"key_id": "a b"}, headers=op)).status_code == 422
