"""Copying provider keys back out: opt-in, audited, never cached or logged."""
import logging

import pytest
from fakeredis.aioredis import FakeRedis
from httpx import AsyncClient

from app.audit import recent_audit
from app.config import get_settings
from app.store.operator import OperatorStore

SECRET = "sk-reveal-canary-0123456789abcdef"


@pytest.fixture
async def operator_headers(fake_redis: FakeRedis) -> dict[str, str]:
    result = await OperatorStore(fake_redis).create_key()
    return {"Authorization": f"Bearer {result['key']}"}


async def _add(client: AsyncClient, headers: dict, key: str = SECRET, **extra) -> dict:
    resp = await client.post(
        "/v1/operator/pool/keys", headers=headers,
        json={"provider": "openai", "models": ["gpt-4o-mini"], "key": key, **extra},
    )
    assert resp.status_code == 201
    return resp.json()


@pytest.mark.asyncio
async def test_off_by_default(async_client: AsyncClient, operator_headers, monkeypatch):
    monkeypatch.setattr(get_settings(), "allow_key_reveal", False)
    key = await _add(async_client, operator_headers)
    for path in (f"/v1/operator/pool/keys/{key['id']}/reveal", "/v1/operator/pool/export-keys"):
        resp = await async_client.post(path, headers=operator_headers)
        assert resp.status_code == 409
        assert resp.json()["error"]["code"] == "key_reveal_disabled"
        assert SECRET not in resp.text


def test_not_runtime_tunable():
    from app.config import TUNABLE_FIELDS

    assert "allow_key_reveal" not in TUNABLE_FIELDS


@pytest.mark.asyncio
async def test_reveal_one_key(async_client: AsyncClient, operator_headers, fake_redis,
                              monkeypatch, caplog):
    monkeypatch.setattr(get_settings(), "allow_key_reveal", True)
    caplog.set_level(logging.DEBUG)
    key = await _add(async_client, operator_headers)

    resp = await async_client.post(
        f"/v1/operator/pool/keys/{key['id']}/reveal", headers=operator_headers
    )
    assert resp.status_code == 200
    assert resp.json() == {"key_id": key["id"], "key": SECRET}
    assert resp.headers["cache-control"] == "no-store"
    assert SECRET not in caplog.text

    entries = await recent_audit(fake_redis, 10)
    reveal = [e for e in entries if e["action"] == "pool_key.reveal"]
    assert reveal and reveal[0]["target"] == key["id"]
    assert SECRET not in str(entries)

    missing = await async_client.post(
        "/v1/operator/pool/keys/no-such-key/reveal", headers=operator_headers
    )
    assert missing.status_code == 404


@pytest.mark.asyncio
async def test_export_all_keys(async_client: AsyncClient, operator_headers, fake_redis, monkeypatch):
    monkeypatch.setattr(get_settings(), "allow_key_reveal", True)
    first = await _add(async_client, operator_headers, label="main", priority=10)
    await _add(async_client, operator_headers, key="sk-second-key-000000000000")

    resp = await async_client.post("/v1/operator/pool/export-keys", headers=operator_headers)
    assert resp.status_code == 200
    assert "attachment" in resp.headers["content-disposition"]
    assert resp.headers["cache-control"] == "no-store"
    keys = {entry["key"]: entry for entry in resp.json()["keys"]}
    assert set(keys) == {SECRET, "sk-second-key-000000000000"}
    assert keys[SECRET]["id"] == first["id"]
    assert keys[SECRET]["label"] == "main" and keys[SECRET]["priority"] == 10

    entries = await recent_audit(fake_redis, 10)
    export = [e for e in entries if e["action"] == "pool_key.export"]
    assert export and export[0]["detail"]["keys"] == 2
    assert SECRET not in str(entries)


@pytest.mark.asyncio
async def test_needs_an_operator(async_client: AsyncClient):
    assert (await async_client.post("/v1/operator/pool/export-keys")).status_code == 401
