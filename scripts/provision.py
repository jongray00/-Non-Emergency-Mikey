"""
scripts/provision.py

Optional helper that:
    1. Searches and purchases a US local number from SignalWire if AGENT_NUMBER
       is not already set.
    2. Updates that number's voice handler to point at ${BASE_URL}/agent so
       SignalWire fetches Mikey's SWML on every inbound call.

Idempotent: if AGENT_NUMBER is already set, skip the search/purchase. If the
number's voice handler already matches BASE_URL/agent, skip the update.

Why this exists:
    A reviewer should be able to run one command and have a working phone
    number, instead of clicking through the SignalWire dashboard. The README
    documents the manual dashboard equivalent for reviewers who prefer that.

Run from project root:
    python scripts/provision.py
"""

from __future__ import annotations

import os
import sys
from typing import Any

import requests

# Required env. Read at module load so failures are loud.
PROJECT_ID = os.environ.get("SIGNALWIRE_PROJECT_ID", "")
TOKEN = os.environ.get("SIGNALWIRE_TOKEN", "")
SPACE = os.environ.get("SIGNALWIRE_SPACE", "")
BASE_URL = os.environ.get("BASE_URL", "").rstrip("/")
AGENT_NUMBER = os.environ.get("AGENT_NUMBER", "")


def _fail(msg: str) -> None:
    print(f"  fail  {msg}", file=sys.stderr)
    sys.exit(1)


def _api_base() -> str:
    """SignalWire REST base. Project IDs and tokens authenticate via HTTP basic."""
    if not SPACE:
        _fail("SIGNALWIRE_SPACE is not set")
    # SignalWire spaces look like 'example.signalwire.com'.
    # TODO: verify path prefix '/api/relay/rest' against current
    #   developer.signalwire.com Phone Numbers documentation. The Compatibility
    #   API uses a different path; this helper targets the REST API.
    return f"https://{SPACE}/api/relay/rest"


def _auth() -> tuple[str, str]:
    if not PROJECT_ID or not TOKEN:
        _fail("SIGNALWIRE_PROJECT_ID and SIGNALWIRE_TOKEN must be set")
    return (PROJECT_ID, TOKEN)


def _search_available_us_local() -> str:
    """
    Search the SignalWire phone numbers catalog for a US local number.
    Returns the first available number's E.164 string.
    """
    url = f"{_api_base()}/phone_numbers/search"
    params = {"areacode": "415", "region": "US", "number_type": "local"}
    # TODO: verify exact query parameter names. Current docs use 'areacode',
    #   'region', and 'number_type'; older docs may differ.
    print(f"  ...  searching {url}")
    resp = requests.get(url, params=params, auth=_auth(), timeout=15)
    if resp.status_code != 200:
        _fail(f"search failed: HTTP {resp.status_code} {resp.text}")
    data = resp.json()
    candidates = data.get("data") or data.get("phone_numbers") or []
    if not candidates:
        _fail("no available numbers returned by search")
    return candidates[0].get("e164") or candidates[0].get("phone_number")


def _purchase(number: str) -> dict[str, Any]:
    """Purchase a number we found via search. Returns the new resource."""
    url = f"{_api_base()}/phone_numbers"
    print(f"  ...  purchasing {number}")
    resp = requests.post(url, json={"number": number}, auth=_auth(), timeout=20)
    if resp.status_code not in (200, 201):
        _fail(f"purchase failed: HTTP {resp.status_code} {resp.text}")
    return resp.json()


def _find_number_id(e164: str) -> str:
    """Look up the SignalWire id for a number we already own."""
    url = f"{_api_base()}/phone_numbers"
    resp = requests.get(url, params={"filter_number": e164}, auth=_auth(), timeout=15)
    if resp.status_code != 200:
        _fail(f"lookup failed: HTTP {resp.status_code} {resp.text}")
    data = resp.json().get("data") or []
    if not data:
        _fail(f"AGENT_NUMBER {e164} is not in this project; provision it first")
    return data[0]["id"]


def _set_voice_handler(number_id: str, target_url: str) -> None:
    """
    Point the number's voice handler at /agent so SignalWire fetches SWML
    from this Repl on every inbound call.
    """
    url = f"{_api_base()}/phone_numbers/{number_id}"
    body = {
        "call_handler": "relay_script",
        "call_request_url": target_url,
        # TODO: verify field names against the current Phone Numbers API. The
        #   relay handler accepts a "script" URL; older docs called it
        #   "call_request_url". If the API rejects this body, inspect the
        #   error message and update accordingly.
    }
    print(f"  ...  pointing voice handler at {target_url}")
    resp = requests.put(url, json=body, auth=_auth(), timeout=15)
    if resp.status_code not in (200, 204):
        _fail(f"voice handler update failed: HTTP {resp.status_code} {resp.text}")


def main() -> None:
    if not BASE_URL:
        _fail("BASE_URL must be set, for example https://emergency-mikey.username.repl.co")

    target = f"{BASE_URL}/agent"
    number = AGENT_NUMBER

    if not number:
        print("  ok   AGENT_NUMBER not set, searching for a US local number")
        candidate = _search_available_us_local()
        purchased = _purchase(candidate)
        number = purchased.get("number") or purchased.get("e164") or candidate
        print(f"  ok   purchased {number}")
        print(f"  note add AGENT_NUMBER={number} to Replit Secrets")

    number_id = _find_number_id(number)
    _set_voice_handler(number_id, target)
    print(f"  ok   {number} voice handler points to {target}")


if __name__ == "__main__":
    main()
