# MCP Tool Contract: Context Engine Agent Query Interface

**Protocol**: Model Context Protocol (MCP) via FastMCP (`stdio` and Streamable HTTP)
**Access Mode**: Strictly read-only (PostgreSQL `context_engine_ro` role + `default_transaction_read_only = on`; LanceDB read-only)
**Authentication (FR-058)**: Every HTTP MCP request MUST carry a verified end-user `Authorization: Bearer <jwt>` validated against the organization's OIDC JWKS. Requests with missing, expired, or invalid tokens fail with `FORBIDDEN`. The engine never trusts an agent-asserted user ID.

---

## Shared Response Envelope

Every tool returns this JSON structure:

```json
{
  "data": {},
  "view": "resolved",
  "citations": [
    {
      "citation_id": "cit_01",
      "source_system": "gdrive_doc",
      "source_uri": "https://docs.google.com/document/d/abc",
      "title": "Q4 Acme Renewal Notes",
      "source_modified_at": "2026-11-28T14:22:00Z",
      "chunk_index": 2,
      "origin": "extracted",
      "mapping_id": null,
      "extraction_version": "v3:gpt-4o-2026-08",
      "linkage_decision_id": "d8f2...",
      "confidence": 0.94
    }
  ],
  "freshness": {
    "iceberg_crm": "2026-11-30T18:00:00Z",
    "gdrive_sales": "2026-11-30T17:55:00Z",
    "gchat_support": "2026-11-30T18:01:00Z"
  },
  "truncated": false,
  "warnings": [],
  "next_hint": null
}
```

## Shared Error Contract

```json
{
  "error": {
    "code": "UNKNOWN_ENTITY_TYPE | AMBIGUOUS_ENTITY | LIMIT_EXCEEDED | FORBIDDEN | TIMEOUT | INVALID_QUERY",
    "message": "Human-readable explanation",
    "hint": "Actionable corrective guidance (e.g., valid entity types or candidate IDs)",
    "candidates": []
  }
}
```

---

## Tool Definitions

### 1. `describe_ontology`
- **Purpose**: Discover active entity types, attributes, relationship types, `SAME_AS` / `MENTIONS` semantics, registered sources, and per-source freshness. Agents should call this first when unfamiliar with the domain.
- **Input**: `{}` (no required parameters)
- **Output (`data`)**: `{ entity_types[], relationship_types[], identity_semantics, sources[{name, source_type, last_sync_at, item_count}] }`

### 2. `search_context`
- **Purpose**: Hybrid (vector + full-text RRF) search over unstructured passages.
- **Input**:
  - `query: str` (required)
  - `source_types: list[str] | None`
  - `entity_ids: list[str] | None`
  - `entity_type: str | None`
  - `owner: str | None`
  - `time_from: datetime | None`, `time_to: datetime | None`
  - `view: "raw" | "resolved" = "resolved"`
  - `limit: int = 10` (hard cap: 50)
  - `cursor: str | None`
- **Output (`data`)**: `{ passages[{chunk_id, text, score, citation_id, linked_entity_ids[], structure_path}], next_cursor }`

### 3. `find_entities`
- **Purpose**: Search/lookup entities by type, key, name, alias, or attribute filters with fuzzy trigram matching. Never silently picks one on ambiguity.
- **Input**:
  - `query: str | None`
  - `entity_type: str | None`
  - `key: str | None`
  - `filters: dict[str, Any] | None`
  - `view: "raw" | "resolved" = "resolved"`
  - `limit: int = 10` (hard cap: 50)
- **Output (`data`)**: `{ entities[{id, entity_type, label, match_score, aliases[], origin, cluster_size}], ambiguous: bool }`

### 4. `get_entity`
- **Purpose**: Retrieve full details of one entity (or resolved cluster): attributes labeled by `origin` (`mapped` vs `extracted`), contributing source records, `SAME_AS` cluster members & scores, relationship counts by type, and top mentioning documents/chats via `MENTIONS`.
- **Input**:
  - `entity_id: str` (required; accepts `node_id` or `cluster_id`)
  - `view: "raw" | "resolved" = "resolved"`
  - `mentions_limit: int = 10` (hard cap: 50)
- **Output (`data`)**: `{ entity{id, entity_type, label, attributes{attr: {value, origin, citation_id}}, cluster_members[], same_as_links[], relationship_counts{}, mentions[{chunk_id, excerpt, span, confidence, link_score, citation_id}]} }`

### 5. `neighbors`
- **Purpose**: Bounded multi-hop graph traversal from a starting entity.
- **Input**:
  - `entity_id: str` (required)
  - `relationship_types: list[str] | None` (validated against active ontology + `MENTIONS`)
  - `direction: "out" | "in" | "both" = "both"`
  - `include_mentions: bool = false`
  - `max_hops: int = 1` (hard cap: 4)
  - `view: "raw" | "resolved" = "resolved"`
  - `limit: int = 25` (hard cap: 100)
- **Output (`data`)**: `{ nodes[], edges[{edge_id, edge_type, from_id, to_id, origin, confidence, properties, citation_id}] }`

### 6. `find_paths`
- **Purpose**: Find shortest path(s) between two entities (optionally traversing `Chunk` vertices via `MENTIONS`).
- **Input**:
  - `from_entity_id: str`, `to_entity_id: str` (required)
  - `relationship_types: list[str] | None`
  - `include_mentions: bool = false`
  - `max_hops: int = 3` (hard cap: 4)
  - `view: "raw" | "resolved" = "resolved"`
  - `limit: int = 5` (hard cap: 20)
- **Output (`data`)**: `{ paths[{hops, nodes[], edges[]}] }`

### 7. `get_context`
- **Purpose**: Assemble a ranked, deduplicated GraphRAG context bundle for a natural-language question within a token budget. Seeds graph traversal from caller-provided `seed_entity_ids`, question label/alias matches, and ACL-visible `linked_entity_ids` from retrieved passages (in passage-rank order), then expands up to `max_hops` over domain relationships (excluding `MENTIONS` edges so document chunks do not starve the edge budget).
- **Input**:
  - `question: str` (required)
  - `seed_entity_ids: list[str] | None`
  - `view: "raw" | "resolved" = "resolved"`
  - `max_hops: int = 2` (hard cap: 3)
  - `token_budget: int = 4000` (hard cap: 16000)
- **Output (`data`)**: `{ passages[], entities[], relationships[], token_count }` (plus `citations[]`, `freshness`, `truncated` in envelope)

### 8. `run_graph_query`
- **Purpose**: Execute a bounded aggregate or filtered structured query using ontology-generated parameterized templates (`count_by`, `filter_entities`, `top_connected`, `relationship_breakdown`).
- **Input**:
  - `template: str` (required unless raw mode enabled)
  - `params: dict[str, Any]`
  - `view: "raw" | "resolved" = "resolved"`
  - `limit: int = 50` (hard cap: 200)
  - `raw_query: str | None` (disabled by default; when explicitly enabled by operator config, passes single-statement read-only allowlist validator + mandatory `LIMIT`)
- **Output (`data`)**: `{ columns[], rows[], row_count }`

### 9. `explain_provenance`
- **Purpose**: Return full lineage for any entity, edge, mention, or chunk ID (source item, mapping/extraction/linkage rule version, per-field scores, text span, ingestion run timestamp). Filtered by caller's ACLs (FR-046).
- **Input**:
  - `target_id: str` (required)
  - `target_kind: "entity" | "edge" | "mention" | "chunk"`
- **Output (`data`)**: `{ origin, source_item, rule_ref, scores, span, decided_by, decided_at }`
