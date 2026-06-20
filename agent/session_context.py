"""Per-turn developer hints — fixed question order, no improvisation."""

from __future__ import annotations

import re
from typing import Any

from agent.db_storage import _default_feedback_session, feedback_sessions
from agent.payment_utils import normalize_payee, normalize_payment_mode, payment_snapshot
from agent.survey_questions import (
    FIELD_ORDER,
    canonical_question,
    next_missing_field,
    next_step_hint,
    question_topic,
)

_FORBIDDEN_NOTE = (
    "FORBIDDEN — never ask: future/collection questions, 'इस महीने का भुगतान', "
    "'तैयार हैं', or current EMI amount ('आपकी ईएमआई की राशि'). "
    "This survey is ONLY about a PAST payment already made."
)

_IDENTITY_YES = re.compile(
    r"(ha|han|haan|hān|yes|ji|jee|bol|boliye|bolie|बोल|बोलिए|बोले|हाँ|हां|जी|आँ|आं|आ |आप)",
    re.I,
)
_LOAN_MARKERS = re.compile(r"(लोन|loan|लिया|liya|borrow)", re.I)
_AFFIRM = re.compile(r"(हाँ|हां|जी|yes|haan|hai|या|किया|किया था|बुक्तान|भुगतान|दिया)", re.I)
_DENY = re.compile(r"(नहीं|no|nahi)", re.I)
_SETTLEMENT = re.compile(r"(settlement|सेटलमेंट|सेटल)", re.I)
_FE_MODE = re.compile(r"(फील्ड|field|एज़ीक्यूटिव|executive|एजिकुट|एग्ज़ीक्यूटिव)", re.I)


def _missing_fields(sess: dict[str, Any]) -> list[str]:
    return [f for f in FIELD_ORDER if _field_missing(sess, f)]


def _field_missing(sess: dict[str, Any], field: str) -> bool:
    from agent.survey_questions import _field_is_missing

    return _field_is_missing(sess, field)


def _stored_summary(sess: dict[str, Any]) -> str:
    parts: list[str] = []
    for key in ("identity_confirmed", "loan_taken", "last_month_payment"):
        val = sess.get(key)
        if val is not None and val != "":
            parts.append(f"{key}={val}")
    payment = payment_snapshot(sess)
    for key, val in payment.items():
        if val is not None and val != "":
            parts.append(f"payment.{key}={val}")
    return ", ".join(parts) if parts else "nothing yet"


def _payment(sess: dict[str, Any]) -> dict[str, Any]:
    if "payment" not in sess:
        sess["payment"] = {}
    return sess["payment"]


def infer_obvious_stores(call_id: str, transcript: str) -> list[str]:
    """Store only unambiguous answers so the LLM does not re-ask."""
    if not call_id or not (transcript or "").strip():
        return []
    sess = feedback_sessions.setdefault(call_id, _default_feedback_session())
    t = transcript.strip()
    actions: list[str] = []
    last_asked = sess.get("_last_asked_field")
    payment = _payment(sess)

    if not sess.get("identity_confirmed") and _IDENTITY_YES.search(t):
        sess["identity_confirmed"] = "YES"
        sess["call_connectivity"] = "connected"
        actions.append("identity_confirmed=YES")

    if sess.get("identity_confirmed") == "YES" and sess.get("loan_taken") is None:
        if last_asked == "loan_taken":
            if _AFFIRM.search(t) and not _DENY.search(t):
                sess["loan_taken"] = True
                actions.append("loan_taken=True")
            elif _DENY.search(t):
                sess["loan_taken"] = False
                actions.append("loan_taken=False")
        elif _LOAN_MARKERS.search(t) and _AFFIRM.search(t):
            sess["loan_taken"] = True
            actions.append("loan_taken=True")

    if sess.get("loan_taken") and not sess.get("last_month_payment"):
        if last_asked == "last_month_payment" and _AFFIRM.search(t):
            sess["last_month_payment"] = t[:120]
            actions.append(f"last_month_payment={t[:40]!r}...")

    if not payment.get("payee") and last_asked == "payment.payee":
        normalized = normalize_payee(t)
        payment["payee"] = normalized
        actions.append(f"payment.payee={normalized}")

    if not payment.get("reason") and last_asked == "payment.reason":
        if _SETTLEMENT.search(t):
            payment["reason"] = "settlement"
            actions.append("payment.reason=settlement")
        elif t:
            payment["reason"] = t[:80]
            actions.append(f"payment.reason={t[:40]!r}")

    if _FE_MODE.search(t) and last_asked in (
        "payment.mode",
        "payment.field_executive_name",
        "payment.field_executive_contact",
        "payment.fe_payment_channel",
    ):
        payment["mode"] = "field_executive"
        actions.append("payment.mode=field_executive")

    if not payment.get("mode") and last_asked == "payment.mode" and t:
        payment["mode"] = normalize_payment_mode(t)
        actions.append(f"payment.mode={payment['mode']}")

    return actions


def note_assistant_question(call_id: str | None, text: str) -> None:
    """Track which field was last asked — blocks duplicate re-asks."""
    if not call_id:
        return
    topic = question_topic(text)
    if not topic or topic == "FORBIDDEN":
        return
    sess = feedback_sessions.setdefault(call_id, _default_feedback_session())
    prev = sess.get("_last_asked_field")
    if prev == topic:
        sess["_repeat_ask_count"] = int(sess.get("_repeat_ask_count") or 0) + 1
    else:
        sess["_last_asked_field"] = topic
        sess["_repeat_ask_count"] = 0


def build_session_context_hint(call_id: str | None, user_transcript: str) -> str:
    if call_id:
        inferred = infer_obvious_stores(call_id, user_transcript)
    else:
        inferred = []

    if not call_id:
        return (
            f"Caller just said (raw ASR — interpret): {user_transcript}\n"
            "Call store_* for inferred fields, then ask the next canonical question."
        )

    sess = feedback_sessions.setdefault(call_id, _default_feedback_session())
    missing = _missing_fields(sess)
    field, step_hint = next_step_hint(sess)
    repeat_n = int(sess.get("_repeat_ask_count") or 0)
    last_asked = sess.get("_last_asked_field")

    lines = [
        f"SESSION STORED: {_stored_summary(sess)}",
    ]
    if inferred:
        lines.append(f"AUTO-STORED THIS TURN: {', '.join(inferred)}")
    lines.append(f"STILL MISSING: {', '.join(missing) or 'none — give summary'}")
    lines.append(step_hint)
    if field and field != "summary":
        lines.append(f"CANONICAL QUESTION ONLY: {canonical_question(field)}")
    lines.append(_FORBIDDEN_NOTE)
    if repeat_n > 0 and last_asked:
        lines.append(
            f"WARNING: You already asked about {last_asked} — do NOT repeat. "
            "Call the matching store_* tool from the caller's last answer, then ask the NEXT field."
        )
    lines.append(f"Caller just said (raw ASR — interpret garbled Hindi/Hinglish): {user_transcript}")
    lines.append(
        "MANDATORY this turn: (1) call store_* for every field inferable from caller words; "
        "(2) speak exactly ONE original-script question above — word-for-word, no shortening; "
        "(3) never ask two questions; (4) no 'समझ गई/ठीक है' before the question."
    )
    return "\n".join(lines)
