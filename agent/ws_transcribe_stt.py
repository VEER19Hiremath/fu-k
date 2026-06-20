"""Streaming STT over a custom WebSocket endpoint (binary PCM in, JSON transcripts out)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Generic, Optional, TypeVar

import aiohttp

from livekit.agents.metrics import STTMetrics
from livekit.agents.metrics.base import Metadata

from agent.ws_transcript_utils import (
    WSTranscriptError,
    extract_transcript,
    is_digit_or_amount_fragment,
    is_spurious_transcript,
    is_unlikely_phone_turn,
    resolve_ws_url,
)
from livekit import rtc
from livekit.agents import (
    DEFAULT_API_CONNECT_OPTIONS,
    APIConnectionError,
    APIConnectOptions,
    APIStatusError,
    APITimeoutError,
    stt,
    utils,
)
from livekit.agents.types import NOT_GIVEN, NotGivenOr
from livekit.agents.utils import AudioBuffer, is_given

logger = logging.getLogger(__name__)

T = TypeVar("T")


@dataclass
class AsrLatencySample:
    """One measured ASR round-trip for a final transcript."""

    final_rtt_ms: float
    ttft_ms: Optional[float]
    utterance_ms: Optional[float]
    audio_duration_s: float
    text_chars: int
    merged_fragments: int = 1


@dataclass
class AsrSessionStats:
    """Aggregated ASR latency + filter counters for end-of-call reports."""

    samples: list[AsrLatencySample] = field(default_factory=list)
    dropped_spurious: int = 0
    dropped_short: int = 0
    suppressed_while_muted: int = 0

    def record_sample(self, sample: AsrLatencySample) -> None:
        self.samples.append(sample)

    def summary(self) -> dict[str, Any]:
        finals = [s.final_rtt_ms for s in self.samples if s.final_rtt_ms > 0]
        ttfts = [s.ttft_ms for s in self.samples if s.ttft_ms is not None and s.ttft_ms > 0]
        utterances = [s.utterance_ms for s in self.samples if s.utterance_ms is not None and s.utterance_ms > 0]
        return {
            "final_count": len(self.samples),
            "final_rtt_ms": {
                "min": round(min(finals), 1) if finals else None,
                "max": round(max(finals), 1) if finals else None,
                "avg": round(sum(finals) / len(finals), 1) if finals else None,
            },
            "ttft_ms": {
                "min": round(min(ttfts), 1) if ttfts else None,
                "max": round(max(ttfts), 1) if ttfts else None,
                "avg": round(sum(ttfts) / len(ttfts), 1) if ttfts else None,
            },
            "utterance_ms": {
                "min": round(min(utterances), 1) if utterances else None,
                "max": round(max(utterances), 1) if utterances else None,
                "avg": round(sum(utterances) / len(utterances), 1) if utterances else None,
            },
            "dropped_spurious": self.dropped_spurious,
            "dropped_short": self.dropped_short,
            "suppressed_while_muted": self.suppressed_while_muted,
            "samples": [
                {
                    "final_rtt_ms": s.final_rtt_ms,
                    "ttft_ms": s.ttft_ms,
                    "utterance_ms": s.utterance_ms,
                    "audio_duration_s": round(s.audio_duration_s, 3),
                    "text_chars": s.text_chars,
                    "merged_fragments": s.merged_fragments,
                }
                for s in self.samples
            ],
        }


class _PeriodicCollector(Generic[T]):
    def __init__(self, callback: Callable[[T], None], *, duration: float) -> None:
        self._duration = duration
        self._callback = callback
        self._last_flush_time = time.monotonic()
        self._total: Optional[T] = None

    def push(self, value: T) -> None:
        if self._total is None:
            self._total = value
        else:
            self._total += value  # type: ignore[operator]
        if time.monotonic() - self._last_flush_time >= self._duration:
            self.flush()

    def flush(self) -> None:
        if self._total is not None:
            self._callback(self._total)
            self._total = None
        self._last_flush_time = time.monotonic()


def _env_int(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _truthy(name: str, default: str = "0") -> bool:
    return (os.getenv(name, default) or "").strip().lower() in {"1", "true", "yes", "y", "on"}


@dataclass(frozen=True)
class WSTranscribeSTTOptions:
    url: str
    sample_rate: int
    num_channels: int
    language: str
    interim_results: bool
    start_message: str | None
    flush_message: str | None
    chunk_ms: int


def _extract_transcript(payload: Any) -> list[tuple[str, bool]]:
    try:
        return extract_transcript(payload)
    except WSTranscriptError as exc:
        raise APIStatusError(message=str(exc), status_code=500) from exc


class WSTranscribeSTT(stt.STT):
    """LiveKit STT adapter for ``ws://…/ws/transcribe`` style servers.

    Protocol:
    - Client → server: binary PCM16LE mono chunks.
    - Server → client: JSON transcript objects.
    """

    def __init__(
        self,
        *,
        url: str | None = None,
        sample_rate: int | None = None,
        num_channels: int = 1,
        language: str = "hi",
        interim_results: bool = True,
        start_message: str | None = None,
        flush_message: str | None = None,
        chunk_ms: int | None = None,
        http_session: aiohttp.ClientSession | None = None,
    ) -> None:
        super().__init__(
            capabilities=stt.STTCapabilities(
                streaming=True,
                interim_results=interim_results,
                diarization=False,
                offline_recognize=True,
            )
        )
        raw_url = (
            url
            or os.getenv("ASR_API_URL")
            or os.getenv("STT_WS_URL")
            or "ws://127.0.0.1:5074/ws/transcribe"
        ).strip()
        sr = int(
            sample_rate
            or _env_int("ASR_SAMPLE_RATE", _env_int("STT_WS_SAMPLE_RATE", 16000))
        )
        lang = (
            os.getenv("ASR_LANGUAGE") or os.getenv("STT_WS_LANGUAGE") or language or "hi"
        ).strip()
        start_env = (os.getenv("STT_WS_START_MESSAGE") or "").strip()
        flush_env = (os.getenv("STT_WS_FLUSH_MESSAGE") or "").strip()

        resolved_start = start_message
        if resolved_start is None and start_env:
            resolved_start = start_env

        resolved_flush = flush_message
        if resolved_flush is None and flush_env:
            resolved_flush = flush_env

        self._opts = WSTranscribeSTTOptions(
            url=resolve_ws_url(raw_url, sample_rate=sr, language=lang),
            sample_rate=sr,
            num_channels=num_channels,
            language=lang,
            interim_results=interim_results,
            start_message=resolved_start,
            flush_message=resolved_flush,
            chunk_ms=max(20, int(chunk_ms or _env_int("STT_WS_CHUNK_MS", 30))),
        )
        self._session = http_session
        self.asr_stats = AsrSessionStats()
        logger.info(
            "WSTranscribeSTT init: url=%s sample_rate=%s language=%s interim=%s",
            self._opts.url,
            self._opts.sample_rate,
            self._opts.language,
            self._opts.interim_results,
        )

    @property
    def model(self) -> str:
        return "ws-transcribe"

    @property
    def provider(self) -> str:
        return "WS-Transcribe"

    def _ensure_session(self) -> aiohttp.ClientSession:
        if not self._session:
            self._session = utils.http_context.http_session()
        return self._session

    async def _recognize_impl(
        self,
        buffer: AudioBuffer,
        *,
        language: NotGivenOr[str] = NOT_GIVEN,
        conn_options: APIConnectOptions = DEFAULT_API_CONNECT_OPTIONS,
    ) -> stt.SpeechEvent:
        lang = self._opts.language if not is_given(language) else str(language)
        pcm = rtc.combine_audio_frames(buffer).data.tobytes()
        transcripts: list[str] = []

        timeout = aiohttp.ClientTimeout(total=max(30.0, conn_options.timeout))
        session = self._ensure_session()
        try:
            async with session.ws_connect(self._opts.url, timeout=timeout) as ws:
                if self._opts.start_message:
                    await ws.send_str(self._opts.start_message)
                for i in range(0, len(pcm), self._opts.sample_rate * 2 // 5):
                    await ws.send_bytes(pcm[i : i + self._opts.sample_rate * 2 // 5])
                if self._opts.flush_message:
                    await ws.send_str(self._opts.flush_message)

                deadline = time.monotonic() + conn_options.timeout
                while time.monotonic() < deadline:
                    try:
                        msg = await ws.receive(timeout=1.0)
                    except asyncio.TimeoutError:
                        break
                    if msg.type != aiohttp.WSMsgType.TEXT:
                        continue
                    for text, is_final in _extract_transcript(json.loads(msg.data)):
                        if is_final:
                            transcripts.append(text)
        except asyncio.TimeoutError as e:
            raise APITimeoutError() from e
        except APIStatusError:
            raise
        except Exception as e:
            raise APIConnectionError(f"WS transcribe failed: {e}") from e

        final_text = " ".join(transcripts).strip()
        return stt.SpeechEvent(
            type=stt.SpeechEventType.FINAL_TRANSCRIPT,
            alternatives=[stt.SpeechData(language=lang, text=final_text)],
        )

    def stream(
        self,
        *,
        language: NotGivenOr[str] = NOT_GIVEN,
        conn_options: APIConnectOptions = DEFAULT_API_CONNECT_OPTIONS,
    ) -> "WSTranscribeSpeechStream":
        lang = self._opts.language if not is_given(language) else str(language)
        return WSTranscribeSpeechStream(stt=self, language=lang, conn_options=conn_options)

    async def aclose(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()


class WSTranscribeSpeechStream(stt.SpeechStream):
    def __init__(
        self,
        *,
        stt: WSTranscribeSTT,
        language: str,
        conn_options: APIConnectOptions,
    ) -> None:
        super().__init__(stt=stt, conn_options=conn_options, sample_rate=stt._opts.sample_rate)
        self._stt = stt
        self._language = language
        self._speaking = False
        self._request_id = utils.shortuuid()
        self._latest_interim: str = ""
        self._audio_duration_collector = _PeriodicCollector(
            callback=self._on_audio_duration_report,
            duration=5.0,
        )
        self._asr_first_audio_mono: float | None = None
        self._asr_last_audio_mono: float | None = None
        self._asr_first_transcript_mono: float | None = None
        self._asr_utterance_audio_s: float = 0.0
        self._asr_tracking_audio: bool = False
        self._asr_merged_fragments: int = 1

    def _asr_stats(self) -> AsrSessionStats:
        stt = self._stt
        if not hasattr(stt, "asr_stats"):
            stt.asr_stats = AsrSessionStats()
        return stt.asr_stats

    def _note_audio_sent(self, frame_duration_s: float) -> None:
        now = time.monotonic()
        if not self._asr_tracking_audio:
            self._asr_tracking_audio = True
            self._asr_first_audio_mono = now
            self._asr_first_transcript_mono = None
            self._asr_utterance_audio_s = 0.0
            self._asr_merged_fragments = 1
        self._asr_last_audio_mono = now
        self._asr_utterance_audio_s += frame_duration_s

    def _note_interim_transcript(self) -> None:
        if self._asr_first_transcript_mono is None:
            self._asr_first_transcript_mono = time.monotonic()

    def _reset_asr_utterance(self) -> None:
        self._asr_tracking_audio = False
        self._asr_first_audio_mono = None
        self._asr_last_audio_mono = None
        self._asr_first_transcript_mono = None
        self._asr_utterance_audio_s = 0.0
        self._asr_merged_fragments = 1

    def _emit_asr_metrics(self, text: str) -> None:
        """Emit LiveKit STTMetrics with measured ASR RTT (final transcript)."""
        now = time.monotonic()
        anchor = self._asr_last_audio_mono or self._asr_first_audio_mono
        final_rtt_ms = max(0.0, (now - anchor) * 1000.0) if anchor else 0.0
        ttft_ms: float | None = None
        if self._asr_first_transcript_mono is not None and self._asr_first_audio_mono is not None:
            ttft_ms = max(0.0, (self._asr_first_transcript_mono - self._asr_first_audio_mono) * 1000.0)
        utterance_ms: float | None = None
        if self._asr_first_audio_mono is not None:
            utterance_ms = max(0.0, (now - self._asr_first_audio_mono) * 1000.0)

        sample = AsrLatencySample(
            final_rtt_ms=round(final_rtt_ms, 1),
            ttft_ms=round(ttft_ms, 1) if ttft_ms is not None else None,
            utterance_ms=round(utterance_ms, 1) if utterance_ms is not None else None,
            audio_duration_s=self._asr_utterance_audio_s,
            text_chars=len(text or ""),
            merged_fragments=self._asr_merged_fragments,
        )
        self._asr_stats().record_sample(sample)

        try:
            self._stt.emit(
                "metrics_collected",
                STTMetrics(
                    request_id=self._request_id,
                    timestamp=time.time(),
                    duration=final_rtt_ms / 1000.0,
                    label=self._stt._label,
                    audio_duration=self._asr_utterance_audio_s,
                    streamed=True,
                    metadata=Metadata(
                        model_name=self._stt.model,
                        model_provider=self._stt.provider,
                    ),
                ),
            )
        except Exception as exc:
            logger.debug("Failed to emit ASR STTMetrics: %s", exc)

        logger.info(
            "ASR RTT: final=%.0fms ttft=%s utterance=%sms audio=%.2fs chars=%s",
            final_rtt_ms,
            f"{ttft_ms:.0f}ms" if ttft_ms is not None else "—",
            f"{utterance_ms:.0f}" if utterance_ms is not None else "—",
            self._asr_utterance_audio_s,
            len(text or ""),
        )
        self._reset_asr_utterance()

    def _on_audio_duration_report(self, duration: float) -> None:
        self._event_ch.send_nowait(
            stt.SpeechEvent(
                type=stt.SpeechEventType.RECOGNITION_USAGE,
                request_id=self._request_id,
                recognition_usage=stt.RecognitionUsage(audio_duration=duration),
            )
        )

    async def _run(self) -> None:
        opts = self._stt._opts
        samples_per_chunk = max(1, opts.sample_rate * opts.chunk_ms // 1000)
        audio_bstream = utils.audio.AudioByteStream(
            sample_rate=opts.sample_rate,
            num_channels=opts.num_channels,
            samples_per_channel=samples_per_chunk,
        )

        async def send_task(ws: aiohttp.ClientWebSocketResponse) -> None:
            try:
                if opts.start_message:
                    await ws.send_str(opts.start_message)

                async for data in self._input_ch:
                    frames: list[rtc.AudioFrame] = []
                    if isinstance(data, rtc.AudioFrame):
                        frames.extend(audio_bstream.write(data.data.tobytes()))
                    elif isinstance(data, self._FlushSentinel):
                        frames.extend(audio_bstream.flush())
                        if opts.flush_message:
                            await ws.send_str(opts.flush_message)
                        self._finalize_pending_interim()

                    for frame in frames:
                        self._audio_duration_collector.push(frame.duration)
                        self._note_audio_sent(frame.duration)
                        await ws.send_bytes(frame.data.tobytes())
            finally:
                self._audio_duration_collector.flush()
                await ws.close()

        async def recv_task(ws: aiohttp.ClientWebSocketResponse) -> None:
            while True:
                msg = await ws.receive()
                if msg.type in (
                    aiohttp.WSMsgType.CLOSED,
                    aiohttp.WSMsgType.CLOSE,
                    aiohttp.WSMsgType.CLOSING,
                ):
                    return
                if msg.type == aiohttp.WSMsgType.ERROR:
                    raise APIConnectionError(f"WS transcribe error: {ws.exception()}")
                if msg.type != aiohttp.WSMsgType.TEXT:
                    if _truthy("STT_WS_LOG_BINARY", "0"):
                        logger.debug("WS transcribe non-text frame type=%s", msg.type)
                    continue

                raw = msg.data
                if _truthy("STT_WS_LOG_RAW", "0"):
                    logger.info("WS transcribe recv: %s", str(raw)[:500])

                try:
                    payload = json.loads(raw)
                except json.JSONDecodeError:
                    text = str(raw).strip()
                    if text:
                        self._emit_transcript(text, True)
                    continue

                for text, is_final in _extract_transcript(payload):
                    self._emit_transcript(text, is_final)

        session = self._stt._ensure_session()
        timeout = aiohttp.ClientTimeout(total=max(60.0, self._conn_options.timeout))
        async with session.ws_connect(opts.url, timeout=timeout, heartbeat=20.0) as ws:
            await asyncio.gather(send_task(ws), recv_task(ws))

    def _finalize_pending_interim(self) -> None:
        """Promote the last interim to final when VAD flushes the STT buffer."""
        if not self._latest_interim or not self._stt._opts.interim_results:
            return
        text = self._latest_interim
        self._latest_interim = ""
        if is_spurious_transcript(text):
            return
        self._emit_final_text(text)

    def _emit_final_text(self, text: str) -> None:
        if not self._speaking:
            self._speaking = True
            self._event_ch.send_nowait(
                stt.SpeechEvent(
                    type=stt.SpeechEventType.START_OF_SPEECH,
                    request_id=self._request_id,
                )
            )
        self._emit_asr_metrics(text)
        self._event_ch.send_nowait(
            stt.SpeechEvent(
                type=stt.SpeechEventType.FINAL_TRANSCRIPT,
                request_id=self._request_id,
                alternatives=[stt.SpeechData(language=self._language, text=text)],
            )
        )
        if self._speaking:
            self._speaking = False
            self._event_ch.send_nowait(
                stt.SpeechEvent(
                    type=stt.SpeechEventType.END_OF_SPEECH,
                    request_id=self._request_id,
                )
            )

    def _emit_transcript(self, text: str, is_final: bool) -> None:
        if not text:
            return

        if is_spurious_transcript(text):
            self._asr_stats().dropped_spurious += 1
            logger.debug(
                "Dropped spurious STT (%s): %s",
                "final" if is_final else "interim",
                text[:80],
            )
            return

        if is_final or not self._stt._opts.interim_results:
            self._latest_interim = ""
            self._emit_final_text(text)
            return

        self._note_interim_transcript()
        self._latest_interim = text
        if not self._speaking:
            self._speaking = True
            self._event_ch.send_nowait(
                stt.SpeechEvent(
                    type=stt.SpeechEventType.START_OF_SPEECH,
                    request_id=self._request_id,
                )
            )
        self._event_ch.send_nowait(
            stt.SpeechEvent(
                type=stt.SpeechEventType.INTERIM_TRANSCRIPT,
                request_id=self._request_id,
                alternatives=[stt.SpeechData(language=self._language, text=text)],
            )
        )


class AgentAwareWSTranscribeSpeechStream(WSTranscribeSpeechStream):
    """STT stream that can ignore mic input while the agent is speaking (TTS echo)."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._merge_parts: list[str] = []
        self._merge_task: asyncio.Task | None = None

    def _merge_window_s(self) -> float:
        try:
            from agent.latency_config import stt_digit_merge_window_s

            return max(0.3, stt_digit_merge_window_s())
        except Exception:
            raw = (os.getenv("TELEPHONY_STT_MERGE_WINDOW_S") or "1.0").strip()
            try:
                return max(0.5, float(raw))
            except ValueError:
                return 1.0

    def _reject_short_finals(self) -> bool:
        return getattr(self._stt, "reject_short_finals", False)

    def _merge_digit_fragments(self) -> bool:
        return getattr(self._stt, "merge_digit_fragments", False)

    def _stt_suppressed(self) -> bool:
        stt = self._stt
        if getattr(stt, "suppress_input", False):
            return True
        return time.monotonic() < getattr(stt, "suppress_until", 0.0)

    def _cancel_merge_task(self) -> None:
        if self._merge_task and not self._merge_task.done():
            self._merge_task.cancel()
        self._merge_task = None

    def _flush_merge(self) -> None:
        self._cancel_merge_task()
        if not self._merge_parts:
            return
        combined = " ".join(self._merge_parts).strip()
        n_frag = len(self._merge_parts)
        self._merge_parts = []
        if combined:
            self._asr_merged_fragments = n_frag
            WSTranscribeSpeechStream._emit_transcript(self, combined, True)

    def _schedule_merge_flush(self) -> None:
        self._cancel_merge_task()

        async def _wait_and_flush() -> None:
            try:
                await asyncio.sleep(self._merge_window_s())
                self._flush_merge()
            except asyncio.CancelledError:
                pass

        self._merge_task = asyncio.create_task(_wait_and_flush())

    def _emit_transcript(self, text: str, is_final: bool) -> None:
        if self._stt_suppressed():
            self._asr_stats().suppressed_while_muted += 1
            return
        if not is_final:
            super()._emit_transcript(text, is_final)
            return

        cleaned = (text or "").strip()
        if not cleaned:
            return

        if self._reject_short_finals() and is_unlikely_phone_turn(cleaned):
            self._asr_stats().dropped_short += 1
            logger.debug("Dropped short phone STT (final): %s", cleaned[:80])
            return

        if self._merge_digit_fragments() and is_digit_or_amount_fragment(cleaned):
            self._merge_parts.append(cleaned)
            self._asr_merged_fragments = len(self._merge_parts)
            self._schedule_merge_flush()
            return

        if self._merge_parts:
            self._merge_parts.append(cleaned)
            self._asr_merged_fragments = len(self._merge_parts)
            self._flush_merge()
            return

        super()._emit_transcript(cleaned, True)


class AgentAwareWSTranscribeSTT(WSTranscribeSTT):
    """Per-session STT with optional input suppression during agent TTS."""

    def __init__(
        self,
        *args,
        reject_short_finals: bool = False,
        merge_digit_fragments: bool = False,
        **kwargs,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.suppress_input = False
        self.suppress_until = 0.0
        self.reject_short_finals = reject_short_finals
        self.merge_digit_fragments = merge_digit_fragments
        self.asr_stats = AsrSessionStats()

    def latency_summary(self) -> dict[str, Any]:
        return self.asr_stats.summary()

    def stream(
        self,
        *,
        language: NotGivenOr[str] = NOT_GIVEN,
        conn_options: APIConnectOptions = DEFAULT_API_CONNECT_OPTIONS,
    ) -> AgentAwareWSTranscribeSpeechStream:
        lang = self._opts.language if not is_given(language) else str(language)
        return AgentAwareWSTranscribeSpeechStream(
            stt=self, language=lang, conn_options=conn_options
        )
