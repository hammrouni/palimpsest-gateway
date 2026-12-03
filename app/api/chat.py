"""``POST /v1/chat/completions`` with server-side session history.

Each request runs the same steps, streaming or not:

1. admission (per-user cap, pool low-water mark)
2. session binding: a supplied ``X-Session-ID`` must belong to the caller
3. the per-session turn lock, held until the turn is persisted
4. context assembly, then the bounded failover loop
5. persistence, settlement and exactly one request-log record

Only step 5 differs: a blocking turn finishes in the handler, a streaming turn
finishes in the SSE generator once the provider stream ends.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Annotated

import anyio
from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from app.api.deps import get_current_account, get_store
from app.config import get_settings
from app.context.rebuild import (
    SessionRef,
    _strip_tool_messages,
    client_sends_history,
    first_attempt_messages,
    rebuild,
    turn_to_persist,
)
from app.core.ids import new_id
from app.core.redact import redact
from app.errors import GatewayError
from app.logging.request_logger import log_request
from app.pool.registry import PoolRegistry
from app.pool.tokens import add_tokens
from app.provider.adapter import AttemptResult
from app.router import live as live_feed
from app.router.exhaustion import PoolExhaustedError, render_exhausted, render_fatal
from app.router.failover import FailoverTrace, capacity_refusal, execute_with_failover
from app.router.groups import is_explicit
from app.router.learning import Needs, model_refused, record_request_refused
from app.router.master import effective_model
from app.router.rebuild import identity_rebuild
from app.router.supermode import is_supermode, needs_of, rank_models
from app.router.supermode_stats import record as record_supermode
from app.router.target import display_name
from app.schemas.chat import (
    ChatCompletionRequest,
    ChatCompletionResponse,
    ChatMessage,
    generate_chat_id,
)
from app.session.policy import (
    LockWaitAbandoned,
    SessionBusy,
    TurnLock,
    acquire_turn_lock,
    release_turn_lock,
)
from app.session.store import SessionStore
from app.settlement import SettlementInput, admit, refund, settle
from app.store.redis_store import RedisStore
from app.usage.calls import record as record_call
from app.usage.store import SERVED_OUTCOMES, UsageStore, track

router = APIRouter(prefix="/v1", tags=["chat"])
logger = logging.getLogger("palimpsest.chat")

_CLIENT_REQUEST_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
SESSION_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")


def valid_session_id(session_id: str) -> bool:
    """Allowed characters, within ``max_session_id_length``."""
    return bool(SESSION_ID_PATTERN.fullmatch(session_id)) and (
        len(session_id) <= get_settings().max_session_id_length
    )


_PROVIDER_PARAMS = (
    "temperature",
    "max_tokens",
    "max_completion_tokens",
    "top_p",
    "frequency_penalty",
    "presence_penalty",
    "stop",
    "seed",
    "n",
    "tools",
    "tool_choice",
    "parallel_tool_calls",
)


def _provider_kwargs(request: ChatCompletionRequest) -> dict:
    """Non-None generation params to forward to the provider."""
    return {
        key: getattr(request, key)
        for key in _PROVIDER_PARAMS
        if getattr(request, key, None) is not None
    }


def _extract_usage(usage: object) -> tuple[int, int, int]:
    """Prompt/completion/total tokens from a litellm ``Usage`` object.

    Estimates the split only when the provider returned just ``total_tokens``.
    """
    total_tokens = getattr(usage, "total_tokens", 0) or 0
    prompt_tokens = getattr(usage, "prompt_tokens", None)
    completion_tokens = getattr(usage, "completion_tokens", None)
    if prompt_tokens is None or completion_tokens is None:
        prompt_tokens = int(total_tokens * 0.3)
        completion_tokens = total_tokens - prompt_tokens
    return prompt_tokens, completion_tokens, total_tokens


def _extract_assistant_message(response: object) -> tuple[dict, int, int, int]:
    """The assistant message (``tool_calls`` included) and token usage."""
    prompt_tokens, completion_tokens, total_tokens = _extract_usage(response.usage)
    # Drop null provider fields but keep ``content``: tool-call messages carry null.
    assistant_message = {
        k: v
        for k, v in response.choices[0].message.model_dump().items()
        if v is not None
    }
    assistant_message.setdefault("content", None)
    return assistant_message, prompt_tokens, completion_tokens, total_tokens


def _message_dict(message: ChatMessage) -> dict:
    """A request message without unset optional fields; ``content`` is always kept."""
    data = message.model_dump(exclude_none=True)
    data.setdefault("content", None)
    return data


def _client_chunk(chunk: object, model: str, chat_id: str) -> dict:
    """A chunk as the client sees it: gateway id and model, no provider fingerprint."""
    data = chunk.model_dump()
    if "id" in data:
        data["id"] = chat_id
    if "model" in data:
        data["model"] = model
    data.pop("system_fingerprint", None)
    return data


def _delta_parts(delta: object) -> tuple[str, list]:
    """``(content, tool_call_deltas)`` from a streamed delta (object or dict)."""
    if isinstance(delta, dict):
        content, tool_calls = delta.get("content"), delta.get("tool_calls")
    else:
        content = getattr(delta, "content", None)
        tool_calls = getattr(delta, "tool_calls", None)
    return (content if isinstance(content, str) else ""), (tool_calls or [])


def _merge_tool_calls(acc: dict[int, dict], deltas: list) -> None:
    """Fold streamed ``tool_calls`` deltas into complete calls, keyed by ``index``."""
    for delta in deltas:
        d = delta if isinstance(delta, dict) else delta.model_dump(exclude_none=True)
        entry = acc.setdefault(
            d.get("index") or 0,
            {"id": None, "type": "function", "function": {"name": "", "arguments": ""}},
        )
        if d.get("id"):
            entry["id"] = d["id"]
        if d.get("type"):
            entry["type"] = d["type"]
        fn = d.get("function") or {}
        entry["function"]["name"] += fn.get("name") or ""
        entry["function"]["arguments"] += fn.get("arguments") or ""


def _describe_stream_error(exc: Exception) -> tuple[str, int | None]:
    """The log label and the provider status (None if absent).

    The label is ``stream:<ExceptionType>[ <status>]``. The message is not part
    of it; the caller logs the message separately, after redaction.
    """
    status = getattr(exc, "status_code", None)
    return (f"stream:{type(exc).__name__}" + (
        f" {status}" if isinstance(status, int) else ""
    ), status if isinstance(status, int) else None)


@dataclass
class _Turn:
    """State shared by one request's helpers: identity, timing and stores."""

    account_id: str
    request_id: str
    settle_id: str
    # What the client sees: the bare model name, never a provider-qualified target.
    model: str
    stream: bool
    started: float
    redis: object
    session_store: SessionStore
    # What the router is asked for: ``model``, or ``<provider>/<model>`` when a
    # supermode pick or a client pinned one provider. Defaults to ``model``.
    routing_model: str = ""
    session_id: str | None = None
    # Provider-reported usage; None until known (or if never reported).
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    # Exception type and status when the provider stream broke mid-reply.
    stream_error: str | None = None
    # True once the SSE generator has begun running.
    stream_started: bool = False
    # Milliseconds until the first streamed chunk reached the client.
    first_chunk_ms: int | None = None
    # Seconds the client was told to wait (Retry-After) on a throttled refusal.
    retry_after_s: int | None = None
    # Supermode: the request named ``palimpsest/supermode`` and ``model`` is the
    # gateway's pick; ``needs`` ranks the next model if this one cannot serve.
    supermode: bool = False
    needs: Needs | None = None
    # Supermode statistics: the model first picked and each move to another one.
    picked: str | None = None
    hops: list[dict] = field(default_factory=list)
    # Why a request was refused before any provider call (which keys were held back).
    note: str | None = None
    # The Live Flow page is open: send it what this request does, as it happens.
    live: bool = False
    # For the call history: what the client asked for and how it was routed.
    requested: str = ""
    routed_by: str | None = None
    tools: bool = False
    started_wall: float = field(default_factory=time.time)
    # When the whole request, every model of a supermode request included, must be over.
    deadline: float = field(default_factory=lambda: time.monotonic() + get_settings().provider_timeout * 2)
    # The ASGI request state, so an error raised after this turn logged itself is
    # not recorded a second time by the global exception handler.
    request_state: object | None = None

    def __post_init__(self) -> None:
        if not self.routing_model:
            self.routing_model = self.model

    def latency_ms(self) -> int:
        return int((time.monotonic() - self.started) * 1000)

    def emit(self, event: dict) -> None:
        """Send one event to the Live Flow page, if it is open (never delays the request)."""
        if self.live:
            track(live_feed.emit(self.redis, {"rid": self.request_id, **event}))

    def headers(self) -> dict[str, str]:
        headers = {"X-Request-ID": self.request_id}
        if self.session_id:
            headers["X-Session-ID"] = self.session_id
        if self.supermode:
            headers["X-Palimpsest-Model"] = self.model
        return headers

    def log(
        self,
        status_code: int,
        outcome: str,
        *,
        trace: FailoverTrace | None = None,
        messages: list[dict] | None = None,
    ) -> None:
        """One request-log record and one usage record per terminal outcome."""
        # From here on this request has been recorded, whatever the handler sees.
        if self.request_state is not None:
            self.request_state.usage_recorded = True
        attempts = trace.attempts if trace is not None else ()
        self.emit({
            "kind": "done", "status_code": status_code, "outcome": outcome,
            "latency_ms": self.latency_ms(), "model": self.model, "stream": self.stream,
            "provider": next((a.provider.value for a in reversed(attempts)), None),
            "attempts": len(attempts), "ttft_ms": self.first_chunk_ms,
            "prompt_tokens": self.prompt_tokens, "completion_tokens": self.completion_tokens,
        })
        track(self._record_call(status_code, outcome, attempts))
        if self.supermode:
            track(self._record_supermode(status_code, outcome, attempts))
        log_request(
            request_id=self.request_id,
            settle_id=self.settle_id,
            account_id=self.account_id,
            session_id=self.session_id or "-",
            model=self.model,
            status_code=status_code,
            latency_ms=self.latency_ms(),
            stream=self.stream,
            outcome=outcome,
            chain=[a.key_id for a in attempts],
            messages=messages,
            prompt_tokens=self.prompt_tokens,
            completion_tokens=self.completion_tokens,
        )
        track(
            self._record_usage(
                status_code,
                outcome,
                len(attempts),
                [
                    {
                        "status_code": a.status_code,
                        "classification": a.classification,
                        "key_id": a.key_id,
                    }
                    for a in attempts
                    if a.outcome == "failed"
                ],
                next(
                    (a.key_id for a in reversed(attempts) if a.outcome == "success"),
                    None,
                ),
                # The provider that served it, or the last one tried.
                next((a.provider.value for a in reversed(attempts)), None),
            )
        )

    async def _record_call(self, status_code: int, outcome: str, attempts: tuple) -> None:
        """The call history: this request and every key and model it tried."""
        await record_call(
            self.redis,
            {
                "rid": self.request_id,
                "t0": int(self.started_wall * 1000),
                "t1": int(time.time() * 1000),
                "account_id": self.account_id,
                "requested": self.requested,
                "model": self.model,
                "routed_by": self.routed_by,
                "stream": self.stream,
                "tools": self.tools,
                "status_code": status_code,
                "outcome": outcome,
                "latency_ms": self.latency_ms(),
                "ttft_ms": self.first_chunk_ms,
                "prompt_tokens": self.prompt_tokens,
                "completion_tokens": self.completion_tokens,
                "attempts": [
                    {
                        "key_id": a.key_id,
                        "provider": a.provider.value,
                        "model": a.model,
                        "ok": a.outcome == "success",
                        "status_code": a.status_code,
                        "classification": a.classification,
                        "reason": a.reason,
                        "detail": a.detail,
                        "ms": a.ms,
                    }
                    for a in attempts
                    if a.outcome != "skipped"
                ],
                "hops": self.hops,
                "note": self.note,
            },
        )

    async def _record_supermode(self, status_code: int, outcome: str, attempts: tuple) -> None:
        """Supermode statistics: what was picked, who answered, where it moved on."""
        served = (
            self.routing_model
            if outcome in SERVED_OUTCOMES and status_code < 400
            else None
        )
        needs = self.needs
        await record_supermode(
            self.redis,
            {
                "request_id": self.request_id,
                "account_id": self.account_id,
                "picked": self.picked,
                "served": served,
                "provider": next((a.provider.value for a in reversed(attempts)), None),
                "outcome": outcome,
                "status_code": status_code,
                "latency_ms": self.latency_ms(),
                "attempts": len(attempts),
                "hops": self.hops,
                "needs": {
                    "tokens": needs.tokens if needs else None,
                    "vision": bool(needs and needs.vision),
                    "tools": bool(needs and needs.tools),
                },
            },
        )

    async def _record_usage(
        self,
        status_code: int,
        outcome: str,
        attempts: int,
        failures: list[dict],
        key_id: str | None = None,
        provider: str | None = None,
    ) -> None:
        """Operator statistics: recent requests, day counters, key and session tokens."""
        if self.stream_error:
            failures = [
                *failures,
                {"status_code": None, "classification": self.stream_error},
            ]
        await UsageStore(self.redis).record_request(
            request_id=self.request_id,
            account_id=self.account_id,
            session_id=self.session_id,
            model=self.model,
            status_code=status_code,
            outcome=outcome,
            latency_ms=self.latency_ms(),
            stream=self.stream,
            attempts=attempts,
            prompt_tokens=self.prompt_tokens,
            completion_tokens=self.completion_tokens,
            failures=failures,
            provider=provider,
            key_id=key_id,
            ttft_ms=self.first_chunk_ms,
            retry_after_s=self.retry_after_s,
        )
        if (
            outcome not in SERVED_OUTCOMES
            or self.prompt_tokens is None
            or self.completion_tokens is None
        ):
            return
        if key_id:
            record = await PoolRegistry(self.redis).get(key_id)
            if record is not None:
                await add_tokens(
                    self.redis, record, self.prompt_tokens + self.completion_tokens
                )
        if self.session_id:
            await self.session_store.add_usage(
                self.account_id,
                self.session_id,
                self.prompt_tokens,
                self.completion_tokens,
                self.model,
            )

    async def settle(
        self, trace: FailoverTrace, status_code: int, *, quiet: bool = False
    ) -> bool:
        """Settle this request; ``quiet`` logs a failure instead of raising.

        Returns False only when settlement itself failed. A normal no-op (no
        key served, the key's cap guard, a duplicate) is not a failure.
        """
        try:
            result = await settle(
                SettlementInput(
                    request_id=self.settle_id,
                    account_id=self.account_id,
                    session_id=self.session_id,
                    model=self.model,
                    trace=trace,
                    status_code=status_code,
                    latency_ms=self.latency_ms(),
                    stream=self.stream,
                ),
                redis=self.redis,
            )
            return not result.failed
        except Exception:
            if not quiet:
                raise
            logger.error(
                "settlement failed for request_id=%s session_id=%s",
                self.request_id,
                self.session_id,
                exc_info=True,
            )
            return False

    def error(self, err: GatewayError) -> GatewayError:
        """Attach this request's identity headers to an error about to be raised."""
        err.headers = {**(err.headers or {}), **self.headers()}
        retry_after = err.headers.get("Retry-After")
        if retry_after and retry_after.isdigit():
            self.retry_after_s = int(retry_after)
        return err


