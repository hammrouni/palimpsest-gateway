"""Operator change feed: what was changed, so open dashboards refresh by themselves.

Every audited action (see ``app.audit``) also lands in a small capped stream. The
dashboard polls this endpoint every few seconds with the cursor it last got and
refreshes the page it shows when something relevant changed. Ids, action names
and timestamps only: never key material, never request content.

Changes the gateway makes on its own (a key cooling down after a 429) are not
audited and so are not in this feed; the dashboard refreshes on a slow timer for
those.
"""
from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query

from app.api.deps import get_store
from app.api.operator_deps import get_current_operator
from app.audit import CHANGES_STREAM
from app.store.redis_store import RedisStore

# No prefix: included under ``/operator/v1`` by ``app.api.operator_live``.
router = APIRouter(tags=["operator"])

Store = Annotated[RedisStore, Depends(get_store)]
Operator = Annotated[dict, Depends(get_current_operator)]

# A stream entry id: milliseconds and a sequence number.
_CURSOR = r"^\d{1,20}-\d{1,20}$"
_EMPTY_CURSOR = "0-0"


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


def _entry(entry_id: Any, fields: dict) -> dict[str, str | None]:
    values = {_text(name): _text(value) for name, value in fields.items()}
    return {
        "id": _text(entry_id),
        "action": values.get("action", ""),
        "target": values.get("target") or None,
        "ts": values.get("ts", ""),
    }


async def _latest_cursor(redis: Any) -> str:
    newest = await redis.xrevrange(CHANGES_STREAM, count=1)
    return _text(newest[0][0]) if newest else _EMPTY_CURSOR


@router.get("/changes")
async def changes(
    store: Store,
    operator: Operator,
    after: Annotated[str | None, Query(pattern=_CURSOR)] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
) -> dict:
    """Changes made after ``after``, oldest first, with the cursor to send next.

    Without ``after`` only the current cursor is returned: a dashboard starts
    from "now" and is told about what happens next.
    """
    if after is None:
        return {"cursor": await _latest_cursor(store.redis), "changes": []}
    found = await store.redis.xread({CHANGES_STREAM: after}, count=limit)
    entries = found[0][1] if found else []
    out = [_entry(entry_id, fields) for entry_id, fields in entries]
    cursor = out[-1]["id"] if out else after
    return {"cursor": cursor, "changes": out}
