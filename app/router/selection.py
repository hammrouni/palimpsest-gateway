"""Quota-aware key selection: which pool key serves this request.

Read-only: routable keys from the registry plus one pipelined read of the
used counters. Key state is changed by the failover loop, counters by
settlement.

Also reads observed rate-limit headers from Redis to skip keys that are
quota-exhausted until their reset time.

Which keys may serve is decided here; the order they are tried in comes from
the routing strategy (``app.router.strategy``).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, datetime

from app.pool.limits import get_observed_many, quota_blocked_until
from app.pool.models import (
    DEFAULT_PRIORITY,
    DEFAULT_WEIGHT,
    KeyRecord,
    KeyState,
    Provider,
    window_bounds,
)
from app.pool.registry import PoolRegistry
from app.router.groups import ExplicitTarget
from app.router.learning import key_load
from app.router.strategy import next_rotation, order, peek_rotation, strategy_for

_USED_COUNTER_PREFIX = "pgw:pool:key"


@dataclass(frozen=True)
class Candidate:
    """One selectable key and its remaining daily cap (``None`` = uncapped).

    ``model`` is set only for group and key-pin members, whose model can differ
    from key to key; otherwise the request's model is used.
    """

    key_id: str
    provider: Provider
    remaining_cap: int | None
    priority: int = DEFAULT_PRIORITY
    weight: int = DEFAULT_WEIGHT
    model: str | None = None

    @property
    def ident(self) -> str:
        """What a failed attempt excludes: the key, or the key+model of a member."""
        return self.key_id if self.model is None else member_ident(self.key_id, self.model)


def member_ident(key_id: str, model: str) -> str:
    return f"{key_id}\x1f{model}"


class NoCandidateError(Exception):
    """No candidate serves ``model``. Carries no provider or key identity."""

    def __init__(self, model: str):
        self.model = model
        super().__init__(f"No active capacity available for model {model!r}.")


def _used_counter_key(key_id: str) -> str:
    return f"{_USED_COUNTER_PREFIX}:{key_id}:used"


def _used_reset_at_key(key_id: str) -> str:
    return f"{_USED_COUNTER_PREFIX}:{key_id}:used_reset_at"


async def _remaining_by_id(
    registry: PoolRegistry, records: list[KeyRecord]
) -> dict[str, int | None]:
    """Remaining cap per key, from one pipelined read of the used counters.

    A counter stamped before the key's current window counts as 0; it is only
    reset by the next settlement.
    """
    if not records:
        return {}

    # Only capped keys need their counters: 12 of the 17 keys in a typical pool
    # are uncapped, and two GETs each would be pure overhead.
    capped = [record for record in records if record.daily_cap is not None]
    remaining: dict[str, int | None] = {record.id: None for record in records}
    if not capped:
        return remaining

    pipe = registry.redis.pipeline(transaction=False)
    for record in capped:
        pipe.get(_used_counter_key(record.id))
        pipe.get(_used_reset_at_key(record.id))
    raw = await pipe.execute()

    now = datetime.now(UTC)
    for i, record in enumerate(capped):
        cap = record.daily_cap
        used_raw, stamped_raw = raw[2 * i], raw[2 * i + 1]
        try:
            used = max(0, int(used_raw or 0))
        except (ValueError, TypeError):
            used = 0
        try:
            stamped = float(stamped_raw) if stamped_raw is not None else None
        except (ValueError, TypeError):
            stamped = None
        if used and stamped is not None:
            window_start, _ = window_bounds(record.reset_at, record.reset_period_hours, now)
            if stamped < window_start:
                used = 0
        remaining[record.id] = max(0, math.floor(cap) - used)
    return remaining


async def _quota_blocked_by_id(registry: PoolRegistry, records: list[KeyRecord]) -> dict[str, bool]:
    """Whether each key's observed rate limit still holds (see ``quota_blocked_until``)."""
    observed = await get_observed_many(registry.redis, [record.id for record in records])
    now = datetime.now(UTC)
    return {key_id: quota_blocked_until(obs, now) is not None for key_id, obs in observed.items()}


