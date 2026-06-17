"""
Periodic callback scheduler — dials customers when callback_date/time is due.
"""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.orm import Session

from agent.callback_schedule import is_callback_due
from api.outbound_calls import initiate_outbound_call
from db.database import SessionLocal, engine
from db.models import Customer, CustomerFeedback

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")

# Stable Postgres advisory-lock key for the scheduler tick (one worker at a time).
_SCHEDULER_ADVISORY_LOCK_KEY = 8347291

_scheduler_state = {
    "enabled": False,
    "last_run_at": None,
    "last_dialed": 0,
    "last_errors": 0,
    "currently_dialing": False,
}


def _is_enabled() -> bool:
    raw = os.getenv("ENABLE_CALLBACK_SCHEDULER", "true").strip().lower()
    return raw in {"1", "true", "yes", "y", "on"}


def _interval_seconds() -> int:
    raw = os.getenv("CALLBACK_SCHEDULER_INTERVAL_SECONDS", "60").strip()
    try:
        return max(15, int(raw))
    except ValueError:
        return 60


def _max_concurrent() -> int:
    raw = os.getenv("CALLBACK_SCHEDULER_MAX_CONCURRENT", "2").strip()
    try:
        return max(1, min(5, int(raw)))
    except ValueError:
        return 2


def get_scheduler_state() -> dict:
    return dict(_scheduler_state)


def _try_acquire_scheduler_lock() -> bool:
    """Ensure only one API worker runs a scheduler tick (Postgres advisory lock)."""
    if engine.dialect.name != "postgresql":
        return True
    with SessionLocal() as db:
        acquired = db.execute(
            text("SELECT pg_try_advisory_lock(:key)"),
            {"key": _SCHEDULER_ADVISORY_LOCK_KEY},
        ).scalar()
        return bool(acquired)


def _release_scheduler_lock() -> None:
    if engine.dialect.name != "postgresql":
        return
    with SessionLocal() as db:
        db.execute(
            text("SELECT pg_advisory_unlock(:key)"),
            {"key": _SCHEDULER_ADVISORY_LOCK_KEY},
        )
        db.commit()


def _resolve_customer(db: Session, feedback: CustomerFeedback) -> Customer | None:
    if feedback.agreement_no:
        customer = db.query(Customer).get(feedback.agreement_no)
        if customer:
            return customer
    if feedback.customer_phone:
        return (
            db.query(Customer)
            .filter(Customer.contact_number == feedback.customer_phone)
            .order_by(Customer.uploaded_at.desc())
            .first()
        )
    return None


def _mark_callback_status(
    feedback_id: int,
    status: str,
    *,
    dialed_at: datetime | None = None,
) -> None:
    with SessionLocal() as db:
        feedback = db.query(CustomerFeedback).get(feedback_id)
        if not feedback:
            return
        feedback.callback_status = status
        if dialed_at is not None:
            feedback.callback_dialed_at = dialed_at
        db.commit()


def _final_callback_status(call_status: str | None) -> str:
    if call_status in ("completed", "incomplete"):
        return "completed"
    return "missed"


def _claim_callback_row(
    db: Session,
    feedback_id: int,
    *,
    allow_missed: bool = True,
) -> dict[str, Any] | None:
    """
    Atomically transition scheduled|missed -> dialing.
    Returns dial context dict or None if the row could not be claimed.
    """
    allowed = ("scheduled", "missed") if allow_missed else ("scheduled",)
    feedback = (
        db.query(CustomerFeedback)
        .filter(
            CustomerFeedback.id == feedback_id,
            CustomerFeedback.disposition == "Call Back",
            CustomerFeedback.callback_status.in_(allowed),
            CustomerFeedback.callback_date.isnot(None),
            CustomerFeedback.callback_time.isnot(None),
        )
        .with_for_update()
        .first()
    )
    if not feedback:
        return None

    customer = _resolve_customer(db, feedback)
    if not customer:
        return None

    feedback.callback_status = "dialing"
    feedback.callback_dialed_at = datetime.now(IST)

    return {
        "feedback_id": feedback.id,
        "agreement_no": customer.agreement_no,
        "customer_name": feedback.customer_name or customer.customer_name,
        "phone_number": feedback.customer_phone or customer.contact_number,
    }


def _claim_due_callbacks(limit: int) -> list[dict[str, Any]]:
    """
    Claim due callback rows with SELECT … FOR UPDATE SKIP LOCKED so concurrent
    workers cannot dial the same callback twice.
    """
    now = datetime.now(IST)
    claimed: list[dict[str, Any]] = []

    with SessionLocal() as db:
        rows = (
            db.query(CustomerFeedback)
            .filter(
                CustomerFeedback.disposition == "Call Back",
                CustomerFeedback.callback_status == "scheduled",
                CustomerFeedback.callback_date.isnot(None),
                CustomerFeedback.callback_time.isnot(None),
            )
            .order_by(
                CustomerFeedback.callback_date.asc(),
                CustomerFeedback.callback_time.asc(),
            )
            .with_for_update(skip_locked=True)
            .limit(limit * 3)
            .all()
        )

        for row in rows:
            if len(claimed) >= limit:
                break
            if not is_callback_due(row.callback_date, row.callback_time, reference=now):
                continue

            customer = _resolve_customer(db, row)
            if not customer:
                continue

            row.callback_status = "dialing"
            row.callback_dialed_at = now
            claimed.append(
                {
                    "feedback_id": row.id,
                    "agreement_no": customer.agreement_no,
                    "customer_name": row.customer_name or customer.customer_name,
                    "phone_number": row.customer_phone or customer.contact_number,
                }
            )

        if claimed:
            db.commit()

    return claimed


