# Data Model: Context Engine (`016-context-engine`)

**Date**: 2026-11-30
**Database**: PostgreSQL 16 (`context_engine` database, with `age`, `pg_trgm`, `fuzzystrmatch` extensions) + LanceDB (`s3://lancedb/context_engine/`)

---

## 1. PostgreSQL Schemas & Tables

### 1.1 `registry` Schema (Versioned Operator Definitions)

All registry tables share versioning columns: `(version INT NOT NULL, status TEXT CHECK (status IN ('draft','active','deprecated')), created_at TIMESTAMPTZ NOT NULL, created_by TEXT NOT NULL)`. Only one `active` version is allowed per logical resource name (enforced via partial unique index `WHERE status = 'active'`).

- **`registry.entity_type`**
  - `id UUID PRIMARY KEY`
  - `name TEXT NOT NULL` (PascalCase identifier, e.g., `Customer`, `Person`)
  - `version INT NOT NULL`
  - `status TEXT NOT NULL` (`draft | active | deprecated`)
  - `attributes JSONB NOT NULL` — array of `{name, type, required, description}`
  - `key_fields TEXT[] NOT NULL` — natural/unique key attribute names
  - `aliases TEXT[] NOT NULL DEFAULT '{}'` — type-level synonyms
  - `extraction_guidance TEXT` — prompt guidance for LLM extraction
  - `examples JSONB NOT NULL DEFAULT '[]'` — example mentions/records
  - `survivorship JSONB NOT NULL DEFAULT '{}'` — attribute survivorship rules for resolved view (`default_strategy`: `mapped_first | most_recent | source_priority | most_complete | longest`, `source_order`: `TEXT[]`, per-attribute overrides)
  - `created_at TIMESTAMPTZ`, `created_by TEXT`
  - *Validation*: `name` matches `^[A-Z][A-Za-z0-9_]{1,63}$`, reserved names (`Chunk`, `Resolved*`) rejected; breaking changes (removing a required attribute or changing `key_fields` type while an active mapping depends on it) are blocked on activation.

- **`registry.relationship_type`**
  - `id UUID PRIMARY KEY`
  - `name TEXT NOT NULL` (`UPPER_SNAKE_CASE`, e.g., `WORKS_ON`, `OWNS`)
  - `version INT NOT NULL`, `status TEXT NOT NULL`
  - `from_types TEXT[] NOT NULL`, `to_types TEXT[] NOT NULL`
  - `attributes JSONB NOT NULL DEFAULT '[]'`
  - `extraction_guidance TEXT`
  - `created_at TIMESTAMPTZ`, `created_by TEXT`
  - *Validation*: reserved edge labels (`SAME_AS`, `POSSIBLE_SAME_AS`, `MENTIONS`) cannot be overridden by user definitions.

- **`registry.source`**
  - `id UUID PRIMARY KEY`
  - `name TEXT UNIQUE NOT NULL`
  - `source_type TEXT NOT NULL` (`iceberg | gdrive | gchat`)
  - `config JSONB NOT NULL` (warehouse/namespace/table, Drive folder/shared drive IDs, Chat space IDs, Iceberg table ACL grants)
  - `enabled BOOLEAN NOT NULL DEFAULT true`
  - `last_sync_at TIMESTAMPTZ`, `last_sync_status TEXT`, `watermark JSONB` (Iceberg `snapshot_id`, Drive `page_token`, Chat `last_message_ts`)
  - `created_at TIMESTAMPTZ`, `updated_at TIMESTAMPTZ`

- **`registry.mapping`**
  - `id UUID PRIMARY KEY`
  - `name TEXT NOT NULL`, `version INT NOT NULL`, `status TEXT NOT NULL`
  - `source_id UUID NOT NULL REFERENCES registry.source(id)`
  - `spec JSONB NOT NULL` — validated `MappingSpec` (`node_mapping`, `edge_mapping[]`, `join_table_mapping[]`, `column_to_node[]`, deterministic transforms, `on_missing_target`)
  - `created_at TIMESTAMPTZ`, `created_by TEXT`

- **`registry.linkage_ruleset`**
  - `id UUID PRIMARY KEY`
  - `name TEXT NOT NULL`, `version INT NOT NULL`, `status TEXT NOT NULL`
  - `kind TEXT NOT NULL` (`pair | mention`)
  - `entity_types TEXT[] NOT NULL`
  - `spec JSONB NOT NULL` — validated `LinkageRulesetSpec` (`blocking[]`, `max_block_size`, `comparisons[]`, `weights`, `thresholds: {match, possible}`, `engine: sql | splink`)
  - `created_at TIMESTAMPTZ`, `created_by TEXT`

---

