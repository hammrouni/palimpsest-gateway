"""One model name on two providers: pin one with ``<provider>/<model>``, keep their facts apart."""
import asyncio

import pytest
from fakeredis.aioredis import FakeRedis
from httpx import ASGITransport, AsyncClient

import app.router.failover as failover_module
from app.config import get_settings
from app.main import app
from app.pool.models import KeyCreate, Provider
from app.pool.registry import PoolRegistry
from app.provider.adapter import AttemptResult, ProviderAttemptError
from app.router.learning import Needs, learned_many, record_failure
from app.router.selection import Candidate, select_candidates
from app.router.supermode import explain_ranking, rank_models
from app.router.target import resolve_target
from app.store.redis_store import RedisStore
from tests.conftest import _FakeBlockingResponse

MODEL = "openai/gpt-oss-120b"
_SMALL = Needs(tokens=100, vision=False, tools=False)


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
    monkeypatch.setattr(get_settings(), "supermode_quality", {})
    monkeypatch.setattr(get_settings(), "list_provider_models", False)


async def _two_providers(redis):
    registry = PoolRegistry(redis)
    groq = await registry.create(KeyCreate(provider=Provider.GROQ, models=[MODEL], key="k-groq"))
    custom = await registry.create(
        KeyCreate(
            provider=Provider.CUSTOM, models=[MODEL], key="k-custom",
            base_url="https://llm.example.com/v1",
        )
    )
    return registry, groq, custom


async def _headers(client) -> dict:
    body = (await client.post("/v1/accounts", json={})).json()
    return {"Authorization": f"Bearer {body['keys'][0]['key']}"}


@pytest.mark.asyncio
async def test_prefix_pins_a_provider_and_a_bare_name_is_untouched(redis):
    registry, _, _ = await _two_providers(redis)

    assert await resolve_target(registry, MODEL) == (None, MODEL)
    assert await resolve_target(registry, f"groq/{MODEL}") == (Provider.GROQ, MODEL)
    assert await resolve_target(registry, f"custom/{MODEL}") == (Provider.CUSTOM, MODEL)
    # A provider that does not serve it, or an unknown name, is left as typed.
    assert await resolve_target(registry, f"mistral/{MODEL}") == (None, f"mistral/{MODEL}")
    assert await resolve_target(registry, "nobody/else") == (None, "nobody/else")


@pytest.mark.asyncio
async def test_selection_only_offers_the_pinned_providers_keys(redis):
    registry, groq, custom = await _two_providers(redis)

    both = {c.key_id for c in await select_candidates(registry, MODEL)}
    only_custom = await select_candidates(registry, MODEL, only_provider=Provider.CUSTOM)

    assert both == {groq.id, custom.id}
    assert [c.key_id for c in only_custom] == [custom.id]


@pytest.mark.asyncio
async def test_chat_with_a_prefix_never_leaves_that_provider(client, redis, monkeypatch):
    _, groq, custom = await _two_providers(redis)
    used: list[tuple[str, str]] = []

    async def fake_attempt(reg, key_id, model, messages, **params):
        used.append((key_id, model))
        return AttemptResult(ok=True, response=_FakeBlockingResponse())

    monkeypatch.setattr(failover_module, "adapter_attempt", fake_attempt)

    resp = await client.post(
        "/v1/chat/completions",
        headers=await _headers(client),
        json={"model": f"custom/{MODEL}", "messages": [{"role": "user", "content": "hi"}]},
    )

    assert resp.status_code == 200
    # The provider receives the real model name, never the gateway's prefix.
    assert used == [(custom.id, MODEL)]


@pytest.mark.asyncio
async def test_a_failing_pinned_provider_does_not_spill_to_the_other(client, redis, monkeypatch):
    _, groq, custom = await _two_providers(redis)
    used: list[str] = []

    async def fake_attempt(reg, key_id, model, messages, **params):
        used.append(key_id)
        return AttemptResult(
            ok=False,
            error=ProviderAttemptError(500, "internal_error", "boom", Provider.CUSTOM),
        )

    monkeypatch.setattr(failover_module, "adapter_attempt", fake_attempt)

    resp = await client.post(
        "/v1/chat/completions",
        headers=await _headers(client),
        json={"model": f"custom/{MODEL}", "messages": [{"role": "user", "content": "hi"}]},
    )

    assert resp.status_code in (429, 503)  # the pinned provider is spent; nothing else is tried
    assert groq.id not in used


@pytest.mark.asyncio
async def test_what_is_learned_stays_with_the_provider_that_taught_it(client, redis, monkeypatch):
    _, groq, custom = await _two_providers(redis)

    async def fake_attempt(reg, key_id, model, messages, **params):
        return AttemptResult(ok=True, response=_FakeBlockingResponse())

    monkeypatch.setattr(failover_module, "adapter_attempt", fake_attempt)
    await client.post(
        "/v1/chat/completions",
        headers=await _headers(client),
        json={"model": f"groq/{MODEL}", "messages": [{"role": "user", "content": "hi"}]},
    )
    await asyncio.sleep(0.05)  # learning is written in the background

    facts = await learned_many(redis, [f"groq/{MODEL}", f"custom/{MODEL}", MODEL])
    assert facts[f"groq/{MODEL}"].ok == 1
    assert facts[f"custom/{MODEL}"].ok == 0
    assert facts[MODEL].ok == 0


