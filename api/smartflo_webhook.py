"""
SmartFlo (Tata Tele) webhook receiver for telephonic_report persistence.

Configure in SmartFlo portal:
  API Connect → Webhook → Outbound → Click to Call
  Triggers: Call hangup (Missed or Answered) / Call hangup (Answered) (updated)
  URL: https://<your-host>/smartflo/webhook
  Method: POST
  Timezone: IST
"""
import logging
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from db.telephonic_report_storage import (
    enrich_from_cdr_api,
    flatten_smartflo_payload,
    upsert_from_smartflo_payload,
)

logger = logging.getLogger(__name__)

router = APIRouter()


async def _parse_webhook_body(request: Request) -> dict[str, Any]:
    content_type = (request.headers.get("content-type") or "").lower()
    if "application/json" in content_type:
        body = await request.json()
        return body if isinstance(body, dict) else {"payload": body}

    form = await request.form()
    if form:
        return {str(k): form.get(k) for k in form.keys()}

    raw = await request.body()
    if not raw:
        return {}
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        return {}
    try:
        import json

        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else {"payload": parsed}
    except json.JSONDecodeError:
        return {"raw": text}


@router.post("/smartflo/webhook")
async def smartflo_webhook(request: Request):
    """
    Receive SmartFlo webhook POST and upsert telephonic_report.
    Returns 200 so SmartFlo does not retry indefinitely.
    """
    try:
        payload = await _parse_webhook_body(request)
        normalized = flatten_smartflo_payload(payload)
        call_id = (
            normalized.get("call_id")
            or normalized.get("call_sid")
            or normalized.get("uuid")
            or normalized.get("ref_id")
        )
        logger.info(
            "[SMARTFLO-WEBHOOK] call_id=%s status=%s direction=%s",
            call_id,
            normalized.get("call_status"),
            normalized.get("direction"),
        )

        report = upsert_from_smartflo_payload(payload)
        if call_id:
            await enrich_from_cdr_api(str(call_id))

        return JSONResponse(
            {
                "success": True,
                "call_id": call_id,
                "telephonic_report_id": report.id if report else None,
            }
        )
    except Exception as exc:
        logger.error("[SMARTFLO-WEBHOOK] handler error: %s", exc, exc_info=True)
        return JSONResponse({"success": False, "error": str(exc)}, status_code=200)
