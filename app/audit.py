"""Operator audit trail: who did what, to what, and when.

A bounded newest-first list. Best-effort: a write failure is logged and never
changes the outcome of the action being audited. Never records key material.
"""
from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger("palimpsest.audit")

_KEY = "pgw:audit"
_MAX = 5000

# The change feed: one small entry per audited action, read by the dashboard to
# refresh what another operator (or another tab) just changed. A capped stream,
# so a reader holds a cursor and gets only what is new.
CHANGES_STREAM = "pgw:ops:changes"
CHANGES_MAX = 1000


async def audit(
    redis: Any,
    operator_id: str,
    action: str,
    target: str | None = None,
    detail: dict[str, Any] | None = None,
) -> None:
    """Append one audit record. Never raises."""
    record = {
        "ts": datetime.now(UTC).isoformat(),
        "operator_id": operator_id,
        "action": action,
        "target": target,
        "detail": detail or {},
    }
    try:
        async with redis.pipeline(transaction=False) as pipe:
            pipe.lpush(_KEY, json.dumps(record, default=str))
            pipe.ltrim(_KEY, 0, _MAX - 1)
            await pipe.execute()
    except Exception:
        logger.error("audit write failed for %s", action, exc_info=True)
    await _announce(redis, action, target, record["ts"])


async def _announce(redis: Any, action: str, target: str | None, ts: str) -> None:
    """Add the change to the feed. Never raises: the action already happened."""
    try:
        await redis.xadd(
            CHANGES_STREAM,
            {"action": action, "target": target or "", "ts": ts},
            maxlen=CHANGES_MAX,
            approximate=True,
        )
    except Exception:
        logger.warning("change feed write failed for %s", action, exc_info=True)


async def recent_audit(redis: Any, limit: int, action: str | None = None) -> list[dict[str, Any]]:
    """Newest first; ``action`` filters by prefix (``account`` matches ``account.disable``)."""
    raw = await redis.lrange(_KEY, 0, _MAX - 1)
    out: list[dict[str, Any]] = []
    for item in raw:
        try:
            record = json.loads(item.decode() if isinstance(item, bytes) else item)
        except ValueError:
            continue
        if action and not str(record.get("action", "")).startswith(action):
            continue
        out.append(record)
        if len(out) >= limit:
            break
    return out
