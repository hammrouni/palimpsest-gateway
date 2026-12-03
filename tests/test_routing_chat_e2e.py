"""``group:`` and ``key:`` model names through the real chat endpoint."""
import pytest
from fakeredis.aioredis import FakeRedis
from httpx import ASGITransport, AsyncClient

import app.router.failover as failover_module
from app.config import get_settings
from app.main import app
from app.pool.models import KeyCreate, Provider
from app.pool.registry import PoolRegistry
from app.provider.adapter import AttemptResult, ProviderAttemptError
from app.router.groups import GroupStore, KeyGroupBody
from app.store.redis_store import RedisStore
from tests.conftest import _FakeBlockingResponse

MESSAGES = [{"role": "user", "content": "hi"}]


@pytest.fixture
async def redis():
    return FakeRedis()


@pytest.fixture
async def client(redis):
    app.state.store = RedisStore(redis)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


@pytest.fixture(autouse=True)
def _plain_settings(monkeypatch):
    monkeypatch.setattr(get_settings(), "master_model", None)
    monkeypatch.setattr(get_settings(), "provider_master_models", {})


async def _headers(client) -> dict:
    body = (await client.post("/v1/accounts", json={})).json()
    return {"Authorization": f"Bearer {body['keys'][0]['key']}"}


@pytest.mark.asyncio
async def test_group_request_reports_the_model_that_answered(client, redis, monkeypatch):
    registry = PoolRegistry(redis)
    first = await registry.create(KeyCreate(provider=Provider.ANTHROPIC, models=["claude-x"], key="a"))
    second = await registry.create(KeyCreate(provider=Provider.OPENAI, models=["gpt-x"], key="b"))
    await GroupStore(redis).put("coding", KeyGroupBody(members=[
        {"key_id": first.id, "model": "claude-x"}, {"key_id": second.id, "model": "gpt-x"},
    ]))
    used: list[tuple[str, str]] = []

    async def fake_attempt(reg, key_id, model, messages, **params):
        used.append((key_id, model))
        if key_id == first.id:
            return AttemptResult(ok=False, error=ProviderAttemptError(
                503, "x", "overloaded", Provider.ANTHROPIC))
        return AttemptResult(ok=True, response=_FakeBlockingResponse())

    monkeypatch.setattr(failover_module, "adapter_attempt", fake_attempt)
    headers = await _headers(client)

    listed = await client.get("/v1/models", headers=headers)
    assert "group:coding" in {m["id"] for m in listed.json()["data"]}

    resp = await client.post(
        "/v1/chat/completions", headers=headers,
        json={"model": "group:coding", "messages": MESSAGES},
    )
    assert resp.status_code == 200, resp.text
    assert used == [(first.id, "claude-x"), (second.id, "gpt-x")]
    assert resp.json()["model"] == "gpt-x"


@pytest.mark.asyncio
async def test_pinned_key_that_is_paused_is_refused_not_rerouted(client, redis, monkeypatch):
    registry = PoolRegistry(redis)
    pinned = await registry.create(KeyCreate(provider=Provider.OPENAI, models=["m"], key="p", label="main"))
    await registry.create(KeyCreate(provider=Provider.OPENAI, models=["m"], key="o"))
    await registry.mark_cooldown(pinned.id, model="m", seconds=60)

    async def fake_attempt(reg, key_id, model, messages, **params):
        raise AssertionError("no provider call expected")

    monkeypatch.setattr(failover_module, "adapter_attempt", fake_attempt)
    resp = await client.post(
        "/v1/chat/completions", headers=await _headers(client),
        json={"model": "key:main/m", "messages": MESSAGES},
    )
    assert resp.status_code == 429
    assert resp.json()["error"]["code"] == "pool_exhausted"
