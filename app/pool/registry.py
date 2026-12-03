"""Provider Key Pool registry: key CRUD, key state, routable reads, decryption.

The only writer of ``pgw:pool:keys*`` and ``pgw:pool:state:*``. Settlement owns
the per-key used counters; ``app.pool.events`` owns the failover-event list.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import time as clock
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from redis.asyncio import Redis

from app.config import get_settings
from app.core.ids import new_id
from app.pool.limits import clear_observed
from app.pool.models import (
    BASE_URL_PROVIDERS,
    DEFAULT_PRIORITY,
    DEFAULT_WEIGHT,
    KeyCreate,
    KeyRecord,
    KeyState,
    KeyStateView,
    KeyUpdate,
    Provider,
)
from app.pool.tokens import carry_over, counter_pattern
from app.security.secrets import get_secrets_manager

_KEYS_SET = "pgw:pool:keys"

# Key ids are generated UUIDs; anything else could address another key type.
_KEY_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")

# HSET only if the hash still exists, so a write racing remove() can never
# resurrect a deleted record as a partial hash.
_CONDITIONAL_HSET_LUA = """
if redis.call('EXISTS', KEYS[1]) == 1 then
  redis.call('HSET', KEYS[1], unpack(ARGV))
  return 1
end
return 0
"""


def _record_key(key_id: str) -> str:
    return f"pgw:pool:keys:{key_id}"


def _digest_key(key_digest: str) -> str:
    return f"pgw:pool:keys:by_digest:{key_digest}"


def _state_key(key_id: str) -> str:
    return f"pgw:pool:state:{key_id}"


# SCAN walks the whole keyspace; a large COUNT keeps the round trips few. Only
# key edits and removals scan, never the request path or the dashboard views.
_SCAN_COUNT = 1000

# One request reads the pool several times (selection, failover, learning).
# A very short in-process snapshot removes that duplication; every write
# invalidates it, so operators never wait for the TTL to see an edit.
_LIST_CACHE_ATTR = "_pgw_pool_list_cache"

# Atomic "mark, unless a longer exclusion is already running": PTTL is the
# remaining life of the existing marker, so a short cooldown can never replace
# an exhaustion that lasts until the quota resets.
_MARK_IF_LONGER_LUA = """
local remaining = redis.call('PTTL', KEYS[1])
if remaining > tonumber(ARGV[1]) then
  return 0
end
redis.call('HSET', KEYS[1], 'state', ARGV[2], 'until', ARGV[3], 'since', ARGV[4])
if ARGV[5] ~= '' then
  redis.call('HSET', KEYS[1], 'reason', ARGV[5])