### 1.2 `graph_mirror` Schema (SQL-Indexed Mirror of Apache AGE)

Updated in the **same PostgreSQL transaction** as `ag_catalog.cypher(...)` writes to `context_graph`.

- **`graph_mirror.vertex`**
  - `node_id TEXT PRIMARY KEY` — deterministic `<entity_type>:<sha256[:24]>` (or `Chunk:<source_id>:<chunk_hash>`)
  - `entity_type TEXT NOT NULL` (indexed)
  - `source_system TEXT NOT NULL` (`iceberg | gdrive | gchat | extracted`)
  - `source_id UUID REFERENCES registry.source(id)`
  - `source_item_id TEXT NOT NULL` (row key, Drive file ID, or Chat thread/message ID)
  - `origin TEXT NOT NULL` (`mapped | extracted | stub`)
  - `label TEXT NOT NULL` — primary display name (trigram GIN index `gin_trgm_ops`)
  - `normalized_key TEXT` (indexed with `entity_type`)
  - `properties JSONB NOT NULL DEFAULT '{}'`
  - `property_provenance JSONB NOT NULL DEFAULT '{}'` — `{attr: [{source_item_id, origin, updated_at, allowed_principals}]}`
  - `cluster_id TEXT NOT NULL` (indexed; defaults to `node_id` for singletons)
  - `mapping_id UUID`, `mapping_version INT`, `extraction_version TEXT`
  - `allowed_principals TEXT[] NOT NULL DEFAULT '{}'` (GIN index)
  - `source_modified_at TIMESTAMPTZ`, `updated_at TIMESTAMPTZ NOT NULL`

- **`graph_mirror.edge`**
  - `edge_id TEXT PRIMARY KEY`
  - `edge_type TEXT NOT NULL` (indexed; includes `MENTIONS`, `SAME_AS`, `POSSIBLE_SAME_AS`, and user-defined types)
  - `from_node_id TEXT NOT NULL REFERENCES graph_mirror.vertex(node_id) ON DELETE CASCADE` (indexed)
  - `to_node_id TEXT NOT NULL REFERENCES graph_mirror.vertex(node_id) ON DELETE CASCADE` (indexed)
  - `origin TEXT NOT NULL` (`mapped | extracted | linkage`)
  - `properties JSONB NOT NULL DEFAULT '{}'`
  - `confidence DOUBLE PRECISION`
  - `source_id UUID`, `source_item_id TEXT`, `mapping_id UUID`, `mapping_version INT`, `extraction_version TEXT`, `decision_id UUID`
  - `allowed_principals TEXT[] NOT NULL DEFAULT '{}'` (GIN index)
  - `updated_at TIMESTAMPTZ NOT NULL`

- **`graph_mirror.alias`**
  - `id BIGSERIAL PRIMARY KEY`
  - `node_id TEXT NOT NULL REFERENCES graph_mirror.vertex(node_id) ON DELETE CASCADE`
  - `entity_type TEXT NOT NULL`
  - `alias TEXT NOT NULL` (trigram GIN index)
  - `normalized_alias TEXT NOT NULL` (B-tree index on `(entity_type, normalized_alias)`)
  - `source TEXT NOT NULL` (`mapping | schema | confirmed_mention | manual`)
  - `source_id UUID` (composite B-tree index on `(source_id, source_item_id)`)
  - `source_item_id TEXT`
  - `confidence DOUBLE PRECISION`
  - `allowed_principals TEXT[] NOT NULL DEFAULT '{}'` (GIN indexed; fail-closed `FORCE ROW LEVEL SECURITY` via `contextengine.principals_json` JSONB `?|` policy)
  - `UNIQUE (node_id, normalized_alias)`

- **`graph_mirror.identity_cluster`**
  - `node_id TEXT PRIMARY KEY REFERENCES graph_mirror.vertex(node_id) ON DELETE CASCADE`
  - `cluster_id TEXT NOT NULL` (indexed)
  - `updated_at TIMESTAMPTZ NOT NULL`

---

### 1.3 `linkage` Schema (Decision Ledger & Review Queue)

- **`linkage.decision`**
  - `decision_id UUID PRIMARY KEY`
  - `kind TEXT NOT NULL` (`pair | mention`)
  - `node_a_id TEXT NOT NULL` (for `pair`: canonically `node_a_id < node_b_id`; for `mention`: `chunk_node_id`)
  - `node_b_id TEXT NOT NULL` (for `pair`: second entity `node_id`; for `mention`: resolved entity `node_id` or `NULL` if rejected)
  - `mention_id UUID` (populated when `kind = 'mention'`)
  - `ruleset_id UUID NOT NULL`, `ruleset_version INT NOT NULL`
  - `field_scores JSONB NOT NULL`
  - `total_score DOUBLE PRECISION NOT NULL`
  - `outcome TEXT NOT NULL` (`match | possible | non_match | human_match | human_non_match`)
  - `decided_by TEXT NOT NULL` (`rule` or `human:<verified_operator_id>`)
  - `decided_at TIMESTAMPTZ NOT NULL`
  - `status TEXT NOT NULL` (`active | overridden | invalidated`)
  - `UNIQUE (kind, node_a_id, node_b_id) WHERE status = 'active'`

