"""
db.py

SQLite storage for Emergency Mikey.

Purpose:
    Persist call records and an audit trail so the dashboard can render history
    and the post-prompt webhook has a durable target.

Depends on:
    Standard library only (sqlite3, json, os, datetime).

Used by:
    main.py (startup init, dashboard routes, post-call webhook).
    scripts/seed.py (bulk demo inserts).

Schema decisions:
    Two tables, calls and audit_log. The full transcript and key facts are stored
    as JSON strings rather than separate tables. This is a study reference, not a
    production analytics system, so denormalised JSON keeps the schema readable.

    UNIQUE(call_sid) on calls protects against duplicate webhook deliveries
    (SignalWire retries on non-2xx).
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Optional


# Single SQLite file in /data. Path is overridable via env for tests and Replit.
DB_PATH = os.environ.get(
    "EMERGENCY_MIKEY_DB",
    os.path.join(os.path.dirname(__file__), "data", "emergency_mikey.sqlite"),
)


SCHEMA = """
CREATE TABLE IF NOT EXISTS calls (
    id INTEGER PRIMARY KEY,
    call_sid TEXT UNIQUE NOT NULL,           -- SignalWire call identifier, idempotency key
    from_number TEXT,                         -- E.164 caller, may be null on test data
    to_number TEXT,                           -- E.164 callee (Mikey's number)
    started_at TEXT,                          -- ISO 8601 timestamp
    ended_at TEXT,                            -- ISO 8601 timestamp
    duration_seconds INTEGER,                 -- Convenience, derivable from start/end
    classification TEXT,                      -- information_request | service_request | emergency
    action_taken TEXT,                        -- answered | escalated | abandoned
    language TEXT,                            -- en-US | es-US (matches add_language code)
    caller_intent TEXT,                       -- Free text, from post_prompt summary
    key_facts_json TEXT,                      -- JSON array of strings
    summary TEXT,                             -- Short caller-facing summary (optional)
    full_transcript_json TEXT,                -- JSON list of {role, text} turns
    recording_url TEXT,                       -- Optional, may be null
    escalation_reason TEXT,                   -- emergency_detected | caller_request | unable_to_resolve | NULL
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY,
    call_sid TEXT,                            -- FK by convention, not enforced
    event_type TEXT,                          -- call_answered | classified | reclassified | escalated | call_completed
    event_details_json TEXT,                  -- JSON blob, free shape per event_type
    occurred_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_calls_started_at ON calls(started_at DESC);
CREATE INDEX IF NOT EXISTS idx_calls_classification ON calls(classification);
CREATE INDEX IF NOT EXISTS idx_calls_action_taken ON calls(action_taken);
CREATE INDEX IF NOT EXISTS idx_audit_call_sid ON audit_log(call_sid);
"""

# Columns added after the original schema. Each entry is (column_name, sql_type).
# Migration runs idempotently on every init_db(): we PRAGMA the table and
# ALTER TABLE for any column not yet present. SQLite has no
# `ADD COLUMN IF NOT EXISTS`, so we have to check ourselves.
EXTRA_COLUMNS: list[tuple[str, str]] = [
    # Identity (from rich post_conversation payloads)
    ("project_id", "TEXT"),
    ("space_id", "TEXT"),
    ("ai_session_id", "TEXT"),
    ("conversation_id", "TEXT"),
    ("app_name", "TEXT"),
    # Caller
    ("caller_id_name", "TEXT"),
    ("caller_id_number", "TEXT"),
    ("call_direction", "TEXT"),                  # inbound | outbound
    ("call_type", "TEXT"),
    ("conversation_type", "TEXT"),
    # Extra timestamps + AI session duration
    ("call_answer_ts", "TEXT"),
    ("ai_start_ts", "TEXT"),
    ("ai_end_ts", "TEXT"),
    ("ai_session_duration_sec", "REAL"),
    # AI outcome
    ("ai_result", "TEXT"),                       # success | failed
    ("content_disposition", "TEXT"),
    ("call_ended_by", "TEXT"),                   # user | assistant | system | unknown
    ("hard_timeout", "INTEGER DEFAULT 0"),       # 0 = false, 1 = true (SQLite bool convention)
    # Aggregate metrics
    ("turn_count", "INTEGER"),
    ("swaig_call_count", "INTEGER"),
    ("total_input_tokens", "INTEGER"),
    ("total_output_tokens", "INTEGER"),
    ("total_minutes", "REAL"),
    ("avg_latency_ms", "INTEGER"),
    ("p95_latency_ms", "INTEGER"),
    ("avg_asr_confidence", "REAL"),
    ("barge_in_count", "INTEGER DEFAULT 0"),
    ("performance_rating", "TEXT"),              # Excellent | Good | Fair | Needs Improvement
    # Provenance + raw payload
    ("swaig_log_json", "TEXT"),                  # Full swaig_log array, JSON-encoded
    ("raw_payload_json", "TEXT"),                # Verbatim post_conversation payload for re-parsing
    ("ingested_at", "TEXT DEFAULT CURRENT_TIMESTAMP"),
    ("source", "TEXT DEFAULT 'webhook'"),        # webhook | seed | upload
]


# Indexes added for the new columns. CREATE INDEX IF NOT EXISTS is supported.
EXTRA_INDEXES = [
    "CREATE INDEX IF NOT EXISTS idx_calls_perf ON calls(performance_rating)",
    "CREATE INDEX IF NOT EXISTS idx_calls_ended_by ON calls(call_ended_by)",
    "CREATE INDEX IF NOT EXISTS idx_calls_app ON calls(app_name)",
    "CREATE INDEX IF NOT EXISTS idx_calls_ingested_at ON calls(ingested_at DESC)",
]


def _migrate(conn: sqlite3.Connection) -> None:
    """Add any EXTRA_COLUMNS that are not already on the calls table."""
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(calls)")}
    for name, sqltype in EXTRA_COLUMNS:
        if name not in existing:
            conn.execute(f"ALTER TABLE calls ADD COLUMN {name} {sqltype}")
    for sql in EXTRA_INDEXES:
        conn.execute(sql)


@contextmanager
def _connect():
    """
    Open a connection with row factory set so we can return dict rows.
    Caller is responsible for committing inside the context if writing.
    """
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def init_db() -> None:
    """Create tables and indexes if they do not exist, then run migrations.
    Safe to call repeatedly."""
    with _connect() as conn:
        conn.executescript(SCHEMA)
        _migrate(conn)
        conn.commit()


JSON_COLUMNS = (
    "key_facts_json",
    "full_transcript_json",
    "event_details_json",
    "swaig_log_json",
    "raw_payload_json",
)


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a sqlite Row into a plain dict, decoding JSON columns."""
    out = dict(row)
    for json_col in JSON_COLUMNS:
        if json_col in out and out[json_col]:
            try:
                # Strip the _json suffix to expose the parsed value under a clean key.
                out[json_col[:-5]] = json.loads(out[json_col])
            except (TypeError, ValueError):
                # Bad JSON should surface as the raw string rather than crashing the dashboard.
                out[json_col[:-5]] = out[json_col]
    return out


def insert_call(call: dict[str, Any]) -> None:
    """
    Insert a call row plus its initial audit_log entries inside a single
    transaction. Idempotent on call_sid; a duplicate insert raises
    sqlite3.IntegrityError so the caller can return a 409 (or ignore).

    The schema has two layers of columns:
      - Original "simple payload" columns: call_sid, from_number, to_number,
        timestamps, classification, etc.
      - "Rich payload" columns added in EXTRA_COLUMNS (see _migrate).

    The simple seed/test path supplies only the original columns; the rich
    extractor.extract() path supplies both. This single helper writes
    whichever subset is present in the dict.
    """
    with _connect() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO calls (
                call_sid, from_number, to_number, started_at, ended_at,
                duration_seconds, classification, action_taken, language,
                caller_intent, key_facts_json, summary, full_transcript_json,
                recording_url, escalation_reason,
                project_id, space_id, ai_session_id, conversation_id, app_name,
                caller_id_name, caller_id_number, call_direction, call_type,
                conversation_type, call_answer_ts, ai_start_ts, ai_end_ts,
                ai_session_duration_sec, ai_result, content_disposition,
                call_ended_by, hard_timeout, turn_count, swaig_call_count,
                total_input_tokens, total_output_tokens, total_minutes,
                avg_latency_ms, p95_latency_ms, avg_asr_confidence,
                barge_in_count, performance_rating, swaig_log_json,
                raw_payload_json, source
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
            )
            """,
            (
                call["call_sid"],
                call.get("from_number"),
                call.get("to_number"),
                call.get("started_at"),
                call.get("ended_at"),
                call.get("duration_seconds"),
                call.get("classification"),
                call.get("action_taken"),
                call.get("language"),
                call.get("caller_intent"),
                json.dumps(call.get("key_facts") or []),
                call.get("summary"),
                json.dumps(call.get("full_transcript") or []),
                call.get("recording_url"),
                call.get("escalation_reason"),
                # Extra columns. None-defaults keep simple-payload inserts working.
                call.get("project_id"),
                call.get("space_id"),
                call.get("ai_session_id"),
                call.get("conversation_id"),
                call.get("app_name"),
                call.get("caller_id_name"),
                call.get("caller_id_number"),
                call.get("call_direction"),
                call.get("call_type"),
                call.get("conversation_type"),
                call.get("call_answer_ts"),
                call.get("ai_start_ts"),
                call.get("ai_end_ts"),
                call.get("ai_session_duration_sec"),
                call.get("ai_result"),
                call.get("content_disposition"),
                call.get("call_ended_by"),
                1 if call.get("hard_timeout") else 0,
                call.get("turn_count"),
                call.get("swaig_call_count"),
                call.get("total_input_tokens"),
                call.get("total_output_tokens"),
                call.get("total_minutes"),
                call.get("avg_latency_ms"),
                call.get("p95_latency_ms"),
                call.get("avg_asr_confidence"),
                call.get("barge_in_count") or 0,
                call.get("performance_rating"),
                json.dumps(call["swaig_log"]) if call.get("swaig_log") is not None else None,
                json.dumps(call["raw_payload"]) if call.get("raw_payload") is not None else None,
                call.get("source") or "webhook",
            ),
        )
        # Audit entries: call_answered always, classified always, then either
        # escalated or call_completed. The dashboard timeline reads these.
        now_iso = datetime.now(timezone.utc).isoformat()
        audit_rows: list[tuple[str, str, str, str]] = [
            (call["call_sid"], "call_answered", json.dumps({"language": call.get("language")}), now_iso),
            (
                call["call_sid"],
                "classified",
                json.dumps({"classification": call.get("classification")}),
                now_iso,
            ),
        ]
        if call.get("action_taken") == "escalated":
            audit_rows.append(
                (
                    call["call_sid"],
                    "escalated",
                    json.dumps({"reason": call.get("escalation_reason")}),
                    now_iso,
                )
            )
        else:
            audit_rows.append(
                (
                    call["call_sid"],
                    "call_completed",
                    json.dumps({"action_taken": call.get("action_taken")}),
                    now_iso,
                )
            )
        cur.executemany(
            "INSERT INTO audit_log (call_sid, event_type, event_details_json, occurred_at) "
            "VALUES (?, ?, ?, ?)",
            audit_rows,
        )
        conn.commit()


def insert_audit(entry: dict[str, Any]) -> None:
    """
    Insert a standalone audit_log row. Used by the seed script when fabricating
    longer event timelines.
    """
    with _connect() as conn:
        conn.execute(
            "INSERT INTO audit_log (call_sid, event_type, event_details_json, occurred_at) "
            "VALUES (?, ?, ?, ?)",
            (
                entry["call_sid"],
                entry["event_type"],
                json.dumps(entry.get("event_details") or {}),
                entry.get("occurred_at") or datetime.now(timezone.utc).isoformat(),
            ),
        )
        conn.commit()


def clear_calls() -> dict[str, int]:
    """
    Delete every row from calls and audit_log. Returns counts so the caller
    can confirm what was wiped. Used by the dashboard's "Clear demo data"
    button after the user confirms.
    """
    with _connect() as conn:
        cur = conn.cursor()
        deleted_calls = cur.execute("SELECT COUNT(*) FROM calls").fetchone()[0]
        deleted_audit = cur.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]
        cur.execute("DELETE FROM calls")
        cur.execute("DELETE FROM audit_log")
        conn.commit()
    return {"deleted_calls": deleted_calls, "deleted_audit": deleted_audit}


# Whitelist of sortable columns. Anything not on this list is rejected so a
# user-supplied `sort` param can never inject SQL.
SORTABLE_COLUMNS = frozenset(
    {
        "started_at",
        "duration_seconds",
        "avg_latency_ms",
        "p95_latency_ms",
        "avg_asr_confidence",
        "barge_in_count",
        "turn_count",
        "swaig_call_count",
        "ingested_at",
    }
)


def get_calls(
    classification: Optional[str] = None,
    action_taken: Optional[str] = None,
    language: Optional[str] = None,
    q: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    min_duration: Optional[float] = None,
    max_duration: Optional[float] = None,
    performance_rating: Optional[str] = None,
    call_ended_by: Optional[str] = None,
    sort: str = "started_at",
    order: str = "desc",
    page: int = 1,
    per_page: int = 25,
) -> dict[str, Any]:
    """
    Return a paginated, filtered, sorted view over the calls table.

    Returns:
        {
            "calls": [...],
            "total": int,           # total matching rows (for paginator math)
            "page": int,
            "per_page": int,
        }

    Filtering:
      - exact-match on classification, action_taken, language, performance_rating, call_ended_by
      - free-text q against call_sid, from_number, caller_intent, summary, app_name
      - date range on started_at
      - duration range on duration_seconds

    Sorting:
      - sort must be in SORTABLE_COLUMNS (otherwise raises ValueError)
      - order is normalised to ASC or DESC

    Pagination:
      - page is 1-based; per_page is clamped to [1, 200]
    """
    if sort not in SORTABLE_COLUMNS:
        raise ValueError(f"sort field '{sort}' is not allowed")
    order_sql = "ASC" if str(order).lower() == "asc" else "DESC"
    page = max(1, int(page))
    per_page = max(1, min(200, int(per_page)))

    where: list[str] = []
    params: list[Any] = []

    if classification:
        where.append("classification = ?")
        params.append(classification)
    if action_taken:
        where.append("action_taken = ?")
        params.append(action_taken)
    if language:
        where.append("language = ?")
        params.append(language)
    if performance_rating:
        where.append("performance_rating = ?")
        params.append(performance_rating)
    if call_ended_by:
        where.append("call_ended_by = ?")
        params.append(call_ended_by)
    if date_from:
        where.append("started_at >= ?")
        params.append(date_from)
    if date_to:
        where.append("started_at <= ?")
        params.append(date_to)
    if min_duration is not None:
        where.append("duration_seconds >= ?")
        params.append(min_duration)
    if max_duration is not None:
        where.append("duration_seconds <= ?")
        params.append(max_duration)
    if q:
        # SQLite LIKE is case-insensitive by default for ASCII. Escape the
        # caller's wildcards so they cannot accidentally match everything.
        like = "%" + q.replace("%", r"\%").replace("_", r"\_") + "%"
        where.append(
            "("
            "call_sid LIKE ? ESCAPE '\\' OR "
            "from_number LIKE ? ESCAPE '\\' OR "
            "caller_intent LIKE ? ESCAPE '\\' OR "
            "summary LIKE ? ESCAPE '\\' OR "
            "app_name LIKE ? ESCAPE '\\'"
            ")"
        )
        params.extend([like, like, like, like, like])

    where_sql = (" WHERE " + " AND ".join(where)) if where else ""

    # `(col IS NULL) ASC` keeps NULL rows at the bottom regardless of order
    # direction, which is the expected behavior when sorting by metric columns
    # like avg_latency_ms (rows missing the metric should never be "first").
    order_sql_full = (
        f" ORDER BY ({sort} IS NULL) ASC, {sort} {order_sql}, id {order_sql}"
    )

    list_sql = f"SELECT * FROM calls{where_sql}{order_sql_full} LIMIT ? OFFSET ?"
    count_sql = f"SELECT COUNT(*) FROM calls{where_sql}"

    offset = (page - 1) * per_page
    with _connect() as conn:
        total = conn.execute(count_sql, params).fetchone()[0]
        rows = conn.execute(list_sql, [*params, per_page, offset]).fetchall()

    return {
        "calls": [_row_to_dict(r) for r in rows],
        "total": total,
        "page": page,
        "per_page": per_page,
    }


def get_call(call_sid: str) -> Optional[dict[str, Any]]:
    """Return a single call by sid, plus its audit_log timeline."""
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM calls WHERE call_sid = ?", (call_sid,)
        ).fetchone()
        if not row:
            return None
        call = _row_to_dict(row)
        audit_rows = conn.execute(
            "SELECT * FROM audit_log WHERE call_sid = ? ORDER BY occurred_at ASC, id ASC",
            (call_sid,),
        ).fetchall()
        call["audit_log"] = [_row_to_dict(r) for r in audit_rows]
        return call


def get_stats() -> dict[str, Any]:
    """
    Summary stats for the dashboard header strip.
    Rates rounded to one decimal place. Avg duration is whole seconds.
    """
    with _connect() as conn:
        cur = conn.cursor()
        total = cur.execute("SELECT COUNT(*) FROM calls").fetchone()[0]
        today = cur.execute(
            "SELECT COUNT(*) FROM calls "
            "WHERE date(started_at) = date('now')"
        ).fetchone()[0]
        answered = cur.execute(
            "SELECT COUNT(*) FROM calls WHERE action_taken = 'answered'"
        ).fetchone()[0]
        escalated = cur.execute(
            "SELECT COUNT(*) FROM calls WHERE action_taken = 'escalated'"
        ).fetchone()[0]
        avg_duration_row = cur.execute(
            "SELECT AVG(duration_seconds) FROM calls"
        ).fetchone()[0]
        by_classification_rows = cur.execute(
            "SELECT classification, COUNT(*) FROM calls GROUP BY classification"
        ).fetchall()
        by_language_rows = cur.execute(
            "SELECT language, COUNT(*) FROM calls GROUP BY language"
        ).fetchall()

    def _rate(numerator: int, denominator: int) -> float:
        if denominator == 0:
            return 0.0
        return round((numerator / denominator) * 100.0, 1)

    return {
        "calls_today": today,
        "calls_total": total,
        "deflection_rate": _rate(answered, total),
        "escalation_rate": _rate(escalated, total),
        "avg_duration_seconds": int(avg_duration_row) if avg_duration_row else 0,
        "by_classification": {
            (row[0] or "unknown"): row[1] for row in by_classification_rows
        },
        "by_language": {
            (row[0] or "unknown"): row[1] for row in by_language_rows
        },
    }
