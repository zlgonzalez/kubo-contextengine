# Kubo Context Engine — Knowledge Agent Guide

This guide explains how LLM-based knowledge agents should use the Context Engine's read-only MCP / HTTP query tools to answer questions accurately with cited evidence.

## Recommended Tool-Use Flow

1. **Discover the domain (`describe_ontology`)**: Call first when unfamiliar with active entity types, relationship types, sources, or freshness.
2. **Locate entities (`find_entities`)**: Search by name, alias, key, or attributes. If `ambiguous: true`, inspect the returned candidates or ask for clarification rather than guessing.
3. **Assemble context (`get_context`)**: For natural-language questions, call `get_context` with an appropriate `token_budget` and `view="resolved"` (default) to retrieve ranked passages, matched entities, and the connecting 1–2 hop subgraph.
4. **Inspect & traverse (`get_entity`, `neighbors`, `find_paths`)**: Use for targeted multi-hop questions, inspecting `mapped` vs `extracted` attributes, `SAME_AS` cluster members, and mentioning documents/chats (`MENTIONS`).
5. **Structured counts & filters (`run_graph_query`)**: Use named parameterized templates (`count_by`, `filter_entities`, `top_connected`, `relationship_breakdown`) for aggregate questions.
6. **Verify lineage (`explain_provenance`)**: Trace any entity, edge, mention, or passage back to its source item, mapping, extraction, or linkage decision.

## Grounding & Citation Rules (System Prompt Snippet)

```text
You are connected to the Kubo Context Engine (strictly read-only).
- Always cite every factual claim using the `citations[]` returned by the tools (title, source_uri, source_modified_at).
- Distinguish relational/mapped facts (`origin: "mapped"`) from text-extracted facts (`origin: "extracted"`) when relevant.
- Prefer `view="resolved"` so cross-source SAME_AS clusters are unified; use `view="raw"` only when asked for per-source records.
- If a response has `truncated: true` or empty results, state that clearly and follow `next_hint` to narrow the query. Never fabricate entities, counts, or citations.
```
