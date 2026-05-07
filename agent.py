"""
agent.py

The MikeyAgent class is the entire agent definition for Emergency Mikey.

Purpose:
    Define the SignalWire AI agent that answers a public safety agency's
    non-emergency line, performs careful triage, and either resolves the call
    or escalates to a human dispatcher.

Depends on:
    signalwire-agents (AgentBase, SwaigFunctionResult).
    Environment variables AGENT_NUMBER, DISPATCHER_NUMBER, BASE_URL (read at
    runtime so a Replit fork picks up Secrets without code changes).

Used by:
    main.py instantiates MikeyAgent once and mounts agent.as_router() at /agent.
    The dashboard reads the rendered SWML from /api/agent/swml, which calls
    MikeyAgent.get_swml_document() in process.

Why a class and not a script:
    The Agents SDK supports both. A class makes the persona (Role, Tone, Triage
    rules, Information you can share) self-documenting in one file, which is
    the entire point of this reference POC.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

from signalwire_agents import AgentBase, SwaigFunctionResult


log = logging.getLogger(__name__)

# Voice for both languages, matching the source SWML reference.
VOICE = "rime.spore:mistv2"

# Built knowledge index. Built by `python scripts/build_index.py`, which wraps
# the SDK's sw-search CLI. Path is resolved relative to this file so the agent
# does not depend on the caller's working directory.
KNOWLEDGE_INDEX_PATH = Path(__file__).parent / "knowledge" / "agency.swsearch"


class MikeyAgent(AgentBase):
    """
    Mikey, the non-emergency virtual assistant.

    Bias: do not escalate prematurely. Two clarifying questions before any
    classification call. Reassess every turn.
    """

    def __init__(self) -> None:
        # route="/agent" so when the SDK router is included in the parent
        # FastAPI app it lives at /agent (avoids the SDK's default "/").
        super().__init__(
            name="Mikey",
            route="/agent",
            use_pom=True,
            auto_answer=True,
        )

        self._configure_languages()
        self._configure_prompt()
        self._configure_post_prompt()
        self._configure_params()
        self._register_tools()
        self._configure_knowledge_search()

    # ------------------------------------------------------------------
    # Configuration helpers, split for readability.
    # ------------------------------------------------------------------

    def _configure_languages(self) -> None:
        """
        Two languages with the same voice. The agent detects on the first turn
        and stays in that language for the rest of the call (per Triage rules).
        """
        self.add_language("English", "en-US", VOICE)
        self.add_language("Spanish", "es-US", VOICE)

    def _configure_prompt(self) -> None:
        """Port the Prompt Object Model sections from the source SWML reference."""

        self.prompt_add_section(
            "Role",
            body=(
                "You are Mikey, a non-emergency virtual assistant for a public-safety agency. "
                "You help callers with information requests and service requests, and you "
                "escalate to a human dispatcher only when there is a real emergency or the "
                "caller asks for a human."
            ),
        )

        self.prompt_add_section(
            "Greeting",
            body=(
                "Open the call with a short, friendly introduction. Example: "
                "'Hi, this is Mikey, the non-emergency assistant. How can I help you today?' "
                "Adjust phrasing naturally, do not read it verbatim every time."
            ),
        )

        self.prompt_add_section(
            "Tone",
            bullets=[
                "Speak naturally and conversationally. Never read menus or ask the caller to press numbers.",
                "Be brief. Two short sentences at a time, then let the caller speak.",
                "Be calm and reassuring. Many callers are stressed.",
            ],
        )

        self.prompt_add_section(
            "Triage rules, read carefully",
            bullets=[
                "Do NOT classify or escalate on the first vague statement. Always ask one or two clarifying questions first.",
                "Ask: 'What is happening right now?', 'How severe is it?', 'Is anyone in immediate danger?'",
                "Only escalate as 'emergency_detected' if the caller describes an immediate threat: someone unresponsive, severe bleeding, chest pain, difficulty breathing, fire, active crime in progress, or a life-threatening situation.",
                "When a caller's situation matches an explicit escalation criterion stated in the knowledge base (for example, an aggressive or rabid animal, an animal bite, a fire out of control, vandalism in progress, theft in progress, a vehicle being driven recklessly, or any case the knowledge base labels as urgent or transfer-to-dispatcher), call escalate_to_dispatch immediately with reason 'emergency_detected'. Do not continue gathering information first.",
                "Minor health complaints like stomach aches, mild pain, headaches, or general discomfort are NOT emergencies. Suggest the caller contact their doctor, urgent care, or dial 9-1-1 themselves if symptoms worsen.",
                "If the caller explicitly asks for a person, an officer, a deputy, a human, or a real operator, escalate immediately with reason 'caller_request'.",
                "If you genuinely cannot resolve the request after two attempts, escalate with reason 'unable_to_resolve'.",
                "Reassess every turn. New details can change a non-emergency into an emergency.",
            ],
        )

        self.prompt_add_section(
            "Information you can share",
            bullets=[
                "Agency website: [website placeholder]",
                "Office address: [address placeholder]",
                "Hours: non-emergency line answered 24/7; admin office Monday-Friday during standard business hours.",
            ],
        )

        self.prompt_add_section(
            "Languages",
            bullets=[
                "Detect the caller's language on the first turn.",
                "Continue in that language for the rest of the call.",
            ],
        )

        # The "Knowledge base" section is added separately in
        # _configure_knowledge_search so it only appears when the index is
        # actually present. Keeping the prompt and skill registration in the
        # same code path prevents the agent from telling the caller about a
        # tool it cannot call.

    def _configure_post_prompt(self) -> None:
        """
        Configure the structured summary the agent emits after each call. The
        SDK calls back to BASE_URL + '/webhooks/post-call' with this payload.
        """
        self.set_post_prompt(
            "Produce a structured summary of this call as JSON with keys: "
            "caller_intent, classification (one of information_request, "
            "service_request, emergency), key_facts (array), action_taken "
            "(one of answered, escalated, abandoned), and language. Keep it "
            "under 80 words."
        )
        base_url = os.environ.get("BASE_URL", "").rstrip("/")
        if base_url:
            self.set_post_prompt_url(f"{base_url}/webhooks/post-call")
        # If BASE_URL is unset (local dev), the SDK still serves SWML, but the
        # post_prompt_url field will be empty. main.py logs a warning at startup.

    def _configure_params(self) -> None:
        """
        SWML/AI parameter knobs. languages_enabled is required for multilanguage,
        swaig_allow_swml lets the escalate tool return a SWML transfer.
        """
        self.set_params(
            {
                "languages_enabled": True,
                "swaig_allow_swml": True,
            }
        )

    # ------------------------------------------------------------------
    # SWAIG tool: escalate_to_dispatch.
    # ------------------------------------------------------------------

    def _register_tools(self) -> None:
        """
        Register the single tool Mikey can call: escalate_to_dispatch.

        The handler returns a SwaigFunctionResult that:
          1. Speaks a brief reassurance to the caller.
          2. Issues a SWML connect action to DISPATCHER_NUMBER, with caller-id
             AGENT_NUMBER. final=True means a permanent transfer; if the
             dispatcher hangs up, the call ends rather than returning to Mikey.

        The SDK generates the appropriate data_map / SWAIG wiring.
        """
        self.define_tool(
            name="escalate_to_dispatch",
            description=(
                "Hand the call off to a human dispatcher at the on-call number. "
                "Use only after gathering enough information to confirm a real "
                "emergency, OR when the caller explicitly asks for a human, OR "
                "when you genuinely cannot resolve the request."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "reason": {
                        "type": "string",
                        "enum": [
                            "emergency_detected",
                            "caller_request",
                            "unable_to_resolve",
                        ],
                        "description": "Why the call is being escalated",
                    },
                    "summary": {
                        "type": "string",
                        "description": (
                            "One-sentence summary of what the caller has reported, "
                            "for the dispatcher's screen"
                        ),
                    },
                },
                "required": ["reason", "summary"],
            },
            handler=self._handle_escalate,
        )

    def _handle_escalate(self, args: dict[str, Any], raw_data: dict[str, Any]) -> SwaigFunctionResult:
        """
        Build the transfer response. Phone numbers are read from env at call
        time, not at construction, so updating Replit Secrets does not require
        a process restart for the agent to pick up new values on the next call.
        """
        dispatcher = os.environ.get("DISPATCHER_NUMBER", "")
        agent_number = os.environ.get("AGENT_NUMBER", "")

        result = SwaigFunctionResult(
            "Connecting you to a human dispatcher now. Please stay on the line."
        )
        # connect() with final=True is a permanent transfer; from_addr sets
        # caller-id so the dispatcher's display shows the agency line.
        # TODO: verify that connect(from_addr=...) is the correct keyword on
        # the installed signalwire-agents version. The reference docs list it,
        # but if pip resolves to an older version it may be from_=... instead.
        if dispatcher:
            result.connect(dispatcher, final=True, from_addr=agent_number or None)
        return result

    # ------------------------------------------------------------------
    # Knowledge base via native_vector_search.
    # ------------------------------------------------------------------

    def _configure_knowledge_search(self) -> None:
        """
        Wire the SDK's native_vector_search skill to a pre-built .swsearch
        index covering agency hours, services, reporting procedures, permits,
        court and jail information, and community programs.

        Why this is gated on file existence:
            The index is generated by `python scripts/build_index.py` (a thin
            wrapper around the SDK's sw-search CLI). On a fresh clone the file
            is not yet present. Calling add_skill with a missing index would
            raise at construction time and block the agent from booting at
            all. Skipping the skill keeps Mikey functional for triage even
            when the knowledge layer is not built.

        Why the prompt section is added here, not in _configure_prompt:
            We only tell the model the tool exists when the tool actually
            exists. Telling the model to "search the knowledge base" when no
            search tool is registered would lead to the model making up
            answers or claiming a tool failed.
        """
        if not KNOWLEDGE_INDEX_PATH.exists():
            log.warning(
                "knowledge index not found at %s; the search_knowledge tool "
                "is disabled. Run `python scripts/build_index.py` to build it.",
                KNOWLEDGE_INDEX_PATH,
            )
            return

        # add_skill takes (skill_name, params: dict). Per SDK docs the second
        # argument is a dict, not kwargs.
        self.add_skill(
            "native_vector_search",
            {
                "tool_name": "search_knowledge",
                "description": (
                    "Search the agency knowledge base for facts about hours, "
                    "services, reporting procedures, permits, court and jail "
                    "information, and community programs. Use this whenever a "
                    "caller asks about something the agency provides."
                ),
                "index_file": str(KNOWLEDGE_INDEX_PATH),
                # 5 chunks gives the model enough surrounding context to find
                # the answer even when the literal best-match phrasing is at
                # rank 2 or 3. Empirically: a query like "where is the office"
                # ranks the phone-numbers paragraph above the address paragraph
                # by a small margin, but both are returned in the top 5.
                "count": 5,
                # 0.0 is the SDK default. The previous 0.3 was filtering out
                # genuinely useful chunks (e.g. "rabid dog" scored 0.30 right
                # at the cliff). We trust the model to pick the right chunk
                # rather than the threshold to filter for it.
                "distance_threshold": 0.0,
            },
        )

        # Tell the model the tool exists and what to do with it.
        self.prompt_add_section(
            "Knowledge base",
            bullets=[
                "Search the knowledge base whenever a caller's situation could plausibly be covered by an agency procedure. This includes BOTH questions ('what are your hours?', 'where is the office?') AND reports or descriptions of incidents ('I want to report a barking dog', 'someone vandalized my fence', 'there's a stray dog').",
                "Do not rely on general or common-sense knowledge for anything agency-specific. If the caller's situation involves anything the agency might handle (noise, animals, vehicles, theft, vandalism, suspicious activity, lost property, permits, reports, court, jail, ride-along, vacation checks, neighborhood watch), call search_knowledge first.",
                "Re-search whenever the topic of the conversation changes. One search per call is almost never enough.",
                "Read the retrieved chunks before answering. Quote specific facts (addresses, hours, fees, response-time windows, escalation rules) verbatim from the result, do not improvise.",
                "Never invent procedural advice. If you find yourself about to suggest a step that is not in the retrieved chunks (for example, 'have you tried talking to the owner first?'), do not say it. Either search again with a better query, or follow the procedure the knowledge base actually gives.",
                "If the search returns nothing relevant, say so plainly and offer to transfer to a human dispatcher.",
            ],
        )

    # ------------------------------------------------------------------
    # Auth: disabled by design for this reference POC.
    # ------------------------------------------------------------------

    def _check_basic_auth(self, request: Any) -> bool:  # type: ignore[override]
        """
        Disable basic auth on the agent endpoint.

        The SDK normally generates a random password per process and rejects
        any request to /agent that does not include matching credentials. For
        this study reference we want a copy-pasteable URL that just works in
        the SignalWire dashboard without configuring auth headers, so we
        always grant access.

        Production note: re-enabling auth is a one-line removal of this
        override. Anyone exposing this code to the internet should do so.
        """
        return True

    # ------------------------------------------------------------------
    # Override on_summary so we have a clear hook for future side-effects.
    # ------------------------------------------------------------------

    def on_summary(self, summary: dict[str, Any] | None, raw_data: dict[str, Any] | None = None) -> None:
        """
        The SDK calls this on every post_prompt completion. The actual database
        write happens in main.py's /webhooks/post-call route (the SDK also POSTs
        there). This override exists so a reader sees where to add in-process
        analytics later, for example a print-line during local debugging.
        """
        # Intentionally minimal. The HTTP webhook path is the source of truth.
        return None
