"""Key routing: priority levels, strategies, groups, key pins, backoff, auto-resume."""
import os
import random
from collections import Counter

import pytest
from fakeredis.aioredis import FakeRedis

from app.config import ConfigPatch, get_settings
from app.pool.models import KeyCreate, KeyUpdate, Provider
from app.pool.registry import PoolRegistry
from app.provider.adapter import AttemptResult, ProviderAttemptError
from app.router import failover as failover_module
from app.router import strategy as strategy_module
from app.router.exhaustion import PoolExhaustedError
from app.router.failover import (
    backoff_seconds,
    breaker_scope,
    capacity_refusal,
    execute_with_failover,
)
from app.router.groups import GroupStore, KeyGroupBody, resolve_explicit
from app.router.selection import Candidate, select_candidates
from app.router.strategy import order

MODEL = "gpt-4o-mini"
MESSAGES = [{"role": "user", "content": "hi"}]


@pytest.fixture(autouse=True)
def _master_key():
    if not os.environ.get("PALIMPSEST_GATE_MASTER_KEY"):
        from cryptography.fernet import Fernet

        os.environ["PALIMPSEST_GATE_MASTER_KEY"] = Fernet.generate_key().decode()


@pytest.fixture(autouse=True)
def _fresh_rotation(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(strategy_module, "_rotation", {})


@pytest.fixture
def settings(monkeypatch: pytest.MonkeyPatch):
    s = get_settings()
    monkeypatch.setattr(s, "routing_strategy", "priority")
    monkeypatch.setattr(s, "model_routing_strategies", {})
    monkeypatch.setattr(s, "cooldown_seconds", 60)
    monkeypatch.setattr(s, "failure_backoff_max_seconds", 3600)
    monkeypatch.setattr(s, "retry_budget", 3)
    return s


@pytest.fixture
async def registry():
    return PoolRegistry(FakeRedis())


async def _add(
    registry: PoolRegistry, key: str, *, provider=Provider.OPENAI, models=None,
    priority: int = 100, weight: int = 1, label: str | None = None,
    base_url: str | None = None, daily_cap: float | None = None,
) -> str:
    record = await registry.create(KeyCreate(
        provider=provider, models=models or [MODEL], key=key, priority=priority,
        weight=weight, label=label, base_url=base_url, daily_cap=daily_cap,
    ))
    return record.id


def _ok() -> AttemptResult:
    return AttemptResult(ok=True, response=object(), headers={})


def _fail(status: int | None, message: str = "err", provider=Provider.OPENAI) -> AttemptResult:
    return AttemptResult(ok=False, error=ProviderAttemptError(status, "x", message, provider))


def _script(monkeypatch: pytest.MonkeyPatch, outcome):
    """Every attempt gets ``outcome(key_id, model)``; returns the (key, model) calls."""
    calls: list[tuple[str, str]] = []

    async def fake(registry, key_id, model, messages, **params):
        calls.append((key_id, model))
        return outcome(key_id, model)

    monkeypatch.setattr(failover_module, "adapter_attempt", fake)
    return calls


# -- the strategy order itself -----------------------------------------------


def _c(key_id: str, priority: int = 100, weight: int = 1) -> Candidate:
    return Candidate(key_id=key_id, provider=Provider.OPENAI, remaining_cap=None,
                     priority=priority, weight=weight)


def test_priority_levels_come_before_any_strategy():
    cands = [_c("a", 50), _c("b", 10), _c("c", 10), _c("d", 50)]
    for strategy in ("priority", "round_robin", "least_used", "weighted"):
        ordered = order(cands, strategy, base_key=lambda c: (c.key_id,), rotation=1,
                        rng=random.Random(1))
        assert {c.key_id for c in ordered[:2]} == {"b", "c"}, strategy
        assert {c.key_id for c in ordered[2:]} == {"a", "d"}, strategy


def test_round_robin_rotates_inside_a_level():
    cands = [_c("a"), _c("b"), _c("c")]
    firsts = [order(cands, "round_robin", base_key=lambda c: (c.key_id,), rotation=r)[0].key_id
              for r in range(6)]
    assert firsts == ["a", "b", "c", "a", "b", "c"]


def test_least_used_prefers_the_idlest_key():
    cands = [_c("a"), _c("b"), _c("c")]
    ordered = order(cands, "least_used", base_key=lambda c: (c.key_id,),
                    sent_last_minute={"a": 9, "b": 0, "c": 4})
    assert [c.key_id for c in ordered] == ["b", "c", "a"]


def test_weighted_follows_the_weights():
    cands = [_c("heavy", weight=9), _c("light", weight=1)]
    rng = random.Random(7)
    firsts = Counter(
        order(cands, "weighted", base_key=lambda c: (c.key_id,), rng=rng)[0].key_id
        for _ in range(4000)
    )
    share = firsts["heavy"] / 4000
    assert 0.85 < share < 0.95


def test_learned_full_keys_still_go_last():
    cands = [_c("a"), _c("b")]
    ordered = order(cands, "round_robin", base_key=lambda c: (c.key_id,), rotation=0,
                    full={"a"})
    assert [c.key_id for c in ordered] == ["b", "a"]


# -- selection with priority, weight and strategies -----------------------------


@pytest.mark.asyncio
async def test_default_strategy_keeps_the_historical_order(registry, settings):
    a = await _add(registry, "ka")
    b = await _add(registry, "kb")
    ordered = [c.key_id for c in await select_candidates(registry, MODEL)]
    assert ordered == sorted([a, b])


@pytest.mark.asyncio
async def test_lower_priority_number_is_tried_first(registry, settings):
    backup = await _add(registry, "backup", priority=200)
    main = await _add(registry, "main", priority=10)
    ordered = [c.key_id for c in await select_candidates(registry, MODEL)]
    assert ordered == [main, backup]


@pytest.mark.asyncio
async def test_round_robin_spreads_requests_over_keys(registry, settings, monkeypatch):
    monkeypatch.setattr(settings, "routing_strategy", "round_robin")
    ids = {await _add(registry, f"k{i}") for i in range(3)}
    firsts = [
        (await select_candidates(registry, MODEL, rotate=True))[0].key_id for _ in range(6)
    ]
    assert set(firsts) == ids
    assert Counter(firsts) == Counter(dict.fromkeys(ids, 2))


@pytest.mark.asyncio
async def test_capacity_checks_do_not_advance_the_rotation(registry, settings, monkeypatch):
    monkeypatch.setattr(settings, "routing_strategy", "round_robin")
    await _add(registry, "k0")
    await _add(registry, "k1")
    first = (await select_candidates(registry, MODEL, rotate=True))[0].key_id
    for _ in range(3):
        assert (await select_candidates(registry, MODEL))[0].key_id == first


@pytest.mark.asyncio
async def test_per_model_strategy_override(registry, settings, monkeypatch):
    monkeypatch.setattr(settings, "model_routing_strategies", {MODEL: "round_robin"})
    a = await _add(registry, "ka")
    b = await _add(registry, "kb")
    firsts = {(await select_candidates(registry, MODEL, rotate=True))[0].key_id for _ in range(2)}
    assert firsts == {a, b}


@pytest.mark.asyncio
async def test_priority_and_weight_are_stored_and_editable(registry, settings):
    key_id = await _add(registry, "k", priority=5, weight=3)
    record = await registry.get(key_id)
    assert (record.priority, record.weight) == (5, 3)
    await registry.update(key_id, KeyUpdate(priority=7, weight=9))
    (listed,) = await registry.list()
    assert (listed.priority, listed.weight) == (7, 9)


def test_config_patch_validates_strategies():
    assert ConfigPatch(routing_strategy="weighted").routing_strategy == "weighted"
    with pytest.raises(ValueError):
        ConfigPatch(routing_strategy="random-ish")
    with pytest.raises(ValueError):
        ConfigPatch(model_routing_strategies={MODEL: "nope"})
    cleaned = ConfigPatch(model_routing_strategies={MODEL: "least_used", "x": ""})
    assert cleaned.model_routing_strategies == {MODEL: "least_used"}


# -- a failing key backs off instead of coming straight back -----------------------


def test_backoff_grows_and_is_capped(settings):
    assert backoff_seconds(None, 1) == 60
    assert backoff_seconds(5, 1) == 5  # the provider's hint wins the first time
    assert backoff_seconds(None, 2) == 120
    assert backoff_seconds(None, 3) == 240
    assert backoff_seconds(None, 50) == 3600


@pytest.mark.asyncio
async def test_repeated_failures_pause_longer_and_success_resets(registry, settings, monkeypatch):
    bad = await _add(registry, "bad", priority=1)
    await _add(registry, "good", priority=2)
    _script(monkeypatch, lambda key_id, model: _fail(500) if key_id == bad else _ok())

    pauses = []
    for _ in range(3):
        await execute_with_failover(registry, MODEL, MESSAGES)
        ttl = await registry.redis.pttl(f"pgw:pool:state:{bad}:model:{MODEL}")
        pauses.append(ttl / 1000)
        await registry.clear_model_pause(bad, MODEL)  # let it be tried again
        # clear_model_pause resets the streak; put it back to simulate expiry
        await registry.redis.hset(f"pgw:pool:streak:{bad}", MODEL, len(pauses))
    assert pauses[0] == pytest.approx(60, abs=2)
    assert pauses[1] == pytest.approx(120, abs=2)
    assert pauses[2] == pytest.approx(240, abs=2)

    (record,) = [r for r in await registry.list() if r.id == bad]
    assert record.failure_streak == {MODEL: 3}
    assert (await registry.get(bad)).failure_streak == {MODEL: 3}

    # The key works again: its streak is forgotten.
    _script(monkeypatch, lambda key_id, model: _ok())
    await execute_with_failover(registry, MODEL, MESSAGES)
    from app.usage.store import drain

    await drain()
    assert not await registry.redis.hget(f"pgw:pool:streak:{bad}", MODEL)


@pytest.mark.asyncio
async def test_busy_provider_hint_is_kept_instead_of_growing(registry, settings, monkeypatch):
    """A 503 with Retry-After is the provider being busy: its hint wins every time."""
    busy = await _add(registry, "busy", priority=1)
    await _add(registry, "good", priority=2)

    def outcome(key_id, model):
        if key_id != busy:
            return _ok()
        error = ProviderAttemptError(503, "x", "The service is busy right now.", Provider.OPENAI)
        return AttemptResult(ok=False, error=error, headers={"retry-after": "10"})

    _script(monkeypatch, outcome)
    for streak in range(1, 5):
        await execute_with_failover(registry, MODEL, MESSAGES)
        ttl = await registry.redis.pttl(f"pgw:pool:state:{busy}:model:{MODEL}")
        assert ttl / 1000 == pytest.approx(10, abs=2)
        await registry.clear_model_pause(busy, MODEL)
        await registry.redis.hset(f"pgw:pool:streak:{busy}", MODEL, streak)


@pytest.mark.asyncio
async def test_unreachable_own_server_pauses_the_key(registry, settings, monkeypatch):
    monkeypatch.setattr(settings, "connect_failure_threshold", 2)
    dead = await _add(registry, "dead", provider=Provider.CUSTOM,
                      base_url="http://10.0.0.1:1234/v1", priority=1)
    alive = await _add(registry, "alive", provider=Provider.CUSTOM,
                       base_url="http://10.0.0.2:1234/v1", priority=2)
    _script(monkeypatch, lambda key_id, model: (
        _fail(500, "Cannot connect to host 10.0.0.1", Provider.CUSTOM) if key_id == dead else _ok()
    ))
    await execute_with_failover(registry, MODEL, MESSAGES)  # first failure: no pause yet
    assert (await registry.get(dead)).state.value == "active"
    await execute_with_failover(registry, MODEL, MESSAGES)  # second: the key rests
    assert (await registry.get(dead)).state.value == "cooldown"
    ordered = [c.key_id for c in await select_candidates(registry, MODEL)]
    assert ordered == [alive]


@pytest.mark.asyncio
async def test_unreachable_hosted_provider_pauses_nothing(registry, settings, monkeypatch):
    key = await _add(registry, "k1")
    await _add(registry, "k2")
    _script(monkeypatch, lambda key_id, model: _fail(500, "Connection refused"))
    for _ in range(3):
        with pytest.raises(PoolExhaustedError):
            await execute_with_failover(registry, MODEL, MESSAGES)
    assert (await registry.get(key)).state.value == "active"


def test_breaker_scope_is_per_server_for_own_base_urls():
    assert breaker_scope(Provider.OPENAI, None) == "openai"
    one = breaker_scope(Provider.CUSTOM, "http://a/v1")
    two = breaker_scope(Provider.CUSTOM, "http://b/v1")
    assert one != two and one.startswith("custom@")
    assert breaker_scope(Provider.CUSTOM, None) == "custom"


# -- groups and key pins ---------------------------------------------------------


@pytest.mark.asyncio
async def test_group_routes_to_members_in_order_with_their_models(registry, settings, monkeypatch):
    claude = await _add(registry, "ka", provider=Provider.ANTHROPIC, models=["claude-x"])
    gpt = await _add(registry, "kb", models=["gpt-x"])
    await _add(registry, "outsider", models=["gpt-x"])  # not in the group: never used
    await GroupStore(registry.redis).put("coding", KeyGroupBody(
        strategy="priority",
        members=[{"key_id": claude, "model": "claude-x"}, {"key_id": gpt, "model": "gpt-x"}],
    ))
    calls = _script(monkeypatch, lambda key_id, model: _fail(503) if key_id == claude else _ok())
    _result, trace = await execute_with_failover(registry, "group:coding", MESSAGES)
    assert calls == [(claude, "claude-x"), (gpt, "gpt-x")]
    assert trace.model == "gpt-x"


@pytest.mark.asyncio
async def test_group_failures_never_leak_outside_the_group(registry, settings, monkeypatch):
    member = await _add(registry, "ka")
    await _add(registry, "outsider")
    await GroupStore(registry.redis).put(
        "solo", KeyGroupBody(members=[{"key_id": member, "model": MODEL}])
    )
    calls = _script(monkeypatch, lambda key_id, model: _fail(500))
    with pytest.raises(PoolExhaustedError):
        await execute_with_failover(registry, "group:solo", MESSAGES)
    assert {k for k, _m in calls} == {member}


@pytest.mark.asyncio
async def test_group_round_robin(registry, settings, monkeypatch):
    a = await _add(registry, "ka")
    b = await _add(registry, "kb")
    await GroupStore(registry.redis).put("rr", KeyGroupBody(
        strategy="round_robin",
        members=[{"key_id": a, "model": MODEL}, {"key_id": b, "model": MODEL}],
    ))
    calls = _script(monkeypatch, lambda key_id, model: _ok())
    for _ in range(4):
        await execute_with_failover(registry, "group:rr", MESSAGES)
    assert Counter(k for k, _m in calls) == Counter({a: 2, b: 2})


@pytest.mark.asyncio
async def test_unknown_group_is_pool_exhausted(registry, settings):
    refusal = await capacity_refusal(registry, "group:nope")
    assert refusal is not None and refusal.code == "pool_exhausted"


@pytest.mark.asyncio
async def test_key_pin_by_id_and_by_label(registry, settings, monkeypatch):
    await _add(registry, "first")
    pinned = await _add(registry, "second", label="Groq main", models=[MODEL, "other"])
    calls = _script(monkeypatch, lambda key_id, model: _ok())
    await execute_with_failover(registry, f"key:{pinned}/other", MESSAGES)
    await execute_with_failover(registry, "key:groq main/" + MODEL, MESSAGES)
    await execute_with_failover(registry, "key:Groq main", MESSAGES)  # first model
    assert calls == [(pinned, "other"), (pinned, MODEL), (pinned, MODEL)]


@pytest.mark.asyncio
async def test_label_with_slash_resolves(registry, settings):
    pinned = await _add(registry, "k", label="team/a", models=["org/model"])
    target = await resolve_explicit(registry.redis, "key:team/a/org/model", await registry.list())
    assert target.found and target.members == ((pinned, "org/model"),)


@pytest.mark.asyncio
async def test_failed_pin_is_exhausted_not_rerouted(registry, settings, monkeypatch):
    pinned = await _add(registry, "pinned")
    await _add(registry, "other")
    calls = _script(monkeypatch, lambda key_id, model: _fail(500))
    with pytest.raises(PoolExhaustedError):
        await execute_with_failover(registry, f"key:{pinned}/{MODEL}", MESSAGES)
    assert {k for k, _m in calls} == {pinned}


# -- auto-resume of gateway-suspended keys -------------------------------------------


@pytest.mark.asyncio
async def test_auto_resume_only_touches_gateway_suspensions(registry, monkeypatch):
    from app.pool import auto_resume

    by_gateway = await _add(registry, "g")
    by_operator = await _add(registry, "o")
    still_bad = await _add(registry, "b")
    await registry.suspend(by_gateway, operator_id="gateway:auth_rejected")
    await registry.suspend(still_bad, operator_id="gateway:auth_rejected")
    await registry.suspend(by_operator, operator_id="op_1")
    await registry.redis.hset(f"pgw:pool:streak:{by_gateway}", MODEL, 4)

    async def fake_probe(reg, key_id, model=None):
        return {"ok": key_id != still_bad, "verdict": "ok" if key_id != still_bad else "key_rejected"}

    monkeypatch.setattr(auto_resume, "probe_key", fake_probe)
    resumed = await auto_resume.resume_round(registry.redis)

    assert resumed == [by_gateway]
    assert (await registry.get(by_gateway)).state.value == "active"
    assert (await registry.get(by_gateway)).last_modified_by == "gateway:auto_resume"
    assert (await registry.get(by_operator)).state.value == "suspended"
    assert (await registry.get(still_bad)).state.value == "suspended"
    assert not await registry.redis.exists(f"pgw:pool:streak:{by_gateway}")
