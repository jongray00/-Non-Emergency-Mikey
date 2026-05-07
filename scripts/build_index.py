"""
scripts/build_index.py

Build the .swsearch knowledge index for Mikey's native_vector_search skill.

Purpose:
    Wrap the SignalWire Agents SDK's sw-search CLI in a one-line Python entry
    point so contributors do not have to remember the flag set. The agent in
    agent.py registers a tool called search_knowledge that loads this index
    at startup.

Depends on:
    The signalwire-agents[search] extra (provides the sw-search CLI plus
    sentence-transformers for the embedding model).

What this produces:
    knowledge/agency.swsearch in the project root. The agent looks for that
    exact path; do not rename without updating KNOWLEDGE_INDEX_PATH in agent.py.

Why markdown chunking:
    The source document at knowledge/agency_knowledge_base.md is structured
    so each `## Section` is a self-contained answer to one kind of caller
    question. The markdown chunking strategy splits at header boundaries and
    keeps the section title in chunk metadata, which is exactly what we want
    for retrieval.

Run from project root:
    python scripts/build_index.py
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SOURCE_DIR = ROOT / "knowledge"
OUTPUT_PATH = SOURCE_DIR / "agency.swsearch"


def _fail(msg: str) -> None:
    print(f"  fail  {msg}", file=sys.stderr)
    sys.exit(1)


def main() -> None:
    if not SOURCE_DIR.exists():
        _fail(f"source directory missing: {SOURCE_DIR}")

    # Prefer the sw-search shipped alongside the same Python that is running
    # this script (covers `.venv/bin/python scripts/build_index.py`). Fall
    # back to PATH so a user with a global pip install also works.
    same_python_bin = Path(sys.executable).parent / "sw-search"
    if same_python_bin.exists():
        sw_search = str(same_python_bin)
    else:
        sw_search = shutil.which("sw-search")
    if not sw_search:
        _fail(
            "sw-search CLI not found. Install the search extras: "
            "pip install 'signalwire-agents[search]'"
        )

    # Tags applied at build time are global to the index. They do not currently
    # filter the search at runtime in our agent, but they are useful provenance
    # if a reviewer cracks open the .swsearch SQLite file.
    cmd = [
        sw_search,
        str(SOURCE_DIR),
        # Each `## Section` in the markdown is a 6-16 sentence self-contained
        # answer. The "sentence" strategy at max-sentences=10 split the
        # longer sections (Agency contact info has 16 sentences) across
        # multiple chunks, so "office address" matched the wrong half. The
        # "paragraph" strategy with --split-newlines 2 splits ONLY on blank
        # lines, which matches the source layout exactly: paragraphs are
        # separated by blank lines and section boundaries are also blank
        # lines. Each chunk ends up being one cohesive paragraph or section.
        "--chunking-strategy", "paragraph",
        "--split-newlines", "2",
        "--file-types", "md",
        # Exclude README.md (meta-documentation about the knowledge base, not
        # facts a caller would ask about). Including it pollutes retrieval:
        # queries like "agency location" matched against "this document is
        # structured for retrieval..." instead of the real address chunk.
        "--exclude", "**/README.md",
        # The 768-dim mpnet model is the SDK default; the previous index
        # somehow ended up on MiniLM-L6-v2 (384-dim, less accurate). Pinning
        # explicitly so the index always uses the better embedding.
        "--model", "sentence-transformers/all-mpnet-base-v2",
        "--tags", "non_emergency,public_safety,agency_info",
        "--output", str(OUTPUT_PATH),
    ]

    print(f"  ...  building index at {OUTPUT_PATH}")
    print(f"  ...  command: {' '.join(cmd)}")
    result = subprocess.run(cmd, cwd=str(ROOT))
    if result.returncode != 0:
        _fail(f"sw-search exited with code {result.returncode}")

    size_kb = OUTPUT_PATH.stat().st_size // 1024
    print(f"  ok   wrote {OUTPUT_PATH} ({size_kb} KB)")
    print("  ok   restart the FastAPI app so the agent picks up the new index")


if __name__ == "__main__":
    main()
