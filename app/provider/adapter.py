"""Single-attempt LiteLLM provider adapter; the only caller of key decryption.

One call is one attempt against one key. Retrying belongs to the failover
loop; LiteLLM's own retry machinery is never used.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
import litellm
from litellm import acompletion
from litellm.exceptions import (
    APIError,
    BadRequestError,
    ContextWindowExceededError,
    InternalServerError,
    RateLimitError,
    ServiceUnavailableError,
    Timeout,
)

from app.config import get_settings
from app.pool.limits import quota_blocked_until, rate_limit_headers, record_observed
from app.pool.models import BASE_URL_PROVIDERS, DEFAULT_BASE_URLS, KeyState, Provider
from app.pool.registry import (
    KeyNotFoundError,
    PoolRegistry,
    _decode_dict,
    _record_key,
    _require_valid_id,
)
from app.usage.store import track

litellm.verbose = False
litellm.logging = False
litellm.suppress_debug_info = True

logger = logging.getLogger("palimpsest.provider")

_GEMINI_GENERATION_RE = re.compile(r"gemini-(\d+)")


def _gemini_3_or_newer(model: str) -> bool:
    match = _GEMINI_GENERATION_RE.search(model)
    return bool(match and int(match.group(1)) >= 3)


def _extend_gemini_signature_rule() -> None:
    """Treat Gemini 4 and later like Gemini 3 when replaying tool calls.

    Gemini 3+ refuses a request whose earlier function calls carry no
    ``thought_signature``. When a conversation moved between models, the earlier
    tool calls came from another model and have none, so litellm sends a
    placeholder signature for them. It decides that with a ``"gemini-3" in model``
    check, so a Gemini 4 model got no placeholder and every such request failed
    with a 400. This widens the check to any generation from 3 up; litellm's own
    answer is kept, so a newer litellm that already covers it is unaffected.
    """
    try:
        from litellm.llms.vertex_ai.gemini.vertex_and_google_ai_studio_gemini import (
            VertexGeminiConfig,
        )

        original = VertexGeminiConfig._is_gemini_3_or_newer
    except (ImportError, AttributeError):
        logger.warning("litellm has no gemini-3 check to extend; gemini 4+ tool history may fail")
        return

    def is_gemini_3_or_newer(model: str) -> bool:
        return bool(original(model)) or _gemini_3_or_newer(model)

    VertexGeminiConfig._is_gemini_3_or_newer = staticmethod(is_gemini_3_or_newer)


_extend_gemini_signature_rule()

_MODEL_PREFIX: dict[Provider, str] = {
    Provider.OPENAI: "openai",
    Provider.ANTHROPIC: "anthropic",
    # litellm has no "google/" route; Gemini API keys are served under "gemini/".
    Provider.GOOGLE: "gemini",
    Provider.OPENROUTER: "openrouter",
    Provider.MISTRAL: "mistral",
    Provider.GROQ: "groq",
    Provider.ZAI: "zai",
    Provider.XAI: "xai",
    Provider.GITHUB: "github",
    Provider.CUSTOM: "openai",  # custom OpenAI-compatible endpoints use openai prefix
}

_LITELLM_PARAM_WHITELIST = frozenset({
    "temperature", "max_tokens", "max_completion_tokens", "top_p",
    "frequency_penalty", "presence_penalty", "stop", "seed", "n", "stream",
    "tools", "tool_choice", "parallel_tool_calls",
})


class CandidateGoneError(KeyNotFoundError):
    """The selected key was removed between selection and the attempt.

    ``__str__`` omits ``key_id`` so it cannot leak through logged tracebacks.
    """

    def __init__(self, key_id: str):
        self.key_id = key_id
        super().__init__("candidate key no longer available")

    def __str__(self) -> str:
        return "candidate key no longer available"


class ProviderAttemptError(Exception):
    """One failed attempt; ``message`` is scrubbed of key material."""

    def __init__(
        self, status_code: int | None, code: str | None, message: str, provider: Provider
    ):
        self.status_code = status_code
        self.code = code
        self.message = message
        self.provider = provider
        super().__init__(message)


@dataclass
class AttemptResult:
    """Outcome of one ``attempt()`` call."""

    ok: bool
    response: Any = None
    error: ProviderAttemptError | None = None
    # Provider response headers (success or error), for rate-limit observation.
    headers: dict | None = None


def _mapped_model(provider: Provider, model: str) -> str:
    return f"{_MODEL_PREFIX[provider]}/{model}"


# Parameters that change what the reply is: never dropped silently.
_TOOL_PARAMS = frozenset({"tools", "tool_choice", "parallel_tool_calls"})

# Providers whose API takes ``max_completion_tokens`` as sent.
_MAX_COMPLETION_TOKENS_PROVIDERS = frozenset({Provider.OPENAI, Provider.OPENROUTER, Provider.GITHUB})


def _api_base(provider: Provider, key_base_url: str | None = None) -> str | None:
    """Where this attempt goes: the key's own base URL, else the provider's setting/default."""
    settings = get_settings()
    if provider == Provider.OPENROUTER:
        return settings.openrouter_base_url
    if provider in BASE_URL_PROVIDERS and key_base_url:
        return key_base_url
    if provider == Provider.OPENAI:
        return settings.openai_base_url or None
    if provider == Provider.MISTRAL:
        return settings.mistral_base_url or None
    if provider == Provider.GROQ:
        return settings.groq_base_url or None
    if provider == Provider.ZAI:
        return settings.zai_base_url or None  # litellm's own default is the Z.ai API
    if provider == Provider.XAI:
        return settings.xai_base_url or None  # litellm's own default is the xAI API
    if provider == Provider.GITHUB:
        # litellm still defaults to GitHub's retired Azure endpoint.
        return settings.github_base_url or DEFAULT_BASE_URLS[Provider.GITHUB]
    if provider == Provider.CUSTOM:
        return settings.custom_base_url or None
    return None


def _scrub(message: str, material: str) -> str:
    """Strip the raw key material out of a provider error message."""
    if not material:
        return message
    return message.replace(material, "[REDACTED]")


def _attempt_error(exc: Exception, code: str, material: str, provider: Provider) -> AttemptResult:
    status_code = getattr(exc, "status_code", None)
    message = _scrub(str(getattr(exc, "message", exc)), material)
    response = getattr(exc, "response", None)
    return AttemptResult(
        ok=False,
        error=ProviderAttemptError(status_code, code, message, provider),
        headers=dict(getattr(response, "headers", None) or {}),
    )


async def attempt(
    registry: PoolRegistry,
    key_id: str,
    model: str,
    messages: list[dict],
    **params: Any,
) -> AttemptResult:
    """One provider attempt, then remember the rate-limit headers it came back with."""
    result = await _attempt_once(registry, key_id, model, messages, **params)
    if result.headers:
        if result.ok and not _blocks_selection(result.headers):
            # Off the response path: these headers only feed the operator views.
            track(record_observed(registry.redis, key_id, result.headers))
        else:
            # Awaited: a failure's retry-after, or a served key now reporting no
            # requests left, must be visible to the very next selection.
            await record_observed(registry.redis, key_id, result.headers)
    return result


def _blocks_selection(headers: dict) -> bool:
    """Whether these headers would hold the key back from selection right now."""
    observed = rate_limit_headers(headers)
    if not observed:
        return False
    return (
        quota_blocked_until(
            {"headers": observed, "updated_at": datetime.now(UTC).isoformat()}
        )
        is not None
    )


async def _key_for_attempt(registry: PoolRegistry, key_id: str) -> tuple[Provider, str | None, str]:
    """``(provider, base_url, decrypted key)`` from one read of the key's record.

    ``registry.get`` followed by ``registry.get_key_material`` read the same
    hash twice per attempt. The checks are theirs: an unknown id, a missing or
    corrupt record and an undecryptable key all mean the candidate is gone.
    """
    try:
        _require_valid_id(key_id)
    except KeyNotFoundError as exc:
        raise CandidateGoneError(key_id) from exc
    decoded = _decode_dict(await registry.redis.hgetall(_record_key(key_id)))
    if not decoded:
        raise CandidateGoneError(key_id)
    try:
        record = registry._to_key_record(decoded, KeyState.ACTIVE)
    except (KeyError, ValueError) as exc:
        raise CandidateGoneError(key_id) from exc  # corrupt or partial record
    try:
        material = registry.secrets.decrypt(decoded["key_enc"])
    except (KeyError, ValueError) as exc:
        raise CandidateGoneError(key_id) from exc
    return record.provider, record.base_url, material


async def _attempt_once(
    registry: PoolRegistry,
    key_id: str,
    model: str,
    messages: list[dict],
    **params: Any,
) -> AttemptResult:
    """Exactly one ``litellm.acompletion`` call with ``key_id``'s decrypted key.

    Raises ``CandidateGoneError`` if the key was removed since selection. Any
    provider failure comes back as ``AttemptResult(ok=False, error=...)``.
    """
    provider, base_url, material = await _key_for_attempt(registry, key_id)
    mapped_model = _mapped_model(provider, model)
    api_base = _api_base(provider, base_url)

    filtered_params = {
        k: v for k, v in params.items() if k in _LITELLM_PARAM_WHITELIST
    }
    if filtered_params.get("stream"):
        # Streams carry token counts only when asked; the usage-only chunk is
        # consumed by the gateway, not forwarded.
        filtered_params["stream_options"] = {"include_usage": True}
    unknown = set(params) - _LITELLM_PARAM_WHITELIST
    if unknown:
        logger.debug("dropping unrecognized litellm params: %s", unknown)

    # max_completion_tokens is OpenAI's newer name; most other APIs (Z.ai, Groq,
    # Mistral, ...) only know max_tokens and litellm refuses the request before
    # sending it. Send the limit under the name the provider takes.
    if provider not in _MAX_COMPLETION_TOKENS_PROVIDERS and "max_completion_tokens" in filtered_params:
        limit = filtered_params.pop("max_completion_tokens")
        filtered_params.setdefault("max_tokens", limit)

    # Gemini 3+ warns that temperature, top_p and top_k are being removed. Drop them
    # for every gemini- model here, not only 3+, so the request stays uniform.
    if provider == Provider.GOOGLE and model.startswith("gemini-"):
        for param in ("temperature", "top_p", "top_k"):
            if param in filtered_params:
                logger.debug("dropping deprecated gemini param: %s", param)
                filtered_params.pop(param)

    try:
        settings = get_settings()
        # litellm takes a float or an httpx.Timeout, never a tuple (a tuple
        # raises TypeError before any request is sent).
        timeout = httpx.Timeout(
            settings.provider_read_timeout,
            connect=settings.provider_connect_timeout,
        )
        response = await acompletion(
            model=mapped_model,
            api_key=material,
            api_base=api_base,
            messages=messages,
            # litellm's own default is 6000s, holding the session lock throughout.
            timeout=timeout,
            # A tuning param this provider does not take (a seed, a penalty) is dropped,
            # not a 400: the client sent a valid OpenAI request. With tools it is not:
            # a reply without the tool call is not what was asked, so the provider
            # refuses and the gateway can move on to a model that supports them.
            drop_params=not (_TOOL_PARAMS & filtered_params.keys()),
            **filtered_params,
        )
        hidden = getattr(response, "_hidden_params", None) or {}
        return AttemptResult(
            ok=True, response=response, headers=hidden.get("additional_headers") or {}
        )
    except RateLimitError as exc:
        return _attempt_error(exc, "rate_limit", material, provider)
    except ContextWindowExceededError as exc:
        return _attempt_error(exc, "context_length_exceeded", material, provider)
    except BadRequestError as exc:
        return _attempt_error(exc, "bad_request", material, provider)
    except ServiceUnavailableError as exc:
        return _attempt_error(exc, "service_unavailable", material, provider)
    except InternalServerError as exc:
        return _attempt_error(exc, "internal_error", material, provider)
    except Timeout as exc:
        return _attempt_error(exc, "timeout", material, provider)
    except APIError as exc:
        return _attempt_error(exc, "provider_error", material, provider)
    except Exception as exc:  # nothing escapes the attempt
        # litellm's AuthenticationError/PermissionDeniedError/NotFoundError are not
        # APIError subclasses; keep their status so a revoked key is not read as
        # a transient outage.
        status_code = getattr(exc, "status_code", None)
        if not isinstance(status_code, int):
            status_code = None
        message = _scrub(str(exc), material)
        return AttemptResult(
            ok=False,
            error=ProviderAttemptError(status_code, "unexpected_error", message, provider),
        )
