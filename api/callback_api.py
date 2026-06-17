"""
Callback queue API — list, filter, dial, and cancel scheduled callbacks.
"""
from __future__ import annotations

from datetime import datetime
from typing import List, Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from agent.callback_schedule import callback_datetime_ist, is_callback_due
from api.callback_scheduler import dial_callback_feedback, get_scheduler_state
from db.database import get_db
from db.models import CustomerFeedback

router = APIRouter()
IST = ZoneInfo("Asia/Kolkata")


class CallbackResponse(BaseModel):
    id: int
    agreement_no: Optional[str] = None
    customer_name: Optional[str] = None
    customer_phone: Optional[str] = None
    callback_date: Optional[str] = None
    callback_time: Optional[str] = None
    scheduled_at: Optional[str] = None
    callback_status: Optional[str] = None
    callback_dialed_at: Optional[str] = None
    is_due: bool = False
    disposition: Optional[str] = None
    sub_disposition: Optional[str] = None
    created_at: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


def _serialize_callback(row: CustomerFeedback, now: datetime | None = None) -> CallbackResponse:
    ref = now or datetime.now(IST)
    scheduled = None
    if row.callback_date and row.callback_time:
        scheduled = callback_datetime_ist(row.callback_date, row.callback_time).isoformat()

    return CallbackResponse(
        id=row.id,
        agreement_no=row.agreement_no,
        customer_name=row.customer_name,
        customer_phone=row.customer_phone,
        callback_date=row.callback_date.isoformat() if row.callback_date else None,
        callback_time=row.callback_time.strftime("%H:%M") if row.callback_time else None,
        scheduled_at=scheduled,
        callback_status=row.callback_status,
        callback_dialed_at=row.callback_dialed_at.isoformat() if row.callback_dialed_at else None,
        is_due=is_callback_due(row.callback_date, row.callback_time, reference=ref)
        if row.callback_status == "scheduled"
        else False,
        disposition=row.disposition,
        sub_disposition=row.sub_disposition,
        created_at=row.created_at.isoformat() if row.created_at else None,
    )


@router.get("/callbacks", response_model=List[CallbackResponse])
async def list_callbacks(
    status: str = Query(default="scheduled"),
    due_only: bool = Query(default=False),
    limit: int = Query(default=200, ge=1, le=500),
    db: Session = Depends(get_db),
):
    """List callback rows. status=All returns every callback disposition row."""
    query = db.query(CustomerFeedback).filter(CustomerFeedback.disposition == "Call Back")

    if status and status.lower() != "all":
        query = query.filter(CustomerFeedback.callback_status == status)

    rows = (
        query.order_by(CustomerFeedback.callback_date.asc(), CustomerFeedback.callback_time.asc())
        .limit(limit)
        .all()
    )

    now = datetime.now(IST)
    items = [_serialize_callback(row, now) for row in rows]
    if due_only:
        items = [item for item in items if item.is_due]
    return items


@router.get("/callbacks/due", response_model=List[CallbackResponse])
async def list_due_callbacks(db: Session = Depends(get_db)):
    now = datetime.now(IST)
    rows = (
        db.query(CustomerFeedback)
        .filter(
            CustomerFeedback.disposition == "Call Back",
            CustomerFeedback.callback_status == "scheduled",
            CustomerFeedback.callback_date.isnot(None),
            CustomerFeedback.callback_time.isnot(None),
        )
        .order_by(CustomerFeedback.callback_date.asc(), CustomerFeedback.callback_time.asc())
        .all()
    )
    return [
        _serialize_callback(row, now)
        for row in rows
        if is_callback_due(row.callback_date, row.callback_time, reference=now)
    ]


@router.get("/callbacks/scheduler/status")
async def callback_scheduler_status():
    return get_scheduler_state()


@router.post("/callbacks/{feedback_id}/dial")
async def dial_callback_now(feedback_id: int):
    result = await dial_callback_feedback(feedback_id, wait_for_completion=True)
    if not result.get("success") and result.get("message") == "Callback not found":
        raise HTTPException(status_code=404, detail=result["message"])
    if not result.get("success"):
        raise HTTPException(status_code=400, detail=result.get("message", "Dial failed"))
    return result


@router.post("/callbacks/{feedback_id}/cancel")
async def cancel_callback(feedback_id: int, db: Session = Depends(get_db)):
    feedback = db.query(CustomerFeedback).get(feedback_id)
    if not feedback:
        raise HTTPException(status_code=404, detail="Callback not found")
    if feedback.disposition != "Call Back":
        raise HTTPException(status_code=400, detail="Not a callback row")
    if feedback.callback_status in ("completed", "dialing"):
        raise HTTPException(
            status_code=400,
            detail=f"Cannot cancel callback in status {feedback.callback_status}",
        )

    feedback.callback_status = "cancelled"
    db.commit()
    return {"success": True, "feedback_id": feedback_id, "callback_status": "cancelled"}
