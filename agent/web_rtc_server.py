import asyncio
import logging
import os
import random
import re
import sys
import time
from pathlib import Path
from typing import Any

# Ensure project root is on sys.path
_project_root = Path(__file__).parent.parent
if str(_project_root) not in sys.path:
    sys.path.insert(0, str(_project_root))

from dotenv import load_dotenv

load_dotenv()


def _bootstrap_ssl_ca_bundle() -> None:
    """Point OpenSSL/Python at Mozilla CA certs when the platform bundle is missing.

    python.org installs on macOS often hit ``SSLCertVerificationError`` for HTTPS
    (e.g. Deepgram) until ``Install Certificates.command`` is run. Using ``certifi``
    matches aiohttp/LiveKit and avoids flaky system trust stores.
    """
    if os.environ.get("SSL_CERT_FILE") or os.environ.get("SSL_CERT_DIR") or os.environ.get(
        "REQUESTS_CA_BUNDLE"
    ):
        return
    try:
        import certifi

        pem = certifi.where()
        os.environ["SSL_CERT_FILE"] = pem
        os.environ["REQUESTS_CA_BUNDLE"] = pem
    except ImportError:
        pass


_bootstrap_ssl_ca_bundle()

from livekit.plugins.turn_detector.multilingual import MultilingualModel

# Keep low-level library loggers quiet; show agent-level logs
# Note: do NOT call logging.basicConfig() here — the LiveKit agents framework sets up its own
# handlers (text + JSON) for each worker process. Calling basicConfig adds an extra text handler
# that causes every log line to appear twice.
for _noisy in ("livekit", "livekit.rtc", "livekit.agents",
               "livekit.plugins.elevenlabs", "livekit.plugins.google", "livekit.plugins.silero",
               "livekit.plugins.sarvam",
               "livekit.plugins.turn_detector", "livekit.plugins.noise_cancellation", "httpx", "httpcore",
               "google_genai", "google.genai", "grpc",):
    logging.getLogger(_noisy).setLevel(logging.WARNING)

logger = logging.getLogger(__name__)

from google.genai import types
from livekit import agents, rtc
from livekit.agents import (
    APIStatusError,
    AgentSession,
    MetricsCollectedEvent,
    ConversationItemAddedEvent,
    UserInputTranscribedEvent,
    AgentStateChangedEvent,
    metrics as lk_metrics,
    room_io,
)
from livekit.agents.voice.events import FunctionToolsExecutedEvent
# from livekit.agents.tts import StreamAdapter  # Priya + Hindi sentence streaming only
from livekit.plugins import google, noise_cancellation, sarvam, silero

# from agent.hindi_sentence_tokenizer import HindiSentenceTokenizer
from agent import latency_fillers
from agent.latency_config import (
    endpointing_delays_s,
    gemini_max_output_tokens,
    low_latency_enabled,
    post_tts_suppress_s as _cfg_post_tts_suppress_s,
    preemptive_generation as _cfg_preemptive_generation,
    sarvam_max_chunk_length as _cfg_sarvam_max_chunk,
    sarvam_min_buffer_size as _cfg_sarvam_min_buffer,
    sarvam_output_bitrate as _cfg_sarvam_bitrate,
    sarvam_pace as _cfg_sarvam_pace,
    silero_min_silence_ms as _cfg_silero_min_silence_ms,
    bridge_audio_warmup_s as _cfg_bridge_audio_warmup_s,
    tool_followup_delay_s as _cfg_tool_followup_delay_s,
    tool_followup_enabled as _cfg_tool_followup_enabled,
    use_turn_detector as _cfg_use_turn_detector,
)
from agent.metrics import MetricsTracker
from agent.call_latency_report import SessionMilestones, build_call_report, save_call_report
from agent.e2e_latency_report import save_e2e_latency_report
from agent.stt_performance_report import save_stt_report_from_call_dict
from agent.ws_transcribe_stt import AgentAwareWSTranscribeSTT, WSTranscribeSTT
# from agent.priya_tts import PriyaTTS
from agent.survey_agent import SurveyAssistant

_gemini_llm_stop_patch_applied = False


def _patch_google_llm_allow_empty_finish_stop() -> None:
    """Gemini sometimes ends with STOP and no streamed parts → plugin raises; common after EndCall.

    Tested with livekit-plugins-google==1.4.5 (monkey-patches LLMStream._run).
    """

    global _gemini_llm_stop_patch_applied
    if _gemini_llm_stop_patch_applied:
        return
    if os.getenv("GEMINI_EMPTY_STOP_PATCH", "1").strip().lower() in {"0", "false", "no", "off"}:
        return
    try:
        from livekit.plugins.google import llm as _gllm
    except ImportError:
        return

    try:
        import importlib.metadata as _im

        _plugin_ver = _im.version("livekit-plugins-google")
    except Exception:
        _plugin_ver = "unknown"
    logger.debug("livekit-plugins-google version: %s", _plugin_ver)

    if not hasattr(_gllm, "LLMStream") or not hasattr(_gllm.LLMStream, "_run"):
        logger.debug(
            "Skipping Gemini empty STOP patch: LLMStream._run not found "
            "(livekit-plugins-google %s)",
            _plugin_ver,
        )
        return

    _orig_run = _gllm.LLMStream._run

    async def _run_tolerate_stop_no_body(self) -> None:
        try:
            await _orig_run(self)
        except APIStatusError as e:
            if e.message != "no response generated":
                raise
            body_flat = str(e.body or "").replace(" ", "").upper()

            if "UNEXPECTED_TOOL_CALL" in body_flat:
                logger.info(
                    "Gemini UNEXPECTED_TOOL_CALL under tool_choice=none — "
                    "no retry (tool follow-up will speak)."
                )
                return

            if "FINISHREASON.STOP" in body_flat:
                try:
                    from agent.db_storage import feedback_sessions

                    if any(fb.get("end_call_invoked") for fb in feedback_sessions.values()):
                        logger.debug("Gemini empty STOP after end_call — benign.")
                        return
                except Exception:
                    pass
                logger.info(
                    "Gemini empty STOP with no speech — no retry (tool follow-up will speak)."
                )
                return
            raise

    _gllm.LLMStream._run = _run_tolerate_stop_no_body  # type: ignore[method-assign]
    _gemini_llm_stop_patch_applied = True


_patch_google_llm_allow_empty_finish_stop()


# Import database storage helpers


