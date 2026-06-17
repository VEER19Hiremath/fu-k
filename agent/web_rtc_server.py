import asyncio
import logging
import os
import random
import re
import sys
import time
from pathlib import Path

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
    metrics as lk_metrics,
    room_io,
)
# from livekit.agents.tts import StreamAdapter  # Priya + Hindi sentence streaming only
from livekit.plugins import google, noise_cancellation, sarvam, silero

# from agent.hindi_sentence_tokenizer import HindiSentenceTokenizer
from agent import latency_fillers
from agent.metrics import MetricsTracker
from agent.ws_transcribe_stt import WSTranscribeSTT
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
            if "FINISHREASON.STOP" in body_flat:
                logger.debug(
                    "Gemini empty stream with STOP (benign—often immediately after end_call); not treating as failure."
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


def _silero_min_silence_s() -> float:
    """Seconds of trailing silence before Silero considers speech ended. Env: SILERO_MIN_SILENCE_SECONDS or *_MS."""
    sec_raw = (os.getenv("SILERO_MIN_SILENCE_SECONDS") or "").strip()
    if sec_raw:
        try:
            return max(0.05, float(sec_raw))
        except ValueError:
            pass
    ms = _env_int("SILERO_MIN_SILENCE_MS", 600)
    return max(0.05, ms / 1000.0)


def _build_asr_stt() -> WSTranscribeSTT:
    """Custom WebSocket ASR (binary PCM in, JSON transcripts out). Env: ASR_API_URL, ASR_SAMPLE_RATE."""
    return WSTranscribeSTT(interim_results=True)


def _silence_prompt_seconds() -> float:
    return max(1.0, _env_float("SILENCE_PROMPT_SECONDS", 10.0))


def _silence_disconnect_seconds() -> float:
    return max(1.0, _env_float("SILENCE_DISCONNECT_SECONDS", 10.0))


def _silence_tts_idle_debounce_s() -> float:
    """Wait this long after the last assistant TTS chunk before counting user silence."""
    return max(0.3, _env_float("SILENCE_TTS_IDLE_DEBOUNCE_S", 5.0))


def _session_endpointing_delays() -> tuple[float, float]:
    """LiveKit AgentSession delays (seconds) before emitting end-of-turn. Env: AGENT_*_ENDPOINTING_DELAY_S."""
    min_s = max(0.0, _env_float("AGENT_MIN_ENDPOINTING_DELAY_S", 0.1))
    max_s = max(0.0, _env_float("AGENT_MAX_ENDPOINTING_DELAY_S", 0.4))
    if min_s > max_s:
        min_s, max_s = max_s, min_s
    return min_s, max_s


def _build_prewarm_llm() -> google.LLM:
    """Gemini LLM for worker prewarm — adjust latency vs quality via env (see GEMINI_*)."""
    model = (os.getenv("GEMINI_MODEL") or "gemini-2.5-flash").strip()
    temperature = float(os.getenv("GEMINI_TEMPERATURE", "0.1"))
    max_raw = (os.getenv("GEMINI_MAX_OUTPUT_TOKENS") or "").strip()

    kw: dict = {
        "model": model,
        "temperature": temperature,
        "thinking_config": types.ThinkingConfig(include_thoughts=False),
    }
    if max_raw.isdigit():
        kw["max_output_tokens"] = int(max_raw)

    tp = os.getenv("GEMINI_TOP_P", "").strip()
    if tp:
        kw["top_p"] = float(tp)
    tk = os.getenv("GEMINI_TOP_K", "").strip()
    if tk:
        kw["top_k"] = float(tk)

    return google.LLM(**kw)


def prewarm(proc: agents.JobProcess):
    print("PREWARMING MODELS...")
    vad_min_silence_s = _silero_min_silence_s()
    proc.userdata["vad"] = silero.VAD.load(min_silence_duration=vad_min_silence_s)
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

    # ── Step 0: Connect to the room FIRST ────────────────────────────────────
    # Must be called before accessing room properties (metadata, participants)
    # or registering event handlers that depend on a live room.
    # session.start() also calls connect() internally but only AFTER we've
    # already tried to read room.metadata / remote_participants below.
    logger.info(f"[{call_id}] Connecting to LiveKit room...")
    await ctx.connect()
    logger.info(f"[{call_id}] ✅ Connected to LiveKit room")

    # ── Step 1: Set up network-resilient disconnect tracking ─────────────────
    # Register ALL room lifecycle handlers here, BEFORE session.start() and
    # BEFORE session.say(), so we never miss events due to timing races.
    disconnect_event = asyncio.Event()

    @ctx.room.on("reconnecting")
    def on_reconnecting():
        logger.warning(f"[{call_id}] ⚠️ Network fluctuation — room reconnecting, staying alive...")

    @ctx.room.on("reconnected")
    def on_reconnected():
        logger.info(f"[{call_id}] ✅ Room reconnected — resuming call")

    @ctx.room.on("disconnected")
    def on_room_disconnect(reason=None):
        # Accept optional `reason` arg that LiveKit SDK passes with this event.
        # Previously this handler had no args, causing a silent TypeError that
        # left disconnect_event unset and the agent hanging forever.
        logger.info(f"[{call_id}] 🔴 Room disconnected (reason={reason})")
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
    if customer_name:
        feedback_sessions[call_id]["customer_name"] = customer_name

    print(f"\n🎯 SESSION START | Room: {call_id} | Agreement: {agreement_no}")

    # Set up end-call signal (moved here so _signal_hangup can reference it)
    call_end_signals[call_id] = asyncio.Event()

    # Event set when the SmartFlo bridge joins the room (customer answered)
    bridge_connected = asyncio.Event()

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
    )
    # The plugin pools WebSockets with a long max session lifetime. Sarvam may close a socket
    # after a session while the client still hands it out from the pool →
    # "Cannot write to closing transport" on the next synth. Force a fresh socket per session
    # until the plugin exposes this (see livekit/agents#5268). Optional override: seconds, or 0.
    _sarvam_pool_max_dur = (os.getenv("SARVAM_WS_POOL_MAX_DURATION_S") or "0").strip()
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

    min_endpoint_s, max_endpoint_s = _session_endpointing_delays()
    silero_s = _silero_min_silence_s()
    asr_url = (os.getenv("ASR_API_URL") or os.getenv("STT_WS_URL") or "").strip()
    logger.info(
        "[%s] EOU tuning — agent min/max_endpointing_delay=%.3fs/%.3fs, silero min_silence=%.3fs, asr=%s",
        call_id,
        min_endpoint_s,
        max_endpoint_s,
        silero_s,
        asr_url or "ASR_API_URL",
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

    session = AgentSession(
        turn_detection=MultilingualModel(),  # type: ignore[arg-type]
        min_endpointing_delay=min_endpoint_s,
        max_endpointing_delay=max_endpoint_s,
        stt=ctx.proc.userdata["stt"],
        llm=ctx.proc.userdata["llm"],
        tts=session_tts,
        vad=ctx.proc.userdata["vad"],
        preemptive_generation=True,
    )

    # ── User silence watchdog (arms only after assistant chat turns + TTS, not fillers) ──

    def _silence_note_user_final() -> None:
        sil_watch["generation"] += 1
        _silence_cancel_idle()

    def _silence_schedule_after_assistant_tts() -> None:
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
                await asyncio.sleep(_silence_tts_idle_debounce_s())
                if sil_watch["generation"] != gen_start:
                    return
                sil_watch["awaiting_assistant_tts"] = False

                await asyncio.sleep(_silence_prompt_seconds())
                if sil_watch["generation"] != gen_start:
                    return

                phrase = "क्या आप मुझे सुन पा रहे हैं?"
                buffer_transcript_turn(call_id=call_id, role="assistant", text=phrase)
                logger.info("[%s] 🔇 Silence prompt — asking if caller can hear", call_id)
                await session.say(phrase, allow_interruptions=True)
                if sil_watch["generation"] != gen_start:
                    return

                gen_after_prompt = sil_watch["generation"]
                await asyncio.sleep(_silence_disconnect_seconds())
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
                        await shutdown()
                    else:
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
            _silence_note_user_final()
            _maybe_play_latency_filler(ev.transcript or "")

    @session.on("error")
    def on_session_error(err):
        logger.error(f"[{call_id}] ❌ Session Error: {err}")

    transcript_buffer = []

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

    @session.on("metrics_collected")
    def on_metrics_collected(ev: MetricsCollectedEvent):
        tracker.on_metrics(ev)
        if isinstance(ev.metrics, lk_metrics.TTSMetrics):
            _silence_schedule_after_assistant_tts()

    # ── Step 3: Register participant_connected BEFORE session.start() ─────────
    # If the customer answers while the greeting TTS is playing, this event fires
    # concurrently. Registering it early ensures we never miss it.
    @ctx.room.on("participant_connected")
    def on_participant_connected(participant_details):
        participant_identity = str(participant_details.identity or "")
        logger.info(
            f"[{call_id}] 📞 Participant connected: {participant_identity} (kind={participant_details.kind})")
        bridge_connected.set()  # Unblock greeting — customer is now on the line
        import threading
        threading.Thread(target=_update_call_status_in_bg, args=(call_id,), daemon=True).start()
        if call_id in feedback_sessions:
            feedback_sessions[call_id]["call_answered"] = True
            # Smartflow participant identity format:
            #   smartflo-caller-<callSid>
            # Keep this ID for downstream persistence (customer_feedback.conversation_id).
            prefix = "smartflo-caller-"
            if participant_identity.startswith(prefix):
                feedback_sessions[call_id]["smartflow_call_id"] = participant_identity[len(prefix):]

    # Handle race: bridge may have joined before the handler was registered
    if ctx.room.remote_participants:
        bridge_connected.set()

    try:
        # ── Step 4: Start session ──────────────────────────────────────────────
        # session.start() internally calls ctx.connect() which is now a no-op
        # since we already connected above. The room is fully live here.
        await session.start(
            room=ctx.room,
            agent=SurveyAssistant(call_id=call_id, customer_name=customer_name, agreement_no=agreement_no,
                                  on_end_call=_signal_hangup),
            room_options=room_io.RoomOptions(
                audio_input=room_io.AudioInputOptions(
                    noise_cancellation=lambda params: (
                        noise_cancellation.BVCTelephony()
                        if params.participant.kind == rtc.ParticipantKind.PARTICIPANT_KIND_SIP
                        else noise_cancellation.BVC()
                    ),
                ),
            ),
        )
        logger.info(f"[{call_id}] ✅ AgentSession started, waiting for SmartFlo bridge...")

        # ── Wait for the SmartFlo bridge (customer answered the phone) ─────────
        # The bridge joins the LiveKit room only AFTER the customer picks up.
        # Saying the greeting before the bridge is present means the customer
        # hears nothing. We block here until the audio path is live.
        try:
            await asyncio.wait_for(bridge_connected.wait(), timeout=120.0)
            logger.info(f"[{call_id}] ✅ Bridge connected — warming up audio path")
            # Short pause for the audio pipeline (track subscription → μ-law forwarding)
            # to fully establish before we start TTS. Without this the customer
            # misses the first ~0.5 s of the greeting.
            await asyncio.sleep(0.15)
        except asyncio.TimeoutError:
            logger.warning(f"[{call_id}] ⚠️ SmartFlo bridge never connected within 120s — aborting")
            return

        name_part = customer_name if customer_name else "आप"
        greeting_text = (
            f"नमस्ते, मैं एल एंड टी फाइनेंस की तरफ़ से बात कर रही हूँ। "
            f"यह कॉल आपके पेमेंट अनुभव को जानने के लिए है। "
            f"क्या मेरी बात {name_part} से हो रही है?"
        )

        buffer_transcript_turn(call_id=call_id, role="assistant", text=greeting_text)
        logger.info(f"[{call_id}] 🎙️ Playing greeting for {customer_name}")
        try:
            await asyncio.wait_for(session.say(greeting_text, allow_interruptions=True), timeout=30.0)
        except Exception as e:
            logger.warning(f"[{call_id}] Greeting say() error: {e}")

        if call_id in feedback_sessions:
            feedback_sessions[call_id]["greeting_finished"] = True

        # ── Step 5: Set up end-call signal and wait for room disconnect ────────
        # call_end_signals[call_id] was already created before session.start().
        # _signal_hangup() (passed to SurveyAssistant) will set it when end_call()
        # is invoked by the LLM, unblocking the task below to publish hangup.
        async def _wait_and_signal_hangup():
            await call_end_signals[call_id].wait()
            await asyncio.sleep(8.0)
            try:
                import json as _j
                hangup_msg = _j.dumps({"action": "hangup"}).encode("utf-8")
                await ctx.room.local_participant.publish_data(hangup_msg, reliable=True)
            except Exception:
                pass

        asyncio.create_task(_wait_and_signal_hangup())

        # When EndCallTool triggers session.shutdown(), session emits "close".
        # Unblock so we proceed to cleanup.
        def on_session_close(ev):
            disconnect_event.set()

        session.once("close", on_session_close)

        # disconnect_event was registered at the TOP of this function, before
        # session.start(), so we can never miss the event.
        logger.info(f"[{call_id}] Waiting for room disconnect...")
        await disconnect_event.wait()

    finally:
        _silence_cancel_idle()
        call_end_signals.pop(call_id, None)
        _latency_filler_last_mono.pop(call_id, None)
        tracker.print_session_summary(call_id=call_id, agreement_no=agreement_no)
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