# Whether the Live Flow page is open is re-read at most this often (per Redis
# client): every request asked, though the answer changes once per page visit.
_WATCHING_CACHE_SECONDS = 1.0
_WATCHING_CACHE_ATTR = "_pgw_live_watching"


async def _watching(redis: object) -> bool:
    """``live_feed.watching``, reused for ``_WATCHING_CACHE_SECONDS``."""
    cached = getattr(redis, _WATCHING_CACHE_ATTR, None)
    now = time.monotonic()
    if cached is not None and now - cached[0] < _WATCHING_CACHE_SECONDS:
        return cached[1]
    value = await live_feed.watching(redis)
    try:
        setattr(redis, _WATCHING_CACHE_ATTR, (now, value))
    except AttributeError:
        pass  # a client that takes no attributes is simply never cached
    return value


def _busy_response(turn: _Turn, busy: SessionBusy) -> JSONResponse:
    return JSONResponse(
        status_code=423,
        content={
            "error": {
                "message": "Session is currently busy. Please retry shortly.",
                "type": "invalid_request_error",
                "code": "session_busy",
                "param": None,
            }
        },
        headers={
            **turn.headers(),
            "X-Palimpsest-Session-Busy": "true",
            "X-Palimpsest-Retry-After": str(busy.retry_after_ms),
        },
    )


