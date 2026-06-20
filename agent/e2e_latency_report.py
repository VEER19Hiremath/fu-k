"""End-to-end latency report: telephony, LiveKit/WebRTC, ASR, VAD/EOU, LLM, TTS."""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from agent.metrics import MetricsTracker

logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _norm_latency_stats(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Normalize min/max/avg keys from ASR summary or MetricsTracker."""
    if not raw:
        return {"min_ms": None, "max_ms": None, "avg_ms": None, "samples": 0}
    if "avg_ms" in raw or "min_ms" in raw:
        return raw
    return {
        "min_ms": raw.get("min"),
        "max_ms": raw.get("max"),
        "avg_ms": raw.get("avg"),
        "samples": raw.get("samples", raw.get("count", 0)),
    }


def _reports_dir() -> Path:
    raw = (os.getenv("E2E_LATENCY_REPORT_DIR") or "reports/e2e").strip()
    path = Path(raw)
    if not path.is_absolute():
        path = _PROJECT_ROOT / path
    return path


def _fmt_ms(val: Optional[float]) -> str:
    if val is None:
        return "—"
    return f"{val:,.0f} ms"


def _stats_row(label: str, stats: dict[str, Any]) -> str:
    if not stats or stats.get("samples", 0) == 0:
        return f"| {label} | — | — | — | 0 |"
    return (
        f"| {label} | {_fmt_ms(stats.get('min_ms'))} | {_fmt_ms(stats.get('avg_ms'))} "
        f"| {_fmt_ms(stats.get('max_ms'))} | {stats.get('samples', 0)} |"
    )


def _build_telephony_section(
    *,
    is_console: bool,
    phase_latencies: dict[str, Any],
    milestones: dict[str, Any],
    config: dict[str, Any],
) -> dict[str, Any]:
    if is_console:
        return {
            "channel": "console",
            "note": "Browser WebRTC console — no SmartFlo PSTN bridge",
            "audio_path": "microphone → LiveKit → agent",
        }
    return {
        "channel": "telephony",
        "audio_path": "PSTN → SmartFlo → μ-law 8kHz WS → LiveKit bridge → agent",
        "smartflo": {
            "from_number": config.get("smartflo_from"),
            "bridge_wait_ms": phase_latencies.get("agent_to_bridge_ms"),
            "post_tts_suppress_s": config.get("post_tts_suppress_s"),
            "echo_guard_ms": phase_latencies.get("greeting_echo_guard_ms"),
        },
        "greeting": {
            "synthesis_ms": phase_latencies.get("greeting_synthesis_ms"),
            "playback_ms": phase_latencies.get("greeting_playback_ms"),
            "wall_ms": phase_latencies.get("greeting_wall_ms"),
            "to_first_user_ms": phase_latencies.get("greeting_to_first_user_ms"),
            "tts_ttfb_ms": milestones.get("greeting_tts_ttfb_ms"),
        },
        "setup_total_ms": phase_latencies.get("agent_to_bridge_ms"),
    }


def _build_livekit_webrtc_section(
    *,
    phase_latencies: dict[str, Any],
    milestones: dict[str, Any],
    config: dict[str, Any],
) -> dict[str, Any]:
    return {
        "livekit_url": config.get("livekit_url"),
        "connect_ms": milestones.get("livekit_connect_ms") or phase_latencies.get("livekit_connect_ms"),
        "session_start_delay_ms": phase_latencies.get("session_start_delay_ms"),
        "reconnect_count": milestones.get("livekit_reconnect_count", 0),
        "close_on_disconnect": config.get("close_on_disconnect"),
        "noise_cancellation": config.get("noise_cancellation"),
        "room_lifecycle": {
            "agent_connected_at": milestones.get("agent_connected_at"),
            "session_started_at": milestones.get("session_started_at"),
            "bridge_connected_at": milestones.get("bridge_connected_at"),
            "session_ended_at": milestones.get("session_ended_at"),
            "session_total_ms": phase_latencies.get("session_total_ms"),
        },
        "webrtc_note": (
            "Telephony uses LiveKit SFU with SmartFlo bridge publishing 8 kHz audio; "
            "console uses browser WebRTC (Opus). Agent-side connect time is measured at ctx.connect()."
        ),
    }


def _build_asr_section(stt_stats: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    final_rtt = _norm_latency_stats(stt_stats.get("final_rtt_ms"))
    ttft = _norm_latency_stats(stt_stats.get("ttft_ms"))
    utterance = _norm_latency_stats(stt_stats.get("utterance_ms"))
    return {
        "provider": "ws_transcribe",
        "api_url": config.get("asr_api_url") or config.get("asr_url"),
        "sample_rate_hz": config.get("asr_sample_rate"),
        "language": config.get("asr_language"),
        "final_rtt_ms": final_rtt,
        "first_partial_ttft_ms": ttft,
        "utterance_ms": utterance,
        "final_count": stt_stats.get("final_count"),
        "dropped_short": stt_stats.get("dropped_short"),
        "dropped_spurious": stt_stats.get("dropped_spurious"),
        "suppressed_while_muted": stt_stats.get("suppressed_while_muted"),
        "samples": stt_stats.get("samples"),
    }


def _build_vad_eou_section(config: dict[str, Any], module_stats: dict[str, Any]) -> dict[str, Any]:
    return {
        "vad": {
            "engine": "silero",
            "min_silence_s": config.get("silero_min_silence_s"),
            "telephony_min_silence_s": config.get("telephony_silero_min_silence_s"),
        },
        "endpointing": {
            "min_delay_s": config.get("min_endpointing_delay_s"),
            "max_delay_s": config.get("max_endpointing_delay_s"),
        },
        "eou_delay_ms": module_stats.get("eou"),
        "preemptive_generation": config.get("preemptive_generation"),
    }


def _build_llm_section(config: dict[str, Any], module_stats: dict[str, Any], usage: dict[str, Any]) -> dict[str, Any]:
    return {
        "model": config.get("gemini_model"),
        "temperature": config.get("gemini_temperature"),
        "max_output_tokens": config.get("gemini_max_output_tokens"),
        "compact_telephony_prompt": config.get("compact_telephony_prompt"),
        "ttft_ms": module_stats.get("llm_ttft"),
        "total_ms": module_stats.get("llm_total"),
        "tokens": {
            "prompt": usage.get("llm_prompt_tokens"),
            "completion": usage.get("llm_completion_tokens"),
            "total": usage.get("llm_total_tokens"),
        },
    }


def _build_tts_section(
    *,
    phase_latencies: dict[str, Any],
    milestones: dict[str, Any],
    config: dict[str, Any],
    module_stats: dict[str, Any],
    usage: dict[str, Any],
) -> dict[str, Any]:
    return {
        "provider": config.get("tts_provider"),
        "sarvam_prewarm_ms": milestones.get("sarvam_prewarm_ms") or phase_latencies.get("sarvam_prewarm_ms"),
        "pace": config.get("sarvam_pace"),
        "min_buffer_ms": config.get("sarvam_min_buffer_ms"),
        "bitrate": config.get("sarvam_bitrate"),
        "greeting_tts_ms": milestones.get("greeting_tts_ms"),
        "greeting_ttfb_ms": milestones.get("greeting_tts_ttfb_ms"),
        "greeting_audio_ms": milestones.get("greeting_audio_ms"),
        "ttfb_ms": module_stats.get("tts_ttfb"),
        "total_ms": module_stats.get("tts_total"),
        "characters": usage.get("tts_characters"),
        "audio_duration_s": usage.get("tts_audio_duration_s"),
    }


def _build_e2e_pipeline_section(module_stats: dict[str, Any], latency_stats: dict[str, Any]) -> dict[str, Any]:
    eou = module_stats.get("eou", {})
    llm_ttft = module_stats.get("llm_ttft", {})
    llm = module_stats.get("llm_total", {})
    tts_ttfb = module_stats.get("tts_ttfb", {})
    tts = module_stats.get("tts_total", {})
    stt = module_stats.get("stt_rtt", {})
    pipeline = module_stats.get("conversational_pipeline", {})

    def _avg(d: dict) -> Optional[float]:
        return d.get("avg_ms") if d else None

    components = {
        "asr_rtt": _avg(stt),
        "eou_vad": _avg(eou),
        "llm_ttft": _avg(llm_ttft),
        "llm_total": _avg(llm),
        "tts_ttfb": _avg(tts_ttfb),
        "tts_total": _avg(tts),
    }
    sum_avg = sum(v for v in components.values() if v is not None)

    return {
        "formula": "user_stops_speaking → EOU → (ASR final) → LLM → TTS → playback",
        "typical_components_avg_ms": components,
        "sum_of_component_avgs_ms": round(sum_avg, 1) if sum_avg else None,
        "measured_pipeline_avg_ms": pipeline.get("avg_ms"),
        "measured_pipeline_min_ms": pipeline.get("min_ms"),
        "measured_pipeline_max_ms": pipeline.get("max_ms"),
        "turn_total_avg_ms": latency_stats.get("avg_ms"),
        "note": (
            "Measured pipeline = STT+EOU+LLM+TTS per conversational turn from LiveKit metrics. "
            "ASR RTT is WebSocket round-trip on final transcript (see stt_performance)."
        ),
    }


def build_e2e_report(
    *,
    tracker: MetricsTracker,
    call_report: dict[str, Any],
) -> dict[str, Any]:
    """Build structured E2E latency report from an existing call report + tracker."""
    is_console = call_report.get("session_mode") == "console"
    milestones = call_report.get("milestones") or {}
    phase_latencies = call_report.get("phase_latencies_ms") or {}
    config = call_report.get("config") or {}
    stt_stats = call_report.get("stt_performance") or {}
    usage = call_report.get("usage") or {}
    latency_stats = call_report.get("latency_statistics") or {}
    module_stats = tracker.summarize_latencies()

    stt_accuracy: dict[str, Any] = {}
    try:
        from agent.stt_performance_report import build_stt_report

        stt_full = build_stt_report(call_report)
        stt_accuracy = stt_full.get("accuracy_summary") or {}
    except Exception:
        pass

    telephony = _build_telephony_section(
        is_console=is_console,
        phase_latencies=phase_latencies,
        milestones=milestones,
        config=config,
    )
    livekit = _build_livekit_webrtc_section(
        phase_latencies=phase_latencies,
        milestones=milestones,
        config=config,
    )
    asr = _build_asr_section(stt_stats, config)
    asr["accuracy"] = stt_accuracy
    vad_eou = _build_vad_eou_section(config, module_stats)
    llm = _build_llm_section(config, module_stats, usage)
    tts = _build_tts_section(
        phase_latencies=phase_latencies,
        milestones=milestones,
        config=config,
        module_stats=module_stats,
        usage=usage,
    )
    e2e_pipeline = _build_e2e_pipeline_section(module_stats, latency_stats)

    executive = {
        "session_mode": call_report.get("session_mode"),
        "call_duration_ms": phase_latencies.get("session_total_ms"),
        "conversational_turns": call_report.get("conversational_turn_count"),
        "avg_response_ms": latency_stats.get("avg_conversational_pipeline_ms"),
        "livekit_connect_ms": livekit.get("connect_ms"),
        "bridge_wait_ms": telephony.get("setup_total_ms") if not is_console else None,
        "avg_llm_ttft_ms": (module_stats.get("llm_ttft") or {}).get("avg_ms"),
        "avg_tts_total_ms": (module_stats.get("tts_total") or {}).get("avg_ms"),
        "avg_eou_ms": (module_stats.get("eou") or {}).get("avg_ms"),
        "asr_final_rtt_avg_ms": (asr.get("final_rtt_ms") or {}).get("avg_ms"),
        "alert_count": len(call_report.get("alerts") or []),
    }

    return {
        "report_type": "e2e_latency",
        "call_id": call_report.get("call_id"),
        "agreement_no": call_report.get("agreement_no"),
        "customer_name": call_report.get("customer_name"),
        "customer_phone": call_report.get("customer_phone"),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "executive_summary": executive,
        "telephony": telephony,
        "livekit_webrtc": livekit,
        "asr_stt": asr,
        "vad_eou": vad_eou,
        "llm": llm,
        "tts": tts,
        "e2e_conversational_pipeline": e2e_pipeline,
        "module_latency_stats": module_stats,
        "per_turn": call_report.get("turns") or [],
        "latency_breakdown": call_report.get("latency_breakdown") or [],
        "alerts": call_report.get("alerts") or [],
        "usage": usage,
        "cost_estimate": call_report.get("cost_estimate") or {},
        "config": config,
        "architecture": {
            "stack": [
                "SmartFlo PSTN (telephony only)",
                "SmartfloLiveKitBridge (8 kHz μ-law ↔ LiveKit)",
                "LiveKit Room / WebRTC SFU",
                "LiveKit Agents session (VAD + endpointing)",
                "WS ASR (ws_transcribe)",
                "Gemini LLM",
                "Sarvam TTS",
            ],
        },
    }


def format_e2e_markdown(report: dict[str, Any]) -> str:
    cid = report.get("call_id", "unknown")
    ex = report.get("executive_summary") or {}
    lines = [
        f"# End-to-End Latency Report — `{cid}`",
        "",
        f"**Generated:** {report.get('generated_at', '')}  ",
        f"**Mode:** {ex.get('session_mode', '—')}  ",
        f"**Customer:** {report.get('customer_name') or '—'} ({report.get('customer_phone') or '—'})  ",
        f"**Agreement:** {report.get('agreement_no') or '—'}",
        "",
        "## Executive summary",
        "",
        "| Metric | Value |",
        "|--------|-------|",
        f"| Call duration | {_fmt_ms(ex.get('call_duration_ms'))} |",
        f"| Conversational turns | {ex.get('conversational_turns', '—')} |",
        f"| Avg response (pipeline) | {_fmt_ms(ex.get('avg_response_ms'))} |",
        f"| LiveKit connect | {_fmt_ms(ex.get('livekit_connect_ms'))} |",
        f"| Bridge wait (telephony) | {_fmt_ms(ex.get('bridge_wait_ms'))} |",
        f"| Avg LLM TTFT | {_fmt_ms(ex.get('avg_llm_ttft_ms'))} |",
        f"| Avg TTS total | {_fmt_ms(ex.get('avg_tts_total_ms'))} |",
        f"| Avg EOU / VAD | {_fmt_ms(ex.get('avg_eou_ms'))} |",
        f"| Avg ASR final RTT | {_fmt_ms(ex.get('asr_final_rtt_avg_ms'))} |",
        f"| Threshold alerts | {ex.get('alert_count', 0)} |",
        "",
        "## Architecture",
        "",
        "```",
        "PSTN → SmartFlo → Bridge (8kHz) → LiveKit → Agent",
        "                                      ├─ Silero VAD / EOU",
        "                                      ├─ WS ASR (streaming)",
        "                                      ├─ Gemini LLM",
        "                                      └─ Sarvam TTS → playback",
        "```",
        "",
    ]

    # Telephony
    tel = report.get("telephony") or {}
    lines.append("## Telephony & SmartFlo")
    lines.append("")
    if tel.get("channel") == "console":
        lines.append(f"*{tel.get('note')}*")
    else:
        sf = tel.get("smartflo") or {}
        gr = tel.get("greeting") or {}
        lines.extend(
            [
                f"**Path:** {tel.get('audio_path', '')}",
                "",
                "| Phase | Latency |",
                "|-------|---------|",
                f"| Bridge wait | {_fmt_ms(sf.get('bridge_wait_ms'))} |",
                f"| Greeting synthesis | {_fmt_ms(gr.get('synthesis_ms'))} |",
                f"| Greeting playback | {_fmt_ms(gr.get('playback_ms'))} |",
                f"| Echo guard after greeting | {_fmt_ms(sf.get('echo_guard_ms'))} |",
                f"| Greeting → first user speech | {_fmt_ms(gr.get('to_first_user_ms'))} |",
            ]
        )
    lines.append("")

    # LiveKit
    lk = report.get("livekit_webrtc") or {}
    lines.extend(
        [
            "## LiveKit & WebRTC",
            "",
            "| Metric | Value |",
            "|--------|-------|",
            f"| LiveKit URL | `{lk.get('livekit_url') or '—'}` |",
            f"| Room connect | {_fmt_ms(lk.get('connect_ms'))} |",
            f"| Session start delay | {_fmt_ms(lk.get('session_start_delay_ms'))} |",
            f"| Reconnects | {lk.get('reconnect_count', 0)} |",
            f"| Noise cancellation | {lk.get('noise_cancellation') or '—'} |",
            f"| Session total | {_fmt_ms((lk.get('room_lifecycle') or {}).get('session_total_ms'))} |",
            "",
            f"*{lk.get('webrtc_note', '')}*",
            "",
        ]
    )

    # Module latency table
    mod = report.get("module_latency_stats") or {}
    lines.extend(
        [
            "## Module latency (per turn)",
            "",
            "| Module | Min | Avg | Max | Samples |",
            "|--------|-----|-----|-----|---------|",
            _stats_row("ASR final RTT", mod.get("stt_rtt") or {}),
            _stats_row("EOU / VAD", mod.get("eou") or {}),
            _stats_row("LLM TTFT", mod.get("llm_ttft") or {}),
            _stats_row("LLM total", mod.get("llm_total") or {}),
            _stats_row("TTS TTFB", mod.get("tts_ttfb") or {}),
            _stats_row("TTS total", mod.get("tts_total") or {}),
            _stats_row("E2E pipeline (conv.)", mod.get("conversational_pipeline") or {}),
            "",
        ]
    )

    # ASR detail
    asr = report.get("asr_stt") or {}
    fr = asr.get("final_rtt_ms") or {}
    lines.extend(
        [
            "## ASR / STT",
            "",
            f"**API:** `{asr.get('api_url') or '—'}` @ {asr.get('sample_rate_hz') or '—'} Hz ({asr.get('language') or '—'})",
            "",
            "| ASR metric | Min | Avg | Max |",
            "|------------|-----|-----|-----|",
            f"| Final RTT | {_fmt_ms(fr.get('min_ms'))} | {_fmt_ms(fr.get('avg_ms'))} | {_fmt_ms(fr.get('max_ms'))} |",
            "",
            f"- Finals: {asr.get('final_count') or 0} | "
            f"Dropped (short/spurious/muted): {asr.get('dropped_short') or 0}/"
            f"{asr.get('dropped_spurious') or 0}/{asr.get('suppressed_while_muted') or 0}",
            "",
        ]
    )
    acc = asr.get("accuracy") or {}
    if acc:
        usable = (acc.get("good") or 0) + (acc.get("acceptable") or 0)
        lines.append(
            f"- STT usability (heuristic): {acc.get('usable_rate_pct', acc.get('usable_pct', '—'))}% "
            f"({usable}/{acc.get('user_turns', '—')} turns) — "
            f"good={acc.get('good', 0)}, partial={acc.get('partial', 0)}, echo={acc.get('echo', 0)}"
        )
        lines.append("")

    # LLM
    llm = report.get("llm") or {}
    lt = llm.get("ttft_ms") or {}
    ltot = llm.get("total_ms") or {}
    tok = llm.get("tokens") or {}
    lines.extend(
        [
            "## LLM (Gemini)",
            "",
            f"**Model:** `{llm.get('model') or '—'}` | temp={llm.get('temperature', '—')} | "
            f"max_tokens={llm.get('max_output_tokens', '—')}",
            "",
            f"| TTFT avg | {_fmt_ms(lt.get('avg_ms'))} | Total avg | {_fmt_ms(ltot.get('avg_ms'))} |",
            f"| Tokens (prompt/completion/total) | {tok.get('prompt', '—')} / "
            f"{tok.get('completion', '—')} / {tok.get('total', '—')} |",
            "",
        ]
    )

    # TTS
    tts = report.get("tts") or {}
    tt = tts.get("total_ms") or {}
    tf = tts.get("ttfb_ms") or {}
    lines.extend(
        [
            "## TTS (Sarvam)",
            "",
            f"**Provider:** {tts.get('provider') or '—'} | pace={tts.get('pace', '—')} | "
            f"prewarm={_fmt_ms(tts.get('sarvam_prewarm_ms'))}",
            "",
            f"| TTFB avg | {_fmt_ms(tf.get('avg_ms'))} | Total avg | {_fmt_ms(tt.get('avg_ms'))} |",
            f"| Characters | {tts.get('characters', '—')} | Audio | {tts.get('audio_duration_s', '—')} s |",
            "",
        ]
    )

    # E2E pipeline
    pipe = report.get("e2e_conversational_pipeline") or {}
    comp = pipe.get("typical_components_avg_ms") or {}
    lines.extend(
        [
            "## End-to-end conversational pipeline",
            "",
            f"**Flow:** {pipe.get('formula', '')}",
            "",
            "| Component | Avg ms |",
            "|-----------|--------|",
        ]
    )
    for name, val in comp.items():
        lines.append(f"| {name} | {_fmt_ms(val)} |")
    lines.extend(
        [
            f"| **Sum of averages** | **{_fmt_ms(pipe.get('sum_of_component_avgs_ms'))}** |",
            f"| Measured pipeline avg | {_fmt_ms(pipe.get('measured_pipeline_avg_ms'))} |",
            "",
            f"*{pipe.get('note', '')}*",
            "",
        ]
    )

    # Per-turn table (conversational only)
    turns = [t for t in (report.get("per_turn") or []) if t.get("llm_ms") is not None]
    if turns:
        lines.extend(
            [
                "## Per-turn detail (conversational)",
                "",
                "| Turn | EOU | ASR | LLM TTFT | LLM | TTS TTFB | TTS | Total |",
                "|------|-----|-----|----------|-----|----------|-----|-------|",
            ]
        )
        for t in turns[:40]:
            lines.append(
                f"| {t.get('turn_id')} "
                f"| {_fmt_ms(t.get('eou_ms'))} "
                f"| {_fmt_ms(t.get('stt_ms'))} "
                f"| {_fmt_ms(t.get('llm_ttft_ms'))} "
                f"| {_fmt_ms(t.get('llm_ms'))} "
                f"| {_fmt_ms(t.get('tts_ttfb_ms'))} "
                f"| {_fmt_ms(t.get('tts_ms'))} "
                f"| {_fmt_ms(t.get('total_ms'))} |"
            )
        if len(turns) > 40:
            lines.append(f"\n*… {len(turns) - 40} more turns in JSON*")
        lines.append("")

    # Alerts
    alerts = report.get("alerts") or []
    if alerts:
        lines.extend(["## Threshold alerts", ""])
        for a in alerts:
            lines.append(f"- {a.get('label')}: {a.get('actual_ms')} ms (limit {a.get('limit_ms')} ms)")
        lines.append("")

    # Cost
    cost = report.get("cost_estimate") or {}
    if cost:
        lines.extend(
            [
                "## Cost estimate",
                "",
                f"LLM ${cost.get('llm_usd', 0):.4f} | STT ${cost.get('stt_usd', 0):.4f} | "
                f"TTS ${cost.get('tts_usd', 0):.4f} | **Total ${cost.get('total_usd', 0):.4f}** "
                f"(₹{cost.get('total_inr', 0):.2f})",
                "",
            ]
        )

    lines.append("---")
    lines.append("*Auto-generated by agent/e2e_latency_report.py*")
    return "\n".join(lines)


def _tracker_from_call_report(call_report: dict[str, Any]) -> MetricsTracker:
    """Rebuild MetricsTracker from saved call JSON (for offline report generation)."""
    from agent.metrics import TurnMetrics

    tracker = MetricsTracker(tts_provider=(call_report.get("config") or {}).get("tts_provider"))
    for row in call_report.get("turns") or []:
        turn = TurnMetrics(
            turn_id=int(row.get("turn_id") or 0),
            stt_ms=row.get("stt_ms"),
            stt_ttft_ms=row.get("stt_ttft_ms"),
            stt_audio_ms=row.get("stt_audio_ms"),
            eou_ms=row.get("eou_ms"),
            llm_ttft_ms=row.get("llm_ttft_ms"),
            llm_ms=row.get("llm_ms"),
            llm_tokens=row.get("llm_tokens"),
            tts_ttfb_ms=row.get("tts_ttfb_ms"),
            tts_ms=row.get("tts_ms"),
            tts_characters=row.get("tts_characters"),
        )
        tracker._turns[turn.turn_id] = turn
        tracker._current_turn_id = max(tracker._current_turn_id, turn.turn_id)
    return tracker


def save_e2e_latency_report_from_dict(call_report: dict[str, Any]) -> Optional[Path]:
    """Generate E2E report from an existing call latency JSON dict."""
    tracker = _tracker_from_call_report(call_report)
    return save_e2e_latency_report(tracker=tracker, call_report=call_report)


def save_e2e_latency_report(
    *,
    tracker: MetricsTracker,
    call_report: dict[str, Any],
) -> Optional[Path]:
    """Write E2E JSON + Markdown under reports/e2e/{call_id}/."""
    try:
        report = build_e2e_report(tracker=tracker, call_report=call_report)
        call_id = report.get("call_id") or "unknown"
        out_dir = _reports_dir() / call_id
        out_dir.mkdir(parents=True, exist_ok=True)

        json_path = out_dir / "latest.json"
        md_path = out_dir / "latest.md"
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        archive_json = out_dir / f"{ts}.json"

        json_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        archive_json.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        md_path.write_text(format_e2e_markdown(report), encoding="utf-8")

        logger.info("[%s] E2E latency report → %s", call_id, md_path)
        return md_path
    except Exception as exc:
        logger.warning("Failed to save E2E latency report: %s", exc, exc_info=True)
        return None
