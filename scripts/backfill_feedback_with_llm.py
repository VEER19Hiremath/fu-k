"""
Backfill customer_feedback rows from conversation transcripts using Gemini.
Usage:
  python scripts/backfill_feedback_with_llm.py
"""
from __future__ import annotations

import json
import os
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from google import genai
from sqlalchemy import func

# Ensure project root is on sys.path when running as a script.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from agent.callback_schedule import (
    default_vague_callback,
    extract_callback_phrase_from_transcript,
    infer_callback_schedule,
)
from db.database import SessionLocal
from db.models import Conversation, CustomerFeedback
from db.telephonic_report_storage import lookup_smartflo_call_id

IST = ZoneInfo("Asia/Kolkata")

ALLOWED_DISPOSITION_TREE: dict[str, dict[str, set[str]]] = {
    "Connect": {
        "Complete Call": {"Full Survey Completed"},
        "Incomplete Call": {
            "Customer Refusal",
            "Language Barrier",
            "Loan not taken",
            "Speech Recognition Error",
        },
        "Call Disconnected": {
            "While Call Opening",
            "During Conversation",
            "No response from Customer",
        },
        "Technical Issue": {
            "BOT Silence/No Audio",
            "BOT Not Responding",
            "Latency/Delay",
        },
    },
    "Wrong Number": {
        "Not the Customer": {"Not the Customer"},
    },
    "Call Back": {
        "Scheduled Call Back": {"Scheduled Call Back"},
    },
}


def _normalize_disposition(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text in {"connect", "connected"}:
        return "Connect"
    if text in {"wrong number", "wrong_number"}:
        return "Wrong Number"
    if text in {"call back", "callback", "scheduled call back"}:
        return "Call Back"
    return "Connect"


def _normalize_sub_disposition(value: Any) -> str | None:
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    # Preserve your naming format from sheet.
    return text


def _normalize_sub_sub_disposition(value: Any) -> str | None:
    if not value:
        return None
    text = str(value).strip()
    return text or None


def _normalize_taxonomy(
    disposition: str,
    sub_disposition: str | None,
    sub_sub_disposition: str | None,
) -> tuple[str, str, str, bool]:
    """Return a valid taxonomy tuple + whether normalization changed values."""
    original = (disposition, sub_disposition, sub_sub_disposition)

    if disposition == "Call Back":
        normalized = ("Call Back", "Scheduled Call Back", "Scheduled Call Back")
    elif disposition == "Wrong Number":
        normalized = ("Wrong Number", "Not the Customer", "Not the Customer")
    else:
        # Default/fallback tree for Connect
        disposition = "Connect"
        if sub_disposition in ALLOWED_DISPOSITION_TREE["Connect"]:
            allowed_sub_subs = ALLOWED_DISPOSITION_TREE["Connect"][sub_disposition]
            if sub_sub_disposition in allowed_sub_subs:
                normalized = (disposition, sub_disposition, sub_sub_disposition)
            else:
                normalized = (disposition, "Call Disconnected", "During Conversation")
        else:
            normalized = (disposition, "Call Disconnected", "During Conversation")

    return normalized[0], normalized[1], normalized[2], normalized != original



def _to_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"true", "yes", "y", "1"}:
        return True
    if text in {"false", "no", "n", "0"}:
        return False
    return None


def _to_date(value: Any) -> date | None:
    if not value:
        return None
    text = str(value).strip()
    # Accept YYYY-MM-DD only to avoid ambiguous parsing.
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        return None


