"""Ops health view: pool, providers, breakers, gate, sessions, request mix.

Reads only aggregates and per-key state (labels and hints, never key material).
Every section degrades to ``None`` on a Redis failure, never a 500.
"""
from __future__ import annotations

import logging
import time
from typing import Annotated

from fastapi import APIRouter, Depends
from fastapi.responses import PlainTextResponse

from app.api.deps import get_store
from app.api.operator_deps import get_current_operator
from app.config import get_settings
from app.pool.models import Provider
from app.pool.registry import PoolRegistry
from app.router.breaker import ProviderBreaker
from app.router.provider_gate import ProviderGate
from app.session.store import SessionStore
from app.settlement.read import utilization_view
from app.store.redis_store import RedisStore
from app.usage.store import UsageStore, dropped_count

logger = logging.getLogger("palimpsest.ops")

router = APIRouter(tags=["operator"])

_SUCCESS_OUTCOMES = {"success", "success_persist_failed", "stream_interrupted"}

# Counting live sessions SCANs the whole keyspace. A Prometheus scraper (and
# every open dashboard) hits this view every few seconds, so the count is
# reused for this long. The client is held, not its id, so the cache cannot be
# mistaken for another client's.
_SESSION_COUNT_TTL_SECONDS = 30.0
_session_count_cache: tuple[object, float, int] | None = None


async def _live_session_count(redis) -> int:
    """``SessionStore.live_session_count``, cached ``_SESSION_COUNT_TTL_SECONDS``."""
    global _session_count_cache
    now = time.monotonic()
    cached = _session_count_cache
    if cached is not None and cached[0] is redis and now - cached[1] < _SESSION_COUNT_TTL_SECONDS:
        return cached[2]
    count = await SessionStore(redis).live_session_count()
    _session_count_cache = (redis, now, count)
    return count


async def build_overview(redis) -> dict:
    settings = get_settings()
    try:
        pool_view = await utilization_view(redis=redis)
    except Exception:
        logger.exception("ops overview: utilization unavailable")
        pool_view = None
    pool = None
    if pool_view is not None:
        keys = pool_view.get("keys", [])
        active = sum(1 for k in keys if k.get("state") == "active")
        pool = {"active": active, "total": len(keys), "keys": keys}

    providers = []
    try:
        registry = PoolRegistry(redis)
        records = await registry.list()
    except Exception:
        logger.exception("ops overview: pool listing unavailable")
        records = []
    by_provider: dict[str, dict[str, int]] = {}
    for record in records:
        bucket = by_provider.setdefault(
            record.provider.value,
            {"active": 0, "exhausted": 0, "cooldown": 0, "suspended": 0},
        )
        bucket[record.state.value] = bucket.get(record.state.value, 0) + 1
    breaker = ProviderBreaker(redis)
    gate = ProviderGate(redis)
    for provider in Provider:
        name = provider.value
        state = await breaker.breaker_state(name)
        providers.append(
            {
                "provider": name,
                "keys_by_state": by_provider.get(
                    name, {"active": 0, "exhausted": 0, "cooldown": 0, "suspended": 0}
                ),
                "inflight": await gate.count(name),
                "cap": settings.provider_max_concurrent,
                "breaker": state,
            }
        )

    sessions = None
    try:
        sessions = {"inflight": await _live_session_count(redis)}
    except Exception:
        logger.exception("ops overview: session count unavailable")

    requests = {"success": 0, "error": 0, "rate_limited": 0}
    try:
        recent = await UsageStore(redis).recent(100)
        for record in recent:
            if record.get("status_code") == 429:
                requests["rate_limited"] += 1
            elif record.get("outcome") in _SUCCESS_OUTCOMES:
                requests["success"] += 1
            else:
                requests["error"] += 1
    except Exception:
        logger.exception("ops overview: request mix unavailable")
        requests = {"success": None, "error": None, "rate_limited": None}

    return {"pool": pool, "providers": providers, "sessions": sessions, "requests": requests}


@router.get("/ops/overview")
async def ops_overview(
    store: Annotated[RedisStore, Depends(get_store)],
    operator: Annotated[dict, Depends(get_current_operator)],
) -> dict:
    """Aggregated ops health; each section is null when its source is down."""
    return await build_overview(store.redis)


@router.get("/metrics", include_in_schema=False)
async def metrics(
    store: Annotated[RedisStore, Depends(get_store)],
    operator: Annotated[dict, Depends(get_current_operator)],
) -> PlainTextResponse:
    """Prometheus text format; authenticate the scraper with an operator Bearer token."""
    redis = store.redis
    overview = await build_overview(redis)
    lines: list[str] = []

    def metric(name: str, help_text: str, mtype: str, samples: list[tuple[dict, float]]) -> None:
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} {mtype}")
        for labels, value in samples:
            label_str = ",".join(f'{k}="{v}"' for k, v in labels.items())
            lines.append(f"{name}{{{label_str}}} {value}")

    req = overview.get("requests") or {}
    metric(
        "pgw_requests_total",
        "Requests in the recent window by outcome.",
        "counter",
        [
            ({"outcome": "success"}, req.get("success") or 0),
            ({"outcome": "error"}, req.get("error") or 0),
            ({"outcome": "rate_limited"}, req.get("rate_limited") or 0),
        ],
    )
    metric(
        "pgw_provider_inflight",
        "Current in-flight upstream attempts per provider.",
        "gauge",
        [( {"provider": p["provider"]}, p["inflight"] or 0) for p in overview["providers"]],
    )
    keys = (overview.get("pool") or {}).get("keys", [])
    by_state: dict[str, int] = {}
    for key in keys:
        by_state[key.get("state")] = by_state.get(key.get("state"), 0) + 1
    metric(
        "pgw_pool_keys",
        "Pool keys by state.",
        "gauge",
        [({"state": state}, count) for state, count in sorted(by_state.items())],
    )
    sessions = overview.get("sessions") or {}
    metric(
        "pgw_sessions_inflight",
        "Live sessions.",
        "gauge",
        [({}, sessions.get("inflight") or 0)],
    )
    metric(
        "pgw_usage_records_dropped_total",
        "Bookkeeping records dropped because too many writes were in flight (this instance).",
        "counter",
        [({}, dropped_count())],
    )
    return PlainTextResponse("\n".join(lines) + "\n", media_type="text/plain; version=0.0.4")
