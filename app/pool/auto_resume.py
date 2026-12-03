"""Bring back keys the gateway suspended, once the provider accepts them again.

A 401/403 suspends a key (``last_modified_by = gateway:auth_rejected``) and,
before this loop, it stayed out until an operator clicked Resume, even when the
refusal was a provider hiccup or the operator fixed the account on the
provider's side. Every ``auto_resume_interval_seconds`` this loop sends each
such key one tiny test request (the dashboard's Test) and resumes it when it
answers. Keys an operator suspended are never touched.

With several gateway instances a short Redis lock lets only one of them run
each round, so a key is tested once per interval, not once per instance.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from app.audit import audit
from app.config import get_settings
from app.pool.models import KeyState
from app.pool.probe import probe_key
from app.pool.registry import KeyNotFoundError, PoolRegistry

logger = logging.getLogger("palimpsest.auto_resume")

GATEWAY_SUSPENDER = "gateway:auth_rejected"
AUTO_RESUME_OPERATOR = "gateway:auto_resume"
_ROUND_LOCK = "pgw:pool:auto_resume:lock"


async def resume_round(redis: Any) -> list[str]:
    """Test every gateway-suspended key once; the ids that were resumed."""
    registry = PoolRegistry(redis)
    resumed: list[str] = []
    for record in await registry.list():
        if record.state != KeyState.SUSPENDED or record.last_modified_by != GATEWAY_SUSPENDER:
            continue
        if not record.models:
            continue
        try:
            outcome = await probe_key(registry, record.id, record.models[0])
        except (KeyNotFoundError, ValueError):
            continue
        except Exception:
            logger.warning("auto-resume test failed to run", exc_info=True)
            continue
        if not outcome.get("ok"):
            logger.info(
                "suspended key still refused key=%s verdict=%s", record.id, outcome.get("verdict")
            )
            continue
        try:
            await registry.resume(record.id, operator_id=AUTO_RESUME_OPERATOR)
        except KeyNotFoundError:
            continue
        resumed.append(record.id)
        logger.warning("key accepted again, resumed key=%s", record.id)
        await audit(
            redis, AUTO_RESUME_OPERATOR, "pool_key.auto_resume", record.id,
            {"model": record.models[0], "latency_ms": outcome.get("latency_ms")},
        )
    return resumed


async def auto_resume_loop(redis: Any) -> None:
    """Run ``resume_round`` every interval while enabled; never raises."""
    while True:
        settings = get_settings()
        interval = max(30, int(settings.auto_resume_interval_seconds))
        try:
            await asyncio.sleep(interval)
            if not get_settings().auto_resume_suspended:
                continue
            # One instance per round: the lock lives a little less than a round.
            if not await redis.set(_ROUND_LOCK, "1", nx=True, ex=max(1, interval - 5)):
                continue
            await resume_round(redis)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("auto-resume round failed", exc_info=True)