@pytest.mark.asyncio
async def test_supermode_ranks_each_providers_copy_on_its_own_facts(redis):
    registry, _, _ = await _two_providers(redis)
    # Groq proved it cannot hold a big prompt; the custom endpoint did not.
    await record_failure(
        redis, f"groq/{MODEL}", "k", Needs(60_000, False, False),
        ProviderAttemptError(400, "context_length_exceeded", "too long", Provider.GROQ),
        "fatal", None, False,
    )

    big = Needs(tokens=70_000, vision=False, tools=False)
    ranked = await rank_models(registry, big, limit=10)

    assert f"custom/{MODEL}" in ranked
    assert f"groq/{MODEL}" not in ranked
    names = {e.model: e for e in await explain_ranking(registry, big)}
    assert names[f"groq/{MODEL}"].reason == "context"
    assert names[f"groq/{MODEL}"].providers == ("groq",)
    assert names[f"custom/{MODEL}"].ranked


@pytest.mark.asyncio
async def test_a_name_one_provider_serves_keeps_its_bare_name(redis):
    registry = PoolRegistry(redis)
    await registry.create(KeyCreate(provider=Provider.OPENAI, models=["gpt-4o"], key="k1"))

    assert await rank_models(registry, _SMALL, limit=10) == ["gpt-4o"]


@pytest.mark.asyncio
async def test_models_listing_names_providers_only_when_asked(client, redis, monkeypatch):
    await _two_providers(redis)
    headers = await _headers(client)

    plain = [m["id"] for m in (await client.get("/v1/models", headers=headers)).json()["data"]]
    assert plain == [MODEL, "palimpsest/supermode"]

    monkeypatch.setattr(get_settings(), "list_provider_models", True)
    shown = [m["id"] for m in (await client.get("/v1/models", headers=headers)).json()["data"]]
    assert shown == [f"custom/{MODEL}", f"groq/{MODEL}", MODEL, "palimpsest/supermode"]


@pytest.mark.asyncio
async def test_sharing_with_every_key_of_a_provider_suspended_does_not_crash(redis, monkeypatch):
    monkeypatch.setattr(get_settings(), "share_models_by_provider", True)
    registry = PoolRegistry(redis)
    key = await registry.create(KeyCreate(provider=Provider.GROQ, models=["m1"], key="k1"))
    await registry.suspend(key.id, operator_id="op")

    serving = registry.serving_models(await registry.list())

    assert serving[key.id] == frozenset({"m1"})


@pytest.mark.asyncio
async def test_a_404_on_one_custom_server_does_not_pause_the_model_on_another(redis):
    registry = PoolRegistry(redis)

    async def make(url, key):
        return await registry.create(
            KeyCreate(provider=Provider.CUSTOM, models=[MODEL], key=key, base_url=url)
        )

    a = await make("https://a.example.com/v1", "ka")
    a2 = await make("https://a.example.com/v1", "ka2")
    b = await make("https://b.example.com/v1", "kb")
    failed = Candidate(key_id=a.id, provider=Provider.CUSTOM, remaining_cap=None)

    await failover_module._pause_model_for_provider(registry, failed, MODEL, 600, "model_not_found")

    ready = {k.id for k in await registry.routable_keys(model=MODEL)}
    # a2 shares a's server, so it is paused with it; b is another server and keeps serving.
    assert ready == {a.id, b.id}
    assert a2.id not in ready


@pytest.mark.asyncio
async def test_supermode_response_names_the_model_and_never_the_provider(
    client, redis, monkeypatch
):
    """A provider-qualified routing target is not a client-facing model name."""
    await _two_providers(redis)

    async def fake_attempt(reg, key_id, model, messages, **params):
        return AttemptResult(ok=True, response=_FakeBlockingResponse("ok"))

    monkeypatch.setattr(failover_module, "adapter_attempt", fake_attempt)
    headers = await _headers(client)

    response = await client.post(
        "/v1/chat/completions",
        headers=headers,
        json={
            "model": "palimpsest/supermode",
            "messages": [{"role": "user", "content": "hi"}],
        },
    )

    assert response.status_code == 200
    # ``MODEL`` itself contains a slash; the provider prefix must not be added.
    assert response.json()["model"] == MODEL
    assert response.headers["x-palimpsest-model"] == MODEL
    assert not response.json()["model"].startswith(("groq/", "custom/"))


@pytest.mark.asyncio
async def test_learning_name_does_not_flip_when_a_provider_is_suspended(redis):
    """Facts stay under the qualified name even if one provider's key is gone."""
    from app.router.target import learn_name

    registry, groq, _custom = await _two_providers(redis)
    before = await learn_name(registry, Provider.GROQ, MODEL)
    await registry.suspend(groq.id, operator_id="op")
    after = await learn_name(registry, Provider.GROQ, MODEL)

    assert before == f"groq/{MODEL}"
    assert after == before


@pytest.mark.asyncio
async def test_supermode_drops_a_model_that_only_ever_failed(redis):
    registry = PoolRegistry(redis)
    await registry.create(KeyCreate(provider=Provider.GOOGLE, models=["tts-model", "chat-model"], key="k"))
    await redis.hset("pgw:learn:model:tts-model", mapping={"ok": 0, "fail": 12})
    await redis.hset("pgw:learn:model:chat-model", mapping={"ok": 3, "fail": 12})

    ranked = await rank_models(registry, _SMALL, limit=10)
    entries = {e.model: e for e in await explain_ranking(registry, _SMALL)}

    assert ranked == ["chat-model"]
    assert entries["tts-model"].reason == "never_worked"
