"""
Shared outbound call initiation used by auto-dialer and callback scheduler.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime
from typing import Optional

from db.database import SessionLocal
from db.models import CallMetadata
from db.telephonic_report_storage import upsert_from_call_initiated
from api.livekit_room import call_in_progress, ensure_room_and_dispatch
from api.smartflo_client import get_smartflo_client

logger = logging.getLogger(__name__)


def normalize_phone(number: str) -> str:
    if not number:
        return ""
    clean = str(number).strip().replace(" ", "").replace("-", "").lstrip("+")
    if clean.startswith("91") and len(clean) > 10:
        clean = clean[2:]
    return clean


async def wait_for_call_completion(
    room_name: str,
    *,
    poll_interval: int = 2,
    unanswered_timeout: int = 60,
    max_call_duration: int = 600,
) -> str:
    """Poll call_metadata until a terminal status is returned."""
    elapsed = 0
    while elapsed < max_call_duration:
        await asyncio.sleep(poll_interval)
        elapsed += poll_interval

        with SessionLocal() as db:
            try:
                call = db.query(CallMetadata).get(room_name)
                if not call:
                    continue
                status = call.call_status
                if status in ("completed", "incomplete", "missedcall"):
                    return status
                if status in ("calling", "pending") and elapsed >= unanswered_timeout:
                    call.call_status = "missedcall"
                    call.updated_at = datetime.now()
                    db.commit()
                    return "missedcall"
            except Exception as exc:
                logger.warning("Poll error for %s: %s", room_name, exc)

    with SessionLocal() as db:
        try:
            call = db.query(CallMetadata).get(room_name)
            if call and call.call_status not in ("completed", "incomplete", "missedcall"):
                call.call_status = "missedcall"
                call.updated_at = datetime.now()
                db.commit()
        except Exception:
            pass
    return "missedcall"


async def initiate_outbound_call(
    agreement_no: str,
    customer_name: str,
    phone_number: str,
    *,
    agent_dispatch_delay: float | None = None,
    wait_for_completion: bool = False,
    max_call_duration: int = 600,
) -> dict:
    """
    Create LiveKit room, dispatch agent, trigger SmartFlo outbound call.

    Returns dict with keys: success, room_name, call_sid, final_status, message
    """
    phone_normalized = normalize_phone(phone_number)
    room_name = f"call-{phone_normalized}"
    if agent_dispatch_delay is None:
        delay_raw = (os.getenv("SMARTFLO_AGENT_DISPATCH_DELAY") or "2").strip()
        try:
            agent_dispatch_delay = float(delay_raw)
        except ValueError:
            agent_dispatch_delay = 2.0
    result: dict = {
        "success": False,
        "room_name": room_name,
        "call_sid": None,
        "final_status": None,
        "message": "",
    }

    if not phone_normalized:
        result["message"] = "Invalid phone number"
        return result

    if call_in_progress(room_name):
        result["success"] = True
        result["message"] = "Call already in progress — room not recreated"
        result["final_status"] = "calling"
        logger.info("Skipping duplicate outbound dial for %s (already in progress)", room_name)
        return result

    try:
        with SessionLocal() as db:
            call_meta = db.query(CallMetadata).get(room_name)
            if not call_meta:
                call_meta = CallMetadata(call_id=room_name, call_count=0)
                db.add(call_meta)

            call_meta.agreement_no = agreement_no
            call_meta.phone_number = phone_number
            call_meta.call_status = "pending"
            call_meta.call_count += 1
            call_meta.last_call_at = datetime.now()
            call_meta.updated_at = datetime.now()
            db.commit()

        from livekit import api as livekit_api

        lk_url = os.getenv("LIVEKIT_URL", "").replace("wss://", "https://")

        async with livekit_api.LiveKitAPI(
            url=lk_url,
            api_key=os.getenv("LIVEKIT_API_KEY", ""),
            api_secret=os.getenv("LIVEKIT_API_SECRET", ""),
        ) as lk:
            await ensure_room_and_dispatch(
                lk,
                room_name=room_name,
                metadata={
                    "customer_phone": phone_normalized,
                    "customer_name": customer_name,
                    "agreement_no": agreement_no,
                },
            )

        await asyncio.sleep(agent_dispatch_delay)

        with SessionLocal() as db:
            call_meta = db.query(CallMetadata).get(room_name)
            if call_meta:
                call_meta.call_status = "calling"
                call_meta.updated_at = datetime.now()
                db.commit()

        smartflo_client = get_smartflo_client()
        call_result = await smartflo_client.initiate_call(
            to_number=phone_number,
            custom_params={
                "customer_name": customer_name,
                "agreement_no": agreement_no,
                "room_name": room_name,
            },
        )

        if not call_result.get("success"):
            with SessionLocal() as db:
                call_meta = db.query(CallMetadata).get(room_name)
                if call_meta:
                    call_meta.call_status = "missedcall"
                    call_meta.updated_at = datetime.now()
                    db.commit()
            result["message"] = call_result.get("message", "SmartFlo trigger failed")
            result["final_status"] = "missedcall"
            return result

        call_sid = call_result.get("call_sid")
        result["call_sid"] = call_sid
        if call_sid:
            upsert_from_call_initiated(
                call_sid=str(call_sid),
                customer_number=phone_number,
                did=os.getenv("SMARTFLO_FROM_NUMBER"),
                custom_identifier=room_name,
            )

        result["success"] = True
        result["message"] = "Call initiated"

        if wait_for_completion:
            final_status = await wait_for_call_completion(
                room_name,
                max_call_duration=max_call_duration,
            )
            result["final_status"] = final_status
        else:
            result["final_status"] = "calling"

        return result
    except Exception as exc:
        logger.error("Outbound call failed for %s: %s", agreement_no, exc, exc_info=True)
        result["message"] = str(exc)
        return result
