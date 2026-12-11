"""Gateway configuration from ``PALIMPSEST_*`` environment variables.

Provider keys and model strings are never echoed to clients. Every setting has
a default, so the gateway boots with only the secrets set.
"""
from __future__ import annotations

import json
import logging
from functools import lru_cache

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings

from app import __version__

# Settings an operator may read and change at runtime. Anything else is
# infrastructure or a credential and is neither returned nor writable.
TUNABLE_FIELDS: tuple[str, ...] = (
    "verbatim_turns_n",
    "retry_budget",
    "pool_low_water_mark",
    "user_daily_cap",
    "request_log_prompts",
    "cooldown_seconds",
    "failover_max_wait_seconds",
    "failover_event_log_size",
    "request_log_ttl_hours",
    "share_models_by_provider",
    "master_model",
    "provider_master_models",
    "routing_strategy",
    "model_routing_strategies",
    "failure_backoff_max_seconds",
    "auto_resume_suspended",
    "auto_resume_interval_seconds",
)

# How keys that serve the same model share the traffic (see app.router.strategy).
ROUTING_STRATEGIES: tuple[str, ...] = ("priority", "round_robin", "least_used", "weighted")


# Tunables where null means "off" rather than "invalid".
_NULLABLE_TUNABLES = frozenset({"user_daily_cap", "master_model"})


