"""Quality scores an operator sets from the dashboard, kept in Redis.

A score set here is the model's starting quality: it replaces the built-in table
value (and the ``SUPERMODE_QUALITY`` environment value) for that exact model, and
takes effect on the next request with no restart. The automatic part keeps
running on top of it: the penalty for failures, throttles and refused requests
(``app.router.learning``) is still subtracted, so a pinned model that starts
failing falls in the ranking by itself.
"""
from __future__ import annotations

import logging
from typing import Any

from app.config import get_settings

logger = logging.getLogger("palimpsest.supermode")

_KEY = "pgw:supermode:quality"
QUALITY_MIN = 0
QUALITY_MAX = 100


async def stored_scores(redis: Any) -> dict[str, int]:
    """Scores set from the dashboard. A Redis fault reads as none, never fails a request."""
    try:
        raw = await redis.hgetall(_KEY)
    except Exception:  # noqa: BLE001 - ranking must not depend on this
        logger.warning("could not read supermode scores", exc_info=True)
        return {}
    scores: dict[str, int] = {}
    for model, value in raw.items():
        try:
            scores[model.decode() if isinstance(model, bytes) else model] = int(value)
        except (TypeError, ValueError):
            continue
    return scores


async def effective_scores(redis: Any) -> dict[str, int]:
    """Environment scores with the dashboard's laid over them: the dashboard wins."""
    return {**get_settings().supermode_quality, **await stored_scores(redis)}


async def set_score(redis: Any, model: str, quality: int) -> None:
    await redis.hset(_KEY, model, int(quality))


async def clear_score(redis: Any, model: str) -> bool:
    return bool(await redis.hdel(_KEY, model))
