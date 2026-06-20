"""Shared WebSocket transcript parsing (no LiveKit dependency)."""

from __future__ import annotations

import os
import re
from collections import Counter
from typing import Any
from urllib.parse import urlparse, urlunparse

_DIGIT_FRAGMENT_RE = re.compile(
    r"\d|[०-९]|"
    r"डबल|ट्रिपल|दबल|दो|तीन|चार|पांच|पाँच|छह|सात|आठ|नौ|एक|शून्य|जीरो|"
    r"वन|टू|थ्री|फोर|फाइव|फुर|फोथ|फोर्ज|फूर्ज|सिक्स|सेवन|एट|नाइन|नाइं|"
    r"डबल|ट्रिपल|हज़ार|हजार|लाख|करोड़|रूपे|रुपये|रुपया",
    re.IGNORECASE,
)


class WSTranscriptError(Exception):
    """Server returned an error field in a transcript JSON payload."""


def resolve_ws_url(raw: str, *, sample_rate: int, language: str) -> str:
    """Allow bare host or path; append sample_rate/language query params if missing."""
    url = raw.strip()
    if not url.startswith(("ws://", "wss://")):
        url = f"ws://{url.lstrip('/')}"
    if "/ws/" not in url and not url.rstrip("/").endswith("transcribe"):
        url = url.rstrip("/") + "/ws/transcribe"

    parsed = urlparse(url)
    q = parsed.query
    parts = []
    if q:
        parts.append(q)
    if "sample_rate=" not in q and "sr=" not in q:
        parts.append(f"sample_rate={sample_rate}")
    if language and "language=" not in q and "lang=" not in q:
        parts.append(f"language={language}")
    query = "&".join(parts)
    return urlunparse(parsed._replace(query=query))


def _coerce_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "y", "final"}:
        return True
    if text in {"0", "false", "no", "n", "interim", "partial"}:
        return False
    return default


def _bare_text_as_final() -> bool:
    """When the ASR sends only ``text`` with no ``is_final`` / ``event``, treat as final utterance."""
    return (os.getenv("ASR_BARE_TEXT_AS_FINAL") or "1").strip().lower() in {"1", "true", "yes", "on"}


def is_spurious_transcript(text: str) -> bool:
    """Detect ASR echo loops and repetition hallucinations on silence or TTS bleed."""
    t = (text or "").strip()
    if not t:
        return True

    words = t.split()
    if len(words) >= 4:
        top_count = Counter(words).most_common(1)[0][1]
        if top_count / len(words) >= 0.55:
            return True
        if len(words) >= 12 and len(set(words)) / len(words) < 0.35:
            return True

    if len(t) > 250 and len(words) > 15:
        if len(set(words)) / len(words) < 0.35:
            return True

    # Phone echo often produces glued repetitions without spaces (e.g. पाइपाइपाइ…).
    compact = t.replace(" ", "")
    if len(compact) >= 12:
        if len(set(compact)) / len(compact) < 0.28:
            return True
        for width in range(2, min(10, len(compact) // 3)):
            chunk = compact[:width]
            if compact.count(chunk) >= 4 and len(chunk) * compact.count(chunk) >= len(compact) * 0.5:
                return True

    return False


_SHORT_HINDI_ACKS = frozenset(
    {
        "हाँ",
        "हां",
        "जी",
        "नहीं",
        "ना",
        "ठीक",
        "हम्म",
        "अलो",
        "हेलो",
        "हां जी",
        "जी हां",
        "जी हाँ",
        "yes",
        "no",
    }
)


def is_digit_or_amount_fragment(text: str) -> bool:
    """Phone numbers and amounts are often spoken in short ASR chunks on telephony."""
    t = (text or "").strip()
    if not t:
        return False
    if re.search(r"\d", t):
        return True
    return bool(_DIGIT_FRAGMENT_RE.search(t))


def is_unlikely_phone_turn(text: str) -> bool:
    """Drop only ultra-short non-digit echo crumbs — never block digits or brief acks."""
    t = (text or "").strip()
    if not t:
        return True
    if t.lower() in _SHORT_HINDI_ACKS or t in _SHORT_HINDI_ACKS:
        return False
    if is_digit_or_amount_fragment(t):
        return False
    return len(t) < 4


def extract_transcript(payload: Any) -> list[tuple[str, bool]]:
    """Return [(text, is_final), ...] from assorted server JSON shapes."""
    if payload is None:
        return []

    if isinstance(payload, str):
        text = payload.strip()
        return [(text, True)] if text else []

    if not isinstance(payload, dict):
        return []

    if err := payload.get("error"):
        raise WSTranscriptError(str(err))

    # Custom ASR servers often use {"event": "partial"|"final", "chunk_text": ..., "text": ...}
    event = payload.get("event")
    if isinstance(event, str):
        event_l = event.strip().lower()
        if event_l == "ready":
            return []
        if event_l in {"partial", "interim"}:
            text = (
                str(payload.get("chunk_text") or payload.get("text") or payload.get("partial") or "")
                .strip()
            )
            return [(text, False)] if text else []
        if event_l in {"final", "done", "complete"}:
            text = str(payload.get("text") or payload.get("transcript") or "").strip()
            return [(text, True)] if text else []

    out: list[tuple[str, bool]] = []

    if "partial" in payload and payload["partial"]:
        out.append((str(payload["partial"]).strip(), False))
    if "interim" in payload and payload["interim"]:
        out.append((str(payload["interim"]).strip(), False))

    for key in ("text", "transcript", "utterance", "result"):
        if key in payload and payload[key]:
            explicit_final = payload.get("is_final", payload.get("final", payload.get("isFinal")))
            if explicit_final is None and isinstance(event, str):
                # Avoid treating streaming `text` as final when event hints interim.
                is_final = event.strip().lower() not in {"partial", "interim"}
            elif explicit_final is None:
                # Streaming payloads use chunk_text; bare text-only messages are usually
                # one utterance per message on our ASR (set ASR_BARE_TEXT_AS_FINAL=0 for
                # servers that stream bare text without flags).
                if payload.get("chunk_text"):
                    is_final = False
                else:
                    is_final = _bare_text_as_final()
            else:
                is_final = _coerce_bool(explicit_final, default=True)
            out.append((str(payload[key]).strip(), is_final))

    if payload.get("chunk_text"):
        chunk = str(payload["chunk_text"]).strip()
        if chunk:
            out.append((chunk, False))

    if "alternatives" in payload and isinstance(payload["alternatives"], list):
        for alt in payload["alternatives"]:
            if isinstance(alt, dict) and alt.get("text"):
                alt_final = alt.get("final", alt.get("is_final"))
                out.append(
                    (
                        str(alt["text"]).strip(),
                        _coerce_bool(alt_final, default=alt_final is not None),
                    )
                )

    channel = payload.get("channel")
    if isinstance(channel, dict):
        alts = channel.get("alternatives")
        if isinstance(alts, list) and alts:
            alt0 = alts[0]
            if isinstance(alt0, dict) and alt0.get("transcript"):
                is_final = payload.get("is_final")
                if is_final is None:
                    is_final = payload.get("speech_final", payload.get("type") == "Results")
                out.append((str(alt0["transcript"]).strip(), _coerce_bool(is_final, True)))

    data = payload.get("data")
    if isinstance(data, dict):
        out.extend(extract_transcript(data))

    seen: set[tuple[str, bool]] = set()
    deduped: list[tuple[str, bool]] = []
    for item in out:
        if not item[0] or item in seen:
            continue
        seen.add(item)
        deduped.append(item)
    return deduped