class Settings(BaseSettings):
    """Runtime configuration for the gateway."""

    project_name: str = "palimpsest-gateway"
    project_version: str = __version__

    # Single-key shortcut: on startup PROVIDER_API_KEY is added to the pool for
    # PROVIDER_NAME, serving PROVIDER_MODEL. Further keys go through the pool API.
    provider_name: str = "openai"
    provider_model: str = "gpt-4o-mini"
    provider_api_key: str = ""
    # Per-attempt provider timeouts, in seconds.
    provider_timeout: float = Field(default=60.0, gt=0)  # the failover loop stops at 2 x this
    provider_connect_timeout: float = Field(default=10.0, gt=0)  # connect timeout
    provider_read_timeout: float = Field(default=60.0, gt=0)  # first-byte / read timeout
    # Streams only: a provider that sends nothing at all for this long after
    # accepting the stream is given up on and the request fails over to the next
    # key. Measured to the first chunk of any kind, so a model that thinks before
    # writing is not cut off once it has started. 0 = only the read timeout.
    stream_first_chunk_timeout: float = Field(default=30.0, ge=0)

    # How often each instance re-reads operator overrides from Redis. 0 disables.
    config_refresh_seconds: float = Field(default=5.0, ge=0)

    redis_url: str = "redis://localhost:6379/0"

    # CORS origins as a JSON array string, e.g. '["http://localhost:3000"]'.
    # Empty by default: the dashboard is same-origin and non-browser clients
    # ignore CORS.
    cors_origins: str = "[]"

    # Self-service signup on POST /v1/accounts. When off, account creation
    # needs an operator key.
    allow_signup: bool = True

    # Let operators copy a provider key back out (one, or export them all).
    # Off by default: keys are otherwise never returned after they are added.
    # Environment only, never runtime-tunable, so an operator key alone cannot
    # switch it on. Every copy and export is audited.
    allow_key_reveal: bool = False

    # Maximum length of a client-supplied X-Session-ID.
    max_session_id_length: int = Field(default=128, ge=1, le=512)

    # Create a session for an unknown X-Session-ID instead of returning 404.
    # Sessions stay per-account either way.
    auto_create_sessions: bool = False

    # Session storage bounds. The gateway keeps only enough history to resume a
    # conversation on failover, not an archive: these caps keep Redis from
    # growing with the size of every client prompt. A stored exchange over
    # ``session_max_exchange_bytes`` keeps its newest messages whole; a session
    # keeps at most ``session_max_exchanges`` exchanges and expires after
    # ``session_ttl_hours`` without activity.
    session_ttl_hours: int = Field(default=72, ge=1, le=720)
    session_max_exchanges: int = Field(default=100, ge=1, le=1000)
    session_max_exchange_bytes: int = Field(default=65536, ge=1024, le=1048576)

    # In-process cache for the pool key list, in seconds. One request reads the
    # registry several times (selection, failover, learning); a short cache
    # removes the duplication. Writes invalidate it. 0 disables.
    pool_cache_seconds: float = Field(default=1.0, ge=0, le=30)

    # Operator statistics: days of token counters kept, recent requests kept.
    usage_retention_days: int = Field(default=90, ge=1, le=365)
    usage_recent_max: int = Field(default=500, ge=10, le=10000)
    # Call history (``usage:calls``): one compact record per request, kept for
    # ``calls_retention_days`` and never more than ``calls_max`` records.
    calls_retention_days: int = Field(default=7, ge=1, le=90)
    calls_max: int = Field(default=100000, ge=500, le=1000000)

    # Key routing (runtime-tunable). ``routing_strategy`` orders the keys that
    # serve one model; ``model_routing_strategies`` overrides it per model name.
    routing_strategy: str = "priority"
    model_routing_strategies: dict[str, str] = Field(default_factory=dict)
    # A key/model that keeps failing pauses for cooldown_seconds x 2^(failures-1),
    # up to this many seconds, and the count resets on its first success.
    failure_backoff_max_seconds: int = Field(default=300, ge=1, le=86400)
    # Keys the gateway suspended after a 401/403 are re-tested in the background
    # every interval and resumed when the provider accepts them again.
    auto_resume_suspended: bool = True
    auto_resume_interval_seconds: int = Field(default=300, ge=30, le=86400)
    # Consecutive "cannot connect" failures after which a key with its own
    # base_url (a self-hosted server) is paused like a failing key.
    connect_failure_threshold: int = Field(default=2, ge=1, le=100)

    # Per-provider circuit breaker: this many failed upstream attempts within
    # the window open it; it stays open for breaker_open_seconds, then one
    # probe request decides whether it closes.
    breaker_fail_threshold: int = Field(default=5, ge=1)
    breaker_window_seconds: int = Field(default=60, ge=1)
    breaker_open_seconds: int = Field(default=30, ge=1)

    # Per-provider cap on upstream attempts in flight at once.
    provider_max_concurrent: int = Field(default=8, ge=1)

    # Session lock contention: wait up to WAIT_MS, then 423. The first retry comes
    # after POLL_MS, each later one waits twice as long (capped at 1 s, jittered).
    # Near the failover deadline (2 x provider_timeout), so a turn already in
    # flight can finish before a second request on the session gets 423.
    session_lock_wait_ms: int = 120000
    session_lock_poll_ms: int = 50

    # Stored turns re-sent verbatim to a replacement provider on failover.
    verbatim_turns_n: int = Field(default=4, ge=1)

    # Log the current turn's messages. Stored history is never logged.
    request_log_prompts: bool = False

    # Serve models per provider instead of per key: a key serves every model any
    # (non-suspended) key of its provider lists, so one key's model list applies
    # to all the provider's keys. Saving a key's models also copies that list to
    # the provider's other keys.
    share_models_by_provider: bool = False

    # List ``<provider>/<model>`` in GET /v1/models for a model that two or more
    # providers serve, so a client can pick one. Off by default: the listing then
    # never names a provider. Requests with the prefix route either way.
    list_provider_models: bool = False

    # When set, every chat request is served by this model, whatever model the
    # client asked for. Empty means each request gets the model it names.
    master_model: str | None = None

    # One master model per provider ({"openrouter": "model-id"}): a request for any
    # model a provider serves goes to that provider's master. ``master_model`` wins.
    provider_master_models: dict[str, str] = Field(default_factory=dict)

    # Supermode (``palimpsest/supermode``): quality scores that replace the
    # built-in ones, by exact model id ({"my-finetune": 90}).
    supermode_quality: dict[str, int] = Field(default_factory=dict)

    # Supermode: what the gateway should believe about a model, by exact model id:
    # ({"my-model": {"context": 128000, "vision": true, "tools": true}}). Replaces the
    # built-in table for the fields given; ``context`` and ``tools`` may be null (unknown).
    supermode_profiles: dict[str, dict[str, int | bool | None]] = Field(default_factory=dict)

    @field_validator("supermode_profiles")
    @classmethod
    def _check_supermode_profiles(
        cls, value: dict[str, dict[str, int | bool | None]]
    ) -> dict[str, dict[str, int | bool | None]]:
        """Only the three known fields, each of a sensible type."""
        for model, fields in value.items():
            unknown = set(fields) - {"context", "vision", "tools"}
            if unknown:
                raise ValueError(f"{model}: unknown field {', '.join(sorted(unknown))}")
            context = fields.get("context")
            if context is not None and (isinstance(context, bool) or context < 1):
                raise ValueError(f"{model}: context must be a positive number of tokens or null")
            if "vision" in fields and not isinstance(fields["vision"], bool):
                raise ValueError(f"{model}: vision must be true or false")
            if fields.get("tools") is not None and not isinstance(fields["tools"], bool):
                raise ValueError(f"{model}: tools must be true, false or null")
        return value

    # Supermode: other models tried, best first, when every key of the chosen
    # model is exhausted. 0 = no model fallback.
    supermode_fallback_models: int = Field(default=2, ge=0, le=10)

    # Hot-path reliability.
    # Remember a successful API-key lookup in process for this many seconds, to
    # save one Redis round trip per request. Off by default: with it on, a
    # revoked key or disabled account keeps working on *other* gateway
    # instances for up to this long (the instance that revoked it forgets at once).
    auth_cache_seconds: float = Field(default=0.0, ge=0, le=60)
    # Redis connection pool: at most ``redis_max_connections`` sockets; a request
    # that finds them all busy waits up to ``redis_pool_timeout`` seconds for one
    # instead of failing at once. Socket timeouts bound a stalled Redis.
    redis_max_connections: int = Field(default=200, ge=1, le=10000)
    redis_pool_timeout: float = Field(default=2.0, gt=0, le=60)
    redis_socket_timeout: float = Field(default=5.0, gt=0, le=300)
    redis_socket_connect_timeout: float = Field(default=2.0, gt=0, le=60)
    redis_health_check_interval: int = Field(default=30, ge=0, le=3600)
    # Fire-and-forget bookkeeping writes (usage, call history, live feed) allowed
    # in flight at once; past this a record is dropped and counted, never queued.
    usage_max_pending: int = Field(default=1000, ge=10, le=100000)
    # A streamed reply is cut (one SSE error event, logged ``stream_interrupted``)
    # once this many seconds have passed since the request arrived.
    stream_max_seconds: float = Field(default=600.0, gt=0, le=86400)

    # Default pause after a transient provider failure, when the provider gives none.
    cooldown_seconds: int = Field(default=60, ge=1)

    # When every key for a model is paused but one comes back within this many
    # seconds, the request waits for it instead of returning 429. 0 = off.
    failover_max_wait_seconds: int = Field(default=0, ge=0, le=30)

    # Retries after the first attempt: at most retry_budget + 1 provider calls.
    # 0 (no failover) is env-only; the runtime PATCH requires >= 1.
    retry_budget: int = Field(default=3, ge=0, le=20)

    # Hours the per-request settlement record (``pgw:ops:request:<id>``) is kept
    # in Redis for troubleshooting with redis-cli. No dashboard page reads it, and
    # it costs one Redis key per request while it lives. 0 = not written at all.
    request_log_ttl_hours: int = Field(default=1, ge=0, le=8760)

    # Throttle new requests when capped pool capacity falls to this. 0 = off.
    pool_low_water_mark: int = Field(default=0, ge=0)

    # Maximum length of the failover-events list.
    failover_event_log_size: int = Field(default=1000, ge=1)
    # Failover events older than this are pruned and never served, so the list
    # cannot grow its read cost with the age of the instance.
    failover_event_retention_hours: int = Field(default=168, ge=1)

    # Settlement idempotency marker TTL. Must outlive the longest request
    # (at least provider_timeout * retry_budget).
    settle_id_ttl_seconds: int = Field(default=300, ge=1)

    # Default per-account daily request cap. None = uncapped.
    user_daily_cap: int | None = Field(default=None, ge=0)

    # Provider base URLs.
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    openai_base_url: str | None = None
    mistral_base_url: str | None = None
    groq_base_url: str | None = None
    zai_base_url: str | None = None
    xai_base_url: str | None = None
    github_base_url: str | None = None
    # Default endpoint for ``custom`` keys that do not set their own base URL.
    custom_base_url: str | None = None

    @property
    def cors_origin_list(self) -> list[str]:
        """``cors_origins`` as a list; a malformed value means no origins."""
        try:
            parsed = json.loads(self.cors_origins)
        except (ValueError, TypeError):
            return []
        if isinstance(parsed, list):
            return [str(origin) for origin in parsed]
        if isinstance(parsed, str) and parsed:
            return [parsed]
        return []

    model_config = {
        "env_prefix": "PALIMPSEST_",
        "env_file": ".env",
        "env_file_encoding": "utf-8",
        "extra": "ignore",
    }


