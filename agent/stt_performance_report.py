"""Generate STT latency, performance, and accuracy reports from call latency JSON."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _reports_dir() -> Path:
    raw = (os.getenv("STT_REPORT_DIR") or "reports/stt").strip()
    path = Path(raw)
    if not path.is_absolute():
        path = _PROJECT_ROOT / path
    return path


def _classify_user_transcript(text: str) -> tuple[str, str]:
    """Heuristic accuracy label for Hindi telephony ASR (no reference audio)."""
    t = (text or "").strip()
    if not t:
        return "empty", "No text"

  # Known-good short acks
    if t in {"हाँ", "हां", "जी", "अलो", "नहीं"}:
        return "good", "Short acknowledgment correctly captured"

    if any(c.isdigit() for c in t) and ("रूपे" in t or "रुप" in t or len(t) >= 8):
        return "good", "Amount or number with digits — usable"

    echo_markers = ("पाइपाइ", "पाइज", "प्राइज")
    if any(m in t for m in echo_markers):
        return "echo", "Likely TTS echo hallucination pattern"

    # Phone number / digit speech
    digit_words = ("नाइं", "डबल", "फूर", "फोर", "वान", "तोग", "तेने")
    if sum(1 for w in digit_words if w in t) >= 2 or (any(c.isdigit() for c in t) and len(t) < 25):
        return "partial", "Phone number / digit chunk — fragmented or romanized Hindi"

    name_garble = ("वीरेश", "नम्वता", "नादम", "एजंट", "अजंट")
    if any(m in t for m in name_garble):
        return "partial", "Name or agent reference — phonetic errors likely"

    online_markers = ("ऑनलाइन", "आउनलाइन", "अउन्लैंग", "ऑनलाइन")
    if any(m in t for m in online_markers):
        return "partial", "Payment mode — spelling variation"

    if len(t) >= 12 and t.count(" ") >= 2:
        return "acceptable", "Longer utterance — likely usable with LLM context"

    return "acceptable", "Brief phrase — context-dependent"


def build_stt_report(call_report: dict[str, Any]) -> dict[str, Any]:
    call_id = call_report.get("call_id") or "unknown"
    config = call_report.get("config") or {}
    usage = call_report.get("usage") or {}
    transcript = call_report.get("transcript") or []
    user_turns = [row for row in transcript if row.get("role") == "user"]

    classifications: list[dict[str, Any]] = []
    counts = {"good": 0, "acceptable": 0, "partial": 0, "echo": 0, "empty": 0}
    for row in user_turns:
        label, note = _classify_user_transcript(str(row.get("text") or ""))
        counts[label] = counts.get(label, 0) + 1
        classifications.append(
            {
                "text": row.get("text"),
                "timestamp": row.get("timestamp"),
                "gap_from_previous_s": row.get("gap_from_previous_s"),
                "accuracy_label": label,
                "note": note,
            }
        )

    total_user = len(user_turns)
    usable = counts["good"] + counts["acceptable"]
    accuracy_pct = round(100.0 * usable / total_user, 1) if total_user else 0.0

    eou_ms = None
    for item in call_report.get("latency_breakdown") or []:
        if item.get("component") == "eou":
            eou_ms = item.get("ms")

    stt_perf = call_report.get("stt_performance") or {}
    final_rtt = stt_perf.get("final_rtt_ms") or {}
    ttft = stt_perf.get("ttft_ms") or {}
    utterance = stt_perf.get("utterance_ms") or {}

    stt_audio_s = usage.get("stt_audio_duration_s")
    session_s = call_report.get("phase_latencies_ms", {}).get("session_total_ms")
    session_s = (session_s / 1000.0) if session_s else None
    stt_duty_pct = None
    if stt_audio_s and session_s and session_s > 0:
        stt_duty_pct = round(100.0 * float(stt_audio_s) / session_s, 1)

    return {
        "call_id": call_id,
        "agreement_no": call_report.get("agreement_no"),
        "customer_name": call_report.get("customer_name"),
        "customer_phone": call_report.get("customer_phone"),
        "session_mode": call_report.get("session_mode"),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source_report": call_report.get("generated_at"),
        "stt_stack": {
            "provider": "WS-Transcribe (custom ASR WebSocket)",
            "asr_url": config.get("asr_url") or os.getenv("ASR_API_URL"),
            "asr_sample_rate_hz": config.get("asr_sample_rate"),
            "language": os.getenv("ASR_LANGUAGE", "hi"),
            "telephony_bridge_rate_hz": 8000,
            "chunk_ms": int(os.getenv("STT_WS_CHUNK_MS", "30")),
            "interim_results": True,
            "adapter": "AgentAwareWSTranscribeSTT",
        },
        "latency": {
            "asr_final_rtt_ms": final_rtt,
            "asr_ttft_ms": ttft,
            "asr_utterance_ms": utterance,
            "asr_final_rtt_note": "Last audio chunk sent → final transcript (includes digit merge window if active)",
            "asr_ttft_note": "First audio in utterance → first interim partial from ASR",
            "asr_utterance_note": "First audio in utterance → final transcript",
            "avg_eou_after_speech_ms": eou_ms,
            "eou_note": "EOU is VAD silence + endpointing AFTER ASR returns text",
            "telephony_post_tts_suppress_s": config.get("stt_post_tts_suppress_s"),
            "greeting_echo_guard_ms": call_report.get("milestones", {}).get("greeting_echo_guard_ms"),
            "digit_merge_window_s": float(os.getenv("TELEPHONY_STT_MERGE_WINDOW_S", "1.0")),
            "metrics_audio_batch_interval_ms": 5000,
            "legacy_reported_stt_ms": 0,
        },
        "usage": {
            "stt_audio_duration_s": stt_audio_s,
            "stt_cost_usd": (call_report.get("cost_estimate") or {}).get("stt_usd"),
            "user_turns_transcribed": total_user,
            "stt_duty_cycle_pct": stt_duty_pct,
        },
        "accuracy_summary": {
            "user_turns": total_user,
            "good": counts["good"],
            "acceptable": counts["acceptable"],
            "partial": counts["partial"],
            "echo": counts["echo"],
            "usable_rate_pct": accuracy_pct,
            "note": "Heuristic labels from transcript text only (no reference audio)",
        },
        "user_transcripts": classifications,
        "filters_active": {
            "is_spurious_transcript": "Drops echo loops / repetition hallucinations",
            "reject_short_finals": "Off by default (TELEPHONY_REJECT_SHORT_STT=0)",
            "merge_digit_fragments": "On by default — adds up to merge window latency",
            "suppress_during_tts": "On for telephony — blocks mic during agent speech",
        },
        "filter_counts": {
            "dropped_spurious": stt_perf.get("dropped_spurious", 0),
            "dropped_short": stt_perf.get("dropped_short", 0),
            "suppressed_while_muted": stt_perf.get("suppressed_while_muted", 0),
        },
    }


def format_stt_report_markdown(report: dict[str, Any]) -> str:
    lines = [
        f"# STT Performance Report — `{report.get('call_id')}`",
        "",
        f"- **Customer:** {report.get('customer_name') or '—'} ({report.get('customer_phone') or '—'})",
        f"- **Mode:** {report.get('session_mode')}",
        f"- **Generated:** {report.get('generated_at')}",
        f"- **Source call report:** {report.get('source_report')}",
        "",
        "## 1. STT stack configuration",
        "",
        "| Setting | Value |",
        "|---------|-------|",
    ]
    for k, v in (report.get("stt_stack") or {}).items():
        lines.append(f"| {k} | {v} |")

    lat = report.get("latency") or {}
    final_rtt = lat.get("asr_final_rtt_ms") or {}
    ttft = lat.get("asr_ttft_ms") or {}
    utterance = lat.get("asr_utterance_ms") or {}
    lines.extend(["", "## 2. Latency & performance", "", "| Metric | Avg | Min | Max | Notes |", "|--------|-----|-----|-----|-------|"])
    rows = [
        ("ASR final RTT", final_rtt.get("avg"), final_rtt.get("min"), final_rtt.get("max"), lat.get("asr_final_rtt_note")),
        ("ASR TTFT", ttft.get("avg"), ttft.get("min"), ttft.get("max"), lat.get("asr_ttft_note")),
        ("ASR utterance", utterance.get("avg"), utterance.get("min"), utterance.get("max"), lat.get("asr_utterance_note")),
        ("EOU after speech", lat.get("avg_eou_after_speech_ms"), "—", "—", lat.get("eou_note")),
        ("Post-TTS STT mute", f"{lat.get('telephony_post_tts_suppress_s')} s", "—", "—", "Echo guard after agent speaks"),
        ("Greeting echo guard", lat.get("greeting_echo_guard_ms"), "—", "—", "STT fully suppressed"),
        ("Digit merge window", f"{lat.get('digit_merge_window_s')} s", "—", "—", "Extra wait when merging number chunks"),
        ("Metrics audio batch", f"{lat.get('metrics_audio_batch_interval_ms')} ms", "—", "—", "Usage reporting interval only"),
    ]
    for a, b, c, d, note in rows:
        b_s = f"{b}" if b is not None else "—"
        c_s = f"{c}" if c is not None else "—"
        d_s = f"{d}" if d is not None else "—"
        lines.append(f"| {a} | {b_s} | {c_s} | {d_s} | {note} |")

    filt = report.get("filter_counts") or {}
    lines.extend(
        [
            "",
            "### Filter counters",
            "",
            f"- Dropped spurious: **{filt.get('dropped_spurious', 0)}**",
            f"- Dropped short: **{filt.get('dropped_short', 0)}**",
            f"- Suppressed while muted: **{filt.get('suppressed_while_muted', 0)}**",
        ]
    )

    usage = report.get("usage") or {}
    lines.extend(
        [
            "",
            "## 3. Usage",
            "",
            f"- STT audio processed: **{usage.get('stt_audio_duration_s')} s**",
            f"- User turns in transcript: **{usage.get('user_turns_transcribed')}**",
            f"- STT duty cycle (audio / call): **{usage.get('stt_duty_cycle_pct')}%**",
            f"- Est. STT cost: **${usage.get('stt_cost_usd')}**",
            "",
        ]
    )

    acc = report.get("accuracy_summary") or {}
    lines.extend(
        [
            "## 4. Accuracy summary (heuristic)",
            "",
            "| Label | Count | Meaning |",
            "|-------|-------|---------|",
            f"| good | {acc.get('good')} | Clear, usable |",
            f"| acceptable | {acc.get('acceptable')} | Usable with LLM context |",
            f"| partial | {acc.get('partial')} | Names, numbers, or phonetic errors |",
            f"| echo | {acc.get('echo')} | TTS bleed / hallucination |",
            f"| **Usable rate** | **{acc.get('usable_rate_pct')}%** | good + acceptable / total |",
            "",
            f"_{acc.get('note')}_",
            "",
            "## 5. User transcript review",
            "",
            "| # | Transcript | Label | Gap (s) | Note |",
            "|---|------------|-------|---------|------|",
        ]
    )
    for i, row in enumerate(report.get("user_transcripts") or [], 1):
        text = (row.get("text") or "").replace("|", "\\|")[:60]
        gap = row.get("gap_from_previous_s")
        gap_s = f"{gap}" if gap is not None else "—"
        lines.append(
            f"| {i} | {text} | {row.get('accuracy_label')} | {gap_s} | {row.get('note')} |"
        )

    lines.extend(
        [
            "",
            "## 6. Observations",
            "",
            "1. **ASR final RTT** is measured from last audio chunk sent to ASR → final transcript received.",
            "2. **ASR TTFT** is first audio in utterance → first interim partial (when ASR sends partials).",
            "3. **EOU (~0.85–0.9 s)** adds after ASR final before the LLM turn is committed.",
            "4. **8 kHz phone → 16 kHz ASR** — SmartFlo bridge sends 8 kHz μ-law; agent resamples to 16 kHz.",
            "5. **Telephony echo** — spurious finals filtered; count in filter counters above.",
            "6. **Digit merge** — adds up to merge-window delay before final is emitted to the agent.",
            "",
            "## 7. Recommendations",
            "",
            "| Priority | Action |",
            "|----------|--------|",
            "| High | Review ASR final RTT avg in this report; target < 500 ms on telephony |",
            "| High | Keep `TELEPHONY_REJECT_SHORT_STT=0` so digit chunks are not dropped |",
            "| Medium | Tune `TELEPHONY_SILERO_MIN_SILENCE_MS=450` and `AGENT_MAX_ENDPOINTING_DELAY_S=0.55` |",
            "| Medium | Consider 8 kHz ASR if server supports it (`TELEPHONY_ASR_SAMPLE_RATE=8000`) |",
            "",
        ]
    )
    return "\n".join(lines)


def save_stt_report_from_call_json(call_json_path: Path) -> Path | None:
    try:
        call_report = json.loads(call_json_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None

    report = build_stt_report(call_report)
    out_dir = _reports_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    call_id = report.get("call_id") or "unknown"
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    json_path = out_dir / f"{call_id}_{ts}_stt.json"
    md_path = out_dir / f"{call_id}_STT_REPORT.md"
    latest_md = out_dir / f"{call_id}_latest_STT.md"

    payload = json.dumps(report, indent=2, ensure_ascii=False)
    md = format_stt_report_markdown(report)
    json_path.write_text(payload, encoding="utf-8")
    md_path.write_text(md, encoding="utf-8")
    latest_md.write_text(md, encoding="utf-8")
    return md_path


def save_stt_report_from_call_dict(call_report: dict[str, Any]) -> Path | None:
    call_id = (call_report.get("call_id") or "unknown").strip()
    out_dir = _reports_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    report = build_stt_report(call_report)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    md_path = out_dir / f"{call_id}_STT_REPORT.md"
    latest_md = out_dir / f"{call_id}_latest_STT.md"
    json_path = out_dir / f"{call_id}_{ts}_stt.json"
    json_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    md = format_stt_report_markdown(report)
    md_path.write_text(md, encoding="utf-8")
    latest_md.write_text(md, encoding="utf-8")
    return md_path