- **`linkage.review_queue`**
  - `review_id UUID PRIMARY KEY`
  - `kind TEXT NOT NULL` (`pair | mention`)
  - `decision_id UUID REFERENCES linkage.decision(decision_id)`
  - `mention_id UUID`
  - `candidates JSONB NOT NULL` — ranked candidate entity IDs with per-field scores
  - `status TEXT NOT NULL` (`pending | accepted | rejected | invalidated`)
  - `resolved_by TEXT`, `resolved_at TIMESTAMPTZ`, `resolution_note TEXT`
  - `created_at TIMESTAMPTZ NOT NULL`

**State Transitions (`linkage.decision`)**:
- `rule` creates `active` (`match` → creates `SAME_AS` edge + updates cluster; `possible` → enqueues `review_queue` item; `non_match` → no edge).
- Human `accept` marks prior automatic decision `overridden`, inserts `active` `human_match`, creates `SAME_AS` (or `MENTIONS` + alias), unions cluster.
- Human `reject` marks prior decision `overridden`, inserts `active` `human_non_match` (prevents re-proposal), removes `SAME_AS` if present, recomputes/splits cluster.
- Human `undo` marks human decision `overridden`, removes `SAME_AS`, recomputes/splits cluster.
- Source delete/edit invalidating a match marks decision `invalidated`, removes `SAME_AS`, recomputes/splits cluster.

---

### 1.4 `extraction` Schema (Chunk Cache & Mentions)

- **`extraction.chunk_cache`**
  - `chunk_hash TEXT NOT NULL` (SHA-256 of normalized chunk text)
  - `schema_version TEXT NOT NULL` (composite hash of active entity/relationship type versions)
  - `model_name TEXT NOT NULL`, `model_version TEXT NOT NULL`
  - `extracted_payload JSONB NOT NULL` (validated mentions + relationships)
  - `created_at TIMESTAMPTZ NOT NULL`
  - `PRIMARY KEY (chunk_hash, schema_version, model_name, model_version)`

- **`extraction.mention`**
  - `mention_id UUID PRIMARY KEY`
  - `chunk_id TEXT NOT NULL` (matches LanceDB `chunk_id` and AGE `Chunk` vertex `node_id`)
  - `source_item_id TEXT NOT NULL`
  - `entity_type TEXT NOT NULL`
  - `surface_text TEXT NOT NULL`
  - `span_start INT NOT NULL`, `span_end INT NOT NULL`
  - `extracted_attributes JSONB NOT NULL DEFAULT '{}'`
  - `extraction_confidence DOUBLE PRECISION NOT NULL`
  - `linked_node_id TEXT REFERENCES graph_mirror.vertex(node_id) ON DELETE SET NULL`
  - `link_score DOUBLE PRECISION`
  - `link_status TEXT NOT NULL` (`linked | review | new_entity | rejected`)
  - `decision_id UUID REFERENCES linkage.decision(decision_id)`
  - `extraction_version TEXT NOT NULL`
  - `created_at TIMESTAMPTZ NOT NULL`

---

### 1.5 `acl`, `query`, and `eval` Schemas

- **`acl.item_acl`**: `(source_id UUID, source_item_id TEXT, allowed_principals TEXT[] NOT NULL, synced_at TIMESTAMPTZ, PRIMARY KEY (source_id, source_item_id))`
- **`acl.principal_group`**: `(user_id TEXT NOT NULL, principal TEXT NOT NULL, synced_at TIMESTAMPTZ, PRIMARY KEY (user_id, principal))` — maps verified OIDC user subject/email to all principals (`user:<email>`, `group:<id>`, `domain:<org>`, `public`).
- **`query.audit_log`**: `(request_id UUID PRIMARY KEY, principal TEXT NOT NULL, tool_name TEXT NOT NULL, params_hash TEXT NOT NULL, view_mode TEXT NOT NULL, result_count INT NOT NULL, latency_ms INT NOT NULL, truncated BOOLEAN NOT NULL, error_code TEXT, created_at TIMESTAMPTZ NOT NULL)`
- **`eval.question_set`**: `(id UUID PRIMARY KEY, name TEXT UNIQUE NOT NULL, questions JSONB NOT NULL, created_at TIMESTAMPTZ)`
- **`eval.run_result`**: `(run_id UUID PRIMARY KEY, question_set_id UUID REFERENCES eval.question_set(id), config_snapshot JSONB, metrics JSONB NOT NULL, per_question JSONB NOT NULL, created_at TIMESTAMPTZ NOT NULL)`

