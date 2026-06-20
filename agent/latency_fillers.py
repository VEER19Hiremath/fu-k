"""Optional spoken backchannels while LLM/TTS catch up (see env vars in web_rtc_server)."""

from __future__ import annotations

import os
import random


def fillers_enabled() -> bool:
    raw = os.getenv("LATENCY_FILLER_ENABLED", "1").strip().lower()
    return raw in {"1", "true", "yes", "y", "on"}


def filler_probability() -> float:
    raw = os.getenv("LATENCY_FILLER_PROBABILITY", "1").strip()
    try:
        p = float(raw)
    except ValueError:
        return 1.0
    return max(0.0, min(1.0, p))


def filler_debounce_s() -> float:
    try:
        from agent.latency_config import latency_filler_debounce_s

        return latency_filler_debounce_s()
    except Exception:
        raw = os.getenv("LATENCY_FILLER_DEBOUNCE_S", "2.5").strip()
        try:
            return max(0.0, float(raw))
        except ValueError:
            return 2.5


def _default_phrases() -> list[str]:
    # Ultra-short backchannels (~0.2–0.5s TTS) for low-latency mode.
    return [
        "हम्म।",
        "ठीक।",
        "जी।",
    ]


def load_filler_phrases() -> list[str]:
    custom = os.getenv("LATENCY_FILLER_PHRASES", "").strip()
    if not custom:
        return _default_phrases()
    parts = [p.strip() for p in custom.replace("\n", "|").split("|")]
    return [p for p in parts if p]


def pick_random_phrase() -> str | None:
    phrases = load_filler_phrases()
    if not phrases:
        return None
    return random.choice(phrases)
