"""
extractor.py

Pull rich metadata out of a SignalWire `post_conversation` webhook payload.

Purpose:
    The SDK posts a sizeable JSON document at the end of every call. The
    interesting fields (per-turn latencies, ASR confidence, SWAIG calls,
    token counts) are buried inside arrays. This module flattens them into
    a dict that maps directly onto the `calls` table columns.

Depends on:
    Standard library only (datetime, statistics).

Used by:
    main.py /webhooks/post-call when payload["action"] == "post_conversation".
    Falls back to the legacy simple-payload path otherwise (see is_post_conversation).

Why a separate module:
    Keeps webhook handling thin and lets the extractor be unit-tested in
    isolation by feeding in a captured payload. Mirrors P.I.E.'s
    backend/services/extractor.py architecture, ported to our schema.

Key conventions:
    SignalWire timestamps are microseconds since epoch (us). Convert with
    us_to_iso(). Latencies inside call_log entries are already in ms.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from statistics import mean as _mean
from typing import Any


def is_post_conversation(payload: dict[str, Any]) -> bool:
    """True if this looks like a SignalWire post_conversation webhook payload."""
    return isinstance(payload, dict) and payload.get("action") == "post_conversation"


def us_to_iso(us: int | float | None) -> str | None:
    """Convert a microsecond epoch timestamp to ISO 8601 UTC string."""
    if not us or us <= 0:
        return None
    return datetime.fromtimestamp(us / 1_000_000, tz=timezone.utc).isoformat()


def _us_to_sec(us: int | float) -> float:
    return round(us / 1_000_000, 3)


def _safe_mean(values: list[float]) -> float | None:
    values = [v for v in values if v is not None and v > 0]
    if not values:
        return None
    return _mean(values)


def _percentile(values: list[float], pct: int) -> float | None:
    """Linear-interpolation percentile; returns None for empty input."""
    cleaned = sorted(v for v in values if v is not None and v > 0)
    if not cleaned:
        return None
    k = (len(cleaned) - 1) * (pct / 100)
    f = int(k)
    c = f + 1
    if c >= len(cleaned):
        return cleaned[f]
    return cleaned[f] + (k - f) * (cleaned[c] - cleaned[f])


def _performance_rating(avg_latency_ms: float | None) -> str | None:
    """
    Bucket avg latency into a human-readable rating. Thresholds match P.I.E.
    so cross-tool comparisons stay apples-to-apples.
    """
    if avg_latency_ms is None:
        return None
    if avg_latency_ms < 1200:
        return "Excellent"
    if avg_latency_ms < 1800:
        return "Good"
    if avg_latency_ms < 2500:
        return "Fair"
    return "Needs Improvement"


def _infer_call_ended_by(payload: dict[str, Any]) -> str:
    """Look at session_end log entries to determine who hung up."""
    if payload.get("call_ended_by"):
        return str(payload["call_ended_by"])
    for entry in payload.get("call_log", []):
        if entry.get("role") == "system-log" and entry.get("action") == "session_end":
            meta = entry.get("metadata") or {}
            return str(meta.get("ended_by", "unknown"))
    return "unknown"


def _infer_call_end_us(payload: dict[str, Any]) -> int:
    """Find the call end timestamp from a session_end log entry if missing at top level."""
    for entry in payload.get("call_log", []):
        if (
            entry.get("role") == "system-log"
            and entry.get("action") == "session_end"
            and entry.get("timestamp")
        ):
            return int(entry["timestamp"])
    return 0


def _normalise_transcript(call_log: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    Reduce SignalWire's verbose call_log to the {role, text} shape the dashboard
    expects. Skips system-log entries since those are flow events, not speech.
    """
    out: list[dict[str, Any]] = []
    for entry in call_log:
        role = entry.get("role")
        if role in ("user", "assistant"):
            text = entry.get("content") or entry.get("text") or ""
            display_role = "Mikey" if role == "assistant" else "caller"
            out.append({"role": display_role, "text": text})
    return out


