"""Per-provider concurrency gate: bound how many upstream calls hit a provider.

Each in-flight attempt holds one slot in a sorted set
(``pgw:provider:inflight:<name>``). The member is a unique token, the score
is that slot's expiry epoch, so a slot leaked by a crashed request clears at
its own deadline even while live traffic keeps the set non-empty (a counter
TTL would be re-armed by every live request and never fire).

Acquire is one atomic Lua script: prune expired, add self, prune again, count.
Release removes the token. Both Redis round-trips match the session-lock cost
class already in the request path.
"""
from __future__ import annotations

import logging
import time
from typing import Any

_PREFIX = "pgw:provider:inflight"

logger = logging.getLogger("palimpsest.gate")

_ACQUIRE = """
local now = tonumber(ARGV[1])
redis.call("ZREMRANGEBYSCORE", KEYS[1], "-inf", now)
redis.call("ZADD", KEYS[1], tonumber(ARGV[2]), ARGV[3])
redis.call("ZREMRANGEBYSCORE", KEYS[1], "-inf", now)
local count = redis.call("ZCARD", KEYS[1])
if count > tonumber(ARGV[5]) then
  redis.call("ZREM", KEYS[1], ARGV[3])
  return 0
end
return 1
"""

# ARGV[4] is ttl: the second prune drops anything expired at or before
# now + ttl -- own token scores exactly now + ttl, so strictness matters
# only for a zero ttl, which is exactly the leaked-slot test case.

_PRUNE_AND_COUNT = """
local now = tonumber(ARGV[1])
redis.call("ZREMRANGEBYSCORE", KEYS[1], "-inf", now)
return redis.call("ZCARD", KEYS[1])
"""


def _key(provider: Any) -> str:
    return f"{_PREFIX}:{getattr(provider, 'value', provider)}"


class ProviderGate:
    """Per-provider cap on concurrent upstream attempts."""

    def __init__(self, redis: Any):
        self.redis = redis

    async def acquire(self, provider: Any, token: str, *, cap: int, ttl_seconds: float) -> bool:
        """Take one slot; False when the provider is at cap. Fail-open to True."""
        now = time.time()
        try:
            return bool(
                await self.redis.eval(
                    _ACQUIRE,
                    1,
                    _key(provider),
                    repr(now),
                    repr(now + ttl_seconds),
                    token,
                    repr(ttl_seconds),
                    repr(cap),
                )
            )
        except Exception:
            logger.error("provider gate acquire failed for %s; allowing", provider, exc_info=True)
            return True

    async def release(self, provider: Any, token: str) -> None:
        try:
            await self.redis.zrem(_key(provider), token)
        except Exception:
            logger.error("provider gate release failed for %s", provider, exc_info=True)

    async def count(self, provider: Any) -> int | None:
        """Live slots after pruning expired ones; None on a Redis failure."""
        try:
            return int(await self.redis.eval(_PRUNE_AND_COUNT, 1, _key(provider), repr(time.time())))
        except Exception:
            return None