# Module-level dict for end-call signal events (per call_id)
call_end_signals: dict[str, asyncio.Event] = {}
_latency_filler_last_mono: dict[str, float] = {}


def _sanitize_assistant_text(text: str) -> str:
    """Remove accidental tool/markdown payloads from assistant text."""
    cleaned = re.sub(r"```[\s\S]*?```", "", text).strip()
    cleaned = re.sub(r"\{[^{}]*tool[^{}]*\}", "", cleaned, flags=re.IGNORECASE).strip()
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _env_float(key: str, default: float) -> float:
    raw = (os.getenv(key) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        logger.warning("Invalid float for %s=%r — using %.4f", key, raw, default)
        return default


def _env_int(key: str, default: int) -> int:
    raw = (os.getenv(key) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        logger.warning("Invalid int for %s=%r — using %s", key, raw, default)
        return default


def _silero_min_silence_s(*, is_console: bool = True) -> float:
    """Seconds of trailing silence before Silero considers speech ended."""
    sec_raw = (os.getenv("SILERO_MIN_SILENCE_SECONDS") or "").strip()
    if sec_raw and is_console:
        try:
            return max(0.05, float(sec_raw))
        except ValueError:
            pass
    if not is_console:
        tel_raw = (os.getenv("TELEPHONY_SILERO_MIN_SILENCE_SECONDS") or "").strip()
        if tel_raw:
            try:
                return max(0.05, float(tel_raw))
            except ValueError:
                pass
    return max(0.05, _cfg_silero_min_silence_ms(is_console=is_console) / 1000.0)


def _build_asr_stt() -> WSTranscribeSTT:
    """Custom WebSocket ASR (binary PCM in, JSON transcripts out). Env: ASR_API_URL, ASR_SAMPLE_RATE."""
    return WSTranscribeSTT(interim_results=True)


def _silence_prompt_seconds(*, is_console: bool) -> float:
    default = 30.0 if is_console else 20.0
    return max(1.0, _env_float("SILENCE_PROMPT_SECONDS", default))


def _silence_disconnect_seconds(*, is_console: bool) -> float:
    default = 45.0 if is_console else 25.0
    return max(1.0, _env_float("SILENCE_DISCONNECT_SECONDS", default))


def _silence_tts_idle_debounce_s(*, is_console: bool) -> float:
    """Wait this long after the last assistant TTS chunk before counting user silence."""
    default = 8.0 if is_console else 10.0
    return max(0.3, _env_float("SILENCE_TTS_IDLE_DEBOUNCE_S", default))


def _silence_prompt_enabled(*, is_console: bool) -> bool:
    """Console: off by default — local mic tests should not play check-in / hang up."""
    if is_console:
        raw = (os.getenv("SILENCE_PROMPT_CONSOLE") or "0").strip().lower()
        return raw in {"1", "true", "yes", "on"}
    raw = (os.getenv("SILENCE_PROMPT_TELEPHONY") or "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def _silence_disconnect_enabled(*, is_console: bool) -> bool:
    """Telephony: off by default — phone echo often looks like silence."""
    if is_console:
        raw = (os.getenv("SILENCE_DISCONNECT_CONSOLE") or "0").strip().lower()
        return raw in {"1", "true", "yes", "on"}
    raw = (os.getenv("SILENCE_DISCONNECT_TELEPHONY") or "0").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _session_endpointing_delays(*, is_console: bool) -> tuple[float, float]:
    return endpointing_delays_s(is_console=is_console)


def _preemptive_generation_enabled(*, is_console: bool) -> bool:
    return _cfg_preemptive_generation(is_console=is_console)


def _telephony_reject_short_stt() -> bool:
    return (os.getenv("TELEPHONY_REJECT_SHORT_STT") or "0").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _telephony_merge_digit_stt() -> bool:
    return (os.getenv("TELEPHONY_MERGE_DIGIT_STT") or "1").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def _suppress_stt_during_tts(*, is_console: bool) -> bool:
    """Mute STT while agent speaks — reduces TTS echo into ASR (console + telephony)."""
    raw = (os.getenv("STT_SUPPRESS_DURING_TTS") or "").strip().lower()
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    return True


def _session_turn_detection(*, is_console: bool):
    if _cfg_use_turn_detector(is_console=is_console):
        return MultilingualModel()  # type: ignore[arg-type]
    return "vad"


def _post_tts_suppress_s(*, is_console: bool) -> float:
    return _cfg_post_tts_suppress_s(is_console=is_console)


def _stt_sample_rate(*, is_console: bool) -> int | None:
    """Use ASR_SAMPLE_RATE unless TELEPHONY_ASR_SAMPLE_RATE is set explicitly."""
    if is_console:
        return None
    raw = (os.getenv("TELEPHONY_ASR_SAMPLE_RATE") or "").strip()
    if not raw:
        return None
    return _env_int("TELEPHONY_ASR_SAMPLE_RATE", 16000)


def _sarvam_pace(*, is_console: bool) -> float:
    return _cfg_sarvam_pace(is_console=is_console)


def _greeting_text(customer_name: str, *, is_console: bool) -> str:
    name_part = customer_name if customer_name else "आप"
    if is_console and not low_latency_enabled():
        return (
            f"नमस्ते, मैं एल एंड टी फाइनेंस की तरफ़ से बात कर रही हूँ। "
            f"यह कॉल आपके पेमेंट अनुभव को जानने के लिए है। "
            f"क्या मेरी बात {name_part} से हो रही है?"
        )
    return (
        f"नमस्ते, मैं एल एंड टी फाइनेंस से बोल रही हूँ। "
        f"क्या मेरी बात {name_part} से हो रही है?"
    )


def _greeting_post_tts_suppress_s() -> float:
    return max(0.0, _env_float("GREETING_POST_TTS_SUPPRESS_S", 1.5))


def _sarvam_min_buffer_size(*, is_console: bool) -> int:
    return _cfg_sarvam_min_buffer(is_console=is_console)


def _sarvam_max_chunk_length(*, is_console: bool) -> int:
    return _cfg_sarvam_max_chunk(is_console=is_console)


def _sarvam_output_bitrate(*, is_console: bool) -> str:
    return _cfg_sarvam_bitrate(is_console=is_console)


def _bridge_audio_warmup_s() -> float:
    return _cfg_bridge_audio_warmup_s()


def _tool_followup_speech_delay_s() -> float:
    return _cfg_tool_followup_delay_s()


def _tool_followup_skip_if_spoke_s() -> float:
    return max(0.0, _env_float("TOOL_FOLLOWUP_SKIP_IF_SPOKE_S", 4.0))


def _tool_followup_enabled(*, is_console: bool) -> bool:
    return _cfg_tool_followup_enabled(is_console=is_console)


def _tool_followup_instructions() -> str:
    return (
        "The customer is waiting. Ask exactly ONE next survey question in Hindi (देवनागरी) — "
        "then stop and wait for their answer. Do not repeat a question already asked this turn."
    )


# Tools that should never trigger a backup generate_reply (terminal / callback / survey done).
_TOOLS_NO_SPEECH_FOLLOWUP = frozenset({
    "complete_survey",
    "end_call",
    "store_callback_from_phrase",
    "store_callback_schedule",
    "store_callback_requested",
})

_STORE_TOOL_PREFIX = "store_"


def _end_call_hangup_delay_s() -> float:
    """Pause after end_call() so closing TTS can finish before SmartFlo hangup signal."""
    return max(0.0, _env_float("END_CALL_HANGUP_DELAY_S", 8.0))


_SMARTFLO_CALLER_PREFIX = "smartflo-caller-"


def _counts_as_user_response(text: str) -> bool:
    from agent.ws_transcript_utils import is_unlikely_phone_turn

    return not is_unlikely_phone_turn(text)


def _is_caller_participant(identity: str, *, is_console: bool) -> bool:
    """Console: any remote participant. Telephony: SmartFlo bridge only."""
    identity = (identity or "").strip()
    if not identity:
        return False
    if is_console:
        return True
    return identity.startswith(_SMARTFLO_CALLER_PREFIX)


def _noise_cancellation_for_participant(params):
    identity = str(getattr(params.participant, "identity", "") or "")
    kind = params.participant.kind
    if (
        kind == rtc.ParticipantKind.PARTICIPANT_KIND_SIP
        or identity.startswith(_SMARTFLO_CALLER_PREFIX)
    ):
        return noise_cancellation.BVCTelephony()
    return noise_cancellation.BVC()


def _build_prewarm_llm() -> google.LLM:
    """Gemini LLM for worker prewarm — adjust latency vs quality via env (see GEMINI_*)."""
    model = (os.getenv("GEMINI_MODEL") or "gemini-2.5-flash").strip()
    temperature = float(os.getenv("GEMINI_TEMPERATURE", "0.1"))
    max_raw = (os.getenv("GEMINI_MAX_OUTPUT_TOKENS") or str(gemini_max_output_tokens())).strip()

    kw: dict = {
        "model": model,
        "temperature": temperature,
        "thinking_config": types.ThinkingConfig(include_thoughts=False),
    }
    if max_raw.isdigit():
        kw["max_output_tokens"] = max(64, int(max_raw))

    tp = os.getenv("GEMINI_TOP_P", "").strip()
    if tp:
        kw["top_p"] = float(tp)
    tk = os.getenv("GEMINI_TOP_K", "").strip()
    if tk:
        kw["top_k"] = float(tk)

    return google.LLM(**kw)


def prewarm(proc: agents.JobProcess):
    print("PREWARMING MODELS...")
    proc.userdata["vad"] = silero.VAD.load(
        min_silence_duration=_silero_min_silence_s(is_console=True)
    )
    proc.userdata["vad_telephony"] = silero.VAD.load(
        min_silence_duration=_silero_min_silence_s(is_console=False)
    )
    proc.userdata["stt"] = _build_asr_stt()
    proc.userdata["llm"] = _build_prewarm_llm()
    # MultilingualModel is NOT pre-warmed here — its __init__ calls
    # get_job_context().inference_executor which is unavailable outside a job.
    # It is instantiated per-session inside my_agent() instead.


# ============================================================================
# Main Agent Session
# ============================================================================

async def my_agent(ctx: agents.JobContext):
    print(f"✅ Job accepted for room: {ctx.room.name}")
    import json as _json

    # call_id in the new schema is the room name
    call_id = ctx.room.name or "unknown"
    is_console = ctx.is_fake_job()

    # ── Step 0: Connect to the room FIRST ────────────────────────────────────
    # Must be called before accessing room properties (metadata, participants)
    # or registering event handlers that depend on a live room.
    # session.start() also calls connect() internally but only AFTER we've
    # already tried to read room.metadata / remote_participants below.
    milestones = SessionMilestones()
    milestones.mark("agent_connected")

    logger.info(f"[{call_id}] Connecting to LiveKit room...")
    _lk_connect_t0 = time.monotonic()
    await ctx.connect()
    milestones.livekit_connect_ms = (time.monotonic() - _lk_connect_t0) * 1000.0
    logger.info(f"[{call_id}] ✅ Connected to LiveKit room ({milestones.livekit_connect_ms:.0f} ms)")

    # ── Step 1: Set up network-resilient disconnect tracking ─────────────────
    # Register ALL room lifecycle handlers here, BEFORE session.start() and
    # BEFORE session.say(), so we never miss events due to timing races.
    disconnect_event = asyncio.Event()
    livekit_reconnect_count = 0

    @ctx.room.on("reconnecting")
    def on_reconnecting():
        nonlocal livekit_reconnect_count
        livekit_reconnect_count += 1
        logger.warning(f"[{call_id}] ⚠️ Network fluctuation — room reconnecting, staying alive...")

    @ctx.room.on("reconnected")
    def on_reconnected():
        logger.info(f"[{call_id}] ✅ Room reconnected — resuming call")

    @ctx.room.on("disconnected")
    def on_room_disconnect(reason=None):
        reason_name = "UNKNOWN"
        try:
            if reason is not None:
                reason_name = rtc.DisconnectReason.Name(reason)
        except Exception:
            reason_name = str(reason)
        logger.info(
            f"[{call_id}] 🔴 Room disconnected (reason={reason_name})"
        )
        disconnect_event.set()

    # ── Step 2: Extract customer info from room metadata ─────────────────────
    customer_phone = None
    customer_name = None
    agreement_no = None

    try:
        room_meta_str = ctx.room.metadata
        if room_meta_str:
            room_meta = _json.loads(room_meta_str)
            customer_phone = room_meta.get("customer_phone")
            customer_name = room_meta.get("customer_name")
            agreement_no = room_meta.get("agreement_no")
            if agreement_no:
                print(f"✅ Relational ID found in room metadata: {agreement_no}")
    except Exception as e:
        print(f"Warning: Could not parse room metadata: {e}")

    # Fallback: check any participants already in the room
    if not customer_phone:
        try:
            for participant in ctx.room.remote_participants.values():
                if participant.metadata:
                    try:
                        metadata = _json.loads(participant.metadata)
                        customer_phone = metadata.get("customer_phone")
                        agreement_no = agreement_no or metadata.get("agreement_no")
                        if customer_phone:
                            break
                    except Exception:
                        pass
        except Exception:
            pass

    from agent.db_storage import (
        _load_call_metadata as load_call_metadata,
        feedback_sessions,
        _default_feedback_session,
        buffer_transcript_turn,
    )

    # DB lookup
    if not agreement_no:
        db_phone, db_name, db_agreement = load_call_metadata(call_id, customer_phone=customer_phone)
        customer_phone = customer_phone or db_phone
        customer_name = db_name or customer_name
        agreement_no = db_agreement

    # Initialize feedback session
    feedback_sessions[call_id] = _default_feedback_session()
    feedback_sessions[call_id]["agreement_no"] = agreement_no
    feedback_sessions[call_id]["customer_phone"] = customer_phone
    feedback_sessions[call_id]["is_console"] = is_console
    if customer_name:
        feedback_sessions[call_id]["customer_name"] = customer_name

    print(f"\n🎯 SESSION START | Room: {call_id} | Agreement: {agreement_no}")
    logger.info(
        "[%s] Session mode: %s",
        call_id,
        "console" if is_console else "telephony (SmartFlo)",
    )

    # Set up end-call signal (moved here so _signal_hangup can reference it)
    call_end_signals[call_id] = asyncio.Event()

    # Event set when the SmartFlo bridge joins the room (customer answered)
    bridge_connected = asyncio.Event()

    def _mark_caller_joined(participant_identity: str) -> None:
        if not _is_caller_participant(participant_identity, is_console=is_console):
            logger.debug("[%s] Ignoring non-caller participant: %s", call_id, participant_identity)
            return
        if not bridge_connected.is_set():
            logger.info("[%s] ✅ SmartFlo bridge / caller joined: %s", call_id, participant_identity)
        bridge_connected.set()
        if call_id in feedback_sessions:
            feedback_sessions[call_id]["call_answered"] = True
            if participant_identity.startswith(_SMARTFLO_CALLER_PREFIX):
                feedback_sessions[call_id]["smartflow_call_id"] = participant_identity[
                    len(_SMARTFLO_CALLER_PREFIX) :
                ]
        if not is_console:
            import threading
            threading.Thread(target=_update_call_status_in_bg, args=(call_id,), daemon=True).start()

    @ctx.room.on("participant_connected")
    def on_participant_connected(participant_details):
        participant_identity = str(participant_details.identity or "")
        logger.info(
            f"[{call_id}] 📞 Participant connected: {participant_identity} (kind={participant_details.kind})"
        )
        _mark_caller_joined(participant_identity)

    @ctx.room.on("participant_disconnected")
    def on_participant_disconnected(participant):
        reason = participant.disconnect_reason
        reason_name = (
            rtc.DisconnectReason.Name(reason)
            if reason is not None
            else "UNKNOWN"
        )
        logger.info(
            "[%s] 📴 Participant disconnected: %s (reason=%s)",
            call_id,
            participant.identity,
            reason_name,
        )

    for participant in ctx.room.remote_participants.values():
        _mark_caller_joined(str(participant.identity or ""))

    def _signal_hangup() -> None:
        """Called by SurveyAssistant when the LLM invokes end_call()."""
        if call_id in call_end_signals:
            call_end_signals[call_id].set()

    # ElevenLabs TTS (disabled):
    # session_tts = elevenlabs.TTS(
    #     model="eleven_turbo_v2_5",
    #     language="hi",
    #     voice_id="XswejgPhV7IAyZmwhk56"
    # )

    # Sarvam Bulbul v3 (streaming WebSocket). Requires SARVAM_API_KEY.
    _sarvam_tts = sarvam.TTS(
        target_language_code="hi-IN",
        model="bulbul:v3",
        speaker="simran",
        pace=_sarvam_pace(is_console=is_console),
        min_buffer_size=_sarvam_min_buffer_size(is_console=is_console),
        max_chunk_length=_sarvam_max_chunk_length(is_console=is_console),
        output_audio_bitrate=_sarvam_output_bitrate(is_console=is_console),
        temperature=float(os.getenv("SARVAM_TEMPERATURE", "0.5")),
    )
    # The plugin pools WebSockets with a long max session lifetime. Sarvam may close a socket
    # after a session while the client still hands it out from the pool →
    # "Cannot write to closing transport" on the next synth. Force a fresh socket per session
    # until the plugin exposes this (see livekit/agents#5268). Optional override: seconds, or 0.
    _sarvam_pool_max_dur = (
        os.getenv("SARVAM_WS_POOL_MAX_DURATION_S")
        or ("120" if not is_console else "0")
    ).strip()
    try:
        _pool_duration = float(_sarvam_pool_max_dur)
    except ValueError:
        logger.warning(
            "Invalid SARVAM_WS_POOL_MAX_DURATION_S=%r — using 0 (no WebSocket reuse)",
            _sarvam_pool_max_dur,
        )
        _pool_duration = 0.0
    try:
        _sarvam_tts._pool._max_session_duration = _pool_duration
    except AttributeError:
        logger.warning(
            "Sarvam TTS plugin internals changed; cannot set _pool._max_session_duration "
            "on %r — skipping pool duration override",
            _sarvam_tts,
        )
    session_tts = _sarvam_tts
    tracker = MetricsTracker(tts_provider=_sarvam_tts.provider)

    # Priya TTS (HTTP POST per phrase). Priya advertises TTSCapabilities(streaming=False);
    # AgentSession wraps that with SentenceTokenizer + chunked synthesis. Hindi needs
    # `।`-aware splitting — default BlingFire is English‑centric — so use StreamAdapter explicitly.
    # _priya = PriyaTTS()
    # if os.getenv("PRIYA_HINDI_STREAMING", "1").strip().lower() in {"1", "true", "yes", "y", "on"}:
    #     session_tts = StreamAdapter(tts=_priya, sentence_tokenizer=HindiSentenceTokenizer(), text_pacing=False)
    # else:
    #     session_tts = _priya
    # tracker = MetricsTracker(tts_provider=_priya.provider)
    tracker.start_turn()

    min_endpoint_s, max_endpoint_s = _session_endpointing_delays(is_console=is_console)
    silero_s = _silero_min_silence_s(is_console=is_console)
    session_vad = (
        ctx.proc.userdata.get("vad_telephony")
        if not is_console
        else ctx.proc.userdata.get("vad")
    ) or ctx.proc.userdata["vad"]
    asr_url = (os.getenv("ASR_API_URL") or os.getenv("STT_WS_URL") or "").strip()
    logger.info(
        "[%s] Pipeline latency — low_latency=%s preemptive=%s tool_followup=%s turn_detector=%s | EOU %.3f/%.3fs silero=%.3fs | "
        "LLM max_tok=%d | TTS normal pace=%.2f buf=%d (unchanged by low-latency)",
        call_id,
        low_latency_enabled(),
        _preemptive_generation_enabled(is_console=is_console),
        _tool_followup_enabled(is_console=is_console),
        _cfg_use_turn_detector(is_console=is_console),
        min_endpoint_s,
        max_endpoint_s,
        silero_s,
        gemini_max_output_tokens(),
        _sarvam_pace(is_console=is_console),
        _sarvam_min_buffer_size(is_console=is_console),
    )

    sil_watch: dict = {
        "generation": 0,
        "idle_task": None,
        "awaiting_assistant_tts": False,
        "disconnecting": False,
    }

    def _silence_cancel_idle() -> None:
        t = sil_watch.get("idle_task")
        if t and not t.done():
            t.cancel()
        sil_watch["idle_task"] = None

    session_stt = AgentAwareWSTranscribeSTT(
        interim_results=True,
        sample_rate=_stt_sample_rate(is_console=is_console),
        reject_short_finals=not is_console and _telephony_reject_short_stt(),
        merge_digit_fragments=not is_console and _telephony_merge_digit_stt(),
    )

    greeting_stt_guard: dict[str, bool] = {"active": True}

    session = AgentSession(
        turn_detection=_session_turn_detection(is_console=is_console),
        min_endpointing_delay=min_endpoint_s,
        max_endpointing_delay=max_endpoint_s,
        stt=session_stt,
        llm=ctx.proc.userdata["llm"],
        tts=session_tts,
        vad=session_vad,
        preemptive_generation=_preemptive_generation_enabled(is_console=is_console),
    )

    def _prewarm_sarvam_tts() -> None:
        """Open Sarvam WebSocket pool without synthesizing audio (HTTP synth prewarm fails on v3)."""
        if (os.getenv("SARVAM_PREWARM") or "1").strip().lower() in {"0", "false", "no", "off"}:
            return
        try:
            session_tts.prewarm()
            logger.info("[%s] Sarvam TTS WebSocket pool prewarm started", call_id)
        except Exception as exc:
            logger.debug("[%s] Sarvam TTS prewarm skipped: %s", call_id, exc)

    _prewarm_t0 = time.monotonic()
    _prewarm_sarvam_tts()
    milestones.sarvam_prewarm_ms = (time.monotonic() - _prewarm_t0) * 1000.0

    @session.on("agent_state_changed")
    def on_agent_state_changed(ev: AgentStateChangedEvent):
        if ev.new_state == "speaking":
            _cancel_tool_followup()
        if _suppress_stt_during_tts(is_console=is_console):
            session_stt.suppress_input = ev.new_state == "speaking"
            if ev.new_state != "speaking" and ev.old_state == "speaking":
                tail = _post_tts_suppress_s(is_console=is_console)
                if tail > 0:
                    session_stt.suppress_until = time.monotonic() + tail
        else:
            session_stt.suppress_input = False
            session_stt.suppress_until = 0.0

    # ── User silence watchdog (arms only after assistant chat turns + TTS, not fillers) ──

    def _silence_note_user_final() -> None:
        sil_watch["generation"] += 1
        _silence_cancel_idle()

    def _silence_schedule_after_assistant_tts() -> None:
        if not _silence_prompt_enabled(is_console=is_console):
            return
        sess_fb = feedback_sessions.get(call_id)
        if not sess_fb or not sess_fb.get("greeting_finished"):
            return
        if sil_watch.get("disconnecting"):
            return
        if not sil_watch.get("awaiting_assistant_tts"):
            return
        _silence_cancel_idle()

        async def _silence_idle_then_escalate() -> None:
            gen_start = sil_watch["generation"]
            try:
                await asyncio.sleep(_silence_tts_idle_debounce_s(is_console=is_console))
                if sil_watch["generation"] != gen_start:
                    return
                sil_watch["awaiting_assistant_tts"] = False

                await asyncio.sleep(_silence_prompt_seconds(is_console=is_console))
                if sil_watch["generation"] != gen_start:
                    return

                phrase = "क्या आप मुझे सुन पा रहे हैं?"
                buffer_transcript_turn(call_id=call_id, role="assistant", text=phrase)
                logger.info("[%s] 🔇 Silence prompt — asking if caller can hear", call_id)
                await session.say(phrase, allow_interruptions=True)
                if sil_watch["generation"] != gen_start:
                    return

                if not _silence_disconnect_enabled(is_console=is_console):
                    logger.info(
                        "[%s] Silence check-in only (telephony auto-disconnect disabled)",
                        call_id,
                    )
                    return

                gen_after_prompt = sil_watch["generation"]
                await asyncio.sleep(_silence_disconnect_seconds(is_console=is_console))
                if sil_watch["generation"] != gen_after_prompt:
                    return

                fb = feedback_sessions.setdefault(call_id, _default_feedback_session())
                fb["silence_disconnect"] = True
                fb["disposition"] = fb.get("disposition") or "Incomplete Call"
                fb["sub_disposition"] = fb.get("sub_disposition") or "No Response"
                logger.warning("[%s] 🔇 Silence disconnect — no caller response after check-in", call_id)
                sil_watch["disconnecting"] = True
                _signal_hangup()
                try:
                    shutdown = getattr(session, "shutdown", None)
                    if callable(shutdown):
                        shutdown()
                    disconnect_event.set()
                except Exception as exc:
                    logger.warning("[%s] Silence disconnect shutdown failed: %s", call_id, exc)
                    disconnect_event.set()
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.warning("[%s] silence watchdog error: %s", call_id, exc)

        sil_watch["idle_task"] = asyncio.create_task(_silence_idle_then_escalate())

    def _maybe_play_latency_filler(user_text: str) -> None:
        """Short Hindi backchannel queued before the agent reply (not added to chat history)."""
        if not latency_fillers.fillers_enabled():
            return
        sess = feedback_sessions.get(call_id)
        if sess and sess.get("is_console"):
            console_fillers = (os.getenv("LATENCY_FILLER_CONSOLE") or "0").strip().lower()
            if console_fillers not in {"1", "true", "yes", "on"}:
                return
        elif sess and not sess.get("is_console"):
            # Extra agent TTS on phone lines worsens acoustic echo into STT.
            tel_fillers = (os.getenv("LATENCY_FILLER_TELEPHONY") or "1").strip().lower()
            if tel_fillers not in {"1", "true", "yes", "on"}:
                return
        if not (user_text or "").strip():
            return
        sess = feedback_sessions.get(call_id)
        if not sess or not sess.get("greeting_finished"):
            return
        now_m = time.monotonic()
        debounce = latency_fillers.filler_debounce_s()
        if debounce > 0 and (now_m - _latency_filler_last_mono.get(call_id, 0.0)) < debounce:
            return
        if random.random() >= latency_fillers.filler_probability():
            return
        phrase = latency_fillers.pick_random_phrase()
        if not phrase:
            return
        try:
            session.say(phrase, allow_interruptions=True, add_to_chat_ctx=False)
            _latency_filler_last_mono[call_id] = now_m
        except RuntimeError:
            # Session closing or not running — ignore.
            pass
        except Exception as exc:
            logger.debug("[%s] latency filler skipped: %s", call_id, exc)

    @session.on("user_input_transcribed")
    def on_user_input_transcribed(ev: UserInputTranscribedEvent):
        if ev.is_final:
            logger.info(f"[{call_id}] 👤 User Speech: {ev.transcript}")
            _cancel_tool_followup()
            if milestones.first_user_speech_at is None:
                milestones.mark("first_user_speech")
            if _counts_as_user_response(ev.transcript or ""):
                _silence_note_user_final()
            _maybe_play_latency_filler(ev.transcript or "")

    transcript_buffer = []
    tool_followup_state: dict[str, Any] = {
        "last_assistant_mono": 0.0,
        "task": None,
        "last_followup_mono": 0.0,
    }

    def _cancel_tool_followup() -> None:
        t = tool_followup_state.get("task")
        if t and not t.done():
            t.cancel()
        tool_followup_state["task"] = None

    def _should_skip_tool_followup(tool_names: set[str]) -> str | None:
        if tool_names <= {"end_call"}:
            return "end_call_only"
        if tool_names & _TOOLS_NO_SPEECH_FOLLOWUP:
            return "terminal_tool"
        if tool_names and all(n.startswith(_STORE_TOOL_PREFIX) for n in tool_names):
            return "store_tools_only"
        last_spoke = tool_followup_state.get("last_assistant_mono") or 0.0
        if last_spoke and (time.monotonic() - last_spoke) < _tool_followup_skip_if_spoke_s():
            return "assistant_spoke_recently"
        try:
            if session.agent_state == "speaking":
                return "agent_speaking"
        except Exception:
            pass
        min_gap = max(0.5, _tool_followup_speech_delay_s())
        last_fu = tool_followup_state.get("last_followup_mono") or 0.0
        if last_fu and (time.monotonic() - last_fu) < min_gap:
            return "followup_cooldown"
        return None

    def _schedule_speech_followup(*, reason: str) -> None:
        async def _ensure_speech() -> None:
            try:
                await asyncio.sleep(_tool_followup_speech_delay_s())
                if disconnect_event.is_set():
                    return
                last_spoke = tool_followup_state.get("last_assistant_mono") or 0.0
                if last_spoke and (time.monotonic() - last_spoke) < _tool_followup_skip_if_spoke_s():
                    logger.debug("[%s] Speech follow-up cancelled (assistant spoke recently)", call_id)
                    return
                try:
                    if session.agent_state == "speaking":
                        logger.debug("[%s] Speech follow-up cancelled (agent speaking)", call_id)
                        return
                except Exception:
                    pass
                logger.info("[%s] Speech follow-up (%s) — generating next question", call_id, reason)
                tool_followup_state["last_followup_mono"] = time.monotonic()
                session.generate_reply(
                    instructions=_tool_followup_instructions(),
                    tool_choice="auto",
                )
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.warning("[%s] speech follow-up failed: %s", call_id, exc)
            finally:
                tool_followup_state["task"] = None

        _cancel_tool_followup()
        tool_followup_state["task"] = asyncio.create_task(_ensure_speech())

    @session.on("error")
    def on_session_error(err):
        logger.error(f"[{call_id}] ❌ Session Error: {err}")
        if not _tool_followup_enabled(is_console=is_console):
            return
        err_blob = str(err).upper()
        if "UNEXPECTED_TOOL_CALL" in err_blob or (
            "NO RESPONSE GENERATED" in err_blob and "END_CALL" not in err_blob
        ):
            _schedule_speech_followup(reason="llm_error_recovery")

    @session.on("function_tools_executed")
    def on_function_tools_executed(ev: FunctionToolsExecutedEvent):
        """Recover when Gemini returns tool-only turns with no spoken follow-up."""
        if not _tool_followup_enabled(is_console=is_console):
            return
        if not ev.has_tool_reply:
            return
        tool_names = {fc.name for fc in ev.function_calls}
        skip = _should_skip_tool_followup(tool_names)
        if skip:
            logger.debug(
                "[%s] Skip tool follow-up (%s) after tools=%s",
                call_id,
                skip,
                sorted(tool_names),
            )
            return
        _schedule_speech_followup(
            reason=f"after_tools:{','.join(sorted(tool_names))}",
        )

    @session.on("conversation_item_added")
    def on_conversation_item_added(event: ConversationItemAddedEvent):
        from datetime import datetime, timezone
        item = event.item
        text_to_store = (item.text_content or "").strip()
        if not text_to_store:
            return

        role = getattr(item, "role", None)
        role_str_to_store = (getattr(role, "value", None) or getattr(role, "name", None) or str(role)).lower()
        speaker_id_to_store = getattr(item, "speaker_id", None)
        ts_to_store = datetime.now(timezone.utc)

        transcript_buffer.append((role_str_to_store, text_to_store, speaker_id_to_store, ts_to_store))
        logger.info(f"[{call_id}] [{role_str_to_store.upper()}] {text_to_store[:120]}")

        if role_str_to_store in ("user", "assistant"):
            buffer_transcript_turn(call_id=call_id, role=role_str_to_store, text=text_to_store,
                                   speaker_id=speaker_id_to_store if role_str_to_store == "user" else None, )
        if role_str_to_store == "assistant":
            sil_watch["awaiting_assistant_tts"] = True
            if len(text_to_store) > 2:
                tool_followup_state["last_assistant_mono"] = time.monotonic()
                from agent.session_context import note_assistant_question

                note_assistant_question(call_id, text_to_store)

    @session.on("metrics_collected")
    def on_metrics_collected(ev: MetricsCollectedEvent):
        tracker.on_metrics(ev)
        if isinstance(ev.metrics, lk_metrics.TTSMetrics):
            if greeting_stt_guard["active"]:
                audio_s = max(0.0, float(getattr(ev.metrics, "audio_duration", 0) or 0))
                milestones.greeting_tts_ms = float(getattr(ev.metrics, "duration", 0) or 0) * 1000.0
                milestones.greeting_tts_ttfb_ms = float(getattr(ev.metrics, "ttfb", 0) or 0) * 1000.0
                milestones.greeting_audio_ms = audio_s * 1000.0
                tail = max(_greeting_post_tts_suppress_s(), _post_tts_suppress_s(is_console=is_console))
                guard_until = time.monotonic() + audio_s + tail
                session_stt.suppress_until = max(session_stt.suppress_until, guard_until)
                milestones.greeting_echo_guard_ms = (audio_s + tail) * 1000.0
                if not is_console:
                    logger.info(
                        "[%s] Greeting echo guard — STT muted %.1fs (audio %.1fs + tail %.1fs)",
                        call_id,
                        audio_s + tail,
                        audio_s,
                        tail,
                    )
                else:
                    logger.debug(
                        "[%s] Console greeting echo guard — STT muted %.1fs",
                        call_id,
                        audio_s + tail,
                    )
            _silence_schedule_after_assistant_tts()

    hangup_task: asyncio.Task | None = None

    try:
        # ── Step 4: Start session ──────────────────────────────────────────────
        # session.start() internally calls ctx.connect() which is now a no-op
        # since we already connected above. The room is fully live here.
        await session.start(
            room=ctx.room,
            agent=SurveyAssistant(
                call_id=call_id,
                customer_name=customer_name,
                agreement_no=agreement_no,
                on_end_call=_signal_hangup,
                is_telephony=not is_console,
            ),
            room_options=room_io.RoomOptions(
                audio_input=room_io.AudioInputOptions(
                    noise_cancellation=_noise_cancellation_for_participant,
                ),
                # Console: stay alive if local participant reconnects (Ctrl+T).
                # Telephony: end session when SmartFlo bridge / caller disconnects.
                close_on_disconnect=not is_console,
            ),
        )
        milestones.mark("session_started")
        if is_console:
            logger.info(
                "[%s] Console mode — session stays open if the local participant reconnects",
                call_id,
            )
        else:
            logger.info(
                "[%s] Telephony mode — session ends when SmartFlo bridge disconnects",
                call_id,
            )
        logger.info(f"[{call_id}] ✅ AgentSession started, waiting for caller audio...")

        # ── Wait for the SmartFlo bridge (customer answered the phone) ─────────
        async def _bridge_wait_with_hints() -> bool:
            if bridge_connected.is_set():
                return True
            if is_console:
                await bridge_connected.wait()
                return True
            deadline = time.monotonic() + 120.0
            warned = False
            while time.monotonic() < deadline:
                try:
                    await asyncio.wait_for(bridge_connected.wait(), timeout=15.0)
                    return True
                except asyncio.TimeoutError:
                    if not warned:
                        warned = True
                        port = (os.getenv("PORT") or "8000").strip()
                        logger.warning(
                            "[%s] Still waiting for SmartFlo bridge (smartflo-caller-*). "
                            "Check: (1) customer answered phone, (2) SmartFlo WebSocket URL is "
                            "wss://<your-tunnel>/smartflo/stream (tunnel must forward to "
                            "localhost:%s), (3) do not re-trigger Call while ringing.",
                            call_id,
                            port,
                        )
            return False

        if not await _bridge_wait_with_hints():
            logger.warning(f"[{call_id}] ⚠️ SmartFlo bridge never connected within 120s — aborting")
            return
        milestones.mark("bridge_connected")
        logger.info(f"[{call_id}] ✅ Caller connected — warming up audio path")
        # Short pause for the audio pipeline (track subscription → μ-law forwarding)
        # to fully establish before we start TTS. Without this the customer
        # misses the first ~0.5 s of the greeting.
        await asyncio.sleep(_bridge_audio_warmup_s())

        greeting_text = _greeting_text(customer_name, is_console=is_console)

        buffer_transcript_turn(call_id=call_id, role="assistant", text=greeting_text)
        logger.info(f"[{call_id}] 🎙️ Playing greeting for {customer_name}")
        milestones.mark("greeting_started")
        try:
            await asyncio.wait_for(session.say(greeting_text, allow_interruptions=True), timeout=30.0)
        except Exception as e:
            logger.warning(f"[{call_id}] Greeting say() error: {e}")
        milestones.mark("greeting_ended")

        greeting_stt_guard["active"] = False

        if call_id in feedback_sessions:
            feedback_sessions[call_id]["greeting_finished"] = True

        if not is_console:
            echo_guard = _greeting_post_tts_suppress_s()
            if echo_guard > 0:
                session_stt.suppress_until = max(
                    session_stt.suppress_until,
                    time.monotonic() + echo_guard,
                )

        # ── Step 5: Set up end-call signal and wait for room disconnect ────────
        # call_end_signals[call_id] was already created before session.start().
        # _signal_hangup() (passed to SurveyAssistant) will set it when end_call()
        # is invoked by the LLM, unblocking the task below to publish hangup.
        async def _wait_and_signal_hangup():
            await call_end_signals[call_id].wait()
            delay_s = _end_call_hangup_delay_s()
            if delay_s > 0:
                await asyncio.sleep(delay_s)
            try:
                import json as _j
                hangup_msg = _j.dumps({"action": "hangup"}).encode("utf-8")
                await ctx.room.local_participant.publish_data(hangup_msg, reliable=True)
                logger.info("[%s] Sent SmartFlo hangup signal", call_id)
            except Exception as exc:
                logger.warning("[%s] Failed to send hangup signal: %s", call_id, exc)

        hangup_task = asyncio.create_task(_wait_and_signal_hangup())

        # When EndCallTool triggers session.shutdown(), session emits "close".
        # Unblock so we proceed to cleanup.
        def on_session_close(ev):
            logger.info("[%s] Session closed (reason=%s)", call_id, getattr(ev, "reason", "unknown"))
            disconnect_event.set()

        session.once("close", on_session_close)

        # disconnect_event was registered at the TOP of this function, before
        # session.start(), so we can never miss the event.
        logger.info(f"[{call_id}] Call active — waiting for hangup or room disconnect...")
        await disconnect_event.wait()

    finally:
        _silence_cancel_idle()
        t = tool_followup_state.get("task")
        if t and not t.done():
            t.cancel()
        if hangup_task and not hangup_task.done():
            hangup_task.cancel()
        call_end_signals.pop(call_id, None)
        _latency_filler_last_mono.pop(call_id, None)
        milestones.mark("session_ended")
        milestones.livekit_reconnect_count = livekit_reconnect_count
        tracker.print_session_summary(call_id=call_id, agreement_no=agreement_no)
        try:
            report = build_call_report(
                tracker=tracker,
                milestones=milestones,
                call_id=call_id,
                agreement_no=agreement_no,
                customer_name=customer_name,
                customer_phone=customer_phone,
                is_console=is_console,
                transcript_buffer=transcript_buffer,
                config={
                    "livekit_url": (os.getenv("LIVEKIT_URL") or "").strip(),
                    "gemini_model": os.getenv("GEMINI_MODEL", "gemini-2.5-flash"),
                    "gemini_temperature": os.getenv("GEMINI_TEMPERATURE", "0.1"),
                    "gemini_max_output_tokens": os.getenv("GEMINI_MAX_OUTPUT_TOKENS", "180"),
                    "compact_telephony_prompt": not is_console,
                    "asr_api_url": (os.getenv("ASR_API_URL") or "").strip(),
                    "asr_url": (os.getenv("ASR_API_URL") or "").strip(),
                    "asr_sample_rate": _stt_sample_rate(is_console=is_console)
                    or _env_int("ASR_SAMPLE_RATE", 16000),
                    "asr_language": (os.getenv("ASR_LANGUAGE") or "hi").strip(),
                    "tts_provider": "Sarvam",
                    "sarvam_pace": _sarvam_pace(is_console=is_console),
                    "sarvam_min_buffer_ms": _sarvam_min_buffer_size(is_console=is_console),
                    "sarvam_bitrate": _sarvam_output_bitrate(is_console=is_console),
                    "smartflo_from": (os.getenv("SMARTFLO_FROM_NUMBER") or os.getenv("SMARTFLO_PHONE_NUMBER") or "").strip(),
                    "agent_min_endpointing_delay_s": min_endpoint_s,
                    "agent_max_endpointing_delay_s": max_endpoint_s,
                    "min_endpointing_delay_s": min_endpoint_s,
                    "max_endpointing_delay_s": max_endpoint_s,
                    "silero_min_silence_s": silero_s,
                    "telephony_silero_min_silence_s": _silero_min_silence_s(is_console=False),
                    "stt_post_tts_suppress_s": _post_tts_suppress_s(is_console=is_console),
                    "post_tts_suppress_s": _post_tts_suppress_s(is_console=is_console),
                    "greeting_post_tts_suppress_s": _greeting_post_tts_suppress_s(),
                    "preemptive_generation": _preemptive_generation_enabled(is_console=is_console),
                    "noise_cancellation": "BVCTelephony" if not is_console else "BVC",
                    "close_on_disconnect": not is_console,
                },
                stt_stats=session_stt.latency_summary(),
            )
            save_call_report(report)
            try:
                e2e_path = save_e2e_latency_report(tracker=tracker, call_report=report)
                if e2e_path:
                    print(f"\n📁 E2E latency report saved: {e2e_path}")
            except Exception as exc:
                logger.warning("[%s] Failed to save E2E report: %s", call_id, exc)
            try:
                stt_path = save_stt_report_from_call_dict(report)
                if stt_path:
                    print(f"\n📁 STT performance report saved: {stt_path}")
            except Exception as exc:
                logger.warning("[%s] Failed to save STT report: %s", call_id, exc)
        except Exception as exc:
            logger.warning("[%s] Failed to save call latency report: %s", call_id, exc)
        try:
            from agent.db_storage import _persist_feedback_to_db_sync
            _persist_feedback_to_db_sync(call_id, agreement_no)
        except Exception as e:
            print(f"❌ Session Flush Error: {e}")
        finally:
            feedback_sessions.pop(call_id, None)
            print(f"📋 Transcript summary:")
            prev_ts = None
            for idx, entry in enumerate(transcript_buffer):
                role_str, text, speaker_id = entry[0], entry[1], entry[2]
                ts = entry[3] if len(entry) > 3 else None
                if ts and prev_ts:
                    gap = (ts - prev_ts).total_seconds()
                    gap_str = f" (+{gap:.1f}s)" if gap >= 0.5 else ""
                else:
                    gap_str = ""
                ts_str = ts.strftime("%H:%M:%S") if ts else ""
                print(f"   {idx + 1}. [{role_str}] [{ts_str}{gap_str}] {text}")
                prev_ts = ts


# ── Helpers used by my_agent ──────────────────────────────────────────────────

def _update_call_status_in_bg(call_id: str) -> None:
    """Thread-safe DB status update — runs in executor to avoid blocking event loop."""
    from agent.db_storage import _update_call_status_sync
    try:
        _update_call_status_sync(call_id, "active")
    except Exception as exc:
        logger.error(f"[{call_id}] Failed to update call status: {exc}")


server = agents.WorkerOptions(
    agent_name="LTFS_SurveyAgent-Soma",
    entrypoint_fnc=my_agent,
    prewarm_fnc=prewarm,
    num_idle_processes=5,
    # ROOM type ensures the agent is optimized for the Jobs API flow
)

if __name__ == "__main__":
    agents.cli.run_app(server)