def _find_escalation_reason(swaig_log: list[dict[str, Any]]) -> str | None:
    """
    If the agent invoked escalate_to_dispatch, surface the reason argument.
    Mikey-specific (the rest of the extractor is generic).
    """
    for entry in swaig_log:
        if entry.get("command_name") != "escalate_to_dispatch":
            continue
        arg_raw = entry.get("command_arg")
        if not arg_raw:
            continue
        try:
            args = json.loads(arg_raw) if isinstance(arg_raw, str) else arg_raw
        except (TypeError, ValueError):
            continue
        if isinstance(args, dict) and args.get("reason"):
            return str(args["reason"])
    return None


def extract(payload: dict[str, Any]) -> dict[str, Any]:
    """
    Flatten a post_conversation payload into a dict matching the calls schema.

    Raises ValueError on missing required fields so the webhook can return 400.
    The full payload is returned under raw_payload so callers can store it
    verbatim and we can re-parse with a newer extractor without losing data.
    """
    if not isinstance(payload, dict):
        raise ValueError("payload must be a JSON object")
    if not payload.get("call_id"):
        raise ValueError("missing required field: call_id")
    if not payload.get("call_start_date"):
        raise ValueError("missing required field: call_start_date")

    call_log = payload.get("call_log") or []
    swaig_log = payload.get("swaig_log") or []
    swml_call = payload.get("SWMLCall") or {}
    swml_vars = payload.get("SWMLVars") or {}
    times = payload.get("times") or []
    post_prompt = payload.get("post_prompt_data") or {}

    # Mikey's post_prompt asks for JSON; the SDK exposes it under .parsed.
    parsed_summary: dict[str, Any] = {}
    if isinstance(post_prompt, dict):
        parsed_block = post_prompt.get("parsed")
        # parsed can be a list of attempts or a dict; the most recent is at index 0.
        if isinstance(parsed_block, list) and parsed_block:
            first = parsed_block[0]
            if isinstance(first, dict):
                parsed_summary = first
        elif isinstance(parsed_block, dict):
            parsed_summary = parsed_block

    # Timestamps (microseconds since epoch).
    call_start_us = int(payload["call_start_date"])
    call_answer_us = int(payload.get("call_answer_date") or 0)
    ai_start_us = int(payload.get("ai_start_date") or 0)
    ai_end_us = int(payload.get("ai_end_date") or 0)
    call_end_us = int(payload.get("call_end_date") or 0) or _infer_call_end_us(payload)

    if call_end_us:
        duration_seconds = _us_to_sec(call_end_us - call_start_us)
    elif ai_end_us:
        duration_seconds = _us_to_sec(ai_end_us - call_start_us)
    else:
        duration_seconds = None

    ai_session_duration_sec = (
        _us_to_sec(ai_end_us - ai_start_us) if (ai_end_us and ai_start_us) else None
    )

    # Turn count: alternating user/assistant.
    turn_count = 0
    last_role = None
    for entry in call_log:
        role = entry.get("role")
        if role in ("user", "assistant") and role != last_role:
            turn_count += 1
            last_role = role

    # Assistant-side latency.
    assistant_latencies = []
    for entry in call_log:
        if entry.get("role") != "assistant":
            continue
        latency = entry.get("audio_latency") or entry.get("utterance_latency") or entry.get("latency")
        if latency and latency > 0:
            assistant_latencies.append(latency)
    avg_latency_ms = _safe_mean(assistant_latencies)
    if avg_latency_ms is not None:
        avg_latency_ms = round(avg_latency_ms)

    # P95 latency from times[].answer_time (seconds), only counting turns that produced words.
    answer_times = [
        t["answer_time"]
        for t in times
        if t.get("answer_time") and t["answer_time"] > 0 and t.get("response_word_count", 0) > 0
    ]
    p95 = _percentile(answer_times, 95)
    p95_latency_ms = round(p95 * 1000) if p95 else None

    # User-side ASR confidence.
    confidences = [
        entry["confidence"]
        for entry in call_log
        if entry.get("role") == "user" and entry.get("confidence") is not None
    ]
    avg_asr_confidence = round(_mean(confidences), 4) if confidences else None

    barge_in_count = sum(
        entry.get("barge_count", 0) for entry in call_log if entry.get("role") == "user"
    )

    # Escalation reason: prefer Mikey's tool args (works even if the model did not
    # set escalation_reason in the post_prompt JSON).
    tool_escalation_reason = _find_escalation_reason(swaig_log)
    escalation_reason = (
        parsed_summary.get("escalation_reason")
        or payload.get("escalation_reason")
        or tool_escalation_reason
    )

    # action_taken inference: if the agent escalated via tool, that is authoritative
    # regardless of what the model wrote in the post_prompt summary.
    action_taken = parsed_summary.get("action_taken")
    if tool_escalation_reason and not action_taken:
        action_taken = "escalated"

    transcript = _normalise_transcript(call_log)

    return {
        # Map call_id to our call_sid (primary unique key).
        "call_sid": str(payload["call_id"]),
        # Identity
        "project_id": payload.get("project_id"),
        "space_id": payload.get("space_id"),
        "ai_session_id": payload.get("ai_session_id"),
        "conversation_id": payload.get("conversation_id"),
        "app_name": payload.get("app_name"),
        # Caller
        "caller_id_name": payload.get("caller_id_name"),
        "caller_id_number": payload.get("caller_id_number"),
        "from_number": swml_call.get("from") or payload.get("caller_id_number"),
        "to_number": swml_call.get("to"),
        "call_direction": swml_call.get("direction"),
        "call_type": swml_call.get("type"),
        "conversation_type": payload.get("conversation_type"),
        # Timestamps
        "started_at": us_to_iso(call_start_us),
        "ended_at": us_to_iso(call_end_us),
        "call_answer_ts": us_to_iso(call_answer_us),
        "ai_start_ts": us_to_iso(ai_start_us),
        "ai_end_ts": us_to_iso(ai_end_us),
        "duration_seconds": int(duration_seconds) if duration_seconds is not None else None,
        "ai_session_duration_sec": ai_session_duration_sec,
        # AI result + outcome
        "ai_result": swml_vars.get("ai_result"),
        "content_disposition": payload.get("content_disposition"),
        "call_ended_by": _infer_call_ended_by(payload),
        "hard_timeout": bool(payload.get("hard_timeout")),
        # Aggregate metrics
        "turn_count": turn_count,
        "swaig_call_count": len(swaig_log),
        "total_input_tokens": payload.get("total_input_tokens"),
        "total_output_tokens": payload.get("total_output_tokens"),
        "total_minutes": payload.get("total_minutes"),
        "avg_latency_ms": avg_latency_ms,
        "p95_latency_ms": p95_latency_ms,
        "avg_asr_confidence": avg_asr_confidence,
        "barge_in_count": barge_in_count,
        "performance_rating": _performance_rating(avg_latency_ms),
        # Mikey's domain-specific fields, sourced from post_prompt_data.parsed
        "classification": parsed_summary.get("classification"),
        "action_taken": action_taken,
        "language": parsed_summary.get("language"),
        "caller_intent": parsed_summary.get("caller_intent"),
        "key_facts": parsed_summary.get("key_facts") or [],
        "summary": parsed_summary.get("summary"),
        "escalation_reason": escalation_reason,
        # Transcript (normalised) + recording
        "full_transcript": transcript,
        "recording_url": (
            payload.get("recording_url")
            or swml_vars.get("record_call_url")
        ),
        # Provenance
        "swaig_log": swaig_log,
        "raw_payload": payload,
        "source": "webhook",
    }
