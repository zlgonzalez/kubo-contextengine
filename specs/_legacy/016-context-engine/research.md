# Phase 0 Research: Context Engine (`016-context-engine`)

**Date**: 2026-11-30
**Branch**: `016-context-engine`
**Repos**: `kubo-contextengine` (application, CLI, flows, query service) + `kubo-datastack` (PostgreSQL + AGE, Lakekeeper, MinIO/S3, LanceDB, Compose service)

---

## 1. PostgreSQL 16 + Apache AGE + Fuzzy Matching in `kubo-datastack`

- **Decision**: Build a lightweight custom PostgreSQL 16 image (`docker/postgres/Dockerfile` in `kubo-datastack`, based on `postgres:16-bookworm` or `apache/age:release_PG16_1.5.0`) that includes Apache AGE alongside PostgreSQL's contrib extensions `pg_trgm` and `fuzzystrmatch`. Update `config/postgres/postgresql.conf` to add `shared_preload_libraries = 'age'` while keeping `wal_level = logical`, `max_wal_senders = 10`, and `max_replication_slots = 10` untouched for RisingWave CDC. Provision a dedicated `context_engine` database via `docker/postgres/init-context-engine.sql` with `age`, `pg_trgm`, and `fuzzystrmatch` enabled, a dedicated `cocoindex` state schema, and a least-privilege `context_engine_ro` role (`CONNECT`, `USAGE`, `SELECT` on mirror/registry/linkage/acl schemas, `USAGE` on `ag_catalog` and the `context_graph` schema, `ALTER ROLE context_engine_ro SET default_transaction_read_only = on`).
- **Rationale**: Keeps the single-Postgres microVM footprint (≤ 2.5–4 GB RAM) of `kubo-datastack` intact, avoids introducing a separate JVM graph database (e.g., Neo4j), preserves RisingWave CDC and Lakekeeper isolation, and gives the Context Engine both Cypher graph traversal (AGE) and indexed trigram/phonetic/Levenshtein SQL queries (`pg_trgm`, `fuzzystrmatch`) in one transactional store.
- **Alternatives considered**:
  - *Separate Neo4j / Memgraph container*: Rejected due to RAM overhead (~1–2 GB extra) and loss of transactional consistency between the graph, decision ledger, and relational mirror.
  - *`postgres:16-alpine` with runtime compilation*: Rejected because Alpine musl builds of Apache AGE are brittle; Debian `postgres:16-bookworm` or official `apache/age` PG16 base image is reliable and still compact.

## 2. Incremental Dataflow Runtime (CocoIndex)

- **Decision**: Use `cocoindex` (Python 3.12+) backed by PostgreSQL (`cocoindex_state` schema in `context_engine` DB) as the incremental indexing and transformation runtime, with modular flow definitions per source family:
  - **Iceberg Source**: Custom CocoIndex source connector using `pyiceberg` against `kubo-datastack`'s Lakekeeper REST catalog (`LAKEKEEPER_URI`, `S3_ENDPOINT`, warehouse `lakehouse`). Tracks Iceberg `snapshot_id` per table and reads incremental snapshot diffs (appends/overwrites/deletes) so only changed rows are processed.
  - **Google Drive Source (Docs, Sheets, Slides)**: Custom Drive API v3 connector (or CocoIndex Google Drive connector extended with `changes.list` page tokens and permissions capture). MIME-aware parsing: Docs exported as Markdown/plain text with heading hierarchy; Sheets read per-tab as structured rows (feeding the relational-to-graph mapping engine) plus optional text summary chunks; Slides extracted per-slide with speaker notes. Captures Drive `permissions.list` (users, groups, domain, anyone) on sync and on permission change events.
  - **Google Chat Source**: Custom connector using Google Chat API (`spaces.messages.list`, thread grouping by `thread.name`, watermarked by `lastActiveTime` / `createTime`), scoped by configured space allowlist, capturing space memberships (`spaces.members.list`) for ACL snapshots.
