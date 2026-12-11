"""Application factory, startup/shutdown and error envelopes."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import redis.asyncio as aioredis
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, Response
from pydantic import ValidationError
from redis.exceptions import (
    BusyLoadingError,
)
from redis.exceptions import (
    ConnectionError as RedisConnectionError,
)
from redis.exceptions import (
    TimeoutError as RedisTimeoutError,
)
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.alerts import alert_loop
from app.api.accounts import router as accounts_router
from app.api.chat import router as chat_router
from app.api.dashboard import mount_dashboard
from app.api.keys import router as keys_router
from app.api.models import router as models_router
from app.api.operator import router as operator_router
from app.api.operator_accounts import router as operator_accounts_router
from app.api.operator_config import router as config_router
from app.api.operator_insights import router as operator_insights_router
from app.api.operator_live import router as operator_live_router
from app.api.operator_ops import router as operator_ops_router
from app.api.operator_supermode import router as operator_supermode_router
from app.api.operator_usage import router as operator_usage_router
from app.api.pool_groups import router as pool_groups_router
from app.api.pool_key_reveal import router as pool_key_reveal_router
from app.api.pool_models import router as pool_models_router
from app.api.pool_routes import ops_router as pool_ops_router
from app.api.pool_routes import router as pool_router
from app.api.sessions import router as sessions_router
from app.config import apply_persisted_overrides, get_settings
from app.core.ids import new_id
from app.errors import GatewayError
from app.logging.request_logger import log_request
from app.pool.auto_resume import auto_resume_loop
from app.pool.models import KeyCreate
from app.pool.registry import DuplicateKeyError, PoolRegistry
from app.store.config import ConfigStore
from app.store.operator import OperatorStore
from app.store.redis_store import RedisStore
from app.usage.stats import UNAUTHENTICATED
from app.usage.store import UsageStore
from app.usage.store import drain as drain_usage

_CLIENT_REQUEST_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_CHAT_PATH = "/v1/chat/completions"


def _request_id_header(request: Request) -> dict[str, str]:
    """Echo a well-formed client X-Request-ID, otherwise generate one."""
    incoming = request.headers.get("X-Request-ID")
    if not incoming or not _CLIENT_REQUEST_ID.fullmatch(incoming):
        incoming = new_id()
    return {"X-Request-ID": incoming}


def _error_outcome(status_code: int, code: str | None) -> str:
    """The outcome token for an error no request path has recorded yet."""
    if status_code == 401:
        return "rejected_401"
    if status_code == 403:
        return "rejected_403"
    if status_code == 404:
        return "rejected_404"
    if status_code == 405:
        return "rejected_405"
    if status_code == 422:
        return "rejected_422"
    if status_code == 429:
        return "rejected_rate_limit"
    if status_code >= 500:
        return "error_5xx"
    return "error_4xx"


async def _record_unlogged_chat_error(
    request: Request, status_code: int, request_id: str, code: str | None = None
) -> None:
    """Record a chat request that failed before its own handler could log it.

    Authentication and malformed-body failures never reach the chat handler, so
    without this they were absent from the request log, the day counters and the
    dashboard's error charts. Every other terminal path marks the request as
    already recorded, so nothing is counted twice.
    """
    if request.url.path != _CHAT_PATH:
        return
    state = request.state
    if getattr(state, "usage_recorded", False):
        return
    state.usage_recorded = True
    store = getattr(request.app.state, "store", None)
    if store is None:
        return
    started = getattr(state, "started", None)
    latency_ms = int((time.monotonic() - started) * 1000) if started else 0
    model = str(getattr(state, "requested_model", "unknown"))[:120]
    account_id = str(getattr(state, "account_id", UNAUTHENTICATED))
    outcome = _error_outcome(status_code, code)
    try:
        log_request(
            request_id=request_id,
            account_id=account_id,
            session_id="-",
            model=model,
            status_code=status_code,
            latency_ms=latency_ms,
            outcome=outcome,
        )
        await UsageStore(store.redis).record_request(
            request_id=request_id,
            account_id=account_id,
            session_id=None,
            model=model,
            status_code=status_code,
            outcome=outcome,
            latency_ms=latency_ms,
            stream=False,
            attempts=0,
            prompt_tokens=None,
            completion_tokens=None,
        )
    except Exception:
        logging.getLogger("palimpsest.requests").warning(
            "could not record a rejected chat request", exc_info=True
        )


async def _retry_while_loading(operation, *, attempts: int = 30, delay: float = 1.0):
    """Run a startup Redis read, retrying while Redis loads its dataset.

    A restart with a multi-gigabyte RDB answers ``BUSY`` for tens of seconds.
    Treating that as fatal made the gateway exit and restart-loop, extending
    the outage past the Redis recovery. Retry instead, then fail loudly.
    """
    log = logging.getLogger("palimpsest.app")
    for attempt in range(1, attempts + 1):
        try:
            return await operation()
        except (BusyLoadingError, RedisConnectionError, RedisTimeoutError):
            if attempt == attempts:
                raise
            if attempt == 1 or attempt % 5 == 0:
                log.warning(
                    "Redis is unavailable or loading its dataset; retrying startup (%s/%s)",
                    attempt,
                    attempts,
                )
            await asyncio.sleep(delay)


def build_redis_client(settings) -> aioredis.Redis:
    """The shared Redis client, on a bounded pool that waits when it is full.

    redis-py's default pool raises ``Too many connections`` the moment every
    connection is busy, which turned a burst into a wave of 503s. A blocking
    pool queues the caller for up to ``redis_pool_timeout`` seconds instead,
    and the socket timeouts keep a stalled Redis from hanging a request (and
    its session lock) indefinitely.
    """
    pool = aioredis.BlockingConnectionPool.from_url(
        settings.redis_url,
        decode_responses=True,
        max_connections=settings.redis_max_connections,
        timeout=settings.redis_pool_timeout,
        socket_timeout=settings.redis_socket_timeout,
        socket_connect_timeout=settings.redis_socket_connect_timeout,
        health_check_interval=settings.redis_health_check_interval,
    )
    # ``from_pool`` hands the pool to the client, so ``aclose()`` closes it too.
    return aioredis.Redis.from_pool(pool)


async def init_store(app: FastAPI) -> None:
    """Connect to Redis, re-apply config overrides and seed bootstrap keys."""
    settings = get_settings()
    redis_client = build_redis_client(settings)
    app.state.store = RedisStore(redis_client)

    # A restarting Redis can answer BUSY for a while; wait for it.
    await _retry_while_loading(redis_client.ping)

    # Operator overrides survive a restart.
    overrides = await _retry_while_loading(
        lambda: ConfigStore(redis_client).get_overrides()
    )
    if overrides:
        apply_persisted_overrides(overrides)

    # Only the key's ciphertext and hash are persisted, never the raw value.
    bootstrap_key = os.environ.get("PALIMPSEST_GATE_OPERATOR_KEY")
    if bootstrap_key:
        await _retry_while_loading(
            lambda: OperatorStore(redis_client).seed_bootstrap_key(bootstrap_key)
        )

    await _retry_while_loading(lambda: seed_provider_key(redis_client))


async def seed_provider_key(redis_client) -> None:
    """Add ``PALIMPSEST_PROVIDER_API_KEY`` to the pool, idempotently.

    A key already in the pool is left alone, so restarts never duplicate it
    and an operator's suspend survives. Failures are logged, never fatal.
    """
    settings = get_settings()
    if not settings.provider_api_key.strip():
        return

    log = logging.getLogger("palimpsest.app")
    try:
        data = KeyCreate(
            provider=settings.provider_name,
            models=[settings.provider_model],
            key=settings.provider_api_key,
        )
    except ValidationError:
        log.error(
            "PALIMPSEST_PROVIDER_API_KEY not added: invalid PALIMPSEST_PROVIDER_NAME "
            "or PALIMPSEST_PROVIDER_MODEL (providers: openai, anthropic, google, openrouter, mistral, groq, zai, xai, github, custom)"
        )
        return
    try:
        await PoolRegistry(redis_client).create(data, operator_id="env:PALIMPSEST_PROVIDER_API_KEY")
        log.info("added PALIMPSEST_PROVIDER_API_KEY to the pool for model %s", settings.provider_model)
    except DuplicateKeyError:
        pass
    except (BusyLoadingError, RedisConnectionError, RedisTimeoutError):
        # Let the startup retry see it: the key was not added yet.
        raise
    except Exception:
        log.error("failed to add PALIMPSEST_PROVIDER_API_KEY to the pool", exc_info=True)


async def refresh_config_overrides(redis_client, interval: float) -> None:
    """Re-read operator overrides every ``interval`` seconds, forever.

    A config PATCH applies on the instance that served it; this loop carries
    it to every other instance.
    """
    store = ConfigStore(redis_client)
    while True:
        await asyncio.sleep(interval)
        try:
            overrides = await store.get_overrides()
            if overrides:
                apply_persisted_overrides(overrides)
        except Exception:
            logging.getLogger("palimpsest.config").warning(
                "config override refresh failed", exc_info=True
            )


async def close_store(app: FastAPI) -> None:
    """Close the Redis connection on shutdown."""
    if hasattr(app.state, "store"):
        await app.state.store.redis.aclose()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Store startup/shutdown and the config refresh loop."""
    await init_store(app)
    refresher = None
    interval = get_settings().config_refresh_seconds
    if interval > 0:
        refresher = asyncio.create_task(
            refresh_config_overrides(app.state.store.redis, interval)
        )
    alerter = asyncio.create_task(alert_loop(app.state.store.redis))
    # Re-tests keys the gateway suspended and resumes those the provider accepts.
    resumer = asyncio.create_task(auto_resume_loop(app.state.store.redis))
    yield
    for task in (alerter, resumer):
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    if refresher is not None:
        refresher.cancel()
        try:
            await refresher
        except asyncio.CancelledError:
            pass
    # Let in-flight usage records land before the connection closes.
    try:
        await asyncio.wait_for(drain_usage(), timeout=5)
    except TimeoutError:
        logging.getLogger("palimpsest.app").warning("usage records still pending at shutdown")
    await close_store(app)