def _empty_trace(model: str) -> FailoverTrace:
    """The trace of a request that failed before any provider attempt."""
    return FailoverTrace(model=model, attempts=(), terminal="fatal", retry_count=0)


def _seconds_until(moment: datetime | None) -> int | None:
    """Whole seconds from now until ``moment`` (at least 1), or None."""
    if moment is None:
        return None
    seconds = math.ceil((moment - datetime.now(UTC)).total_seconds())
    return max(1, seconds)


async def _refusal_note(registry: PoolRegistry, model: str) -> str | None:
    """Which keys are held back for ``model`` and why, for the call history."""
    try:
        names = {model, await display_name(registry, model)}
        parts: list[str] = []
        for view in await registry.list_states():
            held = [c for c in view.cooling_models if c.get("model") in names]
            if view.state.value != "active" and view.reason:
                parts.append(f"{view.provider.value} {view.id[-6:]}: key {view.reason}")
            for entry in held:
                left = int(entry.get("seconds_remaining") or 0)
                parts.append(
                    f"{view.provider.value} {view.id[-6:]}: model {entry.get('reason') or 'paused'} {left}s"
                )
        return "; ".join(parts)[:400] or None
    except Exception:
        return None


async def _admit(turn: _Turn) -> None:
    """Admission gate; a rejection costs nothing."""
    try:
        admission = await admit(turn.account_id, redis=turn.redis)
    except Exception as err:  # Redis fault in the gate: fail closed
        logger.error(
            "admission check failed for request_id=%s", turn.request_id, exc_info=True
        )
        turn.log(503, "error_5xx")
        raise turn.error(
            GatewayError(
                message="Service temporarily unavailable.",
                status_code=503,
                error_type="api_error",
                code="service_unavailable",
            )
        ) from err
    if not admission.admitted:
        # Tell the client when to come back, as the pool-exhausted 429 does.
        wait = _seconds_until(admission.next_reset)
        err = turn.error(
            GatewayError(
                message=admission.message,
                status_code=429,
                error_type="rate_limit_error",
                code=admission.code,
                headers={"Retry-After": str(wait)} if wait is not None else None,
            )
        )
        turn.log(
            429,
            "rejected_user_cap"
            if admission.code == "user_quota_exhausted"
            else "rejected_pool_low_water",
        )
        raise err