async def dial_callback_feedback(feedback_id: int, *, wait_for_completion: bool = True) -> dict:
    """Manually or scheduler-triggered dial for one callback row."""
    with SessionLocal() as db:
        try:
            claim = _claim_callback_row(db, feedback_id, allow_missed=True)
            if not claim:
                feedback = db.query(CustomerFeedback).get(feedback_id)
                if not feedback:
                    return {"success": False, "message": "Callback not found"}
                if feedback.disposition != "Call Back":
                    return {"success": False, "message": "Not a callback row"}
                if feedback.callback_status in ("dialing", "completed", "cancelled"):
                    return {
                        "success": False,
                        "message": f"Callback already {feedback.callback_status}",
                    }
                if not feedback.callback_date or not feedback.callback_time:
                    return {"success": False, "message": "Callback schedule missing"}
                return {"success": False, "message": "Customer not found for callback"}
            db.commit()
        except Exception:
            db.rollback()
            raise

    agreement_no = claim["agreement_no"]
    customer_name = claim["customer_name"]
    phone_number = claim["phone_number"]

    marked_final = False
    try:
        result = await initiate_outbound_call(
            agreement_no=agreement_no,
            customer_name=customer_name,
            phone_number=phone_number,
            wait_for_completion=wait_for_completion,
        )

        final_status = _final_callback_status(result.get("final_status"))
        if not result.get("success"):
            final_status = "missed"

        _mark_callback_status(feedback_id, final_status)
        marked_final = True
        return {
            "success": result.get("success", False),
            "feedback_id": feedback_id,
            "agreement_no": agreement_no,
            "final_status": final_status,
            "message": result.get("message", ""),
        }
    except Exception as exc:
        logger.error("Callback dial failed for feedback %s: %s", feedback_id, exc, exc_info=True)
        _mark_callback_status(feedback_id, "missed")
        marked_final = True
        return {
            "success": False,
            "feedback_id": feedback_id,
            "agreement_no": agreement_no,
            "final_status": "missed",
            "message": str(exc),
        }
    finally:
        if not marked_final:
            # Process crash or unexpected exit — allow scheduler/manual retry.
            _mark_callback_status(feedback_id, "scheduled")


async def _dial_claimed_callback(claim: dict[str, Any]) -> dict:
    feedback_id = claim["feedback_id"]
    marked_final = False
    try:
        result = await initiate_outbound_call(
            agreement_no=claim["agreement_no"],
            customer_name=claim["customer_name"],
            phone_number=claim["phone_number"],
            wait_for_completion=True,
        )
        final_status = _final_callback_status(result.get("final_status"))
        if not result.get("success"):
            final_status = "missed"
        _mark_callback_status(feedback_id, final_status)
        marked_final = True
        return {
            "success": result.get("success", False),
            "feedback_id": feedback_id,
            "final_status": final_status,
        }
    except Exception as exc:
        logger.error("Scheduled callback dial failed for %s: %s", feedback_id, exc, exc_info=True)
        _mark_callback_status(feedback_id, "missed")
        marked_final = True
        return {"success": False, "feedback_id": feedback_id, "final_status": "missed"}
    finally:
        if not marked_final:
            _mark_callback_status(feedback_id, "scheduled")


async def run_callback_scheduler_once() -> dict:
    """Process all due callbacks (respecting concurrency cap)."""
    if _scheduler_state["currently_dialing"]:
        return {"dialed": 0, "skipped": 0, "errors": 0, "reason": "busy"}

    if not _try_acquire_scheduler_lock():
        return {"dialed": 0, "skipped": 0, "errors": 0, "reason": "lock_held"}

    _scheduler_state["currently_dialing"] = True
    dialed = 0
    errors = 0
    try:
        claimed = _claim_due_callbacks(_max_concurrent())
        if not claimed:
            return {"dialed": 0, "skipped": 0, "errors": 0}

        results = await asyncio.gather(
            *[_dial_claimed_callback(item) for item in claimed],
            return_exceptions=True,
        )
        for item in results:
            if isinstance(item, Exception):
                errors += 1
                logger.error("Callback dial task failed: %s", item, exc_info=True)
            elif item.get("success"):
                dialed += 1
            else:
                errors += 1

        _scheduler_state["last_dialed"] = dialed
        _scheduler_state["last_errors"] = errors
        return {"dialed": dialed, "skipped": 0, "errors": errors}
    finally:
        _scheduler_state["last_run_at"] = datetime.now(IST).isoformat()
        _scheduler_state["currently_dialing"] = False
        _release_scheduler_lock()


async def periodic_callback_scheduler(stop_event: asyncio.Event) -> None:
    if not _is_enabled():
        logger.info("Callback scheduler is disabled.")
        return

    interval = _interval_seconds()
    _scheduler_state["enabled"] = True
    logger.info("Callback scheduler started (interval=%ss, max_concurrent=%s).", interval, _max_concurrent())

    while not stop_event.is_set():
        try:
            result = await run_callback_scheduler_once()
            if result.get("dialed") or result.get("errors"):
                logger.info(
                    "Callback scheduler pass: dialed=%s errors=%s",
                    result.get("dialed"),
                    result.get("errors"),
                )
        except Exception as exc:
            logger.error("Callback scheduler pass failed: %s", exc, exc_info=True)

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
        except asyncio.TimeoutError:
            continue

    _scheduler_state["enabled"] = False
    logger.info("Callback scheduler stopped.")
