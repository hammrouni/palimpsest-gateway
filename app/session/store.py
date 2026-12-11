"""Session records and history. The only module that formats session keys.

History is bounded on purpose: the gateway keeps enough of a conversation to
resume it on failover, not an archive. Each stored exchange is capped by bytes
and each session keeps at most ``max_exchanges`` of them, so one client sending
a very large prompt cannot grow Redis without bound. The sessions index is a
ZSET scored by last activity, so expiry is one range delete instead of a sweep
of every member.
"""
import base64
import json
import logging
import time
import zlib
from datetime import UTC, datetime
from typing import Any

from redis.asyncio import Redis

from app.config import get_settings
from app.core.ids import new_id

logger = logging.getLogger("palimpsest.session")

# Fallbacks used when a SessionStore is built without explicit bounds (the
# settings are authoritative for the application; tests pass their own).
SESSION_TTL_SECONDS = 48 * 3600  # 48 hours
SESSION_LOCK_TTL_SECONDS = 30
MAX_HISTORY_EXCHANGES = 100
MAX_EXCHANGE_BYTES = 64 * 1024

# Minimum gap between two stale-index sweeps of one account's session set.
CLEANUP_INTERVAL_SECONDS = 300
# How many index members one sweep checks for a vanished record.
CLEANUP_BATCH = 200
# How many legacy SET members one request moves into the new ZSET.
MIGRATE_BATCH = 500

# Accounts whose legacy index has been fully moved into the ZSET (per process).
_MIGRATED: set[str] = set()

# In-process memory of the sweep marker, kept on the Redis client (one per
# process in production, one per test client): an account checked here within
# ``CLEANUP_INTERVAL_SECONDS`` skips the ``SET NX`` round trip entirely, which
# otherwise ran on every session read. Bounded so idle accounts cannot grow it.
_SWEEP_GATE_ATTR = "_pgw_session_sweep_gate"
_SWEEP_GATE_MAX = 10000

# Idempotent claim: seed the full record only when the id field is new, so a
# reader never sees a record with only ``id`` set.
_CREATE_OR_CLAIM_SCRIPT = """
local created = redis.call('hsetnx', KEYS[1], 'id', ARGV[1])
if created == 1 then
    redis.call('hset', KEYS[1], 'created_at', ARGV[2], 'updated_at', ARGV[2], 'turn_count', '0', 'status', 'active')
end
return created
"""

# Append only if the record still exists, so a delete racing the write cannot
# resurrect a partial hash. One round trip for the list, the counter and every
# TTL, and the index score moves with the activity.
_APPEND_SCRIPT = """
if redis.call('EXISTS', KEYS[1]) == 0 then
    return 0
end
redis.call('RPUSH', KEYS[2], ARGV[1])
redis.call('LTRIM', KEYS[2], -tonumber(ARGV[2]), -1)
redis.call('HINCRBY', KEYS[1], 'turn_count', 1)
redis.call('HSET', KEYS[1], 'updated_at', ARGV[3])
redis.call('EXPIRE', KEYS[1], ARGV[4])
redis.call('EXPIRE', KEYS[2], ARGV[4])
redis.call('EXPIRE', KEYS[3], ARGV[4])
redis.call('ZADD', KEYS[3], ARGV[5], ARGV[6])
return 1
"""

# Read metadata and refresh its activity score only when the record exists: a
# 404 on a foreign or unknown session must not add an id to the index.
_GET_METADATA_SCRIPT = """
if redis.call('EXISTS', KEYS[1]) == 0 then
    return {}
end
local record = redis.call('HGETALL', KEYS[1])
redis.call('ZADD', KEYS[2], ARGV[1], ARGV[2])
redis.call('EXPIRE', KEYS[1], ARGV[3])
redis.call('EXPIRE', KEYS[3], ARGV[3])
redis.call('EXPIRE', KEYS[2], ARGV[3])
return record
"""