- **Rationale**: CocoIndex provides built-in incremental lineage tracking, deterministic keying, and deletion propagation across targets. Custom Python connectors for PyIceberg, Drive (with ACLs + Sheets), and Chat give full control over incremental watermarks, structured tab extraction, and permission snapshots while reusing CocoIndex's flow orchestration and caching.
- **Alternatives considered**:
  - *Airbyte / dlt + custom orchestration*: Rejected because it lacks CocoIndex's integrated chunking, lineage-tracked deletion propagation, and Python-native transformation pipeline.
  - *Pure cron scripts without CocoIndex*: Rejected due to manual state-tracking boilerplate and fragile tombstone cleanup across two stores.

## 3. Dual Target Architecture (LanceDB + Apache AGE + SQL Mirror)

- **Decision**:
  - **LanceDB (Unstructured Context)**: Store chunks, embeddings, source metadata, linked entity IDs, and denormalized `allowed_principals` in LanceDB tables under `kubo-datastack`'s `s3://lancedb/` bucket (`LANCEDB_URI`), reusing `kubo-datastack`'s existing LanceDB compaction and version-pruning tooling (`make lancedb-compact`). Build both IVF-PQ/HNSW vector index and Tantivy full-text index for hybrid search (Reciprocal Rank Fusion).
  - **PostgreSQL + Apache AGE + Relational Mirror**: Implement a custom CocoIndex target exporter that atomically writes to:
    1. Apache AGE property graph (`context_graph`) via parameterized `ag_catalog.cypher(...)` calls for entity vertices (labeled by entity type), `Chunk` vertices, typed edges, `MENTIONS` edges, and `SAME_AS` edges.
    2. A SQL-queryable relational mirror (`graph_mirror.vertex`, `graph_mirror.edge`, `graph_mirror.alias`, `graph_mirror.identity_cluster`) in the same PostgreSQL transaction.
- **Rationale**: Apache AGE excels at multi-hop Cypher traversals, while PostgreSQL relational tables with B-tree, `pg_trgm` GIN, and `allowed_principals` GIN indexes make entity lookup, blocking, incremental linkage, ACL pushdown, and audit joins orders of magnitude faster and simpler at the target scale (10M rows, 100K docs, 5M chat messages). Keeping both in one Postgres transaction prevents drift.
- **Alternatives considered**:
  - *AGE-only without SQL mirror*: Rejected because AGE property filtering lacks native `pg_trgm` GIN and array-overlap GIN indexes needed for sub-3s p95 filtered queries and sub-quadratic record linkage blocking at 10M-row scale.
  - *pgvector instead of LanceDB*: Rejected because `kubo-datastack` already standardizes on S3-backed LanceDB for unstructured/vector storage and compaction.

## 4. LiteLLM-Backed AI Gateway Integration (FR-055, FR-056, FR-057)

