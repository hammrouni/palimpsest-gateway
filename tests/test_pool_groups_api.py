"""Key group operator routes, key priority/weight fields and group model listing."""
import pytest
from fakeredis.aioredis import FakeRedis
from httpx import AsyncClient

from app.store.operator import OperatorStore


@pytest.fixture
async def operator_headers(fake_redis: FakeRedis) -> dict[str, str]:
    result = await OperatorStore(fake_redis).create_key()
    return {"Authorization": f"Bearer {result['key']}"}


async def _add_key(client: AsyncClient, headers: dict, key: str, **extra) -> dict:
    resp = await client.post(
        "/v1/operator/pool/keys", headers=headers,
        json={"provider": "openai", "models": ["gpt-4o-mini"], "key": key, **extra},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


@pytest.mark.asyncio
async def test_priority_and_weight_round_trip(async_client: AsyncClient, operator_headers):
    body = await _add_key(async_client, operator_headers, "sk-prio-1", priority=10, weight=4)
    assert (body["priority"], body["weight"], body["failure_streak"]) == (10, 4, {})

    resp = await async_client.patch(
        f"/v1/operator/pool/keys/{body['id']}", headers=operator_headers, json={"priority": 3}
    )
    assert resp.status_code == 200
    assert resp.json()["priority"] == 3 and resp.json()["weight"] == 4

    bad = await async_client.patch(
        f"/v1/operator/pool/keys/{body['id']}", headers=operator_headers, json={"weight": 0}
    )
    assert bad.status_code == 422


@pytest.mark.asyncio
async def test_group_crud(async_client: AsyncClient, operator_headers):
    key = await _add_key(async_client, operator_headers, "sk-group-1")
    url = "/v1/operator/pool/groups/coding"
    body = {"description": "main", "strategy": "round_robin",
            "members": [{"key_id": key["id"], "model": "gpt-4o-mini"}]}

    created = await async_client.put(url, headers=operator_headers, json=body)
    assert created.status_code == 200, created.text
    assert created.json()["model"] == "group:coding"
    assert created.json()["members"][0]["missing"] is False

    listed = await async_client.get("/v1/operator/pool/groups", headers=operator_headers)
    assert [g["name"] for g in listed.json()["groups"]] == ["coding"]

    assert (await async_client.get(url, headers=operator_headers)).json()["strategy"] == "round_robin"

    assert (await async_client.delete(url, headers=operator_headers)).status_code == 204
    assert (await async_client.get(url, headers=operator_headers)).status_code == 404
    assert (await async_client.delete(url, headers=operator_headers)).status_code == 404


@pytest.mark.asyncio
async def test_group_validation(async_client: AsyncClient, operator_headers):
    key = await _add_key(async_client, operator_headers, "sk-group-2")
    member = [{"key_id": key["id"], "model": "m"}]

    bad_name = await async_client.put(
        "/v1/operator/pool/groups/Bad Name", headers=operator_headers, json={"members": member}
    )
    assert bad_name.status_code == 422
    unknown_key = await async_client.put(
        "/v1/operator/pool/groups/g", headers=operator_headers,
        json={"members": [{"key_id": "nope", "model": "m"}]},
    )
    assert unknown_key.status_code == 422
    bad_strategy = await async_client.put(
        "/v1/operator/pool/groups/g", headers=operator_headers,
        json={"strategy": "fastest", "members": member},
    )
    assert bad_strategy.status_code == 422
    empty = await async_client.put(
        "/v1/operator/pool/groups/g", headers=operator_headers, json={"members": []}
    )
    assert empty.status_code == 422


@pytest.mark.asyncio
async def test_groups_need_an_operator(async_client: AsyncClient):
    assert (await async_client.get("/v1/operator/pool/groups")).status_code == 401