# Token counters are also written only while the session exists, and always
# with a TTL: a deleted session must not leave an immortal partial hash.
_ADD_USAGE_SCRIPT = """
if redis.call('EXISTS', KEYS[1]) == 0 then
    return 0
end
redis.call('HINCRBY', KEYS[1], 'prompt_tokens', ARGV[1])
redis.call('HINCRBY', KEYS[1], 'completion_tokens', ARGV[2])
redis.call('HSET', KEYS[1], 'last_model', ARGV[3])
redis.call('EXPIRE', KEYS[1], ARGV[4])
return 1
"""


class SessionNotFoundError(Exception):
    """A session write targeted a session that was never claimed."""


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


def _pairs_to_dict(values: Any) -> dict[Any, Any]:
    """A Lua ``HGETALL`` reply (flat key/value list) as a dict."""
    if not values:
        return {}
    if isinstance(values, dict):
        return values
    return {values[index]: values[index + 1] for index in range(0, len(values) - 1, 2)}


_PACKED = "z1:"


def pack_exchange(exchange: dict[str, Any]) -> str:
    """An exchange as stored: JSON, deflated and base64 encoded (about 6x smaller).

    Tool-heavy turns are repetitive text, so compression keeps the history cheap
    in Redis. ``unpack_exchange`` also reads the plain JSON older entries use.
    """
    raw = json.dumps(exchange, ensure_ascii=False, default=str).encode()
    packed = base64.b64encode(zlib.compress(raw, 6)).decode("ascii")
    return _PACKED + packed if len(packed) + len(_PACKED) < len(raw) else raw.decode()


def unpack_exchange(item: Any) -> Any:
    text = _text(item)
    if text.startswith(_PACKED):
        return json.loads(zlib.decompress(base64.b64decode(text[len(_PACKED):])))
    return json.loads(text)


def _encoded_len(exchange: dict[str, Any]) -> int:
    """Serialized size in bytes, as Redis will store it."""
    return len(json.dumps(exchange, ensure_ascii=False, default=str).encode())