async def _bind_session(turn: _Turn, x_session_id: str | None) -> dict | None:
    """Resolve the turn's session before taking the lock (no writes).

    An ID this account has not claimed is a 404 unless ``auto_create_sessions``
    is on; without an ID a fresh session is issued. Returns the metadata of an
    existing session, else None.
    """
    if not x_session_id:
        turn.session_id = new_id()
        return None

    if not valid_session_id(x_session_id):
        await refund(turn.account_id, redis=turn.redis)
        turn.log(422, "rejected_422")
        raise turn.error(
            GatewayError(
                message="Invalid session ID format",
                status_code=422,
                error_type="invalid_request_error",
                code="invalid_request",
            )
        )

    metadata = await turn.session_store.get_metadata(turn.account_id, x_session_id)
    turn.session_id = x_session_id
    if not metadata and get_settings().auto_create_sessions:
        return None  # claimed under the lock in _assemble
    if not metadata:
        await refund(turn.account_id, redis=turn.redis)
        turn.log(404, "rejected_404")
        # The session ID is not echoed for a session the caller does not own.
        raise GatewayError(
            message="Session not found.",
            status_code=404,
            error_type="invalid_request_error",
            code="session_not_found",
            headers={"X-Request-ID": turn.request_id},
        )
    return metadata


async def _assemble(
    turn: _Turn, request: ChatCompletionRequest, metadata: dict | None
) -> tuple[list[dict], list[dict], SessionRef]:
    """Claim the session and build the provider messages (under the lock).

    Returns ``(current_messages, provider_messages, session_ref)``.
    """
    try:
        store = turn.session_store
        if metadata is None:
            metadata = await store.create_or_claim(turn.account_id, turn.session_id)
        # An existing session is not re-read under the lock: ``_bind_session``
        # just read (and refreshed) it, only ``turn_count`` is used from it, and
        # nothing downstream depends on that count being current.

        current_messages = [_message_dict(m) for m in request.messages]
        # A client that resends its own history does not need the stored copy,
        # and reading it just to discard it can pull megabytes per turn.
        exchanges = (
            await store.read_recent(turn.account_id, turn.session_id)
            if request.use_history and not client_sends_history(current_messages)
            else []
        )
        provider_messages = first_attempt_messages(
            current_messages, exchanges, has_tools=bool(request.tools)
        )
        session_ref = SessionRef(
            account_id=turn.account_id,
            session_id=turn.session_id,
            turn_count=int((metadata or {}).get("turn_count") or 0),
            redis=store.redis,
        )
        return current_messages, provider_messages, session_ref
    except Exception as exc:
        await refund(turn.account_id, redis=turn.redis)
        turn.log(500, "error_5xx")
        raise turn.error(
            GatewayError(
                message="Internal error",
                status_code=500,
                error_type="api_error",
                code="internal_error",
            )
        ) from exc


