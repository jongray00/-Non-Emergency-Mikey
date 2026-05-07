"""
main.py

FastAPI entry point for Emergency Mikey.

Purpose:
    One process, three concerns:
      1. Mount the SignalWire Agents SDK router at /agent so SignalWire can
         fetch SWML on every inbound call.
      2. Serve dashboard REST endpoints at /api/* and the post_prompt webhook
         at /webhooks/post-call.
      3. Serve the static dashboard at / from /public/index.html.

Depends on:
    fastapi, uvicorn, signalwire-agents, pyyaml.
    Local modules: agent.MikeyAgent, db.

Used by:
    Replit's run command: uvicorn main:app --host 0.0.0.0 --port $PORT.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import yaml
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

import db
import extractor
from agent import MikeyAgent


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("emergency-mikey")


HERE = Path(__file__).parent
PUBLIC_DIR = HERE / "public"
AGENT_PY_PATH = HERE / "agent.py"
KNOWLEDGE_MD_PATH = HERE / "knowledge" / "agency_knowledge_base.md"


# Single agent instance shared across all routes. The SDK is designed so the
# router pulled from as_router() handles its own per-request SWML rendering.
mikey = MikeyAgent()

app = FastAPI(title="Emergency Mikey")


# ----------------------------------------------------------------------
# Startup.
# ----------------------------------------------------------------------

@app.on_event("startup")
def _startup() -> None:
    db.init_db()
    if not os.environ.get("BASE_URL"):
        log.warning(
            "BASE_URL is not set. The agent's post_prompt URL will be empty, "
            "so SignalWire will not be able to deliver call summaries to "
            "/webhooks/post-call. Set BASE_URL in Replit Secrets."
        )


# ----------------------------------------------------------------------
# Mount the agent.
# ----------------------------------------------------------------------

# AgentBase.as_router() returns a FastAPI APIRouter that registers "/" for
# the SWML endpoint plus "/swaig", "/post_prompt", etc. We include it under
# the "/agent" prefix so SignalWire fetches SWML from /agent and our dashboard
# can keep "/" for itself.
app.include_router(mikey.as_router(), prefix="/agent")


# ----------------------------------------------------------------------
# Dashboard REST API.
# ----------------------------------------------------------------------

@app.get("/api/calls")
def api_calls(
    classification: Optional[str] = Query(None),
    action_taken: Optional[str] = Query(None),
    language: Optional[str] = Query(None),
    performance_rating: Optional[str] = Query(None),
    call_ended_by: Optional[str] = Query(None),
    q: Optional[str] = Query(None, description="Free-text search across call_sid, phones, intent, summary, app"),
    date_from: Optional[str] = Query(None, description="ISO 8601 lower bound on started_at"),
    date_to: Optional[str] = Query(None, description="ISO 8601 upper bound on started_at"),
    min_duration: Optional[float] = Query(None, ge=0),
    max_duration: Optional[float] = Query(None, ge=0),
    sort: str = Query("started_at", description="One of db.SORTABLE_COLUMNS"),
    order: str = Query("desc", description="asc or desc; case-insensitive"),
    page: int = Query(1, ge=1),
    per_page: int = Query(25, ge=1, le=200),
) -> JSONResponse:
    """List calls with rich filter, sort, and pagination support."""
    try:
        result = db.get_calls(
            classification=classification,
            action_taken=action_taken,
            language=language,
            performance_rating=performance_rating,
            call_ended_by=call_ended_by,
            q=q,
            date_from=date_from,
            date_to=date_to,
            min_duration=min_duration,
            max_duration=max_duration,
            sort=sort,
            order=order,
            page=page,
            per_page=per_page,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return JSONResponse(result)


@app.get("/api/calls/{call_sid}")
def api_call(call_sid: str) -> JSONResponse:
    call = db.get_call(call_sid)
    if call is None:
        raise HTTPException(status_code=404, detail="call not found")
    return JSONResponse(call)


@app.post("/api/calls/clear")
def api_calls_clear() -> JSONResponse:
    """
    Wipe all rows from calls and audit_log. The dashboard exposes this behind
    a two-click confirm so accidental clicks do not destroy real call history.
    """
    counts = db.clear_calls()
    return JSONResponse({"ok": True, **counts})


@app.get("/api/stats")
def api_stats() -> JSONResponse:
    return JSONResponse(db.get_stats())


@app.get("/api/agent/source")
def api_agent_source() -> PlainTextResponse:
    """Return agent.py as plain text so the dashboard can show the source."""
    if not AGENT_PY_PATH.exists():
        raise HTTPException(status_code=500, detail="agent.py not found on disk")
    return PlainTextResponse(AGENT_PY_PATH.read_text(encoding="utf-8"))


@app.get("/api/agent/connection")
def api_agent_connection(request: Request) -> JSONResponse:
    """
    Return the URLs a user needs to wire this Repl into SignalWire as a
    SWML script webhook.

    Base URL precedence:
        1. The BASE_URL env var (preferred; this is what the agent already
           uses to set its post_prompt_url at boot).
        2. The Host header on the incoming request (covers local dev where
           BASE_URL is unset; the dashboard sees the URL the user typed in).

    Note: basic auth is intentionally disabled on /agent (see
    MikeyAgent._check_basic_auth). The connection panel does not surface
    credentials because none are needed.
    """
    base_url = os.environ.get("BASE_URL", "").rstrip("/")
    base_url_source = "BASE_URL env"
    if not base_url:
        scheme = request.headers.get("x-forwarded-proto") or request.url.scheme
        host = request.headers.get("x-forwarded-host") or request.url.netloc
        base_url = f"{scheme}://{host}"
        base_url_source = "auto-detected from request"

    return JSONResponse(
        {
            "base_url": base_url,
            "base_url_source": base_url_source,
            "agent_url": f"{base_url}/agent",
            "post_prompt_url": f"{base_url}/webhooks/post-call",
        }
    )


@app.get("/api/agent/swml")
def api_agent_swml() -> JSONResponse:
    """
    Return the SWML the agent currently serves.

    Implementation: ask the agent instance directly via get_swml_document(),
    which is what the SDK calls internally before serialising for SignalWire.
    Then convert to YAML with PyYAML for the dashboard's YAML tab.

    Why not HTTP-call /agent? Because that route requires SignalWire's
    request shape and basic auth in some configurations. An in-process call
    is faster, has no auth surface, and is exactly what the SDK would do.
    """
    swml_dict: Any
    if hasattr(mikey, "get_swml_document"):
        swml_dict = mikey.get_swml_document()
    elif hasattr(mikey, "_render_swml"):
        # Some SDK versions expose _render_swml() instead of get_swml_document().
        swml_dict = mikey._render_swml()  # type: ignore[attr-defined]
    else:
        # Last-resort fallback: call handle_request with an empty body.
        # TODO: verify the exact return shape on the installed SDK.
        swml_dict = mikey.handle_request({})  # type: ignore[attr-defined]

    # Some SDK methods return a JSON string rather than a dict. Normalise.
    if isinstance(swml_dict, str):
        try:
            swml_dict = json.loads(swml_dict)
        except json.JSONDecodeError:
            swml_dict = {"raw": swml_dict}

    yaml_text = yaml.safe_dump(swml_dict, sort_keys=False, default_flow_style=False)
    return JSONResponse(
        {
            "yaml": yaml_text,
            "json": swml_dict,
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }
    )


# ----------------------------------------------------------------------
# Post-call webhook.
# ----------------------------------------------------------------------

SIMPLE_REQUIRED_FIELDS = (
    "call_sid",
    "from",
    "to",
    "started_at",
    "ended_at",
    "duration_seconds",
    "post_prompt_data",
    "full_transcript",
)


def _build_simple_row(payload: dict[str, Any]) -> dict[str, Any]:
    """Legacy "simple payload" path. Used by seed.py and the test/upload flow."""
    summary = payload.get("post_prompt_data") or {}
    if not isinstance(summary, dict):
        raise HTTPException(
            status_code=400, detail="post_prompt_data must be an object"
        )
    return {
        "call_sid": payload["call_sid"],
        "from_number": payload.get("from"),
        "to_number": payload.get("to"),
        "started_at": payload.get("started_at"),
        "ended_at": payload.get("ended_at"),
        "duration_seconds": payload.get("duration_seconds"),
        "classification": summary.get("classification"),
        "action_taken": summary.get("action_taken"),
        "language": summary.get("language"),
        "caller_intent": summary.get("caller_intent"),
        "key_facts": summary.get("key_facts") or [],
        "summary": summary.get("summary"),
        "full_transcript": payload.get("full_transcript") or [],
        "recording_url": payload.get("recording_url"),
        "escalation_reason": (
            summary.get("escalation_reason") or payload.get("escalation_reason")
        ),
        "source": payload.get("source") or "webhook",
    }


@app.post("/webhooks/post-call")
async def webhook_post_call(request: Request) -> JSONResponse:
    """
    Receive a post-call payload and persist a row to the calls table plus
    matching audit_log entries (handled in db.insert_call).

    Supports two payload shapes:
      1. Rich SignalWire `post_conversation` (action == "post_conversation").
         Routed to extractor.extract() to flatten latencies, ASR confidence,
         SWAIG calls, tokens, and other metrics.
      2. Legacy simple shape (call_sid + post_prompt_data + full_transcript).
         Used by scripts/seed.py and the future /api/calls/upload route.

    On bad input we return 400 with a useful message, never 500.
    """
    try:
        payload = await request.json()
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="body must be valid JSON")

    if extractor.is_post_conversation(payload):
        try:
            call_row = extractor.extract(payload)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    else:
        missing = [f for f in SIMPLE_REQUIRED_FIELDS if f not in payload]
        if missing:
            raise HTTPException(
                status_code=400,
                detail=f"missing required fields: {', '.join(missing)}",
            )
        call_row = _build_simple_row(payload)

    try:
        db.insert_call(call_row)
    except Exception as exc:  # sqlite IntegrityError on duplicate sid is OK to swallow.
        log.exception("failed to insert call: %s", exc)
        # Status 200 here is deliberate: SignalWire retries on non-2xx, and a
        # duplicate post is not an error worth retrying.
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=200)

    return JSONResponse({"ok": True, "call_sid": call_row["call_sid"]})


# ----------------------------------------------------------------------
# Static dashboard.
# ----------------------------------------------------------------------

# Mount /public so /public/* serves files. The root path returns index.html.
app.mount("/public", StaticFiles(directory=str(PUBLIC_DIR)), name="public")


@app.get("/")
def index() -> FileResponse:
    return FileResponse(PUBLIC_DIR / "index.html")


@app.get("/knowledge")
def knowledge_view() -> FileResponse:
    """Pretty-print viewer for the agency knowledge base. Renders client-side."""
    return FileResponse(PUBLIC_DIR / "knowledge.html")


@app.get("/api/knowledge/source")
def api_knowledge_source() -> PlainTextResponse:
    """
    Return the agency knowledge base markdown as plain text. The
    /knowledge HTML page fetches this and renders it with marked.js.
    Returning the raw markdown (rather than rendering server-side) keeps
    the dependency surface small and means the rendered view always tracks
    the file on disk without any caching layer.
    """
    if not KNOWLEDGE_MD_PATH.exists():
        raise HTTPException(
            status_code=404,
            detail="knowledge/agency_knowledge_base.md not found",
        )
    return PlainTextResponse(KNOWLEDGE_MD_PATH.read_text(encoding="utf-8"))


@app.get("/favicon.ico")
def favicon() -> JSONResponse:
    """Browsers auto-request /favicon.ico; return 204 to keep server logs clean."""
    return JSONResponse(content=None, status_code=204)
