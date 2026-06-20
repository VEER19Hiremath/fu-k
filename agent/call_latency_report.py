"""Per-call latency report: milestones, pipeline breakdown, JSON + Markdown export."""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from agent.metrics import MetricsTracker

logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parent.parent


@dataclass
class SessionMilestones:
    """Wall-clock timestamps for major call phases (UTC)."""

    agent_connected_at: Optional[datetime] = None
    session_started_at: Optional[datetime] = None
    bridge_connected_at: Optional[datetime] = None
    greeting_started_at: Optional[datetime] = None
    greeting_ended_at: Optional[datetime] = None
    first_user_speech_at: Optional[datetime] = None
    session_ended_at: Optional[datetime] = None

    greeting_tts_ms: Optional[float] = None
    greeting_tts_ttfb_ms: Optional[float] = None
    greeting_audio_ms: Optional[float] = None
    greeting_echo_guard_ms: Optional[float] = None
    livekit_connect_ms: Optional[float] = None
    sarvam_prewarm_ms: Optional[float] = None
    livekit_reconnect_count: int = 0

    def mark(self, name: str) -> None:
        now = datetime.now(timezone.utc)
        setattr(self, f"{name}_at", now)

    def delta_ms(self, start: str, end: str) -> Optional[float]:
        a = getattr(self, f"{start}_at", None)
        b = getattr(self, f"{end}_at", None)
        if a and b:
            return max(0.0, (b - a).total_seconds() * 1000.0)
        return None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key in (
            "agent_connected_at",
            "session_started_at",
            "bridge_connected_at",
            "greeting_started_at",
            "greeting_ended_at",
            "first_user_speech_at",
            "session_ended_at",
        ):
            val = getattr(self, key, None)
            out[key] = val.isoformat() if val else None
        out["greeting_tts_ms"] = self.greeting_tts_ms
        out["greeting_tts_ttfb_ms"] = self.greeting_tts_ttfb_ms
        out["greeting_audio_ms"] = self.greeting_audio_ms
        out["greeting_echo_guard_ms"] = self.greeting_echo_guard_ms
        out["livekit_connect_ms"] = self.livekit_connect_ms
        out["sarvam_prewarm_ms"] = self.sarvam_prewarm_ms
        out["livekit_reconnect_count"] = self.livekit_reconnect_count
        return out


def _reports_dir() -> Path:
    raw = (os.getenv("CALL_LATENCY_REPORT_DIR") or "reports/calls").strip()
    path = Path(raw)
    if not path.is_absolute():
        path = _PROJECT_ROOT / path
    return path


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt else None


def _avg(values: list[float]) -> Optional[float]:
    return sum(values) / len(values) if values else None


def _build_phase_latencies(m: SessionMilestones) -> dict[str, Optional[float]]:
    return {
        "agent_to_bridge_ms": m.delta_ms("agent_connected", "bridge_connected"),
        "bridge_to_greeting_ms": m.delta_ms("bridge_connected", "greeting_started"),
        "greeting_synthesis_ms": m.greeting_tts_ms,
        "greeting_playback_ms": m.greeting_audio_ms,
        "greeting_echo_guard_ms": m.greeting_echo_guard_ms,
        "greeting_wall_ms": m.delta_ms("greeting_started", "greeting_ended"),
        "greeting_to_first_user_ms": m.delta_ms("greeting_ended", "first_user_speech"),
        "session_total_ms": m.delta_ms("agent_connected", "session_ended"),
        "livekit_connect_ms": m.livekit_connect_ms,
        "session_start_delay_ms": m.delta_ms("agent_connected", "session_started"),
        "sarvam_prewarm_ms": m.sarvam_prewarm_ms,
    }


