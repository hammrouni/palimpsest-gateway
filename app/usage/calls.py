"""Call history: one compact record per finished request.

Operator-only metadata: account, key, provider and model ids, status codes,
token counts and timings, plus every key and model the request tried in order.
Never message content or key material.

``usage:calls`` is a list of JSON records, newest first, kept for
``calls_retention_days`` (and at most ``calls_max`` records). It is written for
every request, whether or not the Live Flow page is open, so the page can show a long
history and, from the chain of attempts, which key served which model.
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
from typing import Any

from app.config import get_settings
from app.usage.stats import THROTTLED_OUTCOMES

logger = logging.getLogger("palimpsest.calls")

_CALLS = "usage:calls"
# A refusal before any provider was reached, repeated by the same client for the same
# model, is kept once per window: a client retrying in a loop would otherwise push
# every real call out of the capped list.
_REFUSED_MARK = "usage:calls:refused:{account}:{requested}:{outcome}"
_REFUSED_WINDOW_S = 30
# Expired records dropped per write: the tail empties as fast as it fills.
_EXPIRE_BATCH = 20
_PAGE = 500
_SCAN_MAX = 20000


async def record(redis: Any, call: dict[str, Any]) -> None:
    """Add one finished request to the history."""
    if not call.get("attempts") and call.get("outcome") in THROTTLED_OUTCOMES:
        # Hash the client-supplied name: rotating model strings must not create
        # unbounded marker keys.
        requested = hashlib.sha1(
            str(call.get("requested")).encode()
        ).hexdigest()[:16]
        mark = _REFUSED_MARK.format(
            account=call.get("account_id"), requested=requested, outcome=call["outcome"]
        )
        if not await redis.set(mark, "1", nx=True, ex=_REFUSED_WINDOW_S):
            return
    settings = get_settings()
    pipe = redis.pipeline(transaction=False)
    pipe.lpush(_CALLS, json.dumps(call, default=str))
    pipe.ltrim(_CALLS, 0, settings.calls_max - 1)
    pipe.lindex(_CALLS, -1)
    oldest = (await pipe.execute())[-1]
    await _drop_expired(redis, oldest, settings.calls_retention_days)


async def _drop_expired(redis: Any, oldest: Any, retention_days: int) -> None:
    """Pop records older than the retention window off the tail (a few per call)."""
    cutoff = int((time.time() - retention_days * 86400) * 1000)
    for _ in range(_EXPIRE_BATCH):
        try:
            stamp = json.loads(oldest.decode() if isinstance(oldest, bytes) else oldest).get("t1")
        except (ValueError, AttributeError, TypeError):
            stamp = None
        if stamp is None or stamp >= cutoff:
            return
        await redis.rpop(_CALLS)
        oldest = await redis.lindex(_CALLS, -1)
        if oldest is None:
            return


async def recent(redis: Any, limit: int, account_id: str | None = None) -> list[dict[str, Any]]:
    """The newest ``limit`` calls, newest first, optionally one account's."""
    calls: list[dict[str, Any]] = []
    start = 0
    while len(calls) < limit and start < _SCAN_MAX:
        raw = await redis.lrange(_CALLS, start, start + _PAGE - 1)
        if not raw:
            break
        start += _PAGE
        for item in raw:
            try:
                call = json.loads(item.decode() if isinstance(item, bytes) else item)
            except ValueError:
                continue
            if account_id and call.get("account_id") != account_id:
                continue
            calls.append(call)
            if len(calls) >= limit:
                break
    return calls
