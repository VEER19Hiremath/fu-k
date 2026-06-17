"""Streaming STT over a custom WebSocket endpoint (binary PCM in, JSON transcripts out)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass
from typing import Any, Callable, Generic, Optional, TypeVar

import aiohttp

from agent.ws_transcript_utils import WSTranscriptError, extract_transcript, resolve_ws_url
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
            chunk_ms=max(20, int(chunk_ms or _env_int("STT_WS_CHUNK_MS", 50))),
        )
        self._session = http_session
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
        self._audio_duration_collector = _PeriodicCollector(
            callback=self._on_audio_duration_report,
            duration=5.0,
        )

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

                    for frame in frames:
                        self._audio_duration_collector.push(frame.duration)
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

    def _emit_transcript(self, text: str, is_final: bool) -> None:
        if not text:
            return

        if not self._speaking:
            self._speaking = True
            self._event_ch.send_nowait(
                stt.SpeechEvent(
                    type=stt.SpeechEventType.START_OF_SPEECH,
                    request_id=self._request_id,
                )
            )

        if is_final or not self._stt._opts.interim_results:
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
        else:
            self._event_ch.send_nowait(
                stt.SpeechEvent(
                    type=stt.SpeechEventType.INTERIM_TRANSCRIPT,
                    request_id=self._request_id,
                    alternatives=[stt.SpeechData(language=self._language, text=text)],
                )
            )