def _build_latency_breakdown(
    tracker: MetricsTracker,
    milestones: SessionMilestones,
    *,
    is_console: bool,
    stt_stats: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Explain where latency comes from in the voice pipeline."""
    turns = [t for t in tracker.turns if t.has_data()]
    conversational = [t for t in turns if t.llm_ms is not None]

    eou_vals = [t.eou_ms for t in conversational if t.eou_ms is not None]
    llm_ttft_vals = [t.llm_ttft_ms for t in conversational if t.llm_ttft_ms is not None]
    llm_vals = [t.llm_ms for t in conversational if t.llm_ms is not None]
    tts_ttfb_vals = [t.tts_ttfb_ms for t in turns if t.tts_ttfb_ms is not None]
    tts_vals = [t.tts_ms for t in turns if t.tts_ms is not None]

    breakdown: list[dict[str, Any]] = []

    bridge_ms = milestones.delta_ms("agent_connected", "bridge_connected")
    if bridge_ms is not None:
        breakdown.append(
            {
                "component": "bridge_wait",
                "label": "Customer answer / bridge connect",
                "ms": round(bridge_ms, 1),
                "source": "SmartFlo bridge joins LiveKit after customer picks up",
                "tunable": "SMARTFLO_AGENT_DISPATCH_DELAY, outbound dial timing",
            }
        )

    if milestones.greeting_tts_ms is not None:
        breakdown.append(
            {
                "component": "greeting_tts",
                "label": "Greeting TTS synthesis",
                "ms": round(milestones.greeting_tts_ms, 1),
                "source": "Sarvam Bulbul v3 WebSocket",
                "tunable": "TELEPHONY_SARVAM_PACE, shorter greeting text",
            }
        )

    if milestones.greeting_audio_ms is not None:
        breakdown.append(
            {
                "component": "greeting_playback",
                "label": "Greeting audio playback",
                "ms": round(milestones.greeting_audio_ms, 1),
                "source": "TTS audio duration heard on phone line",
                "tunable": "Shorter greeting; higher SARVAM pace",
            }
        )

    if milestones.greeting_echo_guard_ms is not None and not is_console:
        breakdown.append(
            {
                "component": "greeting_echo_guard",
                "label": "Post-greeting STT mute (echo guard)",
                "ms": round(milestones.greeting_echo_guard_ms, 1),
                "source": "STT suppressed while greeting plays + tail",
                "tunable": "GREETING_POST_TTS_SUPPRESS_S",
            }
        )

    greet_to_user = milestones.delta_ms("greeting_ended", "first_user_speech")
    if greet_to_user is not None:
        breakdown.append(
            {
                "component": "user_response_wait",
                "label": "Wait until first user speech",
                "ms": round(greet_to_user, 1),
                "source": "Caller think time + echo guard + STT/EOU (not agent compute)",
                "tunable": "GREETING_POST_TTS_SUPPRESS_S, SILERO_MIN_SILENCE_MS",
            }
        )

    if eou_vals:
        breakdown.append(
            {
                "component": "eou",
                "label": "End-of-utterance delay",
                "ms": round(_avg(eou_vals) or 0, 1),
                "avg_per_turn": round(_avg(eou_vals) or 0, 1),
                "source": "Silero VAD silence + AgentSession endpointing",
                "tunable": "SILERO_MIN_SILENCE_MS, AGENT_*_ENDPOINTING_DELAY_S",
            }
        )

    if llm_ttft_vals:
        breakdown.append(
            {
                "component": "llm_ttft",
                "label": "LLM time to first token",
                "ms": round(_avg(llm_ttft_vals) or 0, 1),
                "avg_per_turn": round(_avg(llm_ttft_vals) or 0, 1),
                "source": f"Gemini ({os.getenv('GEMINI_MODEL', 'gemini-2.5-flash')})",
                "tunable": "GEMINI_MODEL, prompt size, PREEMPTIVE_GENERATION",
            }
        )

    if llm_vals:
        breakdown.append(
            {
                "component": "llm_total",
                "label": "LLM total generation",
                "ms": round(_avg(llm_vals) or 0, 1),
                "avg_per_turn": round(_avg(llm_vals) or 0, 1),
                "source": "Gemini completion streaming",
                "tunable": "GEMINI_MAX_OUTPUT_TOKENS, survey prompt size",
            }
        )

    if tts_ttfb_vals:
        breakdown.append(
            {
                "component": "tts_ttfb",
                "label": "TTS time to first byte",
                "ms": round(_avg(tts_ttfb_vals) or 0, 1),
                "avg_per_turn": round(_avg(tts_ttfb_vals) or 0, 1),
                "source": "Sarvam WebSocket connect + first audio chunk",
                "tunable": "SARVAM_WS_POOL_MAX_DURATION_S (keep WS warm)",
            }
        )

    if tts_vals:
        breakdown.append(
            {
                "component": "tts_total",
                "label": "TTS synthesis total",
                "ms": round(_avg(tts_vals) or 0, 1),
                "avg_per_turn": round(_avg(tts_vals) or 0, 1),
                "source": "Sarvam Bulbul v3",
                "tunable": "TELEPHONY_SARVAM_PACE, shorter agent replies",
            }
        )

    stt_perf = stt_stats or {}
    final_rtt = (stt_perf.get("final_rtt_ms") or {}) if isinstance(stt_perf, dict) else {}
    ttft = (stt_perf.get("ttft_ms") or {}) if isinstance(stt_perf, dict) else {}
    if final_rtt.get("avg") is not None:
        breakdown.append(
            {
                "component": "asr_final_rtt",
                "label": "ASR final RTT (last audio → final transcript)",
                "ms": final_rtt["avg"],
                "min_ms": final_rtt.get("min"),
                "max_ms": final_rtt.get("max"),
                "source": "Measured in ws_transcribe_stt.py per final transcript",
                "tunable": "ASR server, STT_WS_CHUNK_MS, network to ASR host",
            }
        )
    if ttft.get("avg") is not None:
        breakdown.append(
            {
                "component": "asr_ttft",
                "label": "ASR TTFT (first audio → first interim)",
                "ms": ttft["avg"],
                "min_ms": ttft.get("min"),
                "max_ms": ttft.get("max"),
                "source": "First partial transcript from ASR WebSocket",
                "tunable": "ASR server streaming latency",
            }
        )
    else:
        breakdown.append(
            {
                "component": "stt_reported",
                "label": "STT compute (reported)",
                "ms": 0.0,
                "source": "No ASR RTT samples — call may predate instrumentation",
                "tunable": "Restart agent after ws_transcribe_stt ASR RTT update",
            }
        )

    return breakdown


def _transcript_gaps(transcript_buffer: list) -> list[dict[str, Any]]:
    gaps: list[dict[str, Any]] = []
    prev_ts = None
    for entry in transcript_buffer:
        role = entry[0]
        text = entry[1]
        ts = entry[3] if len(entry) > 3 else None
        gap_s: Optional[float] = None
        if ts and prev_ts:
            gap_s = round((ts - prev_ts).total_seconds(), 2)
        gaps.append(
            {
                "role": role,
                "text": (text or "")[:200],
                "timestamp": _iso(ts),
                "gap_from_previous_s": gap_s,
            }
        )
        if ts:
            prev_ts = ts
    return gaps


def build_call_report(
    *,
    tracker: MetricsTracker,
    milestones: SessionMilestones,
    call_id: str,
    agreement_no: Optional[str],
    customer_name: Optional[str],
    customer_phone: Optional[str],
    is_console: bool,
    transcript_buffer: list,
    config: dict[str, Any],
    stt_stats: dict[str, Any] | None = None,
) -> dict[str, Any]:
    usage = tracker.usage_summary()
    turns = tracker.turns_with_data()
    conversational = [t for t in turns if t.llm_ms is not None]
    turn_latencies = [t.total_ms for t in turns if t.total_ms > 0]

    report: dict[str, Any] = {
        "call_id": call_id,
        "agreement_no": agreement_no,
        "customer_name": customer_name,
        "customer_phone": customer_phone,
        "session_mode": "console" if is_console else "telephony",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "milestones": milestones.to_dict(),
        "phase_latencies_ms": _build_phase_latencies(milestones),
        "turns": [t.to_dict() for t in turns],
        "conversational_turn_count": len(conversational),
        "usage": usage,
        "cost_estimate": tracker.cost_estimate(),
        "alerts": [a.to_dict() for a in tracker.alerts],
        "latency_statistics": {
            "turns_completed": len(turn_latencies),
            "min_ms": min(turn_latencies) if turn_latencies else None,
            "max_ms": max(turn_latencies) if turn_latencies else None,
            "avg_ms": round(_avg(turn_latencies), 1) if turn_latencies else None,
            "avg_conversational_pipeline_ms": round(
                _avg([t.total_ms for t in conversational if t.total_ms > 0]) or 0, 1
            )
            if conversational
            else None,
        },
        "latency_breakdown": _build_latency_breakdown(
            tracker, milestones, is_console=is_console, stt_stats=stt_stats
        ),
        "transcript": _transcript_gaps(transcript_buffer),
        "config": config,
        "stt_performance": stt_stats or {},
    }
    return report


def _format_markdown(report: dict[str, Any]) -> str:
    lines = [
        f"# Call Latency Report — {report.get('call_id')}",
        "",
        f"- **Agreement:** {report.get('agreement_no') or '—'}",
        f"- **Customer:** {report.get('customer_name') or '—'} ({report.get('customer_phone') or '—'})",
        f"- **Mode:** {report.get('session_mode')}",
        f"- **Generated:** {report.get('generated_at')}",
        "",
        "## Phase latencies (ms)",
        "",
    ]
    for key, val in (report.get("phase_latencies_ms") or {}).items():
        if val is not None:
            lines.append(f"- **{key}:** {val:.0f} ms")

    lines.extend(["", "## Pipeline breakdown", ""])
    for item in report.get("latency_breakdown") or []:
        ms = item.get("ms")
        ms_str = f"{ms:.0f} ms" if ms is not None else "—"
        lines.append(f"- **{item.get('label')}** ({ms_str}) — {item.get('source')}")
        if item.get("tunable"):
            lines.append(f"  - Tunable: `{item['tunable']}`")

    stats = report.get("latency_statistics") or {}
    lines.extend(
        [
            "",
            "## Turn latency statistics",
            "",
            f"- Turns: {stats.get('turns_completed', 0)}",
            f"- Min / Max / Avg: {stats.get('min_ms')} / {stats.get('max_ms')} / {stats.get('avg_ms')} ms",
            f"- Avg conversational pipeline: {stats.get('avg_conversational_pipeline_ms')} ms",
            "",
        ]
    )

    lines.append("## Per-turn metrics")
    lines.append("")
    for turn in report.get("turns") or []:
        lines.append(f"### Turn {turn.get('turn_id')}")
        for k, v in turn.items():
            if k != "turn_id" and v is not None:
                lines.append(f"- {k}: {v}")
        lines.append("")

    alerts = report.get("alerts") or []
    if alerts:
        lines.extend(["## Threshold alerts", ""])
        for a in alerts:
            lines.append(f"- {a.get('label')}: {a.get('actual_ms')} ms > {a.get('limit_ms')} ms")
        lines.append("")

    lines.extend(["## Transcript timeline", ""])
    for row in report.get("transcript") or []:
        gap = row.get("gap_from_previous_s")
        gap_s = f" (+{gap}s)" if gap is not None else ""
        lines.append(f"- [{row.get('role')}] {row.get('timestamp')}{gap_s}: {row.get('text')}")

    return "\n".join(lines) + "\n"


def save_call_report(report: dict[str, Any]) -> Optional[Path]:
    """Write JSON + Markdown report under reports/calls/{call_id}/."""
    call_id = (report.get("call_id") or "unknown").strip()
    if not call_id:
        logger.warning("Cannot save call report — missing call_id")
        return None

    out_dir = _reports_dir() / call_id
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.error("Failed to create report dir %s: %s", out_dir, exc)
        return None

    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    json_path = out_dir / f"{ts}.json"
    md_path = out_dir / f"{ts}.md"
    latest_json = out_dir / "latest.json"
    latest_md = out_dir / "latest.md"

    try:
        payload = json.dumps(report, indent=2, ensure_ascii=False, default=str)
        json_path.write_text(payload, encoding="utf-8")
        latest_json.write_text(payload, encoding="utf-8")
        md_path.write_text(_format_markdown(report), encoding="utf-8")
        latest_md.write_text(_format_markdown(report), encoding="utf-8")
        logger.info("[%s] Call latency report saved: %s", call_id, json_path)
        print(f"\n📁 Call latency report saved: {json_path}")
        return json_path
    except OSError as exc:
        logger.error("[%s] Failed to write call report: %s", call_id, exc)
        return None
