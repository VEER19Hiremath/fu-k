"""Shared LiveKit room create/dispatch helpers — avoid deleting in-progress calls."""

from __future__ import annotations

import json
import logging
from typing import Any

from db.database import SessionLocal
from db.models import CallMetadata

logger = logging.getLogger(__name__)

_ACTIVE_CALL_STATUSES = frozenset({"pending", "calling", "active"})


def call_in_progress(room_name: str) -> bool:
    with SessionLocal() as db:
        call_meta = db.query(CallMetadata).get(room_name)
        return bool(call_meta and call_meta.call_status in _ACTIVE_CALL_STATUSES)


async def ensure_room_and_dispatch(
    lk: Any,
    *,
    room_name: str,
    metadata: dict[str, Any],
    agent_name: str = "LTFS_SurveyAgent-Soma",
    force_recreate: bool = False,
) -> dict[str, Any]:
    """
    Create LiveKit room and dispatch agent.

    When a call is already pending/calling/active, reuses the existing room instead of
    delete_room (which kicks the agent with DisconnectReason.ROOM_DELETED).
    """
    from livekit import api as livekit_api

    meta_str = json.dumps(metadata)
    result: dict[str, Any] = {
        "room_name": room_name,
        "reused": False,
        "dispatched": False,
    }

    if not force_recreate and call_in_progress(room_name):
        try:
            listed = await lk.room.list_rooms(
                livekit_api.ListRoomsRequest(names=[room_name])
            )
            if listed.rooms:
                result["reused"] = True
                logger.info(
                    "[LIVEKIT] Reusing in-progress room %s (skip delete_room — agent stays connected)",
                    room_name,
                )
                return result
        except Exception:
            pass
        logger.warning(
            "[LIVEKIT] Call %s marked in-progress but room missing — recreating",
            room_name,
        )

    try:
        await lk.room.delete_room(livekit_api.DeleteRoomRequest(room=room_name))
    except Exception:
        pass

    await lk.room.create_room(
        livekit_api.CreateRoomRequest(
            name=room_name,
            empty_timeout=300,
            metadata=meta_str,
        )
    )

    await lk.agent_dispatch.create_dispatch(
        livekit_api.CreateAgentDispatchRequest(
            agent_name=agent_name,
            room=room_name,
            metadata=meta_str,
        )
    )
    result["dispatched"] = True
    return result
