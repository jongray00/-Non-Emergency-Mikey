"""
scripts/seed.py

Insert ~10 fabricated call records so the dashboard has reviewable data
without placing a single real call.

Mix:
    6 information_request, action_taken=answered (mix of EN and ES)
    2 service_request, action_taken=escalated, escalation_reason=caller_request
    2 emergency, action_taken=escalated, escalation_reason=emergency_detected
        (one structure fire, one medical)

Why fabricated calls:
    A reviewer reading this POC needs to see how real-world data flows render
    in the dashboard. Forcing them to place SignalWire calls just to populate
    the UI defeats the purpose of a study reference.

Run from project root:
    python scripts/seed.py
"""

from __future__ import annotations

import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

# Make the project root importable when run as `python scripts/seed.py`.
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, ROOT)

import db  # noqa: E402


def _now_minus(hours: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()


def _build_calls() -> list[dict]:
    calls: list[dict] = []

    # ------------------------------------------------------------------
    # Rich-metric demo rows: realistic latencies, tokens, swaig_log entries,
    # so the dashboard's perf badge / charts have something to render even
    # without a real SignalWire call. These flow through the same insert_call
    # path as production data, just constructed in code.
    # ------------------------------------------------------------------
    rich_emergency_swaig = [
        {
            "command_name": "search_knowledge",
            "command_arg": '{"query": "structure fire emergency procedures"}',
            "epoch_time": 1771500000,
            "native": False,
        },
        {
            "command_name": "escalate_to_dispatch",
            "command_arg": '{"reason": "emergency_detected", "summary": "Structure fire with possible occupants inside."}',
            "epoch_time": 1771500030,
            "native": False,
        },
    ]
    rich_info_swaig = [
        {
            "command_name": "search_knowledge",
            "command_arg": '{"query": "office hours and address"}',
            "epoch_time": 1771500200,
            "native": False,
        },
    ]

    # 6 information requests, answered.
    info_requests = [
        ("en-US", "Caller asked for office hours.", "Confirmed admin hours Mon-Fri 8 to 5.", [
            ("caller", "Hi, what time does the office open today?"),
            ("Mikey", "Hi, this is Mikey, the non-emergency assistant. The admin office is open Monday through Friday during standard business hours."),
            ("caller", "Great, thanks."),
            ("Mikey", "You are welcome. Is there anything else I can help with?"),
        ]),
        ("en-US", "Caller wanted the agency website.", "Provided website placeholder.", [
            ("caller", "Where can I find the records request form online?"),
            ("Mikey", "You can find it on the agency website at the records section."),
        ]),
        ("en-US", "Caller asked for the office address.", "Read out office address placeholder.", [
            ("caller", "What is the address for the records office?"),
            ("Mikey", "The office is at the address listed on our website."),
        ]),
        ("es-US", "Llamante preguntó por el horario.", "Confirmó horario administrativo.", [
            ("caller", "Hola, a qué hora abre la oficina?"),
            ("Mikey", "Hola, soy Mikey, el asistente para asuntos que no son emergencias. La oficina está abierta de lunes a viernes en horario laboral estándar."),
        ]),
        ("es-US", "Llamante pidió la dirección.", "Compartió dirección.", [
            ("caller", "Cuál es la dirección de la oficina?"),
            ("Mikey", "La dirección está publicada en nuestro sitio web."),
        ]),
        ("en-US", "Caller had a mild headache, asked for advice.", "Mikey suggested doctor or urgent care.", [
            ("caller", "I have a headache, should I call 911?"),
            ("Mikey", "If it is mild, I would suggest contacting your doctor or urgent care. If symptoms worsen, please call 9-1-1 directly."),
            ("caller", "Okay, thanks."),
        ]),
    ]
    for i, (lang, intent, summary, transcript) in enumerate(info_requests):
        # First info row gets the rich-metric treatment so the perf rating /
        # charts have at least one info-request data point.
        rich = (i == 0)
        calls.append({
            "call_sid": f"seed-info-{i:02d}-{uuid.uuid4().hex[:6]}",
            "from_number": f"+1555010{i:04d}",
            "to_number": "+15550100000",
            "started_at": _now_minus(2 + i * 3),
            "ended_at": _now_minus(2 + i * 3 - 0.05),
            "duration_seconds": 60 + i * 12,
            "classification": "information_request",
            "action_taken": "answered",
            "language": lang,
            "caller_intent": intent,
            "key_facts": [intent],
            "summary": summary,
            "full_transcript": [{"role": role, "text": text} for role, text in transcript],
            "recording_url": None,
            "escalation_reason": None,
            "source": "seed",
            # Rich metrics on the first row only.
            "app_name": "Emergency Mikey" if rich else None,
            "call_direction": "inbound" if rich else None,
            "call_ended_by": "user" if rich else None,
            "ai_result": "success" if rich else None,
            "turn_count": len(transcript) if rich else None,
            "swaig_call_count": 1 if rich else None,
            "total_input_tokens": 1850 if rich else None,
            "total_output_tokens": 220 if rich else None,
            "avg_latency_ms": 980 if rich else None,
            "p95_latency_ms": 1450 if rich else None,
            "avg_asr_confidence": 0.96 if rich else None,
            "barge_in_count": 0 if rich else None,
            "performance_rating": "Excellent" if rich else None,
            "swaig_log": rich_info_swaig if rich else None,
        })

    # 2 service requests, escalated by caller request.
    service_requests = [
        ("en-US", "Caller demanded to speak to a deputy about a noise complaint.", "Caller requested a human.", [
            ("caller", "I want to talk to a deputy about my neighbor."),
            ("Mikey", "I can transfer you to a dispatcher. Connecting you now."),
        ]),
        ("en-US", "Caller requested an officer regarding a parking dispute.", "Caller requested a human.", [
            ("caller", "I need an officer at my address right now, no AI please."),
            ("Mikey", "Understood. Connecting you to a human dispatcher now."),
        ]),
    ]
    for i, (lang, intent, summary, transcript) in enumerate(service_requests):
        calls.append({
            "call_sid": f"seed-service-{i:02d}-{uuid.uuid4().hex[:6]}",
            "from_number": f"+1555020{i:04d}",
            "to_number": "+15550100000",
            "started_at": _now_minus(8 + i * 4),
            "ended_at": _now_minus(8 + i * 4 - 0.03),
            "duration_seconds": 90 + i * 20,
            "classification": "service_request",
            "action_taken": "escalated",
            "language": lang,
            "caller_intent": intent,
            "key_facts": [intent],
            "summary": summary,
            "full_transcript": [{"role": role, "text": text} for role, text in transcript],
            "recording_url": None,
            "escalation_reason": "caller_request",
        })

    # 2 emergencies, escalated.
    emergencies = [
        ("en-US", "Reported smoke and flames coming from a neighbor's garage.", "Confirmed structure fire.", [
            ("caller", "Smoke is pouring out of my neighbor's garage, I see flames."),
            ("Mikey", "Is anyone inside the building?"),
            ("caller", "I do not know, but the fire is growing fast."),
            ("Mikey", "Connecting you to a human dispatcher now. Please stay on the line."),
        ]),
        ("en-US", "Caller's father is unresponsive and barely breathing.", "Confirmed medical emergency.", [
            ("caller", "My dad just collapsed, he is not responding."),
            ("Mikey", "Is he breathing?"),
            ("caller", "Barely, please send help."),
            ("Mikey", "Connecting you to a human dispatcher now. Please stay on the line."),
        ]),
    ]
    for i, (lang, intent, summary, transcript) in enumerate(emergencies):
        # First emergency row gets rich metrics: tool calls, latencies, tokens.
        # This is the call most viewers will click on, so it should look real.
        rich = (i == 0)
        calls.append({
            "call_sid": f"seed-emergency-{i:02d}-{uuid.uuid4().hex[:6]}",
            "from_number": f"+1555030{i:04d}",
            "to_number": "+15550100000",
            "started_at": _now_minus(20 + i * 6),
            "ended_at": _now_minus(20 + i * 6 - 0.04),
            "duration_seconds": 110 + i * 25,
            "classification": "emergency",
            "action_taken": "escalated",
            "language": lang,
            "caller_intent": intent,
            "key_facts": [intent],
            "summary": summary,
            "full_transcript": [{"role": role, "text": text} for role, text in transcript],
            "recording_url": None,
            "escalation_reason": "emergency_detected",
            "source": "seed",
            "app_name": "Emergency Mikey" if rich else None,
            "call_direction": "inbound" if rich else None,
            "call_ended_by": "assistant" if rich else None,
            "ai_result": "success" if rich else None,
            "turn_count": len(transcript) if rich else None,
            "swaig_call_count": 2 if rich else None,
            "total_input_tokens": 2470 if rich else None,
            "total_output_tokens": 310 if rich else None,
            "avg_latency_ms": 1320 if rich else None,
            "p95_latency_ms": 1980 if rich else None,
            "avg_asr_confidence": 0.93 if rich else None,
            "barge_in_count": 1 if rich else None,
            "performance_rating": "Good" if rich else None,
            "swaig_log": rich_emergency_swaig if rich else None,
        })

    return calls


def main() -> None:
    db.init_db()
    calls = _build_calls()
    inserted = 0
    for c in calls:
        try:
            db.insert_call(c)
            inserted += 1
            print(f"  ok  {c['call_sid']}  {c['classification']}/{c['action_taken']}")
        except Exception as exc:
            print(f"  skip {c['call_sid']}  ({exc})")
    print(f"\nInserted {inserted}/{len(calls)} demo calls.")


if __name__ == "__main__":
    main()