def _base_key(c: Candidate, preferred_provider: Provider | None) -> tuple:
    """The historical order: preferred capped, other capped (most left first), uncapped."""
    preferred = 0 if c.provider == preferred_provider else 1
    if c.remaining_cap is not None:
        return (preferred, -c.remaining_cap, 0, c.key_id)
    return (2, 0, preferred, c.key_id)


def _order_candidates(
    candidates: list[Candidate],
    preferred_provider: Provider | None,
    full: set[str],
    *,
    strategy: str = "priority",
    rotation: int = 0,
    sent: dict[str, int] | None = None,
) -> list[Candidate]:
    """Priority levels, then the strategy inside each; keys at their learned limit last."""
    return order(
        candidates,
        strategy,
        base_key=lambda c: _base_key(c, preferred_provider),
        rotation=rotation,
        sent_last_minute=sent,
        full=full,
        preferred=(lambda c: c.provider == preferred_provider) if preferred_provider else None,
    )


async def candidates_for_targets(
    registry: PoolRegistry,
    targets: dict[str, tuple[str, Provider | None]],
    records: list[KeyRecord],
    excluded: frozenset[str] = frozenset(),
    preferred_provider: Provider | None = None,
    allowed_keys: frozenset[str] | None = None,
    rotate: bool = False,
) -> dict[str, list[Candidate]]:
    """The candidate list of several ``(model, provider)`` targets, in one set of reads.

    ``select_candidates`` answers one target; supermode ranks a whole pool. Asking
    it per model repeated the same pool-wide reads (routable keys, used counters,
    observed rate limits, learned limits) once per model, so the ranking cost grew
    with the number of models. Here the expensive reads happen once and only the
    per-target filtering is repeated.

    A target's provider may be ``None`` to mean "any provider". ``allowed_keys``
    limits the keys considered without changing what a shared model list means:
    supermode passes the keys it may use, but the model list still comes from
    the whole pool.

    ``rotate`` advances the round-robin offset of each target: only the first
    selection of a request does, so retries and capacity checks do not skip keys.
    """
    serving = registry.serving_models(records)
    eligible: dict[str, list[KeyRecord]] = {}
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()
    for name, (model, provider) in targets.items():
        keys = [
            record
            for record in records
            if record.state == KeyState.ACTIVE
            and record.id not in excluded
            and (allowed_keys is None or record.id in allowed_keys)
            and (provider is None or record.provider == provider)
            and model in serving[record.id]
        ]
        eligible[name] = keys
        pairs.extend((record.id, model) for record in keys)
        seen.update(record.id for record in keys)

    paused = await registry.model_paused_many(pairs)
    open_records: dict[str, list[KeyRecord]] = {}
    universe: list[KeyRecord] = []
    for name, (model, _provider) in targets.items():
        open_records[name] = [
            record for record in eligible[name] if (record.id, model) not in paused
        ]
        universe.extend(open_records[name])

    # One key can serve several targets; read its counters and observed limit once.
    unique_universe = list({record.id: record for record in universe}.values())
    remaining_by_id = await _remaining_by_id(registry, unique_universe)
    quota_blocked = await _quota_blocked_by_id(registry, unique_universe)
    full, sent = await key_load(registry.redis, sorted(seen))

    out: dict[str, list[Candidate]] = {}
    for name, (model, provider) in targets.items():
        candidates: list[Candidate] = []
        for record in open_records[name]:
            if quota_blocked.get(record.id, False):
                continue
            remaining = remaining_by_id[record.id]
            if remaining == 0:
                continue
            candidates.append(Candidate(
                key_id=record.id, provider=record.provider, remaining_cap=remaining,
                priority=record.priority, weight=record.weight,
            ))
        strategy = strategy_for(model)
        rotation = 0
        if strategy == "round_robin":
            target = f"{provider.value if provider else '*'}|{model}"
            rotation = next_rotation(target) if rotate else peek_rotation(target)
        out[name] = _order_candidates(
            candidates, preferred_provider, full,
            strategy=strategy, rotation=rotation, sent=sent,
        )
    return out


