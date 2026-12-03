"""Copying a provider key back out of the pool: one key, or all of them.

By default the gateway never returns a provider key after it is added. An
operator who needs their keys back (moving to another gateway, a lost copy)
can opt in with ``PALIMPSEST_ALLOW_KEY_REVEAL=true``. It is an environment
setting on purpose, not a dashboard one: someone holding only an operator key
cannot switch it on.

Every reveal and export is audited with the operator who made it. Responses are
marked ``no-store`` so no browser or proxy keeps a copy. The key itself never
appears in a log line or an audit record.
"""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Path
from fastapi.responses import JSONResponse

from app.api.operator_deps import get_current_operator
from app.api.pool_routes import _key_not_found, _pool_call, get_pool_registry
from app.api.schemas import Error
from app.audit import audit
from app.config import get_settings
from app.errors import GatewayError
from app.pool.registry import KeyNotFoundError, PoolRegistry

router = APIRouter(prefix="/v1/operator/pool", tags=["pool"])

_NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}

_RESPONSES: dict[str | int, dict] = {
    "401": {"model": Error, "description": "Invalid or missing operator credential"},
    "404": {"model": Error, "description": "Unknown key_id"},
    "409": {"model": Error, "description": "Key reveal is turned off on this gateway"},
    "503": {"model": Error, "description": "Store unavailable"},
}


def _require_enabled() -> None:
    # 409, not 403: the operator is allowed, the gateway is configured not to.
    if not get_settings().allow_key_reveal:
        raise GatewayError(
            message=(
                "Copying keys is turned off on this gateway. Set "
                "PALIMPSEST_ALLOW_KEY_REVEAL=true in its environment and restart it."
            ),
            status_code=409,
            error_type="invalid_request_error",
            code="key_reveal_disabled",
        )


@router.post("/keys/{key_id}/reveal", responses=_RESPONSES)
async def reveal_key(
    key_id: Annotated[str, Path()],
    registry: Annotated[PoolRegistry, Depends(get_pool_registry)],
    operator: Annotated[dict, Depends(get_current_operator)],
) -> JSONResponse:
    """One provider key, decrypted. Audited as ``pool_key.reveal``."""
    _require_enabled()
    record = await _pool_call(registry.get, key_id)
    if record is None:
        raise _key_not_found()
    try:
        material = await _pool_call(registry.get_key_material, key_id)
    except KeyNotFoundError as exc:
        raise _key_not_found() from exc
    await audit(registry.redis, operator["id"], "pool_key.reveal", key_id,
                {"provider": record.provider.value})
    return JSONResponse({"key_id": key_id, "key": material}, headers=_NO_STORE)


@router.post("/export-keys", responses=_RESPONSES)
async def export_keys(
    registry: Annotated[PoolRegistry, Depends(get_pool_registry)],
    operator: Annotated[dict, Depends(get_current_operator)],
) -> JSONResponse:
    """Every provider key with its settings, decrypted, as a downloadable JSON file.

    Each entry has the fields ``POST /v1/operator/pool/keys`` takes, so the file
    can be replayed into another gateway. A key the master key can no longer
    decrypt is listed with ``key: null`` and ``error``. Audited as
    ``pool_key.export`` with the number of keys.
    """
    _require_enabled()
    records = await _pool_call(registry.list)
    entries: list[dict] = []
    for record in sorted(records, key=lambda r: (r.provider.value, r.label or "", r.id)):
        entry: dict = {
            "id": record.id,
            "provider": record.provider.value,
            "label": record.label,
            "models": record.models,
            "base_url": record.base_url,
            "daily_cap": record.daily_cap,
            "token_cap": record.token_cap,
            "reset_period_hours": record.reset_period_hours,
            "priority": record.priority,
            "weight": record.weight,
            "supermode": record.supermode,
            "state": record.state.value,
            "key": None,
        }
        try:
            entry["key"] = await _pool_call(registry.get_key_material, record.id)
        except KeyNotFoundError:
            entry["error"] = "cannot be decrypted with the current master key"
        entries.append(entry)
    await audit(registry.redis, operator["id"], "pool_key.export", None,
                {"keys": len(entries)})
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    return JSONResponse(
        {"object": "pool_key_export", "exported_at": datetime.now(UTC).isoformat(),
         "keys": entries},
        headers={
            **_NO_STORE,
            "Content-Disposition": f'attachment; filename="palimpsest-keys-{stamp}.json"',
        },
    )