def _shrink_message(message: dict[str, Any], budget: int) -> dict[str, Any]:
    """The same message with its bulky parts removed/truncated to ``budget`` bytes.

    The role and any small fields survive; content is cut to a byte budget and
    non-text parts (base64 images, large tool payloads) are dropped. History is
    for replay, so a truncated message is still useful where an oversized one
    cannot be stored.
    """
    out = dict(message)
    role = out.get("role")
    content = out.get("content")

    if isinstance(content, list):
        texts = [
            part.get("text", "")
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        ]
        out["content"] = "\n".join(text for text in texts if isinstance(text, str))
        content = out["content"]
    if isinstance(content, str):
        # UTF-8 can take up to 4 bytes per character; keep well inside budget.
        limit = max(64, budget // 4)
        if len(content.encode("utf-8")) > limit:
            out["content"] = content[:limit] + "…"

    if len(json.dumps(out, ensure_ascii=False, default=str).encode()) <= budget:
        return out

    # Tool arguments can be arbitrarily large. They are not needed to resume a
    # conversation, and a later turn without tools strips them anyway.
    out.pop("tool_calls", None)
    out.pop("function_call", None)
    if len(json.dumps(out, ensure_ascii=False, default=str).encode()) <= budget:
        return out

    # Last resort: keep the role and an empty content, which always fits.
    return {"role": role} if role else {}


def fit_exchange(messages: list[dict[str, Any]], ts: str, budget: int) -> dict[str, Any]:
    """One stored exchange inside ``budget`` bytes.

    Keeps the current turn (the last user message and what followed it) whole
    when it fits, then truncates the content of the last one. The resulting
    exchange is always at most ``budget`` bytes.
    """
    current_turn: list[dict[str, Any]] = messages[-2:]
    for index in range(len(messages) - 1, -1, -1):
        if messages[index].get("role") == "user":
            current_turn = messages[index:]
            break

    for candidate in (messages, current_turn):
        exchange = {"ts": ts, "messages": list(candidate)}
        if _encoded_len(exchange) <= budget:
            return exchange

    last = messages[-1] if messages else {"role": "user", "content": ""}
    base = current_turn or [last]
    # Keep the current turn's user message (truncated) and the reply, rather
    # than dropping the prompt and storing only the assistant.
    room = max(256, budget - 128)
    shrunk = [_shrink_message(base[0], room), *base[1:]]
    exchange = {"ts": ts, "messages": shrunk}
    while _encoded_len(exchange) > budget and room > 64:
        room //= 2
        shrunk = [
            _shrink_message(message, max(64, room // max(1, len(base))))
            for message in base
        ]
        exchange = {"ts": ts, "messages": shrunk}
    if _encoded_len(exchange) > budget:
        exchange = {"ts": ts, "messages": [_shrink_message(base[0], 64)]}
    return exchange


class SessionStore:
    """Owner-scoped session CRUD and history. Every method takes account_id first."""

    def __init__(
        self,
        redis: Redis,
        ttl_seconds: int | None = None,
        max_exchanges: int | None = None,
        max_exchange_bytes: int | None = None,
    ):
        """Initialize.

        Args:
            redis: Async Redis client
            ttl_seconds: Session TTL in seconds (defaults to the setting)
            max_exchanges: Cap on the history list length
            max_exchange_bytes: Cap on one stored exchange
        """
        settings = get_settings()
        if ttl_seconds is None:
            ttl_seconds = settings.session_ttl_hours * 3600
        if max_exchanges is None:
            max_exchanges = settings.session_max_exchanges
        if max_exchange_bytes is None:
            max_exchange_bytes = settings.session_max_exchange_bytes
        if max_exchanges < 1:
            # ltrim(-0, -1) would keep the whole list.
            raise ValueError("max_exchanges must be >= 1")
        if max_exchange_bytes < 256:
            raise ValueError("max_exchange_bytes must be >= 256")
        self.redis = redis
        self.ttl_seconds = ttl_seconds
        self.max_exchanges = max_exchanges
        self.max_exchange_bytes = max_exchange_bytes
        self._create_or_claim_script = redis.register_script(_CREATE_OR_CLAIM_SCRIPT)
        self._append_script = redis.register_script(_APPEND_SCRIPT)
        self._add_usage_script = redis.register_script(_ADD_USAGE_SCRIPT)
        self._get_metadata_script = redis.register_script(_GET_METADATA_SCRIPT)

    # Key builders

    def _session_key(self, account_id: str, session_id: str) -> str:
        return f"pgw:user:{account_id}:session:{session_id}"

    def _history_key(self, account_id: str, session_id: str) -> str:
        return f"pgw:user:{account_id}:session:{session_id}:history"

    def _sessions_index_key(self, account_id: str) -> str:
        return f"pgw:user:{account_id}:sessions:z"

    def _legacy_sessions_index_key(self, account_id: str) -> str:
        """The old SET index, read once and drained into the ZSET."""
        return f"pgw:user:{account_id}:sessions"

    def _lock_key(self, account_id: str, session_id: str) -> str:
        return f"pgw:user:{account_id}:session:{session_id}:lock"

    # Session CRUD

    async def create_or_claim(
        self, account_id: str, session_id: str | None = None
    ) -> dict[str, Any]:
        """Create or claim a session (idempotent).

        Args:
            account_id: Owner account
            session_id: Client-supplied ID, or None to generate one

        Returns:
            Session record {id, created_at, updated_at, turn_count, status}
        """
        if session_id is None:
            session_id = new_id()

        await self._migrate_legacy_index(account_id)

        now = datetime.now(UTC)
        key = self._session_key(account_id, session_id)
        index_key = self._sessions_index_key(account_id)

        await self._create_or_claim_script(
            keys=[key], args=[session_id, now.isoformat()]
        )

        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.zadd(index_key, {session_id: now.timestamp()})
            pipe.expire(key, self.ttl_seconds)
            pipe.expire(self._history_key(account_id, session_id), self.ttl_seconds)
            pipe.expire(index_key, self.ttl_seconds)
            pipe.hgetall(key)
            reply = await pipe.execute()
        record = reply[-1]

        try:
            await self._cleanup_stale_sessions(account_id)
        except Exception:
            logger.warning(
                json.dumps({"event": "stale_session_cleanup_failed", "account_id": account_id}),
                exc_info=True,
            )
        return self._decode_dict(record) if record else {}

    async def get_metadata(self, account_id: str, session_id: str) -> dict[str, Any] | None:
        """Session metadata (no history), refreshing its TTL and recency."""
        key = self._session_key(account_id, session_id)
        index_key = self._sessions_index_key(account_id)

        raw = await self._get_metadata_script(
            keys=[key, index_key, self._history_key(account_id, session_id)],
            args=[time.time(), session_id, self.ttl_seconds],
        )

        # Best effort: a failed sweep never blocks the read.
        try:
            await self._cleanup_stale_sessions(account_id)
        except Exception:
            logger.warning(
                json.dumps({"event": "stale_session_cleanup_failed", "account_id": account_id}),
                exc_info=True,
            )

        if not raw:
            return None

        decoded = self._decode_dict(_pairs_to_dict(raw))
        raw_turn = decoded.get("turn_count")
        turn_count = _int(raw_turn)
        if raw_turn not in (None, "") and not str(raw_turn).isdigit():
            logger.warning(
                json.dumps(
                    {
                        "event": "turn_count_corrupt",
                        "account_id": account_id,
                        "session_id": session_id,
                    }
                )
            )
        return {
            "id": decoded.get("id"),
            "created_at": decoded.get("created_at"),
            "updated_at": decoded.get("updated_at"),
            "turn_count": turn_count,
        }

    async def append_exchange(
        self, account_id: str, session_id: str, messages: list[dict[str, Any]]
    ) -> None:
        """Append one exchange to session history, bounded by bytes and count.

        Raises:
            SessionNotFoundError: the session was never claimed for this account,
                so no partial record is created.
        """
        now = datetime.now(UTC).isoformat()
        exchange = fit_exchange(messages, now, self.max_exchange_bytes)
        payload = pack_exchange(exchange)

        appended = await self._append_script(
            keys=[
                self._session_key(account_id, session_id),
                self._history_key(account_id, session_id),
                self._sessions_index_key(account_id),
            ],
            args=[
                payload,
                self.max_exchanges,
                now,
                self.ttl_seconds,
                time.time(),
                session_id,
            ],
        )
        if not appended:
            raise SessionNotFoundError(
                f"session {session_id!r} not claimed for this account"
            )

    async def add_usage(
        self,
        account_id: str,
        session_id: str,
        prompt_tokens: int,
        completion_tokens: int,
        model: str,
    ) -> None:
        """Add one turn's provider-reported tokens to the session record.

        Skipped when the session no longer exists, so no partial record is created.
        """
        await self._add_usage_script(
            keys=[self._session_key(account_id, session_id)],
            args=[
                prompt_tokens,
                completion_tokens,
                model[:64],
                self.ttl_seconds,
            ],
        )

    async def read_recent(
        self, account_id: str, session_id: str, count: int = 10
    ) -> list[dict[str, Any]]:
        """The last ``count`` exchanges, oldest first, refreshing the TTL.

        ``count`` is capped at ``max_exchanges``; corrupt entries are skipped
        with a warning.

        Returns:
            List of exchange dicts [{ts, messages}, ...]
        """
        if count <= 0:
            return []
        count = min(count, self.max_exchanges)

        hist_key = self._history_key(account_id, session_id)
        index_key = self._sessions_index_key(account_id)

        async with self.redis.pipeline(transaction=False) as pipe:
            pipe.expire(self._session_key(account_id, session_id), self.ttl_seconds)
            pipe.expire(hist_key, self.ttl_seconds)
            pipe.expire(index_key, self.ttl_seconds)
            pipe.zadd(index_key, {session_id: time.time()})
            pipe.lrange(hist_key, -count, -1)
            replies = await pipe.execute()
        items = replies[-1]

        out: list[dict[str, Any]] = []
        for item in items:
            try:
                out.append(unpack_exchange(item))
            except (json.JSONDecodeError, TypeError, ValueError, zlib.error):
                logger.warning(
                    json.dumps(
                        {
                            "event": "history_entry_corrupt",
                            "account_id": account_id,
                            "session_id": session_id,
                        }
                    )
                )
        return out

    async def touch(self, account_id: str, session_id: str) -> None:
        """Refresh the session's TTL and recency."""
        index_key = self._sessions_index_key(account_id)
        async with self.redis.pipeline(transaction=False) as pipe:
            pipe.expire(self._session_key(account_id, session_id), self.ttl_seconds)
            pipe.expire(self._history_key(account_id, session_id), self.ttl_seconds)
            pipe.expire(index_key, self.ttl_seconds)
            pipe.zadd(index_key, {session_id: time.time()})
            await pipe.execute()

    async def list_sessions(
        self, account_id: str, limit: int = 100, offset: int = 0
    ) -> list[dict[str, Any]]:
        """The owner's live sessions, most recent activity first (metadata only).

        Paged over the activity index, so a caller never asks Redis for every
        session an account ever had.
        """
        limit = max(1, min(limit, 500))
        offset = max(0, offset)
        index_key = self._sessions_index_key(account_id)
        ids = [
            _text(raw)
            for raw in await self.redis.zrevrange(index_key, offset, offset + limit - 1)
        ]
        if not ids:
            return []
        pipe = self.redis.pipeline(transaction=False)
        for sid in ids:
            pipe.hgetall(self._session_key(account_id, sid))
        rows = await pipe.execute()
        sessions = []
        for sid, raw in zip(ids, rows, strict=True):
            record = self._decode_dict(raw)
            if not record:
                continue  # expired; the index sweep removes it
            sessions.append(
                {
                    "id": sid,
                    "created_at": record.get("created_at"),
                    "updated_at": record.get("updated_at"),
                    "turn_count": _int(record.get("turn_count")),
                    "prompt_tokens": _int(record.get("prompt_tokens")),
                    "completion_tokens": _int(record.get("completion_tokens")),
                    "last_model": record.get("last_model"),
                }
            )
        sessions.sort(key=lambda item: item.get("updated_at") or "", reverse=True)
        return sessions

    async def delete_session(self, account_id: str, session_id: str) -> bool:
        """Delete a session and its history; True if it existed.

        A turn still in flight then fails its persistence step instead of
        recreating a partial record.
        """
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.delete(self._session_key(account_id, session_id))
            pipe.delete(self._history_key(account_id, session_id))
            pipe.zrem(self._sessions_index_key(account_id), session_id)
            deleted, _history, _index = await pipe.execute()
        return bool(deleted)

    async def delete_all_sessions(self, account_id: str) -> int:
        """Delete every session the account owns; returns how many were removed."""
        index_key = self._sessions_index_key(account_id)
        legacy_key = self._legacy_sessions_index_key(account_id)
        removed = 0

        # Members not yet moved into the ZSET still own their hashes; drain the
        # old SET first so an account delete never leaves session data behind.
        while True:
            legacy_ids = [
                _text(raw) for raw in await self.redis.spop(legacy_key, 500)
            ]
            if not legacy_ids:
                break
            async with self.redis.pipeline(transaction=False) as pipe:
                for session_id in legacy_ids:
                    pipe.delete(self._session_key(account_id, session_id))
                    pipe.delete(self._history_key(account_id, session_id))
                results = await pipe.execute()
            removed += sum(1 for pos in range(0, len(results), 2) if results[pos])

        while True:
            ids = [
                _text(raw)
                for raw in await self.redis.zrange(index_key, 0, 499)
            ]
            if not ids:
                break
            async with self.redis.pipeline(transaction=False) as pipe:
                for session_id in ids:
                    pipe.delete(self._session_key(account_id, session_id))
                    pipe.delete(self._history_key(account_id, session_id))
                results = await pipe.execute()
            removed += sum(1 for pos in range(0, len(results), 2) if results[pos])
            await self.redis.zrem(index_key, *ids)
        await self.redis.delete(
            index_key,
            legacy_key,
            f"pgw:user:{account_id}:sessions:swept",
        )
        return removed

    async def _migrate_legacy_index(self, account_id: str) -> None:
        """Move a bounded batch of the old SET index into the activity ZSET.

        Runs on the request path while the index is migrated, at most
        ``MIGRATE_BATCH`` members per call, so the one-time cost is spread out
        instead of a 100k-member block. After the SET is empty the account is
        remembered for the life of the process.
        """
        if account_id in _MIGRATED:
            return
        legacy = self._legacy_sessions_index_key(account_id)
        index_key = self._sessions_index_key(account_id)
        for _ in range(2):
            members = await self.redis.spop(legacy, MIGRATE_BATCH)
            if not members:
                _MIGRATED.add(account_id)
                return
            now = time.time()
            async with self.redis.pipeline(transaction=False) as pipe:
                for raw in members:
                    pipe.zadd(index_key, {_text(raw): now})
                pipe.expire(index_key, self.ttl_seconds)
                await pipe.execute()

    async def _cleanup_stale_sessions(self, account_id: str) -> None:
        """Drop expired IDs and a bounded batch of vanished records from the index.

        Runs on the request path, so it is throttled to once per
        ``CLEANUP_INTERVAL_SECONDS`` per account. Expiry is a ZSET range
        delete; only a small oldest-first batch is checked for a hash that
        disappeared before its score did.
        """
        gate = self._sweep_gate()
        now_mono = time.monotonic()
        if gate.get(account_id, 0.0) > now_mono:
            return
        if len(gate) >= _SWEEP_GATE_MAX:
            for stale_account in [a for a, until in gate.items() if until <= now_mono]:
                del gate[stale_account]
            if len(gate) >= _SWEEP_GATE_MAX:
                gate.clear()
        gate[account_id] = now_mono + CLEANUP_INTERVAL_SECONDS
        swept = await self.redis.set(
            f"pgw:user:{account_id}:sessions:swept",
            "1",
            nx=True,
            ex=CLEANUP_INTERVAL_SECONDS,
        )
        if not swept:
            return
        index_key = self._sessions_index_key(account_id)
        await self.redis.zremrangebyscore(
            index_key, "-inf", time.time() - self.ttl_seconds
        )
        member_ids = [
            _text(raw) for raw in await self.redis.zrange(index_key, 0, CLEANUP_BATCH - 1)
        ]
        if not member_ids:
            return
        pipe = self.redis.pipeline(transaction=False)
        for sid in member_ids:
            pipe.exists(self._session_key(account_id, sid))
        alive = await pipe.execute()
        stale = [sid for sid, exists in zip(member_ids, alive, strict=True) if not exists]
        if stale:
            await self.redis.zrem(index_key, *stale)

    def _sweep_gate(self) -> dict[str, float]:
        """Per-client map of account -> monotonic time its next sweep check is due."""
        gate = getattr(self.redis, _SWEEP_GATE_ATTR, None)
        if gate is None:
            gate = {}
            try:
                setattr(self.redis, _SWEEP_GATE_ATTR, gate)
            except AttributeError:
                pass  # a client that takes no attributes just keeps the Redis marker
        return gate

    async def live_session_count(self) -> int:
        """Session records across all accounts (history, lock and index keys excluded)."""
        count = 0
        async for raw in self.redis.scan_iter(
            match="pgw:user:*:sessions:z", count=500
        ):
            count += int(await self.redis.zcard(_text(raw)))
        # Members not yet migrated from the old SET index still count.
        async for raw in self.redis.scan_iter(
            match="pgw:user:*:sessions", count=500
        ):
            count += int(await self.redis.scard(_text(raw)))
        return count

    def _decode_dict(self, data: dict[Any, Any]) -> dict[str, Any]:
        """Decode a Redis hash (bytes or str)."""
        if not data:
            return {}
        return {
            (_text(k)): (_text(v))
            for k, v in data.items()
        }
