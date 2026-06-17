"""Shared WebSocket transcript parsing (no LiveKit dependency)."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse, urlunparse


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
                out.append(
                    (
                        str(alt["text"]).strip(),
                        _coerce_bool(alt.get("final", alt.get("is_final", True)), default=True),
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
