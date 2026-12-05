# Kubo Context Engine — Canonical Product Baseline Specification

**Status**: Canonical Living Behavioral Baseline (`specs/000-product-baseline/spec.md`)
**Architecture Map**: `.specify/memory/blueprint.md`

---

## 1. Domain Overview & Roles

Kubo Context Engine is a unified relational-to-graph projection, unstructured knowledge extraction, cross-source record linkage, and read-only GraphRAG agent query layer backed by PostgreSQL 16 + Apache AGE, LanceDB, CocoIndex v1.3, and Apache Iceberg (Lakekeeper).

- **Platform Operator**: Defines versioned ontologies (`EntityType`, `RelationshipType`), registers data sources (`iceberg`, `gdrive`, `gchat`), configures declarative relational-to-graph mappings and linkage rulesets, runs incremental syncs, adjudicates human linkage reviews, and runs retrieval evaluations.
- **Knowledge Agent / End User**: Queries the unified graph and unstructured passages strictly read-only via MCP (`stdio` or Streamable HTTP `/mcp`) or FastAPI HTTP (`/v1/*`) using a verified OIDC Bearer JWT, receiving ACL-filtered, cited, token-bounded context bundles.
- **Lakehouse SQL Agent (Optional Companion)**: Queries unmapped relational columns in Lakekeeper Apache Iceberg tables strictly read-only via the separate `kubo-lakehouse-sql` MCP server (`kubo-ctx serve-sql`), using entity `source_item_id` provenance from the Context Engine.

---

## 2. Behavioral Requirements

### Ontology & Source Registry
- **FR-001**: The system MUST allow operators to create, version, activate, deprecate, and list `EntityType` and `RelationshipType` schemas while rejecting reserved names (`Chunk`, `Resolved*`, `SAME_AS`, `POSSIBLE_SAME_AS`, `MENTIONS`) and breaking changes to active key fields or required attributes.
- **FR-002**: The system MUST register data sources (`iceberg`, `gdrive`, `gchat`) while rejecting literal embedded secrets/passwords and requiring `env://` references (failing closed on unconfigured `vault://`/`secret://` backends).

### Relational-to-Graph Projection & Persistence
- **FR-003**: Declarative `MappingSpec` rules MUST deterministically project tabular Iceberg rows into vertices (`origin="mapped"`), aliases, and edges (`HAS_CONTRACT`, etc.) using closed-allowlist transforms (`MappingEngine`) and persist them atomically to PostgreSQL `graph_mirror.*` and Apache AGE (`context_graph`) via `AgeMirrorTarget` and `PostgresBackedStore.persist_graph_batch`.
- **FR-004**: `MappingIntrospector` MUST support schema-based draft mapping suggestion (`suggest`) and side-effect-free dry-run projection previews (`preview`).

### Unstructured Extraction, Mention Linking & Persistence
- **FR-005**: Incremental unstructured connectors (`gdrive`, `gchat`) MUST parse documents/sheets/slides/chat threads into structural sections with normalized ACL principals, validate `folder_id` and RFC3339 `watermark` inputs, embed passages into LanceDB, and extract ontology-constrained mentions and relationships via the AI Gateway (`EntityExtractor`) with chunk-hash + schema-version + model caching.
- **FR-006**: `MentionLinker` MUST reconcile extracted mentions against existing vertices and aliases using dictionary pre-pass + exact/Jaro-Winkler/trigram scoring: auto-linking confident matches (`>= 0.85`) with alias learning and ACL-safe attribute provenance, routing ambiguous/mid-confidence matches (`0.55–0.85`) to the review queue, creating new `origin="extracted"` vertices for unmatched confident mentions of **any** active entity type, and creating `origin="extracted"` relationship edges for **any** active relationship type.
- **FR-007**: `MentionLinker` MUST persist all created/updated vertices (including `Chunk` and arbitrary extracted entity types), aliases, edges (`MENTIONS` and extracted relationships), mentions (with `source_id` and `allowed_principals`), and cleanup deletions atomically to PostgreSQL (`graph_mirror.*`, `extraction.mention`) and Apache AGE (dynamically provisioning vertex/edge labels and functional B-tree property indexes outside DML transactions).

### Cross-Source Record Linkage & Survivorship
- **FR-008**: Pairwise record linkage (`PostgresSqlLinkageEngine`, `LinkageLedger`, `ClusterManager`) MUST maintain `SAME_AS` / `POSSIBLE_SAME_AS` edges, connected-component identity clusters, human review adjudication (`accept`, `reject`, `undo`), and cluster splits on vertex deletion.
- **FR-009**: Attribute survivorship (`resolve_cluster_attributes`) MUST prefer `mapped` attributes over `extracted` attributes while strictly filtering provenance by caller ACL principals.