async def member_candidates(
    registry: PoolRegistry,
    target: ExplicitTarget,
    records: list[KeyRecord] | None = None,
    excluded: frozenset[str] = frozenset(),
    rotate: bool = False,
) -> list[Candidate]:
    """The usable members of a ``group:``/``key:`` target, in strategy order.

    Members are explicit, so a member's model need not be in the key's list.
    All members form one level: for ``priority`` the operator's member order is
    the order; the other strategies share traffic across the members.
    """
    if not target.found or not target.members:
        return []
    records = records if records is not None else await registry.list()
    by_id = {record.id: record for record in records}
    members: list[tuple[int, KeyRecord, str]] = []
    for index, (key_id, model) in enumerate(target.members):
        record = by_id.get(key_id)
        if record is None or record.state != KeyState.ACTIVE:
            continue
        if member_ident(key_id, model) in excluded:
            continue
        members.append((index, record, model))
    if not members:
        return []
    paused = await registry.model_paused_many([(r.id, m) for _i, r, m in members])
    members = [(i, r, m) for i, r, m in members if (r.id, m) not in paused]
    unique = list({r.id: r for _i, r, _m in members}.values())
    remaining_by_id = await _remaining_by_id(registry, unique)
    quota_blocked = await _quota_blocked_by_id(registry, unique)
    full, sent = await key_load(registry.redis, sorted(r.id for r in unique))

    position: dict[str, int] = {}
    candidates: list[Candidate] = []
    for index, record, model in members:
        if quota_blocked.get(record.id, False) or remaining_by_id[record.id] == 0:
            continue
        candidate = Candidate(
            key_id=record.id, provider=record.provider,
            remaining_cap=remaining_by_id[record.id],
            priority=0, weight=record.weight, model=model,
        )
        position[candidate.ident] = index
        candidates.append(candidate)
    rotation = 0
    if target.strategy == "round_robin":
        name = f"{target.kind}:{target.name}"
        rotation = next_rotation(name) if rotate else peek_rotation(name)
    return order(
        candidates,
        target.strategy,
        base_key=lambda c: (position[c.ident],),
        rotation=rotation,
        sent_last_minute=sent,
        full=full,
    )


async def select_candidates(
    registry: PoolRegistry,
    model: str,
    excluded: frozenset[str] = frozenset(),
    preferred_provider: Provider | None = None,
    records: list[KeyRecord] | None = None,
    only_provider: Provider | None = None,
    rotate: bool = False,
) -> list[Candidate]:
    """The ordered candidate list (never raises).

    Routable keys for ``model`` minus ``excluded``, without keys whose cap is
    used up, ordered by priority level and then by the routing strategy (see
    ``app.router.strategy``). The default ``priority`` strategy puts the
    preferred provider's capped keys first, then other capped keys (both by
    remaining desc, then key_id), then uncapped keys (preferred provider first,
    then key_id).

    Also excludes keys whose last observed rate limit is spent and has not reset yet.
    Keys that already sent their learned requests-per-minute this minute (see
    ``app.router.learning``) go last, so traffic goes to keys with room first.
    """
    records = records if records is not None else await registry.list()
    by_target = await candidates_for_targets(
        registry,
        {"": (model, only_provider)},
        records,
        excluded=excluded,
        preferred_provider=preferred_provider,
        rotate=rotate,
    )
    return by_target[""]


async def select(
    registry: PoolRegistry,
    model: str,
    excluded: frozenset[str] = frozenset(),
    preferred_provider: Provider | None = None,
    only_provider: Provider | None = None,
    rotate: bool = False,
) -> Candidate | None:
    """The first candidate, or ``None`` when there is none (never raises)."""
    candidates = await select_candidates(
        registry, model, excluded=excluded, preferred_provider=preferred_provider,
        only_provider=only_provider, rotate=rotate,
    )
    return candidates[0] if candidates else None
