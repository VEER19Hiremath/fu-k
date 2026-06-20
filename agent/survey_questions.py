"""Original LTFS survey questions — exact Hindi wording from production calls."""

from __future__ import annotations

import logging
import re
from typing import Any

from agent.db_storage import feedback_sessions

logger = logging.getLogger(__name__)

# Order from original successful calls (e.g. call-9900456936):
# identity → loan → last month → payee → reason → amount → date → mode → FE extras
FIELD_ORDER: tuple[str, ...] = (
    "identity_confirmed",
    "loan_taken",
    "last_month_payment",
    "payment.payee",
    "payment.payee_name",
    "payment.payee_contact",
    "payment.reason",
    "payment.amount",
    "payment.date",
    "payment.mode",
    "payment.field_executive_name",
    "payment.field_executive_contact",
    "payment.fe_payment_channel",
)

# Exact original Hindi — do not rephrase, shorten, or add ack prefixes.
CANONICAL_QUESTIONS: dict[str, str] = {
    "loan_taken": "क्या आपने एल एंड टी फाइनेंस से कोई लोन लिया है?",
    "last_month_payment": "क्या आपने पिछले महीने का भुगतान किया था?",
    "payment.payee": "भुगतान किसने किया था?",
    "payment.payee_name": "भुगतान करने वाले का नाम क्या है?",
    "payment.payee_contact": "भुगतान करने वाले का संपर्क नंबर क्या है?",
    "payment.reason": "आपने भुगतान किस कारण से किया था?",
    "payment.amount": "आपने कितनी राशि का भुगतान किया था?",
    "payment.date": "आपने भुगतान किस तारीख को किया था?",
    "payment.mode": "आपने भुगतान किस माध्यम से किया था?",
    "payment.field_executive_name": "क्या आप फील्ड एग्ज़ीक्यूटिव का पूरा नाम बता सकती हैं?",
    "payment.field_executive_contact": (
        "क्या आप कृपया फील्ड एग्ज़ीक्यूटिव का 10 अंकों का मोबाइल नंबर बता सकती हैं?"
    ),
    "payment.fe_payment_channel": "क्या आपने यह भुगतान ऑनलाइन किया था या नकद दिया था?",
}

_FORBIDDEN_TOPICS = (
    "इस महीने का भुगतान",
    "इस महीने भुगतान",
    "भुगतान करने के लिए तैयार",
    "भुगतान करना चाहेंगी",
    "आपकी ईएमआई की राशि",
    "ईएमआई की अंतिम तिथि",
    "collection",
)


def _payment_get(sess: dict[str, Any], key: str) -> Any:
    return (sess.get("payment") or {}).get(key)


def _is_fe_mode(mode: str) -> bool:
    t = (mode or "").strip().lower()
    if not t:
        return False
    if t in {"field_executive", "field executive", "fe"}:
        return True
    return any(m in t for m in ("फील्ड", "field", "एग्ज़ीक्यूटिव", "एग्जीक्यूटिव", "executive", "एजिकुट"))


def _field_is_missing(sess: dict[str, Any], field: str) -> bool:
    if field == "identity_confirmed":
        return not sess.get("identity_confirmed")
    if field == "loan_taken":
        return sess.get("loan_taken") is None
    if field == "last_month_payment":
        return not sess.get("last_month_payment")
    if not field.startswith("payment."):
        return False
    key = field.split(".", 1)[1]
    if key in {"payee_name", "payee_contact"}:
        payee = (_payment_get(sess, "payee") or "").strip().lower()
        if payee == "self" or not payee:
            return False
    if key.startswith("field_executive") or key == "fe_payment_channel":
        if not _is_fe_mode(str(_payment_get(sess, "mode") or "")):
            return False
    return not _payment_get(sess, key)


def next_missing_field(sess: dict[str, Any]) -> str | None:
    identity = sess.get("identity_confirmed")
    if identity in {"NO", "NOT_AVAILABLE", "SENSITIVE_SITUATION"}:
        return None
    for field in FIELD_ORDER:
        if _field_is_missing(sess, field):
            return field
    if sess.get("confirmed") is None:
        return "summary"
    return None