end
redis.call('PEXPIRE', KEYS[1], ARGV[1])
return 1
"""


def _streak_key(key_id: str) -> str:
    """Consecutive failures per model of one key: ``{model: count}``."""
    return f"pgw:pool:streak:{key_id}"


# A streak nobody touched for a day is stale: the key has been idle, not failing.
_STREAK_TTL_SECONDS = 86400


def _int_field(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _model_state_key(key_id: str, model: str) -> str:
    """Cooldown marker for one model on one key (the key stays routable for others)."""
    return f"{_state_key(key_id)}:model:{model}"


def _decode_dict(data: dict[Any, Any]) -> dict[str, Any]:
    """Decode a Redis hash response (handles bytes from fakeredis)."""
    if not data:
        return {}
    return {
        (k.decode() if isinstance(k, bytes) else k): (
            v.decode() if isinstance(v, bytes) else v
        )
        for k, v in data.items()
    }


def _decode_members(members: Any) -> list[str]:
    return [m.decode() if isinstance(m, bytes) else m for m in members]


def _as_aware_utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _next_utc_midnight(now: datetime) -> datetime:
    return datetime.combine(now.date() + timedelta(days=1), time.min, tzinfo=UTC)


# A provider's daily reset zone when it is not UTC. Empty: observed provider
# 429s count down to midnight UTC.
_RESET_ZONE: dict[Provider, str] = {}


def _next_midnight(now: datetime, zone_name: str | None) -> datetime:
    """The next midnight in ``zone_name`` (UTC if unknown or unavailable), as UTC."""
    if zone_name:
        try:
            zone = ZoneInfo(zone_name)
        except ZoneInfoNotFoundError:
            zone = None
        if zone is not None:
            local = now.astimezone(zone)
            tomorrow = (local + timedelta(days=1)).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            return tomorrow.astimezone(UTC)
    return _next_utc_midnight(now)


def _key_hint(raw_key: str) -> str:
    """Operator-facing hint that never reveals the whole key.

    Short keys show only their first character.
    """
    if len(raw_key) <= 7:
        return f"{raw_key[:1]}…"
    return f"{raw_key[:3]}…{raw_key[-4:]}"


class KeyNotFoundError(Exception):
    """Raised when a key_id has no registry record (removed or never existed)."""


class DuplicateKeyError(Exception):
    """Raised on add when the same key material is already in the pool.

    ``existing`` is the record already holding it (None if it vanished meanwhile),
    so the caller can tell the operator where to find it.
    """

    def __init__(self, digest: str, existing: KeyRecord | None = None):
        self.existing = existing
        super().__init__(digest)


def _require_valid_id(key_id: str) -> None:
    if not isinstance(key_id, str) or not _KEY_ID.fullmatch(key_id):
        raise KeyNotFoundError(key_id)


class PoolRegistry:
    """CRUD, state changes and reads for the Provider Key Pool."""

    def __init__(self, redis: Redis):
        self.redis = redis
        self.secrets = get_secrets_manager()
        self._mark_script = redis.register_script(_MARK_IF_LONGER_LUA)

    # -- cache ------------------------------------------------------------

    def _invalidate_list_cache(self) -> None:
        """Drop this client's cached key list after any registry write."""
        setattr(self.redis, _LIST_CACHE_ATTR, None)

    # -- CRUD ------------------------------------------------------------

    async def create(self, data: KeyCreate, operator_id: str | None = None) -> KeyRecord:
        """Add a Provider Key. Raises ``DuplicateKeyError`` for repeated material.

        The digest slot is claimed with ``SET NX`` before the record is written,
        so concurrent adds of the same key cannot both commit.
        """
        digest = hashlib.sha256(data.key.encode()).hexdigest()

        key_id = new_id()
        now = datetime.now(UTC)
        reset_at = (
            _as_aware_utc(data.reset_at)
            if data.reset_at
            else _next_midnight(now, _RESET_ZONE.get(data.provider))
        )

        claimed = await self.redis.set(_digest_key(digest), key_id, nx=True)
        if not claimed:
            holder = await self.redis.get(_digest_key(digest))
            holder = holder.decode() if isinstance(holder, bytes) else holder
            raise DuplicateKeyError(digest, await self.get(holder) if holder else None)

        record = {
            "id": key_id,
            "provider": data.provider.value,
            "models": json.dumps(data.models),
            "key_enc": self.secrets.encrypt(data.key),
            "key_hint": _key_hint(data.key),
            "key_digest": digest,
            "reset_at": reset_at.isoformat(),
            "reset_period_hours": str(data.reset_period_hours),
            "suspended": "0",
            "daily_cap": "" if data.daily_cap is None else str(data.daily_cap),
            "token_cap": "" if data.token_cap is None else str(data.token_cap),
            "label": data.label or "",
            "base_url": data.base_url or "",
            "operator_id": operator_id or "",
            "last_modified_by": operator_id or "",
            "supermode": "1" if data.supermode else "0",
            "priority": str(data.priority),
            "weight": str(data.weight),
            "created_at": now.isoformat(),
            "updated_at": now.isoformat(),
        }

        try:
            pipe = self.redis.pipeline(transaction=True)
            pipe.hset(_record_key(key_id), mapping=record)
            pipe.sadd(_KEYS_SET, key_id)
            await pipe.execute()
        except Exception:
            await self.redis.delete(_digest_key(digest))
            raise
        self._invalidate_list_cache()

        return self._to_key_record(record, KeyState.ACTIVE)

    async def get(self, key_id: str) -> KeyRecord | None:
        """One record with its effective state, or ``None`` if absent or corrupt."""
        try:
            _require_valid_id(key_id)
        except KeyNotFoundError:
            return None
        pipe = self.redis.pipeline(transaction=False)
        pipe.hgetall(_record_key(key_id))
        pipe.hgetall(_state_key(key_id))
        pipe.hgetall(_streak_key(key_id))
        raw_record, raw_marker, raw_streak = await pipe.execute()
        decoded = _decode_dict(raw_record)
        if not decoded:
            return None
        try:
            state = self._resolve_state(decoded, _decode_dict(raw_marker))
            streak = {m: _int_field(n, 0) for m, n in _decode_dict(raw_streak).items()}
            return self._to_key_record(decoded, state, streak)
        except (KeyError, ValueError):
            return None  # corrupt or partial record

    async def list(self) -> list[KeyRecord]:
        """All records with effective state, in one pipelined batch.

        Corrupt or partial records are skipped. The result is cached for
        ``pool_cache_seconds`` (default 1 s) and invalidated by every write, so
        the several reads one request needs become one Redis round trip.
        """
        ttl = get_settings().pool_cache_seconds
        if ttl > 0:
            cached = getattr(self.redis, _LIST_CACHE_ATTR, None)
            if cached is not None:
                cached_at, records = cached
                if clock.monotonic() - cached_at < ttl:
                    return list(records)
        records = await self._list_uncached()
        if ttl > 0:
            setattr(self.redis, _LIST_CACHE_ATTR, (clock.monotonic(), records))
        return records

    async def _list_uncached(self) -> list[KeyRecord]:
        """Read every record and its state marker in one pipelined batch."""
        key_ids = _decode_members(await self.redis.smembers(_KEYS_SET))
        if not key_ids:
            return []

        pipe = self.redis.pipeline(transaction=False)
        for key_id in key_ids:
            pipe.hgetall(_record_key(key_id))
            pipe.hgetall(_state_key(key_id))
            pipe.hgetall(_streak_key(key_id))
        rows = await pipe.execute()

        records: list[KeyRecord] = []
        for i, _key_id in enumerate(key_ids):
            decoded = _decode_dict(rows[3 * i])
            if not decoded:
                continue  # stale index entry
            try:
                state = self._resolve_state(decoded, _decode_dict(rows[3 * i + 1]))
                streak = {
                    model: _int_field(count, 0)
                    for model, count in _decode_dict(rows[3 * i + 2]).items()
                }
                records.append(self._to_key_record(decoded, state, streak))
            except (KeyError, ValueError):
                continue
        return records

    async def update(
        self, key_id: str, data: KeyUpdate, operator_id: str | None = None
    ) -> KeyRecord:
        """Edit a key's settings in place; its state is untouched.

        Token usage carries over to the new window when the schedule changes.
        """
        record = await self._require_record(key_id)
        previous = self._to_key_record(dict(record), KeyState.ACTIVE)
        mapping = {
            "updated_at": datetime.now(UTC).isoformat(),
            "last_modified_by": operator_id or "",
        }
        if "models" in data.model_fields_set:
            mapping["models"] = json.dumps(data.models)
        if "daily_cap" in data.model_fields_set:
            mapping["daily_cap"] = "" if data.daily_cap is None else str(data.daily_cap)
        if "label" in data.model_fields_set:
            mapping["label"] = data.label or ""
        if "base_url" in data.model_fields_set:
            provider = Provider(record["provider"])
            if provider not in BASE_URL_PROVIDERS:
                raise ValueError(f"{provider.value} keys do not take a base_url")
            if (
                data.base_url is None
                and provider == Provider.CUSTOM
                and not get_settings().custom_base_url
            ):
                raise ValueError("a custom provider needs a base_url")
            mapping["base_url"] = data.base_url or ""
        if "reset_at" in data.model_fields_set:
            mapping["reset_at"] = _as_aware_utc(data.reset_at).isoformat()
        if "reset_period_hours" in data.model_fields_set:
            mapping["reset_period_hours"] = str(data.reset_period_hours)
        if "token_cap" in data.model_fields_set:
            mapping["token_cap"] = "" if data.token_cap is None else str(data.token_cap)
        if "supermode" in data.model_fields_set:
            mapping["supermode"] = "1" if data.supermode else "0"
        if "priority" in data.model_fields_set:
            mapping["priority"] = str(data.priority)
        if "weight" in data.model_fields_set:
            mapping["weight"] = str(data.weight)
        if not await self._conditional_hset(_record_key(key_id), mapping):
            raise KeyNotFoundError(key_id)
        self._invalidate_list_cache()
        record.update(mapping)
        if "models" in mapping:
            # A removed model must not linger as "paused" in the operator views.
            await self._forget_model_pauses(key_id, set(data.models or ()))
            if get_settings().share_models_by_provider:
                await self._share_models(key_id, record["provider"], mapping["models"])
        state = await self.effective_state(key_id)
        updated = self._to_key_record(record, state)
        if "reset_at" in mapping or "reset_period_hours" in mapping:
            await carry_over(self.redis, previous, updated)
        return updated

    async def _share_models(self, key_id: str, provider: str, models_json: str) -> None:
        """Copy a saved model list to every other key of the same provider.

        Only with ``share_models_by_provider``: the list edited on one key becomes
        the list of all the provider's keys, so a removal reaches them too.
        """
        for other in await self.list():
            if other.id == key_id or other.provider.value != provider:
                continue
            if await self._conditional_hset(_record_key(other.id), {"models": models_json}):
                self._invalidate_list_cache()
                await self._forget_model_pauses(other.id, set(json.loads(models_json)))

    async def suspend(self, key_id: str, operator_id: str | None = None) -> KeyRecord:
        """Exclude the key from selection at once. Idempotent.

        Independent of any cooldown or exhaustion marker.
        """
        record = await self._require_record(key_id)
        now = datetime.now(UTC).isoformat()
        mapping = {"suspended": "1", "updated_at": now, "last_modified_by": operator_id or ""}
        if not await self._conditional_hset(_record_key(key_id), mapping):
            raise KeyNotFoundError(key_id)  # removed between read and write
        self._invalidate_list_cache()
        record.update(mapping)
        return self._to_key_record(record, KeyState.SUSPENDED)

    async def resume(self, key_id: str, operator_id: str | None = None) -> KeyRecord:
        """Clear the suspension flag only; a running exhaustion marker stays."""
        _require_valid_id(key_id)
        pipe = self.redis.pipeline(transaction=False)
        pipe.hgetall(_record_key(key_id))
        pipe.hgetall(_state_key(key_id))
        raw_record, raw_marker = await pipe.execute()
        decoded = _decode_dict(raw_record)
        if not decoded:
            raise KeyNotFoundError(key_id)
        now = datetime.now(UTC).isoformat()
        mapping = {"suspended": "0", "updated_at": now, "last_modified_by": operator_id or ""}
        if not await self._conditional_hset(_record_key(key_id), mapping):
            raise KeyNotFoundError(key_id)  # removed between read and write
        # A resumed key starts with a clean failure record.
        await self.redis.delete(_streak_key(key_id))
        self._invalidate_list_cache()
        decoded.update(mapping)
        state = self._resolve_state(decoded, _decode_dict(raw_marker))
        return self._to_key_record(decoded, state)

    async def remove(self, key_id: str) -> None:
        """Delete the key with its index, digest, state markers and counters."""
        record = await self._require_record(key_id)
        pipe = self.redis.pipeline(transaction=True)
        pipe.delete(_record_key(key_id))
        pipe.srem(_KEYS_SET, key_id)
        digest = record.get("key_digest")
        if digest:
            pipe.delete(_digest_key(digest))
        pipe.delete(_state_key(key_id))
        pipe.delete(_streak_key(key_id))
        await pipe.execute()
        self._invalidate_list_cache()
        async for marker in self.redis.scan_iter(match=_state_key(key_id) + ":model:*", count=_SCAN_COUNT):
            await self.redis.delete(marker)
        await clear_observed(self.redis, key_id)
        async for counter in self.redis.scan_iter(match=counter_pattern(key_id), count=_SCAN_COUNT):
            await self.redis.delete(counter)

    # -- Reads used by selection, failover and operator views ---------------

    def serving_models(self, records: list[KeyRecord]) -> dict[str, frozenset[str]]:
        """Models each key may serve right now, by key id.

        Per key by default. With ``share_models_by_provider`` a key serves the
        union of its provider's non-suspended keys, so one key's list covers
        them all. The stored ``record.models`` are never changed.
        """
        if not get_settings().share_models_by_provider:
            return {r.id: frozenset(r.models) for r in records}
        union: dict[Provider, set[str]] = {}
        for r in records:
            if r.state != KeyState.SUSPENDED:
                union.setdefault(r.provider, set()).update(r.models)
        return {r.id: frozenset(union.get(r.provider, set()) | set(r.models)) for r in records}

    async def routable_keys(
        self,
        model: str | None = None,
        records: list[KeyRecord] | None = None,
        provider: Provider | None = None,
    ) -> list[KeyRecord]:
        """Active keys, optionally only those serving ``model``.

        With a ``model``, keys cooling down for that model are left out. ``records``
        is a key list the caller has just read, to save reading it again. With a
        ``provider``, only that provider's keys.
        """
        keys = records if records is not None else await self.list()
        serving = self.serving_models(keys)
        candidates = [
            k
            for k in keys
            if k.state == KeyState.ACTIVE
            and (model is None or model in serving[k.id])
            and (provider is None or k.provider == provider)
        ]
        if model is None or not candidates:
            return candidates
        pipe = self.redis.pipeline(transaction=False)
        for key in candidates:
            pipe.exists(_model_state_key(key.id, model))
        cooling = await pipe.execute()
        return [key for key, held in zip(candidates, cooling, strict=True) if not held]

    async def next_available_at(
        self,
        model: str,
        provider: Provider | None = None,
        records: list[KeyRecord] | None = None,
    ) -> datetime | None:
        """When a key serving ``model`` is next expected to be routable again.

        The earliest end of a running cooldown or exhaustion; ``None`` if none
        is running (for example, every serving key is suspended). With a
        ``provider``, only that provider's keys count. ``records`` lets a caller
        that has just read the pool avoid reading it again.
        """
        now = datetime.now(UTC)
        best: datetime | None = None
        records = records if records is not None else await self.list()
        serving = self.serving_models(records)
        markers = [
            _state_key(record.id)
            if record.state in (KeyState.EXHAUSTED, KeyState.COOLDOWN)
            else _model_state_key(record.id, model)
            for record in records
            if model in serving[record.id]
            and record.state != KeyState.SUSPENDED
            and (provider is None or record.provider == provider)
        ]
        if not markers:
            return None
        pipe = self.redis.pipeline(transaction=False)
        for marker in markers:
            pipe.ttl(marker)
        for ttl in await pipe.execute():
            if ttl is None or ttl <= 0:
                continue
            until = now + timedelta(seconds=ttl)
            if best is None or until < best:
                best = until
        return best

    async def _forget_model_pauses(self, key_id: str, keep: set[str] | frozenset[str]) -> None:
        """Delete the per-model pauses of models a key no longer serves."""
        prefix = _state_key(key_id) + ":model:"
        async for raw in self.redis.scan_iter(match=prefix + "*", count=_SCAN_COUNT):
            name = raw.decode() if isinstance(raw, bytes) else raw
            if name[len(prefix):] not in keep:
                await self.redis.delete(name)

    async def clear_model_pause(self, key_id: str, model: str) -> bool:
        """Lift the pause on one model of a key. True when a pause was in place.

        Used when a real request just proved the provider serves the model, so a
        stale pause (a daily-limit guess, a cooldown that outlived its cause) does
        not keep a working model out of rotation. The key's own state is untouched.
        """
        _require_valid_id(key_id)
        pipe = self.redis.pipeline(transaction=False)
        pipe.delete(_model_state_key(key_id, model))
        # A fresh start: the next failure pauses for the base time again.
        pipe.hdel(_streak_key(key_id), model)
        deleted, _ = await pipe.execute()
        cleared = bool(deleted)
        self._invalidate_list_cache()
        return cleared

    async def model_paused_many(
        self, pairs: list[tuple[str, str]]
    ) -> set[tuple[str, str]]:
        """Which ``(key_id, model)`` pairs have a live pause, in one round trip.

        Supermode ranks many models at once; checking each pair separately made
        the ranking cost grow with the square of the pool.
        """
        unique = list(dict.fromkeys(pairs))
        if not unique:
            return set()
        pipe = self.redis.pipeline(transaction=False)
        for key_id, model in unique:
            pipe.exists(_model_state_key(key_id, model))
        held = await pipe.execute()
        return {pair for pair, exists in zip(unique, held, strict=True) if exists}

    async def clear_model_pauses(
        self, model: str, provider: Provider | None = None
    ) -> list[str]:
        """Lift ``model``'s pause on every key that serves it; return those keys.

        The operator's way out of a wrong or long pause: one click clears the
        model everywhere it is paused (or only on one provider), instead of
        editing each key in turn. A provider that still refuses it pauses it
        again on the next request.
        """
        records = await self.list()
        serving = self.serving_models(records)
        cleared: list[str] = []
        for record in records:
            if model not in serving[record.id]:
                continue
            if provider is not None and record.provider != provider:
                continue
            if await self.redis.delete(_model_state_key(record.id, model)):
                cleared.append(record.id)
            await self.redis.hdel(_streak_key(record.id), model)
        self._invalidate_list_cache()
        return cleared

    async def effective_state(self, key_id: str) -> KeyState:
        """The key's effective state; raises ``KeyNotFoundError`` if absent."""
        _require_valid_id(key_id)
        pipe = self.redis.pipeline(transaction=False)
        pipe.hgetall(_record_key(key_id))
        pipe.hgetall(_state_key(key_id))
        raw_record, raw_marker = await pipe.execute()
        decoded = _decode_dict(raw_record)
        if not decoded:
            raise KeyNotFoundError(key_id)
        return self._resolve_state(decoded, _decode_dict(raw_marker))

    async def get_key_material(self, key_id: str) -> str:
        """The decrypted key. Called only on the provider-call path.

        An undecryptable key (wrong or rotated master key) is reported as
        ``KeyNotFoundError``: the key is unusable either way.
        """
        _require_valid_id(key_id)
        decoded = _decode_dict(await self.redis.hgetall(_record_key(key_id)))
        if not decoded:
            raise KeyNotFoundError(key_id)
        try:
            return self.secrets.decrypt(decoded["key_enc"])
        except ValueError as exc:
            raise KeyNotFoundError(key_id) from exc

    async def mark_exhausted(
        self, key_id: str, seconds: float | None = None, reason: str | None = None
    ) -> None:
        """Exclude the whole key for ``seconds``, or until its next reset boundary if not given."""
        await self._mark(key_id, KeyState.EXHAUSTED, ttl_seconds=seconds, reason=reason)

    async def mark_cooldown(
        self,
        key_id: str,
        model: str | None = None,
        seconds: float | None = None,
        reason: str | None = None,
    ) -> None:
        """Exclude for ``seconds``, or ``cooldown_seconds`` when not given.

        With a ``model`` only that model is held back; otherwise the whole key.
        """
        await self._mark(
            key_id,
            KeyState.COOLDOWN,
            ttl_seconds=seconds or get_settings().cooldown_seconds,
            model=model,
            reason=reason,
        )

    async def bump_failure_streak(self, key_id: str, model: str) -> int:
        """Count one more consecutive failure of ``model`` on the key; the new count.

        The failover loop grows the pause with this count, so a key that keeps
        failing is tried less and less often instead of every cooldown period.
        """
        _require_valid_id(key_id)
        pipe = self.redis.pipeline(transaction=True)
        pipe.hincrby(_streak_key(key_id), model, 1)
        pipe.expire(_streak_key(key_id), _STREAK_TTL_SECONDS)
        count, _ = await pipe.execute()
        self._invalidate_list_cache()
        return int(count)

    async def reset_failure_streak(self, key_id: str, model: str | None = None) -> None:
        """Forget the failure streak after a success (one model, or every model)."""
        _require_valid_id(key_id)
        if model is None:
            removed = await self.redis.delete(_streak_key(key_id))
        else:
            removed = await self.redis.hdel(_streak_key(key_id), model)
        if removed:
            self._invalidate_list_cache()

    async def list_states(self) -> list[KeyStateView]:
        """All keys + effective state + reset_at + time-remaining-on-marker.

        One pipelined batch for every key. The per-model markers are read by
        name from the models each key serves, never found by scanning the
        keyspace: a SCAN walks every key Redis holds (sessions, usage, ...), so
        doing one per pool key made this view grow with all stored data.
        """
        records = await self.list()
        if not records:
            return []
        serving = self.serving_models(records)

        pipe = self.redis.pipeline(transaction=False)
        plan: list[tuple[KeyRecord, bool, list[str]]] = []
        for record in records:
            paused = record.state in (KeyState.EXHAUSTED, KeyState.COOLDOWN)
            if paused:
                pipe.ttl(_state_key(record.id))
                pipe.hget(_state_key(record.id), "reason")
            models = sorted(serving[record.id])
            for model in models:
                pipe.ttl(_model_state_key(record.id, model))
                pipe.hget(_model_state_key(record.id, model), "reason")
            plan.append((record, paused, models))
        replies = iter(await pipe.execute())

        def text(value: Any) -> str | None:
            value = value.decode() if isinstance(value, bytes) else value
            return value or None

        views = []
        for record, paused, models in plan:
            seconds_remaining = None
            reason = None
            if paused:
                ttl, raw_reason = next(replies), next(replies)
                if ttl is not None and ttl >= 0:
                    seconds_remaining = float(ttl)
                reason = text(raw_reason)
            cooling = []
            for model in models:
                ttl, raw_reason = next(replies), next(replies)
                if ttl is not None and ttl > 0:
                    cooling.append(
                        {"model": model, "seconds_remaining": float(ttl), "reason": text(raw_reason)}
                    )
            views.append(
                KeyStateView(
                    id=record.id,
                    provider=record.provider,
                    models=record.models,
                    state=record.state,
                    reset_at=record.reset_at,
                    seconds_remaining=seconds_remaining,
                    reason=reason,
                    cooling_models=cooling,
                )
            )
        return views

    # -- Internals ---------------------------------------------------------

    async def _require_record(self, key_id: str) -> dict[str, Any]:
        _require_valid_id(key_id)
        decoded = _decode_dict(await self.redis.hgetall(_record_key(key_id)))
        if not decoded:
            raise KeyNotFoundError(key_id)
        return decoded

    async def _conditional_hset(self, key: str, mapping: dict[str, str]) -> bool:
        """HSET ``mapping`` only if the hash still exists."""
        args: list[str] = []
        for field, value in mapping.items():
            args.extend((field, value))
        return int(await self.redis.eval(_CONDITIONAL_HSET_LUA, 1, key, *args)) == 1

    async def _mark(
        self,
        key_id: str,
        state: KeyState,
        ttl_seconds: float | None = None,
        model: str | None = None,
        reason: str | None = None,
    ) -> None:
        record = await self._require_record(key_id)
        now = datetime.now(UTC)
        state_key = _state_key(key_id) if model is None else _model_state_key(key_id, model)

        if ttl_seconds is None:
            anchor = _as_aware_utc(datetime.fromisoformat(record["reset_at"]))
            period = timedelta(hours=int(record["reset_period_hours"]))
            if period.total_seconds() <= 0:
                period = timedelta(hours=24)
            k = max(0, math.ceil((now - anchor) / period))
            boundary = anchor + k * period
            ttl_seconds = (boundary - now).total_seconds()
            if ttl_seconds <= 0:
                ttl_seconds = period.total_seconds()

        new_until = now + timedelta(seconds=ttl_seconds)

        # Compare-and-set in one script: two concurrent marks can no longer both
        # read the old marker and let the shorter one win.
        ttl_ms = max(1, math.ceil(ttl_seconds * 1000))
        await self._mark_script(
            keys=[state_key],
            args=[
                ttl_ms,
                state.value,
                new_until.isoformat(),
                now.isoformat(),
                reason or "",
            ],
        )
        self._invalidate_list_cache()

    @staticmethod
    def _resolve_state(decoded: dict[str, Any], marker: dict[str, Any]) -> KeyState:
        """Suspended, else the live state marker, else active."""
        if decoded.get("suspended") == "1":
            return KeyState.SUSPENDED
        if marker.get("state"):
            return KeyState(marker["state"])
        return KeyState.ACTIVE

    def _to_key_record(
        self,
        decoded: dict[str, Any],
        state: KeyState,
        failure_streak: dict[str, int] | None = None,
    ) -> KeyRecord:
        daily_cap = decoded.get("daily_cap")
        return KeyRecord(
            id=decoded["id"],
            provider=decoded["provider"],
            models=json.loads(decoded["models"]),
            key_hint=decoded["key_hint"],
            reset_at=decoded["reset_at"],
            reset_period_hours=int(decoded["reset_period_hours"]),
            daily_cap=float(daily_cap) if daily_cap else None,
            token_cap=int(decoded["token_cap"]) if decoded.get("token_cap") else None,
            label=decoded.get("label") or None,
            base_url=decoded.get("base_url") or None,
            # Records written before the flag existed are eligible: it is opt-out.
            supermode=decoded.get("supermode", "1") != "0",
            # Records written before routing order existed get the defaults.
            priority=_int_field(decoded.get("priority"), DEFAULT_PRIORITY),
            weight=max(1, _int_field(decoded.get("weight"), DEFAULT_WEIGHT)),
            state=state,
            failure_streak={m: n for m, n in (failure_streak or {}).items() if n > 0},
            operator_id=decoded.get("operator_id") or None,
            last_modified_by=decoded.get("last_modified_by") or None,
            created_at=decoded["created_at"],
            updated_at=decoded["updated_at"],
        )
