"""Day hashes carry no TTL, so a write must sweep a week of aged-out days."""
from datetime import UTC, datetime, timedelta

from app.usage.stats import stale_day_stamps


def test_sweep_covers_a_week_past_retention():
    now = datetime(2026, 11, 30, tzinfo=UTC)
    stamps = stale_day_stamps(now, 90)
    assert stamps[0] == (now - timedelta(days=90)).strftime("%Y%m%d")
    assert stamps[-1] == (now - timedelta(days=97)).strftime("%Y%m%d")
    assert len(set(stamps)) == len(stamps) == 8


async def test_a_quiet_day_hash_is_still_deleted(fake_redis):
    from app.router.supermode_stats import record

    old = datetime.now(UTC) - timedelta(days=93)
    key = "pgw:supermode:day:" + old.strftime("%Y%m%d")
    await fake_redis.hset(key, "n", 1)
    await record(fake_redis, {"account_id": "a", "served": "m"})
    assert await fake_redis.exists(key) == 0
