"""``request_log_ttl_hours``: how long the per-request settlement record lives, 0 = none."""
import pytest
from fakeredis.aioredis import FakeRedis

from app.config import ConfigPatch, Settings, get_settings
from app.pool.models import KeyCreate, Provider
from app.pool.registry import PoolRegistry
from app.router.failover import AttemptRecord, FailoverTrace
from app.settlement.read import get_event
from app.settlement.settle import SettlementInput, settle


async def _settle_one(redis, request_id: str) -> str:
    key = await PoolRegistry(redis).create(
        KeyCreate(provider=Provider.OPENAI, models=["m"], key=f"sk-{request_id}")
    )
    trace = FailoverTrace(
        model="m",
        attempts=(AttemptRecord(key_id=key.id, provider=Provider.OPENAI, classification=None,
                                outcome="success", status_code=None),),
        terminal="success", retry_count=0,
    )
    result = await settle(
        SettlementInput(request_id=request_id, account_id="a", session_id=None, model="m",
                        trace=trace, status_code=200, latency_ms=1, stream=False),
        redis=redis,
    )
    assert result.settled  # the key's counter still moves, whatever the TTL
    return key.id


def test_default_is_one_hour():
    assert Settings.model_fields["request_log_ttl_hours"].default == 1
    assert ConfigPatch(request_log_ttl_hours=0).request_log_ttl_hours == 0


@pytest.mark.asyncio
async def test_record_kept_for_the_ttl(monkeypatch):
    monkeypatch.setattr(get_settings(), "request_log_ttl_hours", 1)
    redis = FakeRedis()
    await _settle_one(redis, "req-kept")
    assert await get_event("req-kept", redis=redis) is not None
    assert 3500 < await redis.ttl("pgw:ops:request:req-kept") <= 3600


@pytest.mark.asyncio
async def test_zero_keeps_no_record_but_still_counts(monkeypatch):
    monkeypatch.setattr(get_settings(), "request_log_ttl_hours", 0)
    redis = FakeRedis()
    key_id = await _settle_one(redis, "req-none")
    assert await get_event("req-none", redis=redis) is None
    assert not await redis.exists("pgw:ops:request:req-none")
    assert int(await redis.get(f"pgw:pool:key:{key_id}:used")) == 1