async def _unexpected_failure(
    turn: _Turn, trace: FailoverTrace | None, exc: Exception
) -> GatewayError:
    """Settle, log and render an unexpected error in the provider phase.

    A trace from a successful provider call is kept so the consumed call is
    still metered against the key that served it.
    """
    trace = trace or _empty_trace(turn.model)
    turn.log(503, "error_5xx", trace=trace)
    await turn.settle(trace, 503, quiet=True)
    logger.error(
        "provider phase failed for request_id=%s", turn.request_id, exc_info=exc
    )
    return turn.error(
        GatewayError(
            message="Provider call failed",
            status_code=503,
            error_type="api_error",
            code="provider_unavailable",
        )
    )


async def _next_supermode_model(turn: _Turn, tried: list[str]) -> str | None:
    """The best model not tried yet that can serve now, or None (also outside supermode)."""
    if not turn.supermode or turn.needs is None:
        return None
    settings = get_settings()
    if len(tried) > settings.supermode_fallback_models or time.monotonic() >= turn.deadline:
        return None
    ranked = await rank_models(
        PoolRegistry(turn.redis), turn.needs, limit=1, exclude=frozenset(tried)
    )
    return ranked[0] if ranked else None


async def _run_failover(
    turn: _Turn,
    request: ChatCompletionRequest,
    provider_messages: list[dict],
    session_ref: SessionRef,
) -> tuple[AttemptResult, FailoverTrace]:
    """Run the failover loop and return a successful attempt.

    Every failure is settled, logged and raised here, before any byte reaches
    the client, so a failed stream is a plain JSON error, never an SSE event.
    """
    extra = {"stream": True} if turn.stream else {}
    trace = None
    has_tools = bool(request.tools)

    if request.use_history and not has_tools:

        async def rebuild_hook(
            messages: list[dict], session: object, attempt_index: int
        ) -> list[dict]:
            rebuilt = await rebuild(messages, session, attempt_index)
            return _strip_tool_messages(rebuilt)
    elif request.use_history:
        rebuild_hook = rebuild
    else:
        rebuild_hook = identity_rebuild

    # Supermode moves to the next model when every key of this one is spent or
    # the model turns the request down. The next model is ranked again live, so
    # keys paused by this very request are already out of the running.
    turn.deadline = time.monotonic() + get_settings().provider_timeout * 2
    earlier: tuple = ()
    tried: list[str] = []
    refused_request: list[str] = []
    model = turn.routing_model
    while True:
        turn.routing_model = model
        tried.append(model)
        try:
            result, trace = await execute_with_failover(
                PoolRegistry(turn.redis),
                model,
                provider_messages,
                session=session_ref,
                rebuild_hook=rebuild_hook,
                observer=turn.emit if turn.live else None,
                deadline=turn.deadline,
                **extra,
                **_provider_kwargs(request),
            )
        except PoolExhaustedError as exc:
            if exc.trace is not None:
                earlier = (*earlier, *exc.trace.attempts)
            following = await _next_supermode_model(turn, tried)
            if following is not None:
                logger.info(
                    "supermode fallback request_id=%s from=%s to=%s cause=exhausted",
                    turn.request_id, model, following,
                )
                turn.hops.append({"from": model, "to": following, "cause": "exhausted"})
                turn.emit({"kind": "hop", **turn.hops[-1]})
                model = following
                turn.model = await display_name(PoolRegistry(turn.redis), following)
                continue
            if exc.trace is not None:
                exc.trace = replace(exc.trace, attempts=earlier)
            rendered = turn.error(render_exhausted(exc, model=turn.model))
            if exc.trace is not None:
                await turn.settle(exc.trace, rendered.status_code, quiet=True)
            outcome = "exhausted_429" if rendered.status_code == 429 else "exhausted_503"
            turn.log(rendered.status_code, outcome, trace=exc.trace)
            raise rendered from exc
        except Exception as exc:
            raise await _unexpected_failure(turn, trace, exc) from exc
        if result.ok and is_explicit(model):
            # A group or key pin names no model the client could price or chart:
            # report the model that actually answered.
            turn.model = trace.model
        cause = (
            model_refused(result.error)
            if not result.ok and turn.supermode and result.error is not None
            else None
        )
        if cause is not None:
            following = await _next_supermode_model(turn, tried)
            if following is not None:
                earlier = (*earlier, *trace.attempts)
                if cause == "request":
                    refused_request.append(model)
                logger.info(
                    "supermode fallback request_id=%s from=%s to=%s cause=%s",
                    turn.request_id, model, following, cause,
                )
                turn.hops.append({"from": model, "to": following, "cause": cause})
                turn.emit({"kind": "hop", **turn.hops[-1]})
                model = following
                turn.model = await display_name(PoolRegistry(turn.redis), following)
                continue
        if earlier:
            trace = replace(trace, attempts=(*earlier, *trace.attempts))
        if result.ok and refused_request:
            # Another model took what these refused: the refusal was theirs.
            await record_request_refused(turn.redis, refused_request)
        break

    if not result.ok:
        classification = trace.classification
        if classification is not None and classification.state == "fatal":
            err = render_fatal(classification, trace.retry_count)
        else:
            err = GatewayError(
                message="Provider call failed",
                status_code=503,
                error_type="api_error",
                code="provider_unavailable",
            )
        turn.error(err)
        await turn.settle(trace, err.status_code, quiet=True)
        turn.log(err.status_code, "error_5xx", trace=trace)
        raise err
    return result, trace


