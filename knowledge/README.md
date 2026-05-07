# Public Safety Agency Knowledge Base

A reference knowledge document for the Emergency Mikey non-emergency triage agent.

This file is the source of truth for facts the agent needs to answer caller information
requests. It is indexed by the SignalWire Agents SDK `native_vector_search` skill, which
exposes a `search_knowledge` tool to the agent. When a caller asks about hours, services,
how to file a report, or any other agency-specific question, the agent searches this
document and uses the retrieved chunks to answer.

## About this document

The content below is fictional and intentionally generic. It uses the placeholder
agency name "the agency" rather than naming a specific public safety organization.
Phone numbers all use the five-five-five prefix that North American fiction has
reserved for use in scripts and demos, so none of the numbers in this document
will ever ring a real line. Addresses, hours, and program names are believable
but invented.

## How this document is optimized for retrieval

This file is structured to work well with the SignalWire SDK's recommended
markdown chunking strategy. A few specific authoring choices are worth
calling out, because they apply to any knowledge base built for an agent
of this kind.

Each `## Section` is a self-contained answer. With the markdown chunking
strategy, header boundaries define chunk boundaries. The agent retrieves
one complete topic at a time rather than a mid-paragraph fragment, and
section hierarchy is preserved in chunk metadata so the agent knows which
topic each chunk came from.

Sections are sized to roughly eight to twelve sentences. The SignalWire
knowledge search guide recommends five to ten sentences per chunk for
retrieval quality. FAQ-style answers tend to run slightly longer because
completeness matters more than tightness. Sections that grow much beyond
this range should be split into sub-topics with their own headers.

Sections are written as descriptive prose, not as literal question-answer
pairs. Embedding-based search matches on meaning rather than keywords,
so a section titled "Filing a noise complaint" will be retrieved by queries
like "how do I report noise" or "loud neighbors at night" without needing
the question phrasing in the source.

Numbers, addresses, and abbreviations are spelled out in word form.
Retrieved chunks are read aloud by the agent's text-to-speech voice,
and TTS engines mispronounce or skip symbols, raw digit strings, and
uncommon abbreviations. Pre-processing the source text avoids those
failure modes at runtime.

Each section is written to stand alone. A reader who jumps to any single
section gets a complete answer without needing to have read what came
before. This protects retrieval quality when chunks surface out of order,
which is the normal case for vector search.

## How to build the search index

This file lives at `/knowledge/agency_knowledge_base.md` in the repository.
The SignalWire Agents SDK ships with a `sw-search` CLI tool that converts
markdown into a portable `.swsearch` index file containing the vector
embeddings. The agent loads the index at startup and queries it on demand
when a caller asks an information question.

To build the index, run the following from the repository root:

```
sw-search ./knowledge \
  --chunking-strategy markdown \
  --file-types md \
  --output ./knowledge/agency.swsearch
```

The `markdown` chunking strategy is explicitly recommended by the SignalWire
knowledge search guide for documentation of this kind. It chunks at header
boundaries, preserves section hierarchy in chunk metadata, and detects code
blocks automatically. This matches the document structure: each `## Section`
becomes one retrievable chunk that the agent can read aloud in isolation.

To filter results by category at search time, apply tags during the build:

```
sw-search ./knowledge \
  --chunking-strategy markdown \
  --tags non_emergency,public_safety,agency_info \
  --output ./knowledge/agency.swsearch
```

Tags applied at build time are global to all chunks in the index. For
per-category tagging, split the knowledge base into multiple markdown files
in topic-named subdirectories and build separate indexes per category.

After building, the agent registers the index in `agent.py` by file path:

```python
self.add_skill("native_vector_search",
    index_file="./knowledge/agency.swsearch",
    tool_name="search_knowledge",
    tool_description="Search the agency knowledge base for facts about hours, services, reporting procedures, permits, court and jail information, and community programs.",
    count=3,
    distance_threshold=0.3,
)
```

When this markdown file changes, rebuild the index with the same `sw-search`
command. The agent will pick up the new index on its next start. The build
step is fast (a few seconds for a document of this size) because embeddings
only need to be computed once per chunk.

---
