"""Payment field normalization and next-step helpers."""

from __future__ import annotations

from typing import Any

from agent.db_storage import feedback_sessions
from agent.survey_questions import next_missing_field, next_step_hint

_SELF_PAYEE_MARKERS = (
    "self",
    "खुद",
    "स्वयं",
    "swayam",
    "khud",
    "kud",
    "maine",
    "मैंने",
    "मैं",
    "main",
    "myself",
    "own",
    "apne",
    "आपने",
)


def normalize_payee(raw: str) -> str:
    """Map Hindi/Hinglish answers to payee enum."""
    t = (raw or "").strip().lower()
    if not t:
        return "self"
    if t in {"self", "relative", "friend", "third_party"}:
        return t
    for marker in _SELF_PAYEE_MARKERS:
        if marker in t:
            return "self"
    if any(m in t for m in ("relative", "रिश्तेदार", "rishtedar", "भाई", "bhai", "पति", "pati")):
        return "relative"
    if any(m in t for m in ("friend", "दोस्त", "dost")):
        return "friend"
    return "third_party"


def normalize_payment_mode(raw: str) -> str:
    """Map Hindi/Hinglish payment mode answers to canonical enum."""
    t = (raw or "").strip().lower()
    if not t:
        return t
    if any(m in t for m in ("फील्ड", "field", "executive", "एग्ज़ीक्यूटिव", "एग्जीक्यूटिव", "एजिकुट")):
        return "field_executive"
    if "upi" in t or "यूपीआई" in t:
        return "upi"
    if "nach" in t:
        return "nach"
    if any(m in t for m in ("cash", "नकद")):
        return "cash"
    if any(m in t for m in ("online", "ऑनलाइन")):
        return "online"
    if any(m in t for m in ("branch", "शाखा")):
        return "branch"
    return t


def payment_snapshot(sess: dict[str, Any]) -> dict[str, Any]:
    return dict(sess.get("payment") or {})


def next_payment_step_hint(call_id: str | None) -> str:
    if not call_id:
        return "Ask identity confirmation."
    sess = feedback_sessions.get(call_id) or {}
    _, hint = next_step_hint(sess)
    return hint