async def _persist(
    turn: _Turn, current_messages: list[dict], assistant_message: dict
) -> bool:
    """Append the turn to session history; False (logged) on failure.

    The provider call is already spent, so a persistence fault must not
    discard the completion.
    """
    try:
        exchange = [*turn_to_persist(current_messages), assistant_message]
        # The append script also refreshes every TTL and the activity score,
        # so no separate ``touch()`` round trip is needed.
        await turn.session_store.append_exchange(
            turn.account_id, turn.session_id, exchange
        )
        return True
    except Exception:
        logger.error(
            "persistence failed for request_id=%s session_id=%s",
            turn.request_id,
            turn.session_id,
            exc_info=True,
        )
        return False


class _StreamDeadlineExceeded(Exception):
    """The stream ran past ``stream_max_seconds`` since the request arrived."""


_END = object()


async def _close_provider_stream(response: object) -> None:
    """Close the provider stream now, so its upstream connection is released.

    A relay that ends early (client gone, deadline, broken stream) otherwise
    leaves litellm's stream, and the HTTP connection under it, open until
    garbage collection, and a disconnected client kept the provider generating.
    """
    aclose = getattr(response, "aclose", None)
    if aclose is None:
        return
    try:
        await aclose()
    except Exception:
        logger.debug("closing the provider stream failed", exc_info=True)


async def _stream_chunks(
    turn: _Turn,
    result: AttemptResult,
    trace: FailoverTrace,
    current_messages: list[dict],
    turn_lock: TurnLock,
) -> AsyncIterator[str]:
    """Relay an established provider stream as SSE.

    A failure while reading chunks is a mid-stream failure: one SSE error
    event, then a stop, with no ``[DONE]`` and no retry. So is a stream still
    running ``stream_max_seconds`` after the request arrived. Persistence,
    settlement, closing the provider stream and the lock release run under a
    shielded scope: a client that disconnects (an OpenAI SDK closes as soon as
    it sees ``[DONE]``) must not drop a completed turn or leave the session
    locked.
    """
    turn.stream_started = True
    chat_id = generate_chat_id()
    finalized = False  # settled and logged; a disconnect must not repeat it
    lock_released = False
    deadline = turn.started + get_settings().stream_max_seconds
    try:
        content = ""
        tool_calls: dict[int, dict] = {}
        try:
            iterator = result.response.__aiter__()
            while True:
                # Only the read is bounded, never the ``yield``: a cancel scope
                # must not stay open while the generator is suspended.
                with anyio.move_on_after(max(0.0, deadline - time.monotonic())) as scope:
                    try:
                        chunk = await iterator.__anext__()
                    except StopAsyncIteration:
                        chunk = _END
                if scope.cancelled_caught:
                    raise _StreamDeadlineExceeded()
                if chunk is _END:
                    break
                usage = getattr(chunk, "usage", None)
                if usage:
                    p, c, total = _extract_usage(usage)
                    if total:
                        turn.prompt_tokens, turn.completion_tokens = p, c
                    if not chunk.choices:
                        continue  # usage-only chunk; not forwarded
                if chunk.choices:
                    piece, deltas = _delta_parts(
                        getattr(chunk.choices[0], "delta", None)
                    )
                    content += piece
                    _merge_tool_calls(tool_calls, deltas)
                    if turn.first_chunk_ms is None:
                        turn.first_chunk_ms = turn.latency_ms()
                yield f"data: {json.dumps(_client_chunk(chunk, turn.model, chat_id))}\n\n"
        except Exception as exc:
            # The client gets a generic error; the cause (type and status,
            # never the message) goes to the log and the Requests page.
            if isinstance(exc, _StreamDeadlineExceeded):
                stream_error, stream_status = "stream:deadline", None
                settle_status = 504
                code = "stream_deadline_exceeded"
                message = "Stream exceeded the gateway's time limit."
                detail = f"stream_max_seconds={get_settings().stream_max_seconds:g}"
            else:
                stream_error, stream_status = _describe_stream_error(exc)
                # The provider's own status when it gave one, otherwise 502.
                settle_status = (
                    stream_status if stream_status and stream_status >= 400 else 502
                )
                code, message = "provider_stream_interrupted", "Provider stream interrupted."
                detail = " ".join(redact(str(getattr(exc, "message", exc))).split())[:300]
            turn.stream_error = stream_error
            logger.warning(
                "provider stream interrupted request_id=%s cause=%s status=%s detail=%s",
                turn.request_id,
                stream_error,
                stream_status,
                detail,
            )
            finalized = True
            with anyio.CancelScope(shield=True):
                await turn.settle(trace, settle_status, quiet=True)
                turn.log(
                    settle_status,
                    "stream_interrupted",
                    trace=trace,
                    messages=current_messages,
                )
            error = {
                "error": {
                    "type": "api_error",
                    "message": message,
                    "code": code,
                    "param": None,
                }
            }
            yield f"data: {json.dumps(error)}\n\n"
            return

        assistant_message: dict = {
            "role": "assistant",
            "content": content or (None if tool_calls else ""),
        }
        if tool_calls:
            assistant_message["tool_calls"] = [
                tool_calls[i] for i in sorted(tool_calls)
            ]
        # Finish the turn before telling the client it is done: a disconnect
        # right after ``[DONE]`` must not lose the exchange, the settlement or
        # the session lock.
        with anyio.CancelScope(shield=True):
            persisted = await _persist(turn, current_messages, assistant_message)
            # A consumed provider call is always settled, even if persistence
            # failed. Only a settlement fault counts against the outcome: a
            # cap-guard or duplicate no-op is a normal settlement.
            settled = await turn.settle(trace, 200, quiet=True)
            finalized = True
            turn.log(
                200,
                "success" if persisted and settled else "success_persist_failed",
                trace=trace,
                messages=current_messages if persisted else None,
            )
            lock_released = True
            await release_turn_lock(turn_lock)
        yield "data: [DONE]\n\n"
    except (GeneratorExit, asyncio.CancelledError):
        # Client disconnect after the provider call: meter the consumed call
        # and record it. The partial reply is not persisted, as for a provider
        # error mid-stream: a truncated answer replayed as history would read
        # as something the model finished saying. Shielded so the
        # cancellation cannot interrupt the writes.
        if not finalized:
            finalized = True
            with anyio.CancelScope(shield=True):
                await turn.settle(trace, 200, quiet=True)
                turn.log(
                    200, "stream_interrupted", trace=trace, messages=current_messages
                )
        raise
    finally:
        with anyio.CancelScope(shield=True):
            await _close_provider_stream(result.response)
            if not lock_released:
                await release_turn_lock(turn_lock)