@lru_cache
def get_settings() -> Settings:
    """Return the cached settings instance."""
    return Settings()


def tunable_values() -> dict[str, object]:
    """Current values of the operator-tunable settings, and nothing else."""
    settings = get_settings()
    return {field: getattr(settings, field) for field in TUNABLE_FIELDS}


def apply_tunables(values: dict[str, object]) -> dict[str, object]:
    """Assign overrides onto the cached ``Settings`` instance in place.

    Clearing the cache would rebuild from the environment and lose the
    override. Values must already have passed ``ConfigPatch`` validation.
    """
    settings = get_settings()
    for field, value in values.items():
        setattr(settings, field, value)
    return values


def apply_persisted_overrides(overrides: dict[str, object]) -> dict[str, object]:
    """Re-apply persisted operator overrides; returns those actually applied.

    Unknown or non-tunable names are skipped, and every value is revalidated.
    """
    applicable: dict[str, object] = {}
    for field, value in overrides.items():
        if field not in TUNABLE_FIELDS or field not in Settings.model_fields:
            continue
        try:
            validated = ConfigPatch(**{field: value}).model_dump(exclude_unset=True)
        except ValidationError:
            logging.getLogger("palimpsest.config").warning(
                "ignoring invalid persisted override for %s", field
            )
            continue
        applicable[field] = validated[field]
    return apply_tunables(applicable)


