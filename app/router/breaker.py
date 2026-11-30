"""Per-provider circuit breaker: stop hammering a provider in a known outage.

State lives in one Redis hash per provider (``pgw:provider:breaker:<name>``)
and all transitions are driven by epoch timestamps in that hash, never by
key existence. The hash carries no TTL that fires inside the open window:
its only expiry (when set) is a cleanup margin far beyond the open window,
so a key that would vanish the moment the half-open probe window begins
can never silently read as "closed".

Fail-open: a Redis read failure allows the call and writes one audit entry
(``breaker_fail_open``), so an outage under Redis failure stays visible.
"""
from __future__ import annotations

import logging
import time
from typing import Any

from app.audit import audit
from app.config import get_settings

logger = logging.getLogger("palimpsest.breaker")

_PREFIX = "pgw:provider:breaker"
# Cleanup expiry long enough that it can never fire before the half-open
# window (open_seconds past opened_at) or a fresh failure window.
_TTL_MARGIN_SECONDS = 24 * 3600

# Single-flight half-open transition: exactly one caller wins the
# open -> half_open move, the rest keep seeing the provider as open.
_TRY_HALF_OPEN = """
if redis.call("HGET", KEYS[1], "state") == "open" then
  local opened = tonumber(redis.call("HGET", KEYS[1], "opened_at") or "0")
  if opened + tonumber(ARGV[2]) <= tonumber(ARGV[1]) then
    redis.call("HSET", KEYS[1], "state", "half_open", "half_open_since", ARGV[1])
    redis.call("EXPIRE", KEYS[1], math.floor(ARGV[3]))
    return 1
  end
end
return 0
"""


def _name(provider: Any) -> str:
    return str(getattr(provider, "value", provider))


def _key(provider: Any) -> str:
    return f"{_PREFIX}:{_name(provider)}"


class BreakerUnavailable(Exception):
    """``is_open`` could not reach the breaker store (fail-open path)."""


class ProviderBreaker:
    """CLOSED -> OPEN -> HALF_OPEN -> CLOSED, per provider, in Redis."""

    def __init__(self, redis: Any, *, operator_id: str = "gateway:breaker"):
        self.redis = redis
        self.operator_id = operator_id

    async def _read(self, provider: Any) -> dict[str, str]:
        raw = await self.redis.hgetall(_key(provider))
        def text(value: Any) -> str:
            return value.decode() if isinstance(value, bytes) else str(value)

        return {text(k): text(v) for k, v in raw.items()} if raw else {}

    async def is_open(self, provider: Any) -> bool:
        """Whether this provider must be skipped for this request.

        Fail-open: any Redis failure allows the call and is audit-logged.
        """
        try:
            state = await self._read(provider)
        except Exception:
            await audit(
                self.redis,
                self.operator_id,
                "breaker_fail_open",
                _name(provider),
                {"provider": _name(provider), "reason": "redis_unavailable"},
            )
            return False
        if not state or state.get("state", "closed") == "closed":
            return False
        if state.get("state") == "half_open":
            # One probe is in flight: every other caller keeps treating the
            # provider as open until that probe closes the breaker.
            return True
        # state == "open": inside the open window, or past it.
        settings = get_settings()
        now = time.time()
        opened_at = float(state.get("opened_at") or 0)
        if now < opened_at + settings.breaker_open_seconds:
            return True
        # Past the window: one caller wins the half-open probe.
        won = await self.redis.eval(
            _TRY_HALF_OPEN,
            1,
            _key(provider),
            repr(now),
            repr(float(settings.breaker_open_seconds)),
            repr(float(settings.breaker_open_seconds + _TTL_MARGIN_SECONDS)),
        )
        return not bool(won)

    async def record_failure(self, provider: Any) -> None:
        """One failed attempt against this provider; opens the breaker at threshold."""
        settings = get_settings()
        now = time.time()
        key = _key(provider)
        # Read-modify-write with one read; the failover loop is bounded, so
        # the blast radius of a lost increment is a delayed open, not an error.
        state = await self._read(provider)
        if state.get("state") == "half_open":
            await self._write_open(key, now)
            return
        if state.get("state") == "open":
            return
        window_start = float(state.get("window_start") or 0)
        failures = int(state.get("failures") or 0)
        if window_start == 0 or now - window_start > settings.breaker_window_seconds:
            window_start, failures = now, 0
        failures += 1
        if failures >= settings.breaker_fail_threshold:
            await self._write_open(key, now)
            return
        async with self.redis.pipeline(transaction=False) as pipe:
            pipe.hset(
                key,
                mapping={
                    "state": "closed",
                    "failures": failures,
                    "window_start": window_start,
                },
            )
            pipe.expire(key, settings.breaker_window_seconds + _TTL_MARGIN_SECONDS)
            await pipe.execute()

    async def record_success(self, provider: Any) -> None:
        """One successful attempt; a half-open probe closes the breaker.

        A success from a request that started before the breaker tripped must
        not close it: only the probe decides.
        """
        key = _key(provider)
        state = await self._read(provider)
        if not state:
            return
        if state.get("state") == "half_open":
            async with self.redis.pipeline(transaction=False) as pipe:
                pipe.hset(key, mapping={"state": "closed", "failures": 0, "window_start": time.time(), "opened_at": 0})
                pipe.expire(key, _TTL_MARGIN_SECONDS)
                await pipe.execute()
        elif state.get("state") == "closed" and state.get("failures"):
            async with self.redis.pipeline(transaction=False) as pipe:
                pipe.hset(key, mapping={"failures": 0, "window_start": time.time()})
                await pipe.execute()

    async def breaker_state(self, provider: Any) -> dict[str, Any]:
        """Snapshot for the ops view; ``unknown`` on a Redis read failure."""
        try:
            state = await self._read(provider)
        except Exception:
            return {"state": "unknown", "failures": None, "opened_at": None}
        if not state:
            return {"state": "closed", "failures": 0, "opened_at": None}
        name = state.get("state", "closed")
        opened = state.get("opened_at")
        return {
            "state": name,
            "failures": int(state.get("failures") or 0),
            "opened_at": float(opened) if opened else None,
        }

    async def _write_open(self, key: str, now: float) -> None:
        settings = get_settings()
        async with self.redis.pipeline(transaction=False) as pipe:
            pipe.hset(
                key,
                mapping={
                    "state": "open",
                    "opened_at": now,
                    "failures": settings.breaker_fail_threshold,
                    "window_start": now,
                },
            )
            pipe.expire(key, settings.breaker_open_seconds + _TTL_MARGIN_SECONDS)
            await pipe.execute()