def _validation_param(exc: RequestValidationError) -> str | None:
    """Best-effort name of the offending field, for the envelope's ``param``."""
    for err in exc.errors():
        loc = [str(part) for part in err.get("loc", ())]
        named = [part for part in loc if part != "body"]
        if named:
            return named[-1]
    return None


def _validation_message(exc: RequestValidationError) -> str:
    """``Invalid request.``, or the reason when a ``base_url`` was refused.

    The reasons are fixed sentences written for the operator ("must not point at a
    cloud metadata service") and never repeat the submitted value, so they are
    safe to return; other fields keep the generic message.
    """
    for err in exc.errors():
        if err.get("loc", ())[-1:] == ("base_url",) or "base_url" in str(err.get("msg", "")):
            message = str(err.get("msg", "")).removeprefix("Value error, ")
            if message:
                return message[:200]
    return "Invalid request."


def _envelope(error_type: str, message: str, code: str, param: str | None = None) -> dict:
    return {"error": {"type": error_type, "message": message, "param": param, "code": code}}


class _DeadSocketLogFilter(logging.Filter):
    """Keep asyncio's repeated ``socket.send() raised exception.`` to one line a minute.

    It is logged on every write to a connection the client already closed (a
    dropped stream), which flooded the log with tens of thousands of copies.
    """

    def __init__(self, interval: float = 60.0) -> None:
        super().__init__()
        self._interval = interval
        self._last = 0.0
        self._dropped = 0

    def filter(self, record: logging.LogRecord) -> bool:
        if "socket.send() raised exception" not in record.getMessage():
            return True
        now = time.monotonic()
        if now - self._last < self._interval:
            self._dropped += 1
            return False
        if self._dropped:
            record.msg = f"{record.getMessage()} ({self._dropped} similar suppressed)"
            record.args = ()
            self._dropped = 0
        self._last = now
        return True