---

## 2. Apache AGE Property Graph (`context_graph`)

- **Vertex Labels**:
  - Dynamically provisioned per active `registry.entity_type` (e.g., `Customer`, `Person`, `Project`, `Incident`). Properties: `node_id`, `label`, `origin`, `source_system`, `source_item_id`, `cluster_id`, plus entity attributes.
  - Built-in `Chunk` vertex label: `node_id` (`chunk_id`), `source_system`, `source_item_id`, `source_uri`, `title`, `chunk_index`, `source_modified_at`.
- **Edge Labels**:
  - Dynamically provisioned per active `registry.relationship_type` (e.g., `WORKS_ON`, `OWNS`). Properties: `edge_id`, `origin` (`mapped | extracted`), `confidence`, `source_item_id`, `mapping_id`, `extraction_version`.
  - Built-in `MENTIONS` (`Chunk` → entity): `edge_id`, `span_start`, `span_end`, `confidence`, `link_score`, `decision_id`, `target_origin`.
  - Built-in `SAME_AS` (entity → entity, canonical `from < to`, queried undirected): `decision_id`, `score`, `outcome`, `ruleset_id`, `ruleset_version`, `decided_at`.
  - Built-in `POSSIBLE_SAME_AS` (excluded from default traversals).

---

## 3. LanceDB Unstructured Store (`s3://lancedb/context_engine/`)

Table: `context_chunks`

| Column | Arrow Type | Description |
|--------|------------|-------------|
| `chunk_id` | `utf8` | Deterministic PK (`<source_id>:<source_item_id>:<chunk_index>`) |
| `source_id` | `utf8` | Registered source UUID |
| `source_type` | `utf8` | `iceberg \| gdrive_doc \| gdrive_sheet \| gdrive_slide \| gchat` |
| `source_item_id` | `utf8` | File ID, thread ID, or table row key |
| `source_uri` | `utf8` | Clickable link/URI for citations |
| `title` | `utf8` | Document title, space name, or table name |
| `owner` | `utf8` | Document owner / message sender |
| `structure_path` | `utf8` | Heading path, sheet tab name, slide number, or thread ID |
| `chunk_index` | `int32` | Position within source item |
| `text` | `utf8` | Chunk text (Tantivy FTS indexed) |
| `vector` | `fixed_size_list<float32>` | Embedding from LiteLLM gateway (IVF-PQ/HNSW indexed) |
| `embedding_model` | `utf8` | Gateway model name + version (FR-056) |
| `linked_entity_ids` | `list<utf8>` | Resolved `node_id`s from `MENTIONS` |
| `linked_cluster_ids` | `list<utf8>` | Resolved `cluster_id`s for resolved-view filtering |
| `linked_entity_types` | `list<utf8>` | Distinct entity types mentioned in chunk |
| `allowed_principals` | `list<utf8>` | Denormalized ACL principals for pushdown `WHERE` filtering |
| `source_modified_at` | `timestamp[us, tz=UTC]` | Source timestamp for freshness & time-range filters |
| `ingested_at` | `timestamp[us, tz=UTC]` | Last ingestion timestamp |


---

## Migration Alignment Notes (`003`–`006`)

- `graph_mirror.vertex`, `graph_mirror.edge`, `graph_mirror.alias`, and `extraction.mention` enforce `FORCE ROW LEVEL SECURITY` for `context_engine_ro` via `allowed_principals && acl.current_principals()` bound once per transaction by `acl.set_request_principals(TEXT[])` (Migrations `003`–`004`).
- `graph_mirror.alias` includes `source_id`, `source_item_id`, `confidence`, and `allowed_principals`; `linkage.decision.ruleset_id` is nullable for human-only adjudications (Migration `003`).
- `extraction.mention` includes `source_id UUID REFERENCES registry.source(id) ON DELETE CASCADE` and `allowed_principals TEXT[]` with GIN and `(source_id, source_item_id)` indexes for scoped ACL revocation (Migrations `004`, `006`).
- Apache AGE vertex/edge label tables (`context_graph."<Label>"`) receive functional B-tree indexes on `node_id` and `edge_id` properties when provisioned by `AgeGraphClient.ensure_vlabel` / `ensure_elabel`.
- CocoIndex v1.3 incremental flow state is persisted in local LMDB (`COCOINDEX_DB_PATH`).
