"""Operator endpoints for key groups (``group:<name>`` routing targets).

A group is an ordered list of ``(key, model)`` members with a routing strategy.
Clients use it as the model name ``group:<name>``; see ``app.router.groups``.
"""
from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path

from app.api.operator_deps import get_current_operator
from app.api.pool_routes import _pool_call, get_pool_registry
from app.api.schemas import Error
from app.audit import audit
from app.errors import GatewayError
from app.pool.registry import PoolRegistry
from app.router.groups import (
    GROUP_PREFIX,
    GroupStore,
    KeyGroup,
    KeyGroupBody,
    valid_group_name,
)

router = APIRouter(prefix="/v1/operator/pool/groups", tags=["pool"])

_RESPONSES: dict[str | int, dict[str, Any]] = {
    "401": {"model": Error, "description": "Invalid or missing operator credential"},
    "403": {"model": Error, "description": "Valid user-realm key on an operator route"},
    "404": {"model": Error, "description": "Unknown group"},
    "422": {"model": Error, "description": "Invalid group name, strategy or member"},
    "503": {"model": Error, "description": "Store unavailable"},
}


def _group_not_found() -> GatewayError:
    return GatewayError(
        message="Group not found.", status_code=404,
        error_type="invalid_request_error", code="group_not_found",
    )


def _invalid(message: str, param: str | None = None) -> GatewayError:
    return GatewayError(
        message=message, status_code=422,
        error_type="invalid_request_error", code="invalid_request", param=param,
    )


def _body(group: KeyGroup, known_keys: set[str]) -> dict:
    return {
        "object": "pool_group",
        "name": group.name,
        "model": f"{GROUP_PREFIX}{group.name}",
        "description": group.description,
        "strategy": group.strategy,
        "members": [
            {"key_id": m.key_id, "model": m.model, "missing": m.key_id not in known_keys}
            for m in group.members
        ],
    }


async def _known_keys(registry: PoolRegistry) -> set[str]:
    return {record.id for record in await _pool_call(registry.list)}


@router.get("", responses=_RESPONSES)
async def list_groups(
    registry: Annotated[PoolRegistry, Depends(get_pool_registry)],
    _operator: Annotated[dict, Depends(get_current_operator)],
) -> dict:
    """Every group, by name. ``missing`` marks a member whose key was removed."""
    groups = await _pool_call(GroupStore(registry.redis).list)
    known = await _known_keys(registry)
    return {"object": "list", "groups": [_body(g, known) for g in groups]}


@router.get("/{name}", responses=_RESPONSES)
async def get_group(
    name: Annotated[str, Path()],
    registry: Annotated[PoolRegistry, Depends(get_pool_registry)],
    _operator: Annotated[dict, Depends(get_current_operator)],
) -> dict:
    group = await _pool_call(GroupStore(registry.redis).get, name)
    if group is None:
        raise _group_not_found()
    return _body(group, await _known_keys(registry))


@router.put("/{name}", responses=_RESPONSES)
async def put_group(
    name: Annotated[str, Path()],
    body: KeyGroupBody,
    registry: Annotated[PoolRegistry, Depends(get_pool_registry)],
    operator: Annotated[dict, Depends(get_current_operator)],
) -> dict:
    """Create or replace a group. Every member's key must exist."""
    if not valid_group_name(name):
        raise _invalid(
            "Group names use lowercase letters, digits, '-' and '_' (at most 64).", "name"
        )
    known = await _known_keys(registry)
    unknown = sorted({m.key_id for m in body.members} - known)
    if unknown:
        raise _invalid(f"Unknown key id: {', '.join(unknown)}", "members")
    group = await _pool_call(GroupStore(registry.redis).put, name, body)
    await audit(
        registry.redis, operator["id"], "pool_group.put", name,
        {"strategy": group.strategy, "members": len(group.members)},
    )
    return _body(group, known)


@router.delete("/{name}", status_code=204, responses=_RESPONSES)
async def delete_group(
    name: Annotated[str, Path()],
    registry: Annotated[PoolRegistry, Depends(get_pool_registry)],
    operator: Annotated[dict, Depends(get_current_operator)],
) -> None:
    if not await _pool_call(GroupStore(registry.redis).delete, name):
        raise _group_not_found()
    await audit(registry.redis, operator["id"], "pool_group.delete", name)