def create_app() -> FastAPI:
    logging.getLogger("asyncio").addFilter(_DeadSocketLogFilter())
    """Create and configure the FastAPI application."""
    settings = get_settings()

    app = FastAPI(
        title="Palimpsest Gateway",
        description="OpenAI-compatible LLM gateway with non-disclosure policy",
        version=settings.project_version,
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
        lifespan=lifespan,
    )
    app.state.created_at = int(datetime.now(UTC).timestamp())

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(GZipMiddleware, minimum_size=1000)

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon() -> Response:
        """Answer browsers' automatic favicon request with an empty 204."""
        return Response(status_code=204)

    @app.get("/healthz")
    async def health_check() -> dict[str, str]:
        """Liveness probe."""
        return {"status": "ok"}

    @app.get("/readyz", include_in_schema=False)
    async def readiness_check() -> Response:
        """Readiness probe: the process is up *and* Redis answers.

        Liveness stays true during a Redis outage so the container is not
        restarted into a loop; a proxy can use this endpoint to stop sending
        traffic while settlement and session writes cannot work.
        """
        try:
            await asyncio.wait_for(app.state.store.redis.ping(), timeout=2)
        except Exception:
            return JSONResponse(
                status_code=503, content={"status": "unavailable", "redis": "unreachable"}
            )
        return JSONResponse(status_code=200, content={"status": "ok", "redis": "ok"})

    @app.get("/")
    async def root() -> dict[str, str]:
        """Service info."""
        return {
            "service": "palimpsest-gateway",
            "version": settings.project_version,
            "description": "OpenAI-compatible LLM gateway",
            "endpoints": (
                "/v1/accounts,/v1/accounts/{id}/keys,/v1/chat/completions,/v1/models,/v1/sessions,"
                "/operator/v1/keys,/v1/operator/pool/keys,"
                "/v1/operator/pool/utilization,/v1/operator/pool/failover-events,"
                "/healthz,/dashboard/"
            ),
        }

    app.include_router(accounts_router)
    app.include_router(keys_router)
    app.include_router(chat_router)
    app.include_router(models_router)
    app.include_router(sessions_router)
    app.include_router(operator_router)
    app.include_router(operator_accounts_router)
    app.include_router(config_router)
    app.include_router(operator_usage_router)
    app.include_router(operator_insights_router)
    app.include_router(operator_supermode_router)
    app.include_router(operator_live_router)
    app.include_router(operator_ops_router)
    app.include_router(pool_router)
    app.include_router(pool_ops_router)
    app.include_router(pool_groups_router)
    app.include_router(pool_models_router)
    app.include_router(pool_key_reveal_router)

    mount_dashboard(app)

    @app.exception_handler(GatewayError)
    async def gateway_error_handler(request: Request, exc: GatewayError) -> JSONResponse:
        """Render a ``GatewayError`` in the OpenAI error envelope."""
        headers = {**_request_id_header(request), **(exc.headers or {})}
        request_id = headers.get("X-Request-ID") or new_id()
        await _record_unlogged_chat_error(request, exc.status_code, request_id, exc.code)
        return JSONResponse(
            status_code=exc.status_code,
            content=_envelope(exc.type, exc.message, exc.code, exc.param),
            # The route's own X-Request-ID wins over a generated one.
            headers=headers,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        """Malformed request bodies: 422 in the OpenAI envelope."""
        headers = _request_id_header(request)
        await _record_unlogged_chat_error(
            request, 422, headers["X-Request-ID"], "invalid_request"
        )
        return JSONResponse(
            status_code=422,
            content=_envelope(
                "invalid_request_error", _validation_message(exc), "invalid_request",
                _validation_param(exc),
            ),
            headers=headers,
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        """Framework HTTP errors (404/405/...) in the OpenAI envelope."""
        code = {404: "not_found", 405: "method_not_allowed"}.get(exc.status_code, "http_error")
        client_error = exc.status_code < 500
        headers = {**(exc.headers or {}), **_request_id_header(request)}
        await _record_unlogged_chat_error(
            request, exc.status_code, headers["X-Request-ID"], code
        )
        return JSONResponse(
            status_code=exc.status_code,
            content=_envelope(
                "invalid_request_error" if client_error else "api_error",
                str(exc.detail) if client_error else "Internal error.",
                code,
            ),
            headers=headers,
        )

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        """Last resort: a non-disclosing 500."""
        logging.getLogger("palimpsest.app").error(
            "unhandled exception on %s %s", request.method, request.url.path, exc_info=exc
        )
        headers = _request_id_header(request)
        await _record_unlogged_chat_error(
            request, 500, headers["X-Request-ID"], "internal_error"
        )
        return JSONResponse(
            status_code=500,
            content=_envelope("api_error", "Internal error.", "internal_error"),
            headers=headers,
        )

    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "app.main:app",
        host="0.0.0.0",
        port=8000,
        reload=True,
    )