class ConfigPatch(BaseModel):
    """A partial update to the tunable settings, with each setting's bounds.

    ``extra="allow"`` keeps unknown keys visible so the route can tell an
    ignored unknown key from a known but non-tunable one.
    """

    model_config = ConfigDict(extra="allow")

    verbatim_turns_n: int | None = Field(default=None, ge=1)
    retry_budget: int | None = Field(default=None, ge=1, le=20)
    pool_low_water_mark: int | None = Field(default=None, ge=0)
    user_daily_cap: int | None = Field(default=None, ge=1)
    request_log_prompts: bool | None = None
    cooldown_seconds: int | None = Field(default=None, ge=1)
    failover_max_wait_seconds: int | None = Field(default=None, ge=0, le=30)
    failover_event_log_size: int | None = Field(default=None, ge=1, le=1_000_000)
    request_log_ttl_hours: int | None = Field(default=None, ge=0, le=8760)
    share_models_by_provider: bool | None = None
    master_model: str | None = Field(default=None, max_length=200)

    provider_master_models: dict[str, str] | None = None
    routing_strategy: str | None = None
    model_routing_strategies: dict[str, str] | None = None
    failure_backoff_max_seconds: int | None = Field(default=None, ge=1, le=86400)
    auto_resume_suspended: bool | None = None
    auto_resume_interval_seconds: int | None = Field(default=None, ge=30, le=86400)

    @field_validator("routing_strategy")
    @classmethod
    def _known_strategy(cls, value: str | None) -> str | None:
        if value is not None and value not in ROUTING_STRATEGIES:
            raise ValueError(f"routing_strategy must be one of {', '.join(ROUTING_STRATEGIES)}")
        return value

    @field_validator("model_routing_strategies")
    @classmethod
    def _clean_model_strategies(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        """Known strategies only; a blank strategy drops that model's override."""
        if value is None:
            return None
        cleaned = {model.strip(): (strategy or "").strip() for model, strategy in value.items()}
        bad = sorted({s for s in cleaned.values() if s and s not in ROUTING_STRATEGIES})
        if bad:
            raise ValueError(f"unknown routing strategy: {', '.join(bad)}")
        return {model: strategy for model, strategy in cleaned.items() if model and strategy}

    @field_validator("provider_master_models")
    @classmethod
    def _clean_provider_masters(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        """Known providers only; a blank model drops that provider's master."""
        if value is None:
            return None
        from app.pool.models import Provider

        known = {p.value for p in Provider}
        unknown = sorted(set(value) - known)
        if unknown:
            raise ValueError(f"unknown provider: {', '.join(unknown)}")
        cleaned = {name: model.strip() for name, model in value.items()}
        return {name: model for name, model in cleaned.items() if model}

    @field_validator("master_model")
    @classmethod
    def _blank_master_model_clears_it(cls, value: str | None) -> str | None:
        return (value.strip() or None) if value is not None else None

    @model_validator(mode="after")
    def _null_only_clears_the_user_cap(self) -> ConfigPatch:
        """``null`` clears ``user_daily_cap`` or ``master_model``; the rest need a value."""
        for field in self.model_fields_set:
            if field in TUNABLE_FIELDS and field not in _NULLABLE_TUNABLES and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        return self