class _TurnStreamingResponse(StreamingResponse):
    """Finalizes the turn however the response ends.

    Starlette never closes the body iterator, so a client that disconnects
    early would leave the generator suspended (or never started) and the
    session lock renewed forever.
    """

    def __init__(self, body: AsyncIterator[str], on_close, **kwargs) -> None:
        super().__init__(body, **kwargs)
        self._on_close = on_close

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self._on_close()


def _stream_response(
    turn: _Turn,
    result: AttemptResult,
    trace: FailoverTrace,
    current_messages: list[dict],
    turn_lock: TurnLock,
) -> StreamingResponse:
    body = _stream_chunks(turn, result, trace, current_messages, turn_lock)

    async def on_close() -> None:
        # The response is already leaving Starlette's task group: shield the
        # cleanup so a disconnect cannot cancel it half-way.
        with anyio.CancelScope(shield=True):
            await body.aclose()  # runs the generator's own cleanup if suspended
            if not turn.stream_started:
                # The generator never ran, so its cleanup did not close this.
                await _close_provider_stream(result.response)
                await turn.settle(trace, 200, quiet=True)
                turn.log(
                    200, "stream_interrupted", trace=trace, messages=current_messages
                )
                await release_turn_lock(turn_lock)

    return _TurnStreamingResponse(
        body, on_close, media_type="text/event-stream", headers=turn.headers()
    )


async def get_session_store(request: Request) -> SessionStore:
    """Session store bound to the app's Redis client."""
    if not hasattr(request.app.state, "store"):
        raise GatewayError(
            message="Store not initialized",
            status_code=500,
            code="store_not_initialized",
        )
    return SessionStore(request.app.state.store.redis)