### Incremental CocoIndex Runtime
- **FR-010**: `CocoIndexFlowOrchestrator` MUST execute memoized incremental flows (`iceberg_flow`, `gdrive_flow`, `gchat_flow`) backed by LMDB state, incorporating `active_schema_version_hash()` into unstructured fingerprints and closing its LMDB/loop resources cleanly via `.close()` / context manager.

### Security, Authentication, ACL Enforcement & Read-Only Isolation
- **FR-011**: Every HTTP `/v1/*` and MCP HTTP `/mcp` request MUST require a verified OIDC Bearer JWT (`RS256`/`ES256`, `email_verified` enforced, `OIDC_ALLOWED_DOMAINS` enforced outside `dev`). `MCPAuthMiddleware` MUST enforce fail-closed session owner binding without awaiting inside locks, reject duplicate `Mcp-Session-Id` headers, and run HTTP FastMCP in stateless mode (`stateless_http=True`).
- **FR-012**: PostgreSQL read-only queries MUST execute through `context_engine_ro` with `default_transaction_read_only=on` and `FORCE ROW LEVEL SECURITY` across `graph_mirror.{vertex,edge,alias}` and `extraction.mention`, bound per transaction via cryptographically HMAC-signed `acl.set_request_principals` / `acl.current_principals` (Migrations `004`–`007`).
- **FR-013**: `AclSyncManager.set_item_acl` MUST persist ACL updates to PostgreSQL (including `SAME_AS`/`POSSIBLE_SAME_AS` endpoint intersections) and propagate to LanceDB *before* committing in-memory state so transient failures never silently drop revocations.

### Agent Query Layer, Lakehouse SQL MCP & Evaluation
- **FR-014**: `QueryService` MUST expose 9 read-only tools (`describe_ontology`, `search_context`, `find_entities`, `get_entity`, `neighbors`, `find_paths`, `get_context`, `run_graph_query`, `explain_provenance`) over HTTP `/v1/*` and MCP, enforcing per-principal rate limits before DB work, bounded pagination (`cursor <= 500`, `mentions_limit <= 50`, `max_hops <= 4`), per-request RLS snapshots on read-only PostgreSQL stores, human-actor redaction on provenance, and structured `QueryEnvelope` responses with citations and audit logging.
- **FR-015**: `LakehouseSQLService` and `LakehouseSQLMCPServer` (`kubo-ctx serve-sql`) MUST provide a separate read-only SQL MCP server (`list_lakehouse_tables`, `describe_lakehouse_table`, `run_lakehouse_sql`) over Lakekeeper Apache Iceberg tables with fail-closed S3 credentials and `table_acls` outside `dev`, `require_auth=True` default, strict identifier validation, `SELECT`/`WITH`-only validation (blocking `RECURSIVE` and DDL/DML), SQLite `set_authorizer` (blocking `zeroblob`/`randomblob`/`load_extension`), and `set_progress_handler` statement timeout.
- **FR-016**: `EvalHarness` MUST run question sets against `QueryService` and compute retrieval metrics (`recall`, `precision`, `citation_coverage`, `path_coverage`, latency) for regression comparison.

---

## 3. Acceptance Scenarios

1. **Structured + Unstructured Correlation**:
   - *Given* mapped Iceberg `Customer` and `Contract` tables and Google Drive notes mentioning `"Acme"` and account manager `"Jane Doe"`,
   - *When* CocoIndex sync runs,
   - *Then* `Customer`, `Contract`, `Person`, `Chunk`, `HAS_CONTRACT`, `MANAGES`, and `MENTIONS` are persisted to PostgreSQL + Apache AGE, and `get_context` returns unified attributes, relationships, and cited LanceDB passages.
2. **Zero-Leakage ACL & Tamper-Proof RLS**:
   - *Given* documents and vertices restricted to `user:alice@example.com`,
   - *When* `outsider@other.com` queries any HTTP/MCP tool or attempts `SET LOCAL contextengine.principals_json = ...` on `context_engine_ro`,
   - *Then* zero entities, edges, mentions, or passages are returned.
3. **Unmapped Relational Columns via Separate SQL MCP**:
   - *Given* Iceberg tables containing unmapped columns (`billing_address`, `payment_terms`, `discount_cap_pct`) alongside mapped graph properties and LanceDB renewal notes,
   - *When* an agent queries an unmapped attribute combined with unstructured renewal notes,
   - *Then* `LakehouseSQLMCPServer` retrieves the unmapped Iceberg columns read-only while `QueryService` supplies graph context and LanceDB passages, and non-`SELECT` or injected column/namespace queries are rejected.
