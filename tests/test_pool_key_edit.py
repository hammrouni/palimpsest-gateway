"""PATCH /v1/operator/pool/keys/{id}: edit models and daily cap in place."""
import pytest
from fakeredis.aioredis import FakeRedis
from httpx import ASGITransport, AsyncClient

from app.main import app
from app.pool.models import KeyCreate, Provider
from app.pool.registry import PoolRegistry
from app.store.operator import OperatorStore
from app.store.redis_store import RedisStore

BASE = "/v1/operator/pool/keys"


@pytest.fixture
async def redis():
    return FakeRedis()


@pytest.fixture
async def client(redis):
    app.state.store = RedisStore(redis)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


@pytest.fixture
async def headers(redis):
    return {"Authorization": f"Bearer {(await OperatorStore(redis).create_key())['key']}"}


async def _key(redis, **kwargs) -> str:
    data = {"provider": Provider.OPENROUTER, "models": ["a"], "key": "sk-or-material", **kwargs}
    return (await PoolRegistry(redis).create(KeyCreate(**data))).id


@pytest.mark.asyncio
async def test_models_can_be_replaced_and_become_routable(client, redis, headers):
    key_id = await _key(redis)

    resp = await client.patch(f"{BASE}/{key_id}", headers=headers, json={"models": ["a", " b ", "b", "c/d:free"]})

    assert resp.status_code == 200
    assert resp.json()["models"] == ["a", "b", "c/d:free"]  # trimmed, de-duplicated, ordered
    registry = PoolRegistry(redis)
    assert [k.id for k in await registry.routable_keys(model="c/d:free")] == [key_id]
    assert (await client.get(f"{BASE}/{key_id}", headers=headers)).json()["models"] == ["a", "b", "c/d:free"]


@pytest.mark.asyncio
async def test_removed_models_stop_routing(client, redis, headers):
    key_id = await _key(redis, models=["a", "b"])

    await client.patch(f"{BASE}/{key_id}", headers=headers, json={"models": ["b"]})

    registry = PoolRegistry(redis)
    assert await registry.routable_keys(model="a") == []
    assert [k.id for k in await registry.routable_keys(model="b")] == [key_id]


@pytest.mark.asyncio
async def test_daily_cap_set_changed_and_cleared_with_null(client, redis, headers):
    key_id = await _key(redis)

    assert (await client.patch(f"{BASE}/{key_id}", headers=headers, json={"daily_cap": 50})).json()["daily_cap"] == 50
    # Editing models alone leaves the cap alone.
    kept = (await client.patch(f"{BASE}/{key_id}", headers=headers, json={"models": ["z"]})).json()
    assert kept["daily_cap"] == 50 and kept["models"] == ["z"]
    cleared = (await client.patch(f"{BASE}/{key_id}", headers=headers, json={"daily_cap": None})).json()
    assert cleared["daily_cap"] is None


@pytest.mark.asyncio
async def test_supermode_flag_is_saved_and_returned(client, redis, headers):
    """Unticking "Use in Supermode" must survive the save.

    The flag is stored, but a response that drops it makes the dashboard draw the
    key as "On" again the moment it is saved, so the operator's change is lost.
    """
    key_id = await _key(redis)

    turned_off = await client.patch(f"{BASE}/{key_id}", headers=headers, json={"supermode": False})
    assert turned_off.status_code == 200
    assert turned_off.json()["supermode"] is False

    # Still off when the key is read back, and when the table's list is drawn.
    assert (await client.get(f"{BASE}/{key_id}", headers=headers)).json()["supermode"] is False
    listed = (await client.get(BASE, headers=headers)).json()
    assert [row["supermode"] for row in listed] == [False]

    # And it can be turned back on.
    turned_on = await client.patch(f"{BASE}/{key_id}", headers=headers, json={"supermode": True})
    assert turned_on.json()["supermode"] is True


@pytest.mark.asyncio
async def test_a_new_key_can_be_added_with_supermode_off(client, redis, headers):
    body = {
        "provider": "openrouter",
        "models": ["a"],
        "key": "sk-or-material",
        "supermode": False,
    }

    created = await client.post(BASE, json=body, headers=headers)

    assert created.status_code == 201
    assert created.json()["supermode"] is False
    assert (await PoolRegistry(redis).get(created.json()["id"])).supermode is False


@pytest.mark.asyncio
async def test_edit_keeps_state_and_never_exposes_material(client, redis, headers):
    key_id = await _key(redis)
    await PoolRegistry(redis).suspend(key_id)

    resp = await client.patch(f"{BASE}/{key_id}", headers=headers, json={"models": ["b"]})

    assert resp.json()["state"] == "suspended"  # an edit is not a resume
    assert "sk-or-material" not in resp.text
    assert resp.json()["last_modified_by"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [{}, {"models": []}, {"models": ["ok", "  "]}, {"models": None}, {"daily_cap": -1}, {"provider": "openai"}],
)
async def test_invalid_edits_are_rejected_without_changing_anything(client, redis, headers, body):
    key_id = await _key(redis, models=["keep"])

    resp = await client.patch(f"{BASE}/{key_id}", headers=headers, json=body)

    assert resp.status_code == 422
    assert (await client.get(f"{BASE}/{key_id}", headers=headers)).json()["models"] == ["keep"]


@pytest.mark.asyncio
async def test_unknown_key_404_and_auth_required(client, redis, headers):
    key_id = await _key(redis)

    assert (await client.patch(f"{BASE}/nope", headers=headers, json={"models": ["a"]})).status_code == 404
    assert (await client.patch(f"{BASE}/{key_id}", json={"models": ["a"]})).status_code == 401


@pytest.mark.asyncio
async def test_saving_models_copies_them_to_the_providers_other_keys_when_sharing(
    client, redis, headers, monkeypatch
):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "share_models_by_provider", True)
    edited = await _key(redis, models=["a", "b"], key="sk-or-1")
    sibling = await _key(redis, models=["a", "old"], key="sk-or-2")
    other_provider = await _key(redis, provider=Provider.GROQ, models=["g"], key="gsk-3")

    resp = await client.patch(f"{BASE}/{edited}", json={"models": ["a", "new"]}, headers=headers)

    assert resp.status_code == 200
    registry = PoolRegistry(redis)
    assert (await registry.get(sibling)).models == ["a", "new"]
    assert (await registry.get(other_provider)).models == ["g"]


@pytest.mark.asyncio
async def test_models_stay_per_key_when_not_sharing(client, redis, headers):
    edited = await _key(redis, models=["a"], key="sk-or-1")
    sibling = await _key(redis, models=["old"], key="sk-or-2")

    await client.patch(f"{BASE}/{edited}", json={"models": ["new"]}, headers=headers)

    assert (await PoolRegistry(redis).get(sibling)).models == ["old"]