def _safe_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _to_ist(dt: datetime | None) -> datetime | None:
    """Normalize a datetime to Asia/Kolkata (IST)."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(IST)


def _timestamps_from_turns(
    turns: list[Conversation],
) -> tuple[datetime | None, datetime | None]:
    """Return (started_at, call_timestamp) in IST from first/last turn timestamps."""
    if not turns:
        return None, None
    return _to_ist(turns[0].created_at), _to_ist(turns[-1].created_at)


def _apply_callback_fields_from_transcript(
    feedback: CustomerFeedback,
    disposition: str,
    sub_disposition: str | None,
    transcript: str,
    reference: datetime | None,
) -> None:
    """
    Infer callback_date/time from transcript phrases (matches live agent parser).
    Falls back to ~2 hours after the call reference when disposition is Call Back
    but no phrase can be parsed.
    """
    if disposition != "Call Back" or sub_disposition != "Scheduled Call Back":
        feedback.callback_date = None
        feedback.callback_time = None
        feedback.callback_status = None
        return

    ref = reference or datetime.now(IST)
    phrase = extract_callback_phrase_from_transcript(transcript)
    parsed = infer_callback_schedule(phrase, reference=ref) if phrase else None
    if parsed is None:
        parsed = default_vague_callback(reference=ref)

    cb_date, cb_time = parsed
    feedback.callback_date = cb_date
    feedback.callback_time = cb_time
    feedback.callback_status = "scheduled"


def _finalize_remark(
    inferred: dict[str, Any],
    disposition: str,
    sub_disp: str,
    sub_sub_disp: str,
    six_fields_complete: bool,
    normalized_by_validator: bool,
) -> str | None:
    """
    Prefer model remark; append a short note when validator overrides taxonomy.
    """
    base = _safe_str(inferred.get("remark"))
    if six_fields_complete and sub_sub_disp == "Full Survey Completed":
        llm_sub_sub = _normalize_sub_sub_disposition(inferred.get("sub_sub_disposition"))
        if llm_sub_sub != "Full Survey Completed":
            extra = "Validation: all six core survey fields were present; taxonomy forced to Connect > Complete Call > Full Survey Completed."
            return f"{base.rstrip()} {extra}".strip() if base else extra

    if normalized_by_validator:
        extra = (
            f"Validation: taxonomy normalized to {disposition} > {sub_disp} > {sub_sub_disp} "
            "to match allowed disposition hierarchy."
        )
        return f"{base.rstrip()} {extra}".strip() if base else extra

    return base


def _infer_feedback_from_transcript(client: genai.Client, transcript: str) -> dict[str, Any]:
    ref = datetime.now(IST).date()
    ref_year = ref.year
    this_month_label = date(ref.year, ref.month, 1).strftime("%B %Y")
    if ref.month == 1:
        prev_y, prev_m = ref.year - 1, 12
    else:
        prev_y, prev_m = ref.year, ref.month - 1
    last_month_label = date(prev_y, prev_m, 1).strftime("%B %Y")
    prompt = f"""
You are extracting structured call feedback for a loan payment call.
Given transcript lines, return STRICT JSON only with this exact schema:
{{
  "identity_confirmed": true|false|null,
  "loan_taken": true|false|null,
  "last_month_payment": true|false|null,
  "payee": string|null,
  "payee_name": string|null,
  "payee_contact": string|null,
  "payment_date": "YYYY-MM-DD"|null,
  "payment_amount": string|null,
  "payment_mode": string|null,
  "payment_reason": string|null,
  "field_executive_name": string|null,
  "field_executive_contact": string|null,
  "fe_payment_channel": string|null,
  "fe_online_payment_to": string|null,
  "fe_cash_receipt_provided": string|null,
  "customer_name": string|null,
  "disposition": "Connect"|"Wrong Number"|"Call Back"|null,
  "sub_disposition": string|null,
  "sub_sub_disposition": string|null,
  "remark": string|null
}}

Rules:
- Use null when unknown. Never invent facts.
- Reference "today" for this extraction: {ref.isoformat()}. Current calendar month: **{this_month_label}** (year {ref_year}). "Last month" / equivalent Hindi phrases mean **{last_month_label}**; "this month" means **{this_month_label}**. Resolve relative months only from this reference — never a stale month/year from training defaults.
- When the transcript implies a date but does not name a year, use {ref_year}. When it implies "last month" with only a day, use month/year of **{last_month_label}**. Do not default payment_date to 2024 (or any stale year) unless the transcript explicitly states that year.
- last_month_payment must be boolean or null.
- payment_date must be YYYY-MM-DD or null.
- You must classify using this strict hierarchy:
  1) disposition
  2) sub_disposition
  3) sub_sub_disposition
