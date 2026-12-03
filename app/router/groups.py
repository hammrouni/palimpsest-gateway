"""Key groups and key pins: routing targets the operator names explicitly.

A provider and a model name are not always the unit an operator thinks in.
Two extra model strings let a client address keys directly:

* ``group:<name>``: an operator-defined group, an ordered list of
  ``(key, model)`` members with its own routing strategy. Members may mix
  providers and models ("coding" = Claude on key A, then GPT on key B).
* ``key:<key id or label>/<model>``: exactly one key. With no model
  (``key:groq-main``) the key's first model is used.

Both still fail over, but only inside their members: a pinned key that fails
returns ``pool_exhausted`` instead of leaking onto keys the client did not ask for.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

from pydantic import BaseModel, Field, field_validator, model_validator
from redis.asyncio import Redis

from app.config import ROUTING_STRATEGIES
from app.pool.models import KeyRecord

GROUP_PREFIX = "group:"
KEY_PIN_PREFIX = "key:"

_GROUPS_HASH = "pgw:pool:groups"
GROUP_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
MAX_MEMBERS = 200


class GroupMember(BaseModel):
    """One ``(key, model)`` pair of a group."""

    key_id: str = Field(min_length=1, max_length=64)
    model: str = Field(min_length=1, max_length=200)

    @field_validator("model", "key_id")
    @classmethod
    def _strip(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value


class KeyGroupBody(BaseModel):
    """The ``PUT /v1/operator/pool/groups/{name}`` body."""

    description: str | None = Field(default=None, max_length=200)
    strategy: str = "priority"
    members: list[GroupMember] = Field(min_length=1, max_length=MAX_MEMBERS)

    @field_validator("strategy")
    @classmethod
    def _known_strategy(cls, value: str) -> str:
        if value not in ROUTING_STRATEGIES:
            raise ValueError(f"strategy must be one of {', '.join(ROUTING_STRATEGIES)}")
        return value

    @field_validator("description")
    @classmethod
    def _clean_description(cls, value: str | None) -> str | None:
        return (value.strip() or None) if value is not None else None

    @model_validator(mode="after")
    def _no_repeated_members(self) -> KeyGroupBody:
        seen: set[tuple[str, str]] = set()
        unique: list[GroupMember] = []
        for member in self.members:
            pair = (member.key_id, member.model)
            if pair not in seen:
                seen.add(pair)
                unique.append(member)
        self.members = unique
        return self


class KeyGroup(KeyGroupBody):
    """A stored group."""

    name: str


def valid_group_name(name: str) -> bool:
    return GROUP_NAME_RE.fullmatch(name) is not None


class GroupStore:
    """The groups, one JSON value per name in a single Redis hash."""

    def __init__(self, redis: Redis):
        self.redis = redis

    async def list(self) -> list[KeyGroup]:
        raw = await self.redis.hgetall(_GROUPS_HASH)
        groups: list[KeyGroup] = []
        for name, value in raw.items():
            name = name.decode() if isinstance(name, bytes) else name
            group = _parse(name, value)
            if group is not None:
                groups.append(group)
        return sorted(groups, key=lambda g: g.name)

    async def get(self, name: str) -> KeyGroup | None:
        if not valid_group_name(name):
            return None
        return _parse(name, await self.redis.hget(_GROUPS_HASH, name))

    async def put(self, name: str, body: KeyGroupBody) -> KeyGroup:
        if not valid_group_name(name):
            raise ValueError("invalid group name")
        group = KeyGroup(name=name, **body.model_dump())
        await self.redis.hset(
            _GROUPS_HASH, name, json.dumps(group.model_dump(exclude={"name"}))
        )
        return group

    async def delete(self, name: str) -> bool:
        if not valid_group_name(name):
            return False
        return bool(await self.redis.hdel(_GROUPS_HASH, name))


def _parse(name: str, value: object) -> KeyGroup | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        value = value.decode()
    try:
        return KeyGroup(name=name, **json.loads(value))
    except (ValueError, TypeError):
        return None  # corrupt entry: ignored, not fatal


@dataclass(frozen=True)
class ExplicitTarget:
    """A ``group:`` or ``key:`` request, resolved to its members."""

    kind: str  # "group" | "key"
    name: str  # the group name or the key reference, for messages and rotation
    strategy: str
    members: tuple[tuple[str, str], ...]  # (key_id, model), in the operator's order
    found: bool  # False: no such group or key (the request then gets pool_exhausted)


def is_explicit(model: str) -> bool:
    return model.startswith(GROUP_PREFIX) or model.startswith(KEY_PIN_PREFIX)


def find_key(records: list[KeyRecord], ref: str) -> KeyRecord | None:
    """A key by id, else by label (case-insensitive)."""
    for record in records:
        if record.id == ref:
            return record
    lowered = ref.casefold()
    for record in records:
        if record.label and record.label.casefold() == lowered:
            return record
    return None


def _split_pin(rest: str, records: list[KeyRecord]) -> tuple[KeyRecord | None, str]:
    """``<ref>/<model>`` -> (key, model); the longest matching key reference wins.

    A label may contain ``/`` and a model name usually does, so every split
    point is tried, longest reference first.
    """
    record = find_key(records, rest)
    if record is not None:
        return record, ""
    positions = [i for i, ch in enumerate(rest) if ch == "/"]
    for i in reversed(positions):
        record = find_key(records, rest[:i])
        if record is not None:
            return record, rest[i + 1:]
    return None, ""


async def resolve_explicit(
    redis: Redis, requested: str, records: list[KeyRecord]
) -> ExplicitTarget | None:
    """The members of a ``group:``/``key:`` model string, or None for any other name."""
    if requested.startswith(GROUP_PREFIX):
        name = requested[len(GROUP_PREFIX):]
        group = await GroupStore(redis).get(name)
        if group is None:
            return ExplicitTarget("group", name, "priority", (), False)
        return ExplicitTarget(
            "group", name, group.strategy,
            tuple((m.key_id, m.model) for m in group.members), True,
        )
    if requested.startswith(KEY_PIN_PREFIX):
        rest = requested[len(KEY_PIN_PREFIX):].strip()
        record, model = _split_pin(rest, records)
        if record is None:
            return ExplicitTarget("key", rest, "priority", (), False)
        model = model.strip() or (record.models[0] if record.models else "")
        if not model:
            return ExplicitTarget("key", rest, "priority", (), False)
        return ExplicitTarget("key", record.id, "priority", ((record.id, model),), True)
    return None