def canonical_question(field: str | None) -> str:
    if not field:
        return ""
    if field == "summary":
        return (
            "Give ONE full Hindi summary of all stored payment details, then ask: "
            "क्या यह जानकारी सही है?"
        )
    if field == "identity_confirmed":
        return "Identity already asked in greeting — call store_identity_confirmed if caller confirmed."
    return CANONICAL_QUESTIONS.get(field, "")


def next_step_hint(sess: dict[str, Any]) -> tuple[str | None, str]:
    field = next_missing_field(sess)
    if field is None:
        return None, "Handle refusal/sensitivity or end_call."
    if field == "summary":
        return field, canonical_question("summary")
    q = canonical_question(field)
    return field, f"Ask EXACTLY (original script): {q}"


def question_topic(text: str) -> str | None:
    t = (text or "").strip().lower()
    if not t:
        return None
    if any(f in t for f in _FORBIDDEN_TOPICS):
        return "FORBIDDEN"
    if "लोन" in t or "loan" in t:
        return "loan_taken"
    if "पिछले महीने" in t or "last month" in t:
        return "last_month_payment"
    if ("किसने" in t and "भुगतान" in t) or "खुद किया" in t or "रिश्तेदार" in t:
        return "payment.payee"
    if "करने वाले का नाम" in t or ("नाम" in t and "भुगतान" in t):
        return "payment.payee_name"
    if "करने वाले का संपर्क" in t:
        return "payment.payee_contact"
    if "संपर्क" in t or "नंबर" in t:
        if "फील्ड" in t or "executive" in t or "एग्ज़ीक्यूटिव" in t:
            return "payment.field_executive_contact"
        return "payment.payee_contact"
    if "तारीख" in t or "date" in t:
        return "payment.date"
    if "माध्यम" in t or "तरीका" in t or "mode" in t:
        return "payment.mode"
    if "कारण" in t or "reason" in t or "किस लिए" in t:
        return "payment.reason"
    if "कितनी राशि" in t or ("राशि" in t and "कितनी" in t):
        return "payment.amount"
    if "फील्ड" in t and "नाम" in t:
        return "payment.field_executive_name"
    if "बात" in t and "हो रही" in t:
        return "identity_confirmed"
    return None


def _normalize_spoken(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip())


def _matches_canonical(spoken: str, canon: str) -> bool:
    """True if assistant spoke the intended script question."""
    s = _normalize_spoken(spoken).rstrip("?").strip()
    c = _normalize_spoken(canon).rstrip("?").strip()
    if not s or not c:
        return False
    if s == c or c in s or s in c:
        return True
    # Same survey step even if LLM added "जी/ठीक है" prefix.
    return question_topic(s) == question_topic(c)


_CLOSING_PHRASES = ("धन्यवाद", "आपका दिन शुभ", "माफ़ करना")
_SUMMARY_MARKER = "क्या यह जानकारी सही"
_CUSTOMER_VOICE = re.compile(
    r"(मैंने लोन लिया|जी हाँ.*मैंने|हाँ.*मैंने लोन|मैंने.*भुगतान किया था)",
    re.I,
)


def enforce_survey_speech(call_id: str | None, text: str) -> str:
    """Replace improvised / premature assistant lines with the next canonical question."""
    spoken = _normalize_spoken(text)
    if not spoken or not call_id:
        return text

    if any(p in spoken for p in _CLOSING_PHRASES) and _SUMMARY_MARKER not in spoken:
        return text

    sess = feedback_sessions.get(call_id) or {}
    field = next_missing_field(sess)

    if _CUSTOMER_VOICE.search(spoken):
        canon = canonical_question(field) if field and field != "summary" else ""
        if canon:
            logger.info("[%s] Blocked customer-voice line → canonical question", call_id)
            return canon

    # Premature summary while fields still missing.
    if _SUMMARY_MARKER in spoken or (len(spoken) > 80 and "रुपये" in spoken):
        if field and field != "summary":
            canon = canonical_question(field)
            if canon:
                logger.info("[%s] Blocked premature summary → %s", call_id, field)
                return canon

    if field == "summary":
        return text

    if field and field != "identity_confirmed":
        canon = canonical_question(field)
        if canon and not _matches_canonical(spoken, canon):
            logger.info(
                "[%s] Enforced canonical question for %s (was: %s)",
                call_id,
                field,
                spoken[:60],
            )
            return canon

    return text