- Allowed hierarchy values:
  - Connect > Complete Call > Full Survey Completed
  - Connect > Incomplete Call > Customer Refusal
  - Connect > Incomplete Call > Language Barrier
  - Connect > Incomplete Call > Loan not taken
  - Connect > Incomplete Call > Speech Recognition Error
  - Connect > Call Disconnected > While Call Opening
  - Connect > Call Disconnected > During Conversation
  - Connect > Call Disconnected > No response from Customer
  - Connect > Technical Issue > BOT Silence/No Audio
  - Connect > Technical Issue > BOT Not Responding
  - Connect > Technical Issue > Latency/Delay
  - Wrong Number > Not the Customer > Not the Customer
  - Call Back > Scheduled Call Back > Scheduled Call Back
- Full Survey Completed is MANDATORY when all six core fields are present:
  loan_taken, last_month_payment, payment_date, payment_amount, payment_mode, payment_reason.
- remark: 1–4 short English sentences explaining why the chosen hierarchy matches the transcript. Use null only if impossible.
- Return JSON only, no markdown.

Transcript:
{transcript}
""".strip()

    resp = client.models.generate_content(
        model="gemini-2.5-flash",
        contents=prompt,
    )
    raw = (resp.text or "").strip()
    # Guard against fenced responses.
    if raw.startswith("```"):
        raw = raw.strip("`")
        raw = raw.replace("json", "", 1).strip()
    data = json.loads(raw)
    return data if isinstance(data, dict) else {}


def _pick_latest_turn_set(db, agreement_no: str) -> tuple[str | None, list[Conversation]]:
    """
    Return (call_id, turns) for the latest conversation group for an agreement.
    Works even when call_id is NULL.
    """
    latest_call = (
        db.query(
            Conversation.call_id,
            func.max(Conversation.created_at).label("latest_ts"),
        )
        .filter(Conversation.agreement_no == agreement_no)
        .group_by(Conversation.call_id)
        .order_by(func.max(Conversation.created_at).desc())
        .first()
    )

    if not latest_call:
        return None, []

    call_id = latest_call.call_id
    if call_id is None:
        turns = (
            db.query(Conversation)
            .filter(Conversation.agreement_no == agreement_no, Conversation.call_id.is_(None))
            .order_by(Conversation.created_at.asc(), Conversation.id.asc())
            .all()
        )
    else:
        turns = (
            db.query(Conversation)
            .filter(Conversation.call_id == call_id)
            .order_by(Conversation.created_at.asc(), Conversation.id.asc())
            .all()
        )
    return call_id, turns


def run_backfill_once() -> dict[str, int]:
    """Run one LLM backfill pass and return counters."""
    load_dotenv()
    if not os.getenv("GOOGLE_API_KEY"):
        raise RuntimeError("GOOGLE_API_KEY is required for LLM backfill.")

    client = genai.Client()

    inserted = 0
    updated = 0
    skipped = 0

    with SessionLocal() as db:
        # Only backfill agreements that have conversation data but no disposition yet.
        conv_agreements = {
            row[0]
            for row in db.query(Conversation.agreement_no)
            .filter(Conversation.agreement_no.isnot(None))
            .distinct()
            .all()
        }
        all_agreements = sorted(conv_agreements)
        print(
            f"[LLM-BACKFILL] Agreements with conversation data: {len(all_agreements)}"
        )

        for agreement_no in all_agreements:
            existing_feedback = (
                db.query(CustomerFeedback)
                .filter(CustomerFeedback.agreement_no == agreement_no)
                .first()
            )
            if existing_feedback and existing_feedback.disposition:
                skipped += 1
                continue

            call_id, turns = _pick_latest_turn_set(db, agreement_no)
            if not turns:
                skipped += 1
                continue

            transcript_lines: list[str] = []
            for t in turns:
                if t.customer_transcript:
                    transcript_lines.append(f"USER: {t.customer_transcript}")
                if t.agent_transcript:
                    transcript_lines.append(f"AGENT: {t.agent_transcript}")
            transcript = "\n".join(transcript_lines).strip()
            if not transcript:
                skipped += 1
                continue

            try:
                inferred = _infer_feedback_from_transcript(client, transcript)
            except Exception as e:
                print(
                    f"[LLM-BACKFILL][WARN] {agreement_no} ({call_id}) - "
                    f"LLM parse error: {e}; using fallback defaults."
                )
                inferred = {}

            # Upsert key: agreement_no only (requested coverage is agreement-based).
            # Do not fallback by call_id, because multiple agreements can share
            # a call_id in this dataset and that would overwrite rows.
            feedback = (
                db.query(CustomerFeedback)
                .filter(CustomerFeedback.agreement_no == agreement_no)
                .first()
            )
            is_new = feedback is None
            if is_new:
                feedback = CustomerFeedback(call_id=call_id)
                db.add(feedback)

            started_at, call_timestamp = _timestamps_from_turns(turns)

            feedback.call_id = call_id
            feedback.agreement_no = agreement_no
            feedback.customer_phone = turns[-1].customer_phone
            feedback.started_at = started_at
            feedback.call_timestamp = call_timestamp
            feedback.conversation_id = (
                lookup_smartflo_call_id(feedback.customer_phone) or call_id
            )
            feedback.identity_confirmed = _to_bool(inferred.get("identity_confirmed"))
            feedback.loan_taken = _to_bool(inferred.get("loan_taken"))
            feedback.last_month_payment = _to_bool(inferred.get("last_month_payment"))
            feedback.payee = _safe_str(inferred.get("payee"))
            feedback.payee_name = _safe_str(inferred.get("payee_name"))
            feedback.payee_contact = _safe_str(inferred.get("payee_contact"))
            feedback.payment_date = _to_date(inferred.get("payment_date"))
            feedback.payment_amount = _safe_str(inferred.get("payment_amount"))
            feedback.payment_mode = _safe_str(inferred.get("payment_mode"))
            feedback.payment_reason = _safe_str(inferred.get("payment_reason"))
            feedback.field_executive_name = _safe_str(inferred.get("field_executive_name"))
            feedback.field_executive_contact = _safe_str(inferred.get("field_executive_contact"))
            feedback.fe_payment_channel = _safe_str(inferred.get("fe_payment_channel"))
            feedback.fe_online_payment_to = _safe_str(inferred.get("fe_online_payment_to"))
            feedback.fe_cash_receipt_provided = _safe_str(inferred.get("fe_cash_receipt_provided"))
            feedback.customer_name = _safe_str(inferred.get("customer_name"))
            disposition = _normalize_disposition(inferred.get("disposition"))
            sub_disp = _normalize_sub_disposition(inferred.get("sub_disposition"))
            sub_sub_disp = _normalize_sub_sub_disposition(inferred.get("sub_sub_disposition"))

            # Hard rule: if all 6 core survey fields are present, force
            # Connect > Complete Call > Full Survey Completed.
            _six_fields = [
                inferred.get("loan_taken"),
                inferred.get("last_month_payment"),
                inferred.get("payment_date"),
                inferred.get("payment_amount"),
                inferred.get("payment_mode"),
                inferred.get("payment_reason"),
            ]
            six_fields_complete = all(
                v is not None and v != "" for v in _six_fields
            )
            if six_fields_complete:
                disposition = "Connect"
                sub_disp = "Complete Call"
                sub_sub_disp = "Full Survey Completed"

            disposition, sub_disp, sub_sub_disp, normalized_by_validator = _normalize_taxonomy(
                disposition,
                sub_disp,
                sub_sub_disp,
            )

            feedback.disposition = disposition
            feedback.sub_disposition = sub_disp
            feedback.sub_sub_disposition = sub_sub_disp
            feedback.remark = _finalize_remark(
                inferred,
                disposition,
                sub_disp,
                sub_sub_disp,
                six_fields_complete,
                normalized_by_validator,
            )
            feedback.campaign_name = "PL"
            _apply_callback_fields_from_transcript(
                feedback,
                disposition,
                sub_disp,
                transcript,
                call_timestamp or started_at,
            )
            feedback.conversation_json = [
                {"role": "user", "text": t.customer_transcript}
                if t.customer_transcript
                else {"role": "assistant", "text": t.agent_transcript}
                for t in turns
                if t.customer_transcript or t.agent_transcript
            ]

            if is_new:
                inserted += 1
            else:
                updated += 1

        db.commit()

    print(f"[LLM-BACKFILL] Done. inserted={inserted}, updated={updated}, skipped={skipped}")
    return {"inserted": inserted, "updated": updated, "skipped": skipped}


if __name__ == "__main__":
    run_backfill_once()

