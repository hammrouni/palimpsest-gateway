"""Per-account, per-model token usage and a capped list of recent requests.

Operator-only metadata: ids, provider and model names, counts and timings.
Never message content or key material.

Layout in Redis:

* ``usage:day:<YYYYMMDD>`` is one hash per UTC day. Each field is
  ``<account_id>|<provider>|<model>|<metric>`` with metric one of ``req`` (served
  requests), ``ok`` (completed cleanly), ``pt`` / ``ct`` (prompt / completion
  tokens) and ``nu`` (requests whose provider reported no usage). The hash
  has no TTL (Redis would evict it under memory pressure); the day past
  ``usage_retention_days`` is deleted instead.
* ``usage:recent`` is a list of JSON records, newest first, trimmed to
  ``usage_recent_max``.

Only requests a provider actually served feed the day hashes, so the model
string is one the pool vets and a client cannot grow the hash with arbitrary
names. The recent list takes every outcome but is length-capped and truncates
the model string.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Coroutine
from datetime import UTC, datetime, timedelta
from typing import Any

from app.config import get_settings
from app.usage.stats import THROTTLED_OUTCOMES, StatsStore, stale_day_stamps

logger = logging.getLogger("palimpsest.usage")

# One hash per UTC day; fields are ``account|provider|model|metric``.
_DAY_KEY = "usage:day:{day}"
_UNKNOWN = "unknown"
_RECENT_KEY = "usage:recent"
_MODEL_MAX = 64
_MAX_RANGE_DAYS = 366

# Outcomes where a provider served the request, so the model string is trusted.
SERVED_OUTCOMES = frozenset({"success", "success_persist_failed", "stream_interrupted"})
_CLEAN_OUTCOMES = frozenset({"success", "success_persist_failed"})

# A throttled client that retries inside its Retry-After window is one event, not
# one per retry: the first refusal sets this marker, later ones only count as
# repeats. The marker never outlives the window, and is capped so a long wait
# (a daily cap) still shows up again from time to time.
_THROTTLE_MARK = "usage:throttled:{account}:{model}"
_THROTTLE_MARK_DEFAULT_S = 60
_THROTTLE_MARK_MAX_S = 900

_pending: set[asyncio.Task] = set()
# Records dropped because ``usage_max_pending`` writes were already in flight.
_dropped = 0


def dropped_count() -> int:
    """How many bookkeeping records were dropped at the in-flight cap (this process)."""
    return _dropped


def track(coro: Coroutine[Any, Any, Any]) -> None:
    """Run a bookkeeping coroutine without delaying or failing the request.

    The task is held in a set so it is not garbage-collected mid-flight, and any
    error is logged and dropped: statistics must never change a client outcome.
    When Redis is slow these writes pile up faster than they finish; past
    ``usage_max_pending`` in flight a new one is dropped (and counted) rather
    than growing memory and the connection-pool queue without bound.
    """
    global _dropped
    if len(_pending) >= get_settings().usage_max_pending:
        coro.close()
        _dropped += 1
        logger.debug("usage record dropped: %d writes already in flight", len(_pending))
        return

    async def guarded() -> None:
        try:
            await coro
        except Exception:
            logger.error("usage recording failed", exc_info=True)

    try:
        task = asyncio.get_running_loop().create_task(guarded())
    except RuntimeError:
        coro.close()
        return
    _pending.add(task)
    task.add_done_callback(_pending.discard)


async def drain() -> None:
    """Wait for this event loop's in-flight recording tasks.

    Tasks left behind by a closed loop can never finish, so they are dropped
    rather than awaited.
    """
    loop = asyncio.get_running_loop()
    _pending.difference_update({t for t in _pending if t.get_loop().is_closed()})
    while True:
        tasks = [t for t in _pending if t.get_loop() is loop and not t.done()]
        if not tasks:
            return
        await asyncio.gather(*tasks, return_exceptions=True)


def _day(moment: datetime) -> str:
    return moment.strftime("%Y%m%d")


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


class UsageStore:
    def __init__(self, redis: Any) -> None:
        self.redis = redis

    async def record_request(
        self,
        *,
        request_id: str,
        account_id: str,
        session_id: str | None,
        model: str,
        status_code: int,
        outcome: str,
        latency_ms: int,
        stream: bool,
        attempts: int,
        prompt_tokens: int | None,
        completion_tokens: int | None,
        failures: list[dict[str, Any]] | None = None,
        provider: str | None = None,
        key_id: str | None = None,
        ttft_ms: int | None = None,
        retry_after_s: int | None = None,
        now: datetime | None = None,
    ) -> None:
        """Append one recent-request record and, if served, bump the day counters.

        A throttled outcome (see ``THROTTLED_OUTCOMES``) repeated by the same
        account for the same model within ``retry_after_s`` is only counted as a
        repeat: no recent-request entry, no request or error count.
        """
        settings = get_settings()
        now = now or datetime.now(UTC)
        model = model[:_MODEL_MAX]
        if outcome in THROTTLED_OUTCOMES:
            ttl = retry_after_s if retry_after_s and retry_after_s > 0 else _THROTTLE_MARK_DEFAULT_S
            # Hash the model: a client rotating names must not mint one Redis
            # key per name on an instance that has no maxmemory.
            model_tag = hashlib.sha1(model.encode()).hexdigest()[:16]
            marker = _THROTTLE_MARK.format(account=account_id, model=model_tag)
            first = await self.redis.set(marker, "1", nx=True, ex=min(ttl, _THROTTLE_MARK_MAX_S))
            if not first:
                await StatsStore(self.redis).record_repeat(account_id=account_id, now=now)
                return
        known = prompt_tokens is not None and completion_tokens is not None
        record = {
            "timestamp": now.isoformat(),
            "request_id": request_id,
            "account_id": account_id,
            "session_id": session_id,
            "model": model,
            "provider": provider or None,
            # The pool key that served it (an id, never key material), so the
            # operator views can link the request to its key.
            "key_id": key_id or None,
            "status_code": status_code,
            "outcome": outcome,
            "latency_ms": latency_ms,
            "stream": stream,
            "attempts": attempts,
            # One entry per failed provider try: HTTP status and how the gateway
            # classified it. Never the provider's message or any key.
            "failures": [{k: v for k, v in f.items() if k != "key_id"} for f in failures or []],
            "ttft_ms": ttft_ms,
            "prompt_tokens": prompt_tokens if known else None,
            "completion_tokens": completion_tokens if known else None,
        }
        async with self.redis.pipeline(transaction=False) as pipe:
            pipe.lpush(_RECENT_KEY, json.dumps(record))
            pipe.ltrim(_RECENT_KEY, 0, settings.usage_recent_max - 1)
            if outcome in SERVED_OUTCOMES:
                key = _DAY_KEY.format(day=_day(now))
                prefix = f"{account_id}|{provider or _UNKNOWN}|{model}|"
                pipe.hincrby(key, prefix + "req", 1)
                if outcome in _CLEAN_OUTCOMES:
                    pipe.hincrby(key, prefix + "ok", 1)
                if known:
                    pipe.hincrby(key, prefix + "pt", int(prompt_tokens))
                    pipe.hincrby(key, prefix + "ct", int(completion_tokens))
                else:
                    pipe.hincrby(key, prefix + "nu", 1)
                pipe.persist(key)
                pipe.delete(
                    *(
                        _DAY_KEY.format(day=stamp)
                        for stamp in stale_day_stamps(now, settings.usage_retention_days)
                    )
                )
            await pipe.execute()
        # Aggregate analytics (latency, errors, per-key, hourly) take every outcome.
        await StatsStore(self.redis).record(
            account_id=account_id,
            provider=provider,
            model=model,
            key_id=key_id,
            status_code=status_code,
            outcome=outcome,
            latency_ms=latency_ms,
            attempts=attempts,
            prompt_tokens=prompt_tokens if known else None,
            completion_tokens=completion_tokens if known else None,
            failures=failures,
            served=outcome in SERVED_OUTCOMES,
            clean=outcome in _CLEAN_OUTCOMES,
            ttft_ms=ttft_ms,
            now=now,
        )

    async def usage(
        self, days: int, now: datetime | None = None, *, detail: bool = False
    ) -> dict[str, Any]:
        """Token usage over the last ``days`` UTC days (today included).

        Returns per-account-per-model ``rows`` plus per-day totals in ``daily``.
        """
        days = max(1, min(days, _MAX_RANGE_DAYS))
        today = (now or datetime.now(UTC)).replace(hour=0, minute=0, second=0, microsecond=0)
        day_list = [today - timedelta(days=offset) for offset in range(days)]

        async with self.redis.pipeline(transaction=False) as pipe:
            for moment in day_list:
                pipe.hgetall(_DAY_KEY.format(day=_day(moment)))
            hashes = await pipe.execute()

        rows: dict[tuple[str, str, str], dict[str, int]] = {}
        daily: list[dict[str, Any]] = []
        # Per-day rows by account, provider and model; only when asked (cost views).
        daily_rows: dict[tuple[str, str, str, str], dict[str, int]] = {}
        for index, moment in enumerate(day_list):
            totals = {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0}
            for field, value in (hashes[index] or {}).items():
                # Model strings may contain '|': take the account and provider
                # from the left and the metric from the right.
                account_id, _, rest = _text(field).partition("|")
                middle, _, metric = rest.rpartition("|")
                provider, _, model = middle.partition("|")
                row = rows.setdefault(
                    (account_id, provider, model),
                    {
                        "requests": 0,
                        "ok": 0,
                        "prompt_tokens": 0,
                        "completion_tokens": 0,
                        "requests_without_usage": 0,
                    },
                )
                try:
                    count = int(value)
                except (TypeError, ValueError):
                    continue
                if detail and metric in ("req", "pt", "ct"):
                    cell = daily_rows.setdefault(
                        (moment.date().isoformat(), account_id, provider, model),
                        {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0},
                    )
                    cell[{"req": "requests", "pt": "prompt_tokens", "ct": "completion_tokens"}[metric]] += count
                if metric == "req":
                    row["requests"] += count
                    totals["requests"] += count
                elif metric == "ok":
                    row["ok"] += count
                elif metric == "pt":
                    row["prompt_tokens"] += count
                    totals["prompt_tokens"] += count
                elif metric == "ct":
                    row["completion_tokens"] += count
                    totals["completion_tokens"] += count
                elif metric == "nu":
                    row["requests_without_usage"] += count
            daily.append({"day": moment.date().isoformat(), **totals})

        out_rows = [
            {
                "account_id": account_id,
                "provider": provider,
                "model": model,
                **row,
                "total_tokens": row["prompt_tokens"] + row["completion_tokens"],
            }
            for (account_id, provider, model), row in rows.items()
        ]
        out_rows.sort(key=lambda r: r["total_tokens"], reverse=True)
        daily.reverse()  # oldest first, for charting
        result = {
            "days": days,
            "since": day_list[-1].date().isoformat(),
            "rows": out_rows,
            "daily": daily,
        }
        if detail:
            result["daily_rows"] = [
                {"day": d, "account_id": a, "provider": p, "model": m, **v}
                for (d, a, p, m), v in sorted(daily_rows.items())
            ]
        return result

    async def recent(self, limit: int, account_id: str | None = None) -> list[dict[str, Any]]:
        """Most recent requests first; optionally only one account's."""
        limit = max(1, limit)
        settings = get_settings()
        raw = await self.redis.lrange(_RECENT_KEY, 0, settings.usage_recent_max - 1)
        out: list[dict[str, Any]] = []
        for item in raw:
            try:
                record = json.loads(_text(item))
            except ValueError:
                continue
            if account_id and record.get("account_id") != account_id:
                continue
            out.append(record)
            if len(out) >= limit:
                break
        return out

    async def recent_filtered(
        self,
        *,
        outcome: str | None = None,
        provider: str | None = None,
        account_id: str | None = None,
        since: datetime | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        """Recent requests matching every given filter, newest first.

        ``total`` counts all matches inside the retained window; ``entries`` is
        capped at ``limit``. Records carry no key ids or message content.
        """
        limit = max(1, limit)
        raw = await self.redis.lrange(_RECENT_KEY, 0, get_settings().usage_recent_max - 1)
        total = 0
        entries: list[dict[str, Any]] = []
        for item in raw:
            try:
                record = json.loads(_text(item))
            except ValueError:
                continue
            if outcome and record.get("outcome") != outcome:
                continue
            if provider and record.get("provider") != provider:
                continue
            if account_id and record.get("account_id") != account_id:
                continue
            if since is not None:
                try:
                    when = datetime.fromisoformat(record.get("timestamp", ""))
                except ValueError:
                    continue
                if when.tzinfo is None:
                    when = when.replace(tzinfo=UTC)
                if when < since:
                    continue
            total += 1
            if len(entries) < limit:
                entries.append(record)
        return {"object": "list", "total": total, "entries": entries}
