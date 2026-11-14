"""Ops overview and metrics endpoints."""
from __future__ import annotations

import pytest
from fakeredis.aioredis import FakeRedis
from httpx import AsyncClient

from app.pool.models import KeyCreate, Provider
from app.pool.registry import PoolRegistry
from app.store.operator import OperatorStore
from app.usage.store import UsageStore


@pytest.fixture
async def operator_headers(fake_redis: FakeRedis) -> dict[str, str]:
    result = await OperatorStore(fake_redis).create_key()
    return {"Authorization": f"Bearer {result['key']}"}


@pytest.mark.asyncio
async def test_ops_overview_shape(
    async_client: AsyncClient, fake_redis: FakeRedis, operator_headers: dict[str, str]
):
    await PoolRegistry(fake_redis).create(
        KeyCreate(provider=Provider.OPENAI, models=["gpt-4o-mini"], key="sk-test-abc123")
    )
    response = await async_client.get("/ops/overview", headers=operator_headers)
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"pool", "providers", "sessions", "requests"}
    assert len(body["providers"]) == len(Provider)
    assert body["pool"]["active"] == 1 and body["pool"]["total"] == 1
    openai = next(p for p in body["providers"] if p["provider"] == "openai")
    assert openai["inflight"] == 0 and openai["cap"] == 8
    assert openai["breaker"] == {"state": "closed", "failures": 0, "opened_at": None}
    assert body["sessions"]["inflight"] == 0


@pytest.mark.asyncio
async def test_ops_overview_counts_only_session_records(
    async_client: AsyncClient, fake_redis: FakeRedis, operator_headers: dict[str, str]
):
    from app.session.store import SessionStore

    store = SessionStore(fake_redis)
    await store.create_or_claim("acct-1", "sess-1")
    await store.create_or_claim("acct-1", "sess-2")
    await store.create_or_claim("acct-2", "sess-3")
    raw = await fake_redis.keys("*")
    sessionish = [k for k in raw if b"session" in (k if isinstance(k, bytes) else k.encode())]
    assert len(sessionish) > 3
    response = await async_client.get("/ops/overview", headers=operator_headers)
    assert response.status_code == 200
    assert response.json()["sessions"]["inflight"] == 3


@pytest.mark.asyncio
async def test_ops_overview_requires_operator(
    async_client: AsyncClient,
):
    response = await async_client.get("/ops/overview")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_metrics_prometheus_text(
    async_client: AsyncClient, fake_redis: FakeRedis, operator_headers: dict[str, str]
):
    await UsageStore(fake_redis).record_request(
        request_id="r1",
        account_id="acct-1",
        session_id="s1",
        model="gpt-4o-mini",
        provider="openai",
        status_code=200,
        outcome="success",
        latency_ms=10,
        stream=False,
        attempts=1,
        prompt_tokens=None, completion_tokens=None,
    )
    response = await async_client.get("/metrics", headers=operator_headers)
    assert response.status_code == 200
    text = response.text
    assert "pgw_requests_total" in text
    assert "pgw_provider_inflight" in text
    assert "pgw_pool_keys" in text
    assert "pgw_sessions_inflight" in text


@pytest.mark.asyncio
async def test_metrics_requires_operator(async_client: AsyncClient):
    response = await async_client.get("/metrics")
    assert response.status_code == 401
