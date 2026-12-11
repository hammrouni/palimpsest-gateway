"""GET /v1/operator/pool/models: every callable model name, for the operator."""
import pytest
from fakeredis.aioredis import FakeRedis
from httpx import ASGITransport, AsyncClient

from app.main import app
from app.pool.models import KeyCreate, Provider
from app.pool.registry import PoolRegistry
from app.store.operator import OperatorStore
from app.store.redis_store import RedisStore


@pytest.fixture
async def redis():
    return FakeRedis(decode_responses=True)


@pytest.fixture
async def client(redis):
    app.state.store = RedisStore(redis)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


@pytest.fixture
async def op(redis):
    result = await OperatorStore(redis).create_key()
    return {"Authorization": f"Bearer {result['key']}"}


@pytest.mark.asyncio
async def test_lists_models_with_providers_and_key_counts(client, redis, op):
    registry = PoolRegistry(redis)
    await registry.create(KeyCreate(provider=Provider.OPENAI, models=["shared", "only-a"], key="sk-secret-a"))
    await registry.create(KeyCreate(provider=Provider.GROQ, models=["shared"], key="sk-secret-b"))

    resp = await client.get("/v1/operator/pool/models", headers=op)

    assert resp.status_code == 200
    rows = {r["id"]: r for r in resp.json()["data"]}
    assert set(rows) == {"shared", "only-a", "palimpsest/supermode"}
    assert rows["shared"]["providers"] == ["groq", "openai"]
    assert rows["shared"]["keys_total"] == 2 and rows["shared"]["keys_active"] == 2
    assert rows["shared"]["pinned"] == ["groq/shared", "openai/shared"]
    assert rows["only-a"]["pinned"] == []
    assert rows["palimpsest/supermode"]["kind"] == "supermode"
    assert "sk-secret" not in resp.text


@pytest.mark.asyncio
async def test_suspended_only_model_is_shown_as_paused_and_not_listed(client, redis, op):
    registry = PoolRegistry(redis)
    await registry.create(KeyCreate(provider=Provider.OPENAI, models=["live"], key="sk-a"))
    gone = await registry.create(KeyCreate(provider=Provider.OPENAI, models=["off"], key="sk-b"))
    await registry.suspend(gone.id)

    rows = {r["id"]: r for r in (await client.get("/v1/operator/pool/models", headers=op)).json()["data"]}

    assert rows["off"]["status"] == "paused" and rows["off"]["listed"] is False
    assert rows["live"]["status"] == "available" and rows["live"]["listed"] is True


@pytest.mark.asyncio
async def test_requires_operator_key(client):
    assert (await client.get("/v1/operator/pool/models")).status_code == 401
    body = (await client.post("/v1/accounts", json={})).json()
    user = {"Authorization": f"Bearer {body['keys'][0]['key']}"}
    assert (await client.get("/v1/operator/pool/models", headers=user)).status_code == 403


@pytest.mark.asyncio
async def test_group_row_reflects_member_key_states(client, redis, op):
    from app.router.groups import GroupMember, GroupStore, KeyGroupBody

    registry = PoolRegistry(redis)
    ok = await registry.create(KeyCreate(provider=Provider.OPENAI, models=["m"], key="sk-a"))
    off = await registry.create(KeyCreate(provider=Provider.OPENAI, models=["m"], key="sk-b"))
    await registry.suspend(off.id)
    store = GroupStore(redis)
    await store.put("both", KeyGroupBody(members=[GroupMember(key_id=ok.id, model="m"), GroupMember(key_id=off.id, model="m")]))
    await store.put("dead", KeyGroupBody(members=[GroupMember(key_id=off.id, model="m")]))

    rows = {r["id"]: r for r in (await client.get("/v1/operator/pool/models", headers=op)).json()["data"]}

    assert rows["group:both"]["kind"] == "group"
    assert rows["group:both"]["keys_total"] == 1 and rows["group:both"]["keys_active"] == 1
    assert rows["group:both"]["status"] == "available"
    assert "group:dead" not in rows  # every member suspended: not listed, like /v1/models