- **Decision**: Route **100%** of LLM extraction calls, embedding calls (document chunks, entity descriptions, query text), and optional semantic-similarity calls through a single OpenAI-compatible client configured with `AI_GATEWAY_BASE_URL` and `AI_GATEWAY_API_KEY` (pointing at the organization's LiteLLM proxy). Configure model names per purpose (`EXTRACTION_MODEL`, `EMBEDDING_MODEL`, `LINKAGE_EMBEDDING_MODEL`) and record `(model_name, model_version/fingerprint, prompt_schema_version)` on every cached extraction and embedding. Implement bounded exponential backoff with jitter on HTTP 429/5xx/timeouts, strict Pydantic validation of structured LLM outputs (rejecting malformed payloads without writing unverified graph facts), and graceful degradation so read-only queries that only need stored data continue working during gateway outages.
- **Rationale**: Satisfies FR-055–FR-057 cleanly: the engine never holds provider-specific SDK keys or bypasses organizational governance, model upgrades trigger targeted re-processing via version keys, and transient gateway failures never corrupt the graph.
- **Alternatives considered**:
  - *Direct Anthropic/OpenAI/Vertex SDK calls*: Rejected by FR-055.

## 5. Relational-to-Graph Mapping Engine

- **Decision**: Represent mappings as versioned Pydantic specs (`MappingSpec`) stored in `registry.mapping` and exportable as YAML/JSON. Support four mapping primitives:
  - `node_mapping` (table/sheet → entity type, composite/single key, label, aliases, column transforms, row filter)
  - `edge_mapping` (FK column(s) → typed edge, direction, properties, `on_missing_target`: `skip | create_stub_node | error`)
  - `join_table_mapping` (many-to-many table → typed edge with properties)
  - `column_to_node` (column value promotion → deduplicated entity node + edge)
  Evaluate transforms using a closed, deterministic vocabulary (`rename`, `cast`, `trim`, `lower`, `upper`, `regex_extract`, `concat`, `constant`, `coalesce`) — no `eval` or arbitrary Python execution. Derive deterministic `node_id` as `<entity_type>:<sha256(source_system + '\x1f' + normalized_keys)[:24]>`. Tag every derived vertex/edge with `(mapping_id, mapping_version, source_row_key)` for surgical incremental updates/deletions. Implement `mapping suggest` by introspecting Iceberg schemas (PyIceberg) and optional PostgreSQL `information_schema` FK metadata + `*_id` naming heuristics.
- **Rationale**: Deterministic IDs make re-syncs and FK edge creation idempotent without extra lookups, while a closed transform vocabulary prevents code-injection risks and keeps previews fast and reproducible.
- **Alternatives considered**:
  - *Jinja2 / Python lambda transforms*: Rejected for security and non-determinism reasons.

## 6. Record Linkage & Unstructured Mention Linking

- **Decision**: Define a pluggable `LinkageEngine` interface with:
  - **Default implementation (`PostgresSqlLinkageEngine`)**: Uses PostgreSQL `pg_trgm` (`similarity`, `%` operator with GIN index), `fuzzystrmatch` (`soundex`, `dmetaphone`, `levenshtein`), normalized exact keys, numeric/date proximity, and optional embedding cosine similarity (against stored entity embeddings). Runs incrementally: for each new/updated vertex, computes blocking keys (with configurable `max_block_size` cap to prevent quadratic blowup on common values), fetches candidates, scores per-field comparators, computes weighted sum, and classifies into `match` (≥ T1), `possible` (T2 ≤ s < T1), or `non_match` (< T2).
  - **Optional adapter (`SplinkLinkageEngine`)**: Fellegi-Sunter probabilistic model over DuckDB for operators who want EM-trained `m`/`u` weights, emitting the exact same `LinkageDecision` ledger entries.
  - **Unstructured Extraction + Mention Linking**: After chunking, run a fast Aho-Corasick / trigram dictionary pre-pass against `graph_mirror.alias` followed by LLM structured extraction via the LiteLLM gateway (cached in `extraction.chunk_cache` keyed by `(chunk_hash, schema_version, extraction_model)`). Resolve each extracted mention against `graph_mirror.vertex` + `graph_mirror.alias` using the same linkage engine (with co-mentioned entity context boost). Outcomes: confident match → `MENTIONS` edge to existing node (no duplicate); ambiguous/low-confidence → `linkage.review_queue` (`kind='mention'`); no match → new unstructured-origin vertex (`origin='extracted'`) eligible for future `SAME_AS` linkage. Confirmed links append newly discovered surface forms to `graph_mirror.alias`.
- **Rationale**: SQL-in-Postgres needs zero extra infrastructure, handles 10M-row scale with GIN blocking indexes, and shares the same transactional ledger (`linkage.decision`) and review queue (`linkage.review_queue`) for both pair linkage and mention disambiguation. Human decisions (`decided_by = 'human:<user>'`) always take precedence and survive re-runs.
- **Alternatives considered**:
  - *Splink-only*: Rejected as sole engine because incremental single-record updates on a 10M-row table are faster and simpler directly against indexed PostgreSQL mirror tables; keeping Splink as an optional adapter preserves probabilistic training when needed.

## 7. Identity Edges (`SAME_AS`), Clusters, and Resolved View

- **Decision**:
  - Persist confirmed matches as `SAME_AS` edges in AGE (canonical `node_a_id < node_b_id`, treated as undirected in queries) carrying `{decision_id, score, outcome, ruleset_id, ruleset_version, decided_at}`. Keep `POSSIBLE_SAME_AS` edges separate (or in `linkage.review_queue` only) and exclude them from default traversals.
  - Maintain transitive identity clusters in `graph_mirror.identity_cluster (node_id PRIMARY KEY, cluster_id)` with deterministic `cluster_id = min(member node_id)` (or stable UUID with continuity on merge). On edge addition, union the two components; on edge removal/invalidation/undo, run bounded BFS from both endpoints to detect and apply splits cleanly. Propagate `cluster_id` back to `graph_mirror.vertex` and AGE vertices.
  - Implement the `resolved` view at query time (backed by SQL helper/view over `graph_mirror.vertex` joined with `identity_cluster` + ACL filter) applying configurable survivorship rules (`mapped` beats `extracted` by default, then `source_priority` / `most_recent` / `most_complete` / `longest`).
- **Rationale**: Computing the resolved view dynamically over `identity_cluster` after applying the requesting user's ACL filter guarantees that restricted cluster members are never leaked into resolved attributes, counts, or traversals (FR-046).
- **Alternatives considered**:
  - *Materialized `Resolved<Type>` vertices in AGE*: Rejected as primary mechanism because pre-materialized golden records cannot safely enforce per-user ACL filtering when a cluster mixes visible and restricted sources.

## 8. Agent Query Layer, Verified User Identity (FR-058), and ACL Enforcement (FR-046)

- **Decision**:
  - **Shared Core Service**: Implement `contextengine.query.QueryService` as a pure-Python library wrapped by three thin front ends: (1) FastMCP server (`mcp` Python SDK) supporting stdio and streamable HTTP, (2) FastAPI HTTP/JSON API with OpenAPI schema, and (3) `kubo-ctx query ...` CLI.
  - **Verified User Identity (FR-058)**: Every MCP HTTP / FastAPI request MUST include an end-user bearer token (OIDC/JWT) validated against the organization's configured JWKS endpoint (`OIDC_JWKS_URL`, `OIDC_ISSUER`, `OIDC_AUDIENCE`). Missing, expired, or invalid tokens return HTTP 401 / MCP `FORBIDDEN` error; the engine never trusts an unverified user header or agent-asserted identity. The verified subject/email is resolved to principal IDs (`user:<email>`, `group:<id>`, `domain:<org>`, `public`) via `acl.principal_group` (synced from Google Directory / IdP claims). For local CLI testing (`kubo-ctx query --as`), require explicit local operator auth mode.
  - **ACL Pushdown (FR-046)**: Denormalize `allowed_principals TEXT[]` (GIN-indexed) onto `graph_mirror.vertex`, `graph_mirror.edge`, and LanceDB chunk rows. An entity/edge is visible iff `allowed_principals && $user_principals` (i.e., user can see ≥1 contributing source). Source-scoped attributes, mentions, and citations are filtered per contributing source so evidence supported only by restricted sources is stripped before returning or counting.
  - **Safety & Limits**: Connect via `context_engine_ro` role with `default_transaction_read_only = on` and `statement_timeout` (default 3000ms). Hard-cap `max_hops` (default 4), `max_results`, and `token_budget`. Constrained structured queries use ontology-generated parameterized templates by default; optional raw read-only Cypher/SQL is disabled by default and guarded by an AST/regex allowlist + mandatory `LIMIT` + read-only DB role.
- **Rationale**: Pushdown ACL filtering + read-only Postgres role provides defense-in-depth against both data leakage and prompt-injection write attempts, while meeting the 3s p95 latency target at 10M-row scale.
- **Alternatives considered**:
  - *Post-filter ACLs in Python after fetching top-K*: Rejected because post-filtering leaks existence via counts/empty pages and degrades recall when top-K is dominated by restricted items.
