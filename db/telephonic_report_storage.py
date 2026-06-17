"""
Persist Tata Tele SmartFlo telephony CDR data into telephonic_report.

Data sources (merged by SmartFlo call_id):
  1. Click-to-call API response (call originated)
  2. WebSocket stream start/stop (real-time bridge events)
  3. SmartFlo webhook (hangup / answered / missed — authoritative CDR fields)
  4. SmartFlo /v1/call/records API (optional enrichment)
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Any, Mapping, Optional
from zoneinfo import ZoneInfo

from sqlalchemy.exc import IntegrityError

from db.database import SessionLocal
from db.models import TelephonicReport

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")

_DATETIME_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M:%S.%f",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M:%S.%f",
    "%Y-%m-%dT%H:%M:%S%z",
    "%Y-%m-%dT%H:%M:%S.%f%z",
)


def normalize_phone(number: str | None) -> str | None:
    if not number:
        return None
    clean = str(number).strip().replace(" ", "").replace("-", "").lstrip("+")
    if clean.startswith("91") and len(clean) > 10:
        clean = clean[2:]
    return clean or None


def _now_ist() -> datetime:
    return datetime.now(IST)


def _normalize_key(key: str) -> str:
    return str(key).strip().lstrip("$").lower()


def flatten_smartflo_payload(payload: Mapping[str, Any] | None) -> dict[str, Any]:
    """Normalize SmartFlo webhook / CDR keys (strip leading '$', lowercase)."""
    if not payload:
        return {}
    flat: dict[str, Any] = {}
    for raw_key, value in payload.items():
        key = _normalize_key(raw_key)
        if isinstance(value, dict):
            for sub_key, sub_val in value.items():
                flat[_normalize_key(sub_key)] = sub_val
        flat[key] = value
    return flat


def _first(data: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        norm = _normalize_key(key)
        if norm in data and data[norm] not in (None, ""):
            return data[norm]
    return None


def _parse_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return None


def _parse_ist_datetime(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=IST)
        return value.astimezone(IST)
    text = str(value).strip()
    if text.endswith("Z"):
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(IST)
        except ValueError:
            pass
    for fmt in _DATETIME_FORMATS:
        try:
            parsed = datetime.strptime(text, fmt)
            if parsed.tzinfo is None:
                return parsed.replace(tzinfo=IST)
            return parsed.astimezone(IST)
        except ValueError:
            continue
    logger.warning("Could not parse SmartFlo datetime %r as IST", value)
    return None


def _extract_circle_operator(data: Mapping[str, Any]) -> tuple[str | None, str | None]:
    billing = _first(data, "billing_circle", "telecom_circle")
    circle = _safe_str(_first(data, "telecom_circle", "circle"))
    operator = _safe_str(_first(data, "telecom_operator", "operator"))

    if isinstance(billing, dict):
        circle = circle or _safe_str(
            billing.get("circle") or billing.get("telecom_circle") or billing.get("billing_circle")
        )
        operator = operator or _safe_str(
            billing.get("operator") or billing.get("telecom_operator")
        )
    elif isinstance(billing, str) and billing.strip():
        circle = circle or billing.strip()

    return circle, operator


def _safe_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def build_report_fields_from_smartflo(data: Mapping[str, Any]) -> dict[str, Any]:
    """Map normalized SmartFlo payload keys to TelephonicReport columns."""
    call_start = _parse_ist_datetime(_first(data, "start_stamp", "start_time", "call_start_time"))
    call_end = _parse_ist_datetime(_first(data, "end_stamp", "end_time", "call_end_time"))
    report_time = call_end or _parse_ist_datetime(_first(data, "report_time", "time")) or _now_ist()

    customer_number = normalize_phone(
        _first(
            data,
            "customer_number",
            "customer_no_with_prefix",
            "customer_number_with_prefix",
            "call_to_number",
            "destination_number",
        )
    )
    circle, operator = _extract_circle_operator(data)

    direction = _safe_str(_first(data, "direction")) or "outbound"
    if direction.lower() in {"click_to_call", "c2c"}:
        direction = "outbound"

    return {
        "direction": direction,
        "call_status": _safe_str(_first(data, "call_status", "status")),
        "call_id": _safe_str(
            _first(data, "call_id", "call_sid", "calls_id", "uuid", "sid", "ref_id")
        ),
        "report_time": report_time,
        "customer_number": customer_number,
        "did": _safe_str(_first(data, "caller_id_number", "caller_id", "did")),
        "hangup_cause": _safe_str(_first(data, "hangup_cause", "hangup_cause_q850")),
        "call_start_time": call_start,
        "call_end_time": call_end,
        "conversation_duration": _parse_int(
            _first(data, "billsec", "conversation_duration", "talk_time", "outbound_sec")
        ),
        "call_duration": _parse_int(_first(data, "duration", "call_duration", "total_duration")),
        "recording": _safe_str(
            _first(data, "recording_url", "recording", "aws_call_recording_identifier")
        ),
        "reason_key": _safe_str(_first(data, "reason_key", "reason")),
        "circle": circle,
        "operator": operator,
        "hold_duration": _parse_int(
            _first(data, "hold_duration", "total_hold_duration", "customer_hold_duration")
        ),
        "hold_count": _parse_int(_first(data, "hold_count", "total_hold_count")),
    }


def _merge_fields(existing: TelephonicReport, incoming: Mapping[str, Any]) -> None:
    """Apply incoming fields without overwriting non-empty values with null."""
    for key, value in incoming.items():
        if value is None:
            continue
        if key in {"call_start_time", "call_end_time", "report_time"}:
            setattr(existing, key, value)
            continue
        current = getattr(existing, key)
        if current in (None, "") or key in {
            "call_status",
            "hangup_cause",
            "conversation_duration",
            "call_duration",
            "recording",
            "reason_key",
            "circle",
            "operator",
            "hold_duration",
            "hold_count",
        }:
            setattr(existing, key, value)


def upsert_telephonic_report(fields: Mapping[str, Any]) -> TelephonicReport | None:
    """Insert or update a telephonic_report row keyed by SmartFlo call_id."""
    call_id = fields.get("call_id")
    if not call_id:
        logger.warning("Skipping telephonic_report upsert — missing call_id")
        return None

    with SessionLocal() as db:
        try:
            report = (
                db.query(TelephonicReport)
                .filter(TelephonicReport.call_id == call_id)
                .order_by(TelephonicReport.created_at.desc())
                .first()
            )
            if report is None:
                report = TelephonicReport(call_id=call_id)
                db.add(report)
                for key, value in fields.items():
                    if value is not None:
                        setattr(report, key, value)
            else:
                _merge_fields(report, fields)

            db.commit()
            db.refresh(report)
            logger.info("[TELEPHONIC] upsert call_id=%s status=%s", call_id, report.call_status)
            return report
        except IntegrityError:
            db.rollback()
            report = (
                db.query(TelephonicReport)
                .filter(TelephonicReport.call_id == call_id)
                .first()
            )
            if report is None:
                logger.error("[TELEPHONIC] upsert race lost for call_id=%s", call_id)
                return None
            _merge_fields(report, fields)
            db.commit()
            db.refresh(report)
            logger.info("[TELEPHONIC] upsert (retry) call_id=%s status=%s", call_id, report.call_status)
            return report
        except Exception as exc:
            db.rollback()
            logger.error("[TELEPHONIC] upsert failed for call_id=%s: %s", call_id, exc)
            return None


def upsert_from_smartflo_payload(payload: Mapping[str, Any]) -> TelephonicReport | None:
    data = flatten_smartflo_payload(payload)
    fields = build_report_fields_from_smartflo(data)
    return upsert_telephonic_report(fields)


def upsert_from_stream_start(
    call_sid: str,
    from_number: str | None = None,
    to_number: str | None = None,
    *,
    stream_sid: str | None = None,
) -> TelephonicReport | None:
    if not call_sid:
        return None
    now = _now_ist()
    return upsert_telephonic_report(
        {
            "call_id": call_sid,
            "direction": "outbound",
            "call_status": "active",
            "report_time": now,
            "call_start_time": now,
            "customer_number": normalize_phone(to_number) or normalize_phone(from_number),
            "did": _safe_str(from_number),
        }
    )


def upsert_from_stream_stop(call_sid: str, call_status: str = "completed") -> TelephonicReport | None:
    now = _now_ist()
    fields: dict[str, Any] = {
        "call_id": call_sid,
        "call_status": call_status,
        "report_time": now,
        "call_end_time": now,
    }
    with SessionLocal() as db:
        report = (
            db.query(TelephonicReport)
            .filter(TelephonicReport.call_id == call_sid)
            .first()
        )
        if report and report.call_start_time:
            elapsed = int((now - report.call_start_time).total_seconds())
            if elapsed >= 0:
                fields["call_duration"] = report.call_duration or elapsed
    return upsert_telephonic_report(fields)


def upsert_from_call_initiated(
    call_sid: str,
    customer_number: str,
    *,
    did: str | None = None,
    custom_identifier: str | None = None,
) -> TelephonicReport | None:
    now = _now_ist()
    fields = {
        "call_id": call_sid,
        "direction": "outbound",
        "call_status": "calling",
        "report_time": now,
        "call_start_time": now,
        "customer_number": normalize_phone(customer_number),
        "did": _safe_str(did),
    }
    return upsert_telephonic_report(fields)


def merge_cdr_record(record: Mapping[str, Any] | str) -> TelephonicReport | None:
    if not record:
        return None
    if isinstance(record, str):
        try:
            record = json.loads(record)
        except json.JSONDecodeError:
            return None
    data = flatten_smartflo_payload(record)
    fields = build_report_fields_from_smartflo(data)
    return upsert_telephonic_report(fields)


async def enrich_from_cdr_api(call_sid: str) -> TelephonicReport | None:
    """Fetch SmartFlo CDR for a call and merge into telephonic_report."""
    if not call_sid:
        return None
    try:
        from api.smartflo_client import get_smartflo_client

        client = get_smartflo_client()
        result = await client.get_call_records(call_id=call_sid)
        if not result.get("success"):
            logger.warning("[TELEPHONIC] CDR fetch failed for %s: %s", call_sid, result.get("error"))
            return None

        payload = result.get("data") or {}
        records: list[Any] = []
        if isinstance(payload, list):
            records = payload
        elif isinstance(payload, dict):
            for key in ("results", "records", "data", "call_records", "calls"):
                bucket = payload.get(key)
                if isinstance(bucket, list):
                    records = bucket
                    break
            if not records:
                records = [payload]

        report = None
        for item in records:
            if isinstance(item, dict):
                report = merge_cdr_record(item)
        return report
    except Exception as exc:
        logger.error("[TELEPHONIC] CDR enrichment error for %s: %s", call_sid, exc)
        return None


def lookup_smartflo_call_id(customer_number: str | None) -> str | None:
    """Return the latest SmartFlo call_id for a normalized customer number."""
    phone = normalize_phone(customer_number)
    if not phone:
        return None
    with SessionLocal() as db:
        report = (
            db.query(TelephonicReport)
            .filter(TelephonicReport.customer_number == phone)
            .order_by(TelephonicReport.report_time.desc(), TelephonicReport.created_at.desc())
            .first()
        )
        return report.call_id if report else None


def schedule_cdr_enrichment(call_sid: str) -> None:
    """Background CDR enrichment (safe to call from sync bridge code)."""
    if not call_sid:
        return

    async def _run() -> None:
        await asyncio.sleep(3)
        await enrich_from_cdr_api(call_sid)

    try:
        loop = asyncio.get_running_loop()
        loop.create_task(_run())
    except RuntimeError:
        import threading

        threading.Thread(target=lambda: asyncio.run(_run()), daemon=True).start()
