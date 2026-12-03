"""UsageStore.recent_filtered and the /usage/recent endpoint."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fakeredis.aioredis import FakeRedis
from httpx import AsyncClient

from app.store.operator import OperatorStore
from app.usage.store import UsageStore


async def _seed(store: UsageStore) -> None:
    now = datetime.now(UTC)
    await store.record_request(
        request_id="r1", account_id="acct-1", session_id="s1", model="gpt-4o-mini",
        provider="openai", status_code=200, outcome="success", latency_ms=10,
        stream=False, attempts=1, prompt_tokens=None, completion_tokens=None, now=now - timedelta(minutes=5),
    )
    await store.record_request(
        request_id="r2", account_id="acct-1", session_id="s2", model="gpt-4o-mini",
        provider="anthropic", status_code=429, outcome="failed", latency_ms=20,
        stream=False, attempts=2, prompt_tokens=None, completion_tokens=None, now=now - timedelta(minutes=2),
        failures=[{"key_id": "k1", "status_code": 429, "classification": "exhausted"}],
    )
    await store.record_request(
        request_id="r3", account_id="acct-2", session_id="s3", model="gpt-4o-mini",
        provider="openai", status_code=500, outcome="failed", latency_ms=30,
        stream=False, attempts=1, prompt_tokens=None, completion_tokens=None, now=now - timedelta(days=2),
    )


@pytest.mark.asyncio
async def test_recent_filtered_by_outcome_and_provider(fake_redis: FakeRedis):
    store = UsageStore(fake_redis)
    await _seed(store)
    result = await store.recent_filtered(outcome="failed", provider="anthropic")
    assert result["total"] == 1
    entry = result["entries"][0]
    assert entry["request_id"] == "r2"
    # Only the serving key is named (an id, for the operator views); failed tries never are.
    assert entry.get("key_id") is None
    assert entry["failures"] == [{"status_code": 429, "classification": "exhausted"}]


@pytest.mark.asyncio
async def test_recent_filtered_window(fake_redis: FakeRedis):
    store = UsageStore(fake_redis)
    await _seed(store)
    since = datetime.now(UTC) - timedelta(hours=1)
    result = await store.recent_filtered(since=since)
    assert result["total"] == 2
    assert {e["request_id"] for e in result["entries"]} == {"r1", "r2"}


@pytest.mark.asyncio
async def test_recent_filtered_limit_and_account(fake_redis: FakeRedis):
    store = UsageStore(fake_redis)
    await _seed(store)
    result = await store.recent_filtered(limit=1, account_id="acct-1")
    assert result["total"] == 2
    assert len(result["entries"]) == 1


@pytest.mark.asyncio
async def test_endpoint(async_client: AsyncClient, fake_redis: FakeRedis):
    await _seed(UsageStore(fake_redis))
    key = (await OperatorStore(fake_redis).create_key())["key"]
    response = await async_client.get(
        "/operator/v1/usage/recent",
        headers={"Authorization": f"Bearer {key}"},
        params={"since": (datetime.now(UTC) - timedelta(hours=1)).isoformat()},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == 2
    assert all("key_id" not in f for e in body["entries"] for f in e["failures"])
