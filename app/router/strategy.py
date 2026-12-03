"""How keys that can serve the same request share the traffic.

Selection first works out *which* keys may serve a request (state, pauses,
caps). This module decides the *order* they are tried in.

Every strategy honours ``priority`` levels first: all keys of the lowest
priority number are used before any key of the next level, so a level is a
fallback tier ("free keys at 10, paid keys at 50"). Inside one level:

* ``priority``: the historical order, kept as the default. Capped keys with the
  most requests left come first, then uncapped keys, by key id. Fills one key
  before the next.
* ``round_robin``: rotates the starting key on every request, so each key of the
  level takes its turn.
* ``least_used``: the key that sent the fewest requests in the last minute first.
* ``weighted``: a random order where a key's chance to come first is
  proportional to its ``weight``.

Keys already at their learned requests-per-minute go last whatever the
strategy, and a preferred provider (the one a failed attempt just used, for
context continuity) comes first inside its level.
"""
from __future__ import annotations

import random
from collections.abc import Callable, Sequence
from itertools import groupby
from typing import Protocol, TypeVar

from app.config import ROUTING_STRATEGIES, get_settings

DEFAULT_STRATEGY = "priority"


class Routable(Protocol):
    key_id: str
    priority: int
    weight: int


T = TypeVar("T", bound=Routable)

# Rotation offsets per routing target, in process. A shared Redis counter would
# cost one round trip per request for a fairness the process-local counter
# already gives within each instance.
_rotation: dict[str, int] = {}
_ROTATION_MAX_TARGETS = 10_000


def strategy_for(model: str | None) -> str:
    """The strategy that applies to ``model``: its override, else the global one."""
    settings = get_settings()
    if model:
        override = (settings.model_routing_strategies or {}).get(model)
        if override in ROUTING_STRATEGIES:
            return override
    strategy = settings.routing_strategy
    return strategy if strategy in ROUTING_STRATEGIES else DEFAULT_STRATEGY


def next_rotation(target: str) -> int:
    """Advance and return the rotation offset of one routing target."""
    if target not in _rotation and len(_rotation) >= _ROTATION_MAX_TARGETS:
        _rotation.clear()  # bounded: forgetting offsets only restarts the rotation
    value = _rotation.get(target, -1) + 1
    _rotation[target] = value
    return value


def peek_rotation(target: str) -> int:
    """The current rotation offset, without advancing it."""
    return max(0, _rotation.get(target, 0))


def _rotate(items: list[T], offset: int) -> list[T]:
    if not items:
        return items
    k = offset % len(items)
    return items[k:] + items[:k]


def _weighted_shuffle(items: list[T], rng: random.Random | None = None) -> list[T]:
    """Random order, a key first with probability ``weight / total`` (Efraimidis-Spirakis)."""
    draw = (rng or random).random
    return sorted(items, key=lambda c: draw() ** (1.0 / max(1, c.weight)), reverse=True)


def order(
    candidates: Sequence[T],
    strategy: str,
    *,
    base_key: Callable[[T], tuple],
    rotation: int = 0,
    sent_last_minute: dict[str, int] | None = None,
    full: set[str] | frozenset[str] = frozenset(),
    preferred: Callable[[T], bool] | None = None,
    rng: random.Random | None = None,
) -> list[T]:
    """``candidates`` in the order they should be tried.

    ``base_key`` is the strategy-independent order inside a level (used as-is by
    ``priority`` and as the tie-break of the others), so the caller keeps its own
    notion of headroom or member order.
    """
    sent = sent_last_minute or {}
    ordered: list[T] = []
    by_level = sorted(candidates, key=lambda c: (c.priority, base_key(c)))
    for _level, group in groupby(by_level, key=lambda c: c.priority):
        level = list(group)  # already in base order
        if strategy == "round_robin":
            level = _rotate(level, rotation)
        elif strategy == "least_used":
            level = sorted(level, key=lambda c: (sent.get(c.key_id, 0), base_key(c)))
        elif strategy == "weighted":
            level = _weighted_shuffle(level, rng)
        if preferred is not None and strategy != "priority":
            # ``priority`` carries the preference in ``base_key`` (its historical
            # order). Stable: keeps the strategy's order inside each half.
            level = [c for c in level if preferred(c)] + [c for c in level if not preferred(c)]
        ordered.extend(level)
    if not full:
        return ordered
    return [c for c in ordered if c.key_id not in full] + [c for c in ordered if c.key_id in full]