@router.post(
    "/chat/completions",
    response_model=ChatCompletionResponse,
    summary="Chat Completion",
    description="Create a chat completion request with session binding.",
)
async def chat_completions(
    request: ChatCompletionRequest,
    store: Annotated[RedisStore, Depends(get_store)],
    session_store: Annotated[SessionStore, Depends(get_session_store)],
    account: Annotated[dict, Depends(get_current_account)],
    http_request: Request,
    x_session_id: Annotated[str | None, Header()] = None,
    x_request_id: Annotated[str | None, Header()] = None,
):
    """Create a chat completion (blocking, or SSE when ``stream`` is true).

    Raises:
        GatewayError: 401 (auth), 422 (validation), 404 (foreign session),
            429 (admission), 503 (provider / pool exhausted)
    """
    # A valid client X-Request-ID is echoed but never used as the settlement
    # idempotency key, so a reused ID cannot look like a duplicate settlement.
    # Marked before anything can fail: the exception handlers use this to bill a
    # failure that never reached the request logging below.
    http_request.state.started = time.monotonic()
    http_request.state.requested_model = request.model
    requested_model = request.model
    request_id = (
        x_request_id
        if x_request_id and _CLIENT_REQUEST_ID.fullmatch(x_request_id)
        else new_id()
    )
    settle_id = new_id() if request_id == x_request_id else request_id
    try:
        served_model = await effective_model(PoolRegistry(store.redis), request.model)
        if served_model != request.model:
            # A master model is on: it serves the request, whatever the client asked.
            request = request.model_copy(update={"model": served_model})

        supermode = is_supermode(request.model)
        needs = needs_of(request) if supermode else None
        picked: str | None = None
        if needs is not None:
            # The gateway picks the model: best quality that fits and can serve now.
            ranked = await rank_models(PoolRegistry(store.redis), needs, limit=1)
            if ranked:
                request = request.model_copy(update={"model": ranked[0]})
                picked = ranked[0]

        # The router may need a provider-qualified target; the client never sees it.
        routing_model = request.model
        display_model = (
            await display_name(PoolRegistry(store.redis), picked) if picked else routing_model
        )
        live = await _watching(store.redis)
    except GatewayError:
        raise
    except Exception as err:
        # A Redis fault before admission: nothing was charged yet. The global
        # handler records the request once (it is not marked recorded here).
        logger.error("routing lookup failed for request_id=%s", request_id, exc_info=True)
        raise GatewayError(
            message="Service temporarily unavailable.",
            status_code=503,
            error_type="api_error",
            code="service_unavailable",
            headers={"X-Request-ID": request_id},
        ) from err
    turn = _Turn(
        account_id=account["id"],
        request_id=request_id,
        settle_id=settle_id,
        model=display_model,
        routing_model=routing_model,
        stream=request.stream,
        started=time.monotonic(),
        redis=store.redis,
        session_store=session_store,
        supermode=supermode,
        needs=needs,
        picked=picked,
        live=live,
        requested=requested_model[:120],
        routed_by="supermode" if supermode else ("master" if served_model != requested_model else None),
        tools=bool(request.tools),
        request_state=http_request.state,
    )

    turn.emit({
        "kind": "request", "account_id": account["id"], "requested": turn.requested,
        "model": request.model, "stream": request.stream,
        "routed_by": turn.routed_by, "tools": turn.tools,
    })

    await _admit(turn)

    try:
        metadata = await _bind_session(turn, x_session_id)

        # No key can serve the model right now: answer before the session lock
        # and history read, and give the admission back, so a client retrying
        # through a rate-limit wait costs neither quota nor work.
        refusal = await capacity_refusal(PoolRegistry(store.redis), request.model)
        if refusal is not None:
            await refund(turn.account_id, redis=turn.redis)
            turn.note = await _refusal_note(
                PoolRegistry(store.redis), turn.routing_model
            )
            rendered = turn.error(
                render_exhausted(refusal, model=turn.model)
            )
            outcome = "exhausted_429" if rendered.status_code == 429 else "exhausted_503"
            turn.log(rendered.status_code, outcome, trace=refusal.trace)
            raise rendered

        settings = get_settings()
        try:
            turn_lock = await acquire_turn_lock(
                store.redis,
                turn.account_id,
                turn.session_id,
                wait_ms=settings.session_lock_wait_ms,
                poll_ms=settings.session_lock_poll_ms,
                is_disconnected=http_request.is_disconnected,
            )
        except SessionBusy as busy:
            await refund(turn.account_id, redis=turn.redis)
            turn.log(423, "busy_423")
            return _busy_response(turn, busy)
        except LockWaitAbandoned:
            # Nobody is left to answer: give the unit back, record it, stop.
            await refund(turn.account_id, redis=turn.redis)
            turn.log(499, "client_closed")
            return Response(status_code=499, headers=turn.headers())
    except GatewayError:
        # Already refunded and logged by the path that raised it.
        raise
    except Exception as err:
        # A Redis fault between admission and the lock: give the unit back and
        # record the request instead of losing both behind a generic 500.
        await refund(turn.account_id, redis=turn.redis)
        turn.log(503, "error_5xx")
        logger.error(
            "pre-provider phase failed for request_id=%s", turn.request_id,
            exc_info=True,
        )
        raise turn.error(
            GatewayError(
                message="Service temporarily unavailable.",
                status_code=503,
                error_type="api_error",
                code="service_unavailable",
            )
        ) from err

    handed_to_stream = False
    try:
        current_messages, provider_messages, session_ref = await _assemble(
            turn, request, metadata
        )
        result, trace = await _run_failover(
            turn, request, provider_messages, session_ref
        )

        if turn.stream:
            handed_to_stream = True  # the response owns the lock from here
            return _stream_response(turn, result, trace, current_messages, turn_lock)

        try:
            assistant_message, prompt_tokens, completion_tokens, total_tokens = (
                _extract_assistant_message(result.response)
            )
            if total_tokens:
                turn.prompt_tokens, turn.completion_tokens = (
                    prompt_tokens,
                    completion_tokens,
                )
            finish_reason = (
                getattr(result.response.choices[0], "finish_reason", None) or "stop"
            )
            persisted = await _persist(turn, current_messages, assistant_message)
            response_data = {
                "id": generate_chat_id(),
                "object": "chat.completion",
                "created": int(time.time()),
                "model": turn.model,
                "choices": [
                    {
                        "index": 0,
                        "message": assistant_message,
                        "finish_reason": finish_reason,
                    }
                ],
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": total_tokens,
                },
            }
            # Settle before logging, so a settlement failure yields one
            # accurate failure record rather than a success plus a failure.
            await turn.settle(trace, 200)
        except Exception as exc:
            raise await _unexpected_failure(turn, trace, exc) from exc

        turn.log(
            200,
            "success" if persisted else "success_persist_failed",
            trace=trace,
            messages=current_messages,
        )
        return JSONResponse(content=response_data, headers=turn.headers())
    finally:
        if not handed_to_stream:
            await release_turn_lock(turn_lock)
