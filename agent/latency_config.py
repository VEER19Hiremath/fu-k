"""Central latency tuning — LOW_LATENCY_MODE affects pipeline only (not TTS quality)."""

from __future__ import annotations

import os


def low_latency_enabled() -> bool:
    raw = (os.getenv("LOW_LATENCY_MODE") or "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def gemini_max_output_tokens() -> int:
    raw = (os.getenv("GEMINI_MAX_OUTPUT_TOKENS") or "").strip()
    if raw.isdigit():
        return max(64, int(raw))
    return 96 if low_latency_enabled() else 180


def use_compact_survey_instructions(*, is_telephony: bool) -> bool:
    raw = (os.getenv("SURVEY_INSTRUCTIONS_COMPACT") or "").strip().lower()
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    if low_latency_enabled():
        return True
    return is_telephony


def preemptive_generation(*, is_console: bool) -> bool:
    """Off by default — preemptive + tool follow-up causes duplicate assistant questions."""
    if is_console:
        raw = (
            os.getenv("PREEMPTIVE_GENERATION_CONSOLE")
            or os.getenv("PREEMPTIVE_GENERATION")
            or "0"
        ).strip().lower()
    else:
        raw = (
            os.getenv("PREEMPTIVE_GENERATION_TELEPHONY")
            or os.getenv("PREEMPTIVE_GENERATION")
            or "0"
        ).strip().lower()
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    return False


def tool_followup_enabled(*, is_console: bool) -> bool:
    """Backup generate_reply after tool-only turns — off by default (causes repetition)."""
    global_raw = (os.getenv("TOOL_FOLLOWUP") or "").strip().lower()
    if global_raw in {"0", "false", "no", "off"}:
        return False
    if global_raw in {"1", "true", "yes", "on"}:
        return True
    if is_console:
        raw = (os.getenv("TOOL_FOLLOWUP_CONSOLE") or "0").strip().lower()
    else:
        raw = (os.getenv("TOOL_FOLLOWUP_TELEPHONY") or "0").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def silero_min_silence_ms(*, is_console: bool) -> int:
    if is_console:
        return int(os.getenv("SILERO_MIN_SILENCE_MS") or ("350" if low_latency_enabled() else "600"))
    tel = (os.getenv("TELEPHONY_SILERO_MIN_SILENCE_MS") or "").strip()
    if tel:
        return int(tel)
    return 300 if low_latency_enabled() else 450


def endpointing_delays_s(*, is_console: bool) -> tuple[float, float]:
    if low_latency_enabled():
        lo, hi = (0.05, 0.28) if is_console else (0.05, 0.38)
    else:
        lo, hi = (0.1, 0.4) if is_console else (0.08, 0.55)
    min_s = float((os.getenv("AGENT_MIN_ENDPOINTING_DELAY_S") or str(lo)).strip() or lo)
    max_s = float((os.getenv("AGENT_MAX_ENDPOINTING_DELAY_S") or str(hi)).strip() or hi)
    if min_s > max_s:
        min_s, max_s = max_s, min_s
    return max(0.0, min_s), max(0.0, max_s)


# --- TTS (Sarvam): always natural defaults — NOT tied to LOW_LATENCY_MODE ---


def sarvam_pace(*, is_console: bool) -> float:
    """Natural speech pace. Override via SARVAM_PACE / TELEPHONY_SARVAM_PACE only."""
    if is_console:
        raw = (os.getenv("SARVAM_PACE") or "1.0").strip()
    else:
        raw = (
            os.getenv("TELEPHONY_SARVAM_PACE") or os.getenv("SARVAM_PACE") or "1.0"
        ).strip()
    try:
        return max(0.5, min(2.0, float(raw)))
    except ValueError:
        return 1.0


def sarvam_min_buffer_size(*, is_console: bool) -> int:
    default = 50 if is_console else 50
    return max(30, min(200, int(os.getenv("SARVAM_MIN_BUFFER_SIZE") or default)))


def sarvam_max_chunk_length(*, is_console: bool) -> int:
    default = 150 if is_console else 150
    return max(50, min(500, int(os.getenv("SARVAM_MAX_CHUNK_LENGTH") or default)))


def sarvam_output_bitrate(*, is_console: bool) -> str:
    raw = (os.getenv("SARVAM_OUTPUT_BITRATE") or "").strip()
    if raw:
        return raw
    return "128k" if is_console else "64k"


def tool_followup_delay_s() -> float:
    """Wait for pipeline tool-reply to finish before backup generate_reply."""
    default = 0.75 if low_latency_enabled() else 1.2
    try:
        return max(0.3, float(os.getenv("TOOL_FOLLOWUP_SPEECH_DELAY_S") or default))
    except ValueError:
        return default


def latency_filler_debounce_s() -> float:
    default = 1.0 if low_latency_enabled() else 2.5
    try:
        return max(0.0, float(os.getenv("LATENCY_FILLER_DEBOUNCE_S") or default))
    except ValueError:
        return default


def stt_digit_merge_window_s() -> float:
    default = 0.6 if low_latency_enabled() else 1.0
    try:
        return max(0.0, float(os.getenv("TELEPHONY_STT_MERGE_WINDOW_S") or default))
    except ValueError:
        return default


def post_tts_suppress_s(*, is_console: bool) -> float:
    if is_console:
        default = 0.4 if low_latency_enabled() else 0.6
        raw = (os.getenv("CONSOLE_STT_POST_TTS_SUPPRESS_S") or os.getenv("STT_POST_TTS_SUPPRESS_S") or "").strip()
        if raw:
            try:
                return max(0.0, float(raw))
            except ValueError:
                pass
        return default
    default = 0.35 if low_latency_enabled() else 0.5
    try:
        return max(0.0, float(os.getenv("STT_POST_TTS_SUPPRESS_S") or default))
    except ValueError:
        return default


def use_turn_detector(*, is_console: bool) -> bool:
    """ML turn detector often times out on Windows console — VAD-only is more reliable."""
    if is_console:
        raw = (os.getenv("CONSOLE_TURN_DETECTOR") or "0").strip().lower()
        return raw in {"1", "true", "yes", "on"}
    raw = (os.getenv("TELEPHONY_TURN_DETECTOR") or "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def bridge_audio_warmup_s() -> float:
    """Pause after SmartFlo bridge joins before greeting TTS (telephony travel/setup)."""
    default = 0.05 if low_latency_enabled() else 0.08
    try:
        return max(0.0, float(os.getenv("BRIDGE_AUDIO_WARMUP_S") or default))
    except ValueError:
        return default
