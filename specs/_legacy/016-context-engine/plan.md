# Implementation Plan: Context Engine

**Branch**: `016-context-engine` | **Date**: 2026-11-30 | **Spec**: [spec.md](spec.md)

**Input**: Feature specification from `/specs/016-context-engine/spec.md`

## Summary

Build a multi-repo Context Engine spanning `kubo-contextengine` and `kubo-datastack` that unifies structured lakehouse records (Apache Iceberg) and unstructured workspace knowledge (Google Drive Docs/Sheets/Slides and Google Chat) into dual synchronized stores: S3-backed **LanceDB** for hybrid vector/full-text search and **PostgreSQL 16 + Apache AGE** (with a transactional SQL graph mirror) for a typed entity-relationship graph. Operators define entity/relationship schemas, declarative relational-to-graph mappings, and record-linkage rule sets via the `kubo-ctx` CLI. A **CocoIndex** incremental dataflow pipeline ingests sources, projects tabular rows into graph nodes/edges, extracts and links mentions from unstructured chunks via an organization-operated **LiteLLM-backed AI gateway**, resolves cross-source duplicates into non-destructive `SAME_AS` identity edges and transitive clusters, and exposes a strictly read-only **MCP + FastAPI + CLI** query interface enforcing verified end-user credentials and source-level ACLs.

## Technical Context

**Language/Version**: Python 3.12+ (managed with `uv`) in `kubo-contextengine`; Docker / SQL / Bash / Makefile in `kubo-datastack`
**Primary Dependencies**: `cocoindex`, `pyiceberg`, `lancedb`, `psycopg[binary,pool]`, `pydantic` v2, `typer`, `fastapi`, `uvicorn`, `mcp` (FastMCP), `openai` / `httpx` (LiteLLM gateway client), `google-api-python-client` / `google-auth`, `pyahocorasick`, `pyjwt[crypto]` (OIDC JWKS verification), `opentelemetry-sdk`, `prometheus-client`, optional `splink` + `duckdb` adapter
**Storage**:
- PostgreSQL 16 + Apache AGE + `pg_trgm` + `fuzzystrmatch` (`context_engine` DB in `kubo-datastack`; AGE graph `context_graph`; schemas `registry`, `graph_mirror`, `linkage`, `extraction`, `acl`, `query`, `eval`, `cocoindex_state`)
- LanceDB on S3/MinIO (`s3://lancedb/context_engine/context_chunks`)
- Apache Iceberg (read source) via Lakekeeper REST Catalog (`http://lakekeeper:8181/catalog`, warehouse `lakehouse`) on MinIO/S3
**Testing**: `pytest`, `pytest-asyncio`, `httpx` TestClient, in-process MCP client, recorded LLM fixtures for deterministic CI, live `kubo-datastack` Docker Compose integration suite
**Target Platform**: Linux containers (Docker Compose / microVMs within 2.5–4 GB RAM envelope) and macOS/Linux developer CLI
**Project Type**: Multi-repo platform: Python library + CLI + MCP/HTTP query service (`kubo-contextengine`) + containerized data-platform infrastructure (`kubo-datastack`)
**Performance Goals**: Typical agent context queries ≤ 3s p95 at supported scale; single-item incremental sync & linkage ≤ 1 minute; zero-write idempotent no-op re-runs
**Constraints**: Strictly read-only query path (`context_engine_ro` role, `default_transaction_read_only=on`, `statement_timeout`); verified end-user JWT on every query (FR-058); ACL pushdown with zero leakage (FR-046); 100% of LLM/embedding calls routed through LiteLLM-compatible AI gateway (FR-055); preserve `wal_level=logical` for existing RisingWave CDC in `kubo-datastack`
**Scale/Scope**: First-release target up to ~10M table rows, 100K documents, 5M chat messages; single organization/tenant; text-only content

## Constitution Check

*GATE: Evaluated before Phase 0 research and re-checked after Phase 1 design.*

- **Open Feature Spec Synchronization (NON-NEGOTIABLE)** (from `.specify/memory/constitution.md` & `AGENTS.md`):
  - **PASS**: Active feature spec lives at `specs/016-context-engine/spec.md` on synchronized branch `016-context-engine` across both `kubo-contextengine` and `kubo-datastack`. Any surgical implementation changes will be mirrored back to `spec.md`, `plan.md`, `data-model.md`, and `contracts/` in the same branch before merge/distill.
- **Installed Skills Check** (from `AGENTS.md` / `before_plan`):
  - **PASS**: Reviewed installed skills. Existing RisingWave CDC in `kubo-datastack` is preserved untouched (`wal_level=logical`, `max_wal_senders`, `max_replication_slots`); no new RisingWave SQL pipelines are added by this feature.
- **Core Constitution Principles** (ratified `v1.0.0` in `.specify/memory/constitution.md`):
  - **PASS (Principles I–V)**: Design follows library-first core packages (`contextengine.*`), exposes all capabilities via `kubo-ctx` CLI with `--json` and `--dry-run`, enforces test-first contract/unit/security/integration verification, isolates read-only queries with verified end-user credentials and ACL pushdown, and emits structured audit logs, Prometheus metrics, and OpenTelemetry traces.

*Post-Design Re-Check*: All Phase 1 artifacts (`data-model.md`, `contracts/*`, `quickstart.md`) satisfy FR-001 through FR-058 and SC-001 through SC-013 with no unjustified complexity violations.

## Project Structure

### Documentation (this feature)

```text
specs/016-context-engine/
├── spec.md                              # Feature specification (FR-001..FR-058, SC-001..SC-013)
├── plan.md                              # This file
├── research.md                          # Phase 0 architectural decisions & tradeoffs
├── data-model.md                        # Phase 1 PostgreSQL, AGE, and LanceDB schemas
├── quickstart.md                        # Phase 1 end-to-end validation guide
├── checklists/
│   └── requirements.md                  # Spec quality checklist
├── contracts/
│   ├── cli-contract.md                  # kubo-ctx CLI command tree & exit codes
│   ├── mcp-tools-contract.md            # MCP tool schemas, envelope, errors, auth
│   ├── http-api-openapi.yaml            # FastAPI OpenAPI 3.1 contract
│   └── specs-schema.md                  # YAML/JSON schemas for operator definitions
└── tasks.md                             # Phase 2 output (/speckit-tasks)
```

### Source Code (multi-repo workspace)

**Repository 1: `kubo-contextengine/`** (primary application & CLI)
```text
kubo-contextengine/
├── pyproject.toml                       # uv / Python 3.12+ project & kubo-ctx entrypoint
├── Dockerfile                           # Container image for query server (MCP + HTTP)
├── AGENT_GUIDE.md                       # System prompt & tool-use guide for knowledge agents
├── examples/
│   ├── mcp_config.json                  # Sample Antigravity/IDE MCP client config
│   ├── entity_types/                    # Sample Customer, Person, Project, Incident YAMLs
│   ├── mappings/                        # Sample Iceberg & Sheets mapping YAMLs
│   ├── rulesets/                        # Sample pair & mention linkage ruleset YAMLs
│   └── eval/                            # Sample retrieval evaluation question set
├── migrations/                          # Ordered SQL migrations (registry, graph_mirror, linkage, extraction, acl, query, eval)
├── src/contextengine/
│   ├── config.py                        # Pydantic settings (PG, AGE, LanceDB, Lakekeeper, AI Gateway, OIDC)
│   ├── db/
│   │   ├── postgres.py                  # Connection pools (rw + ro), migrations runner
│   │   └── age.py                       # Parameterized ag_catalog.cypher helper & label provisioning
│   ├── gateway/
│   │   └── client.py                    # LiteLLM-compatible OpenAI client, retries, model-version tracking
│   ├── registry/
│   │   ├── models.py                    # Pydantic specs: EntityType, RelationshipType, MappingSpec, LinkageRuleset
│   │   └── store.py                     # Versioned CRUD, breaking-change validation, YAML/JSON import/export
│   ├── mapping/
│   │   ├── transforms.py                # Deterministic closed transform evaluator
│   │   ├── engine.py                    # Table/FK/join-table/column-to-node projection & deterministic node IDs
│   │   └── introspect.py                # PyIceberg + optional PG FK schema suggestion & preview
│   ├── connectors/
│   │   ├── iceberg.py                   # Custom CocoIndex PyIceberg source (snapshot tracking)
│   │   ├── gdrive.py                    # Drive API v3 Docs/Sheets/Slides parser + changes.list + ACL capture
│   │   └── gchat.py                     # Google Chat spaces/threads connector + membership ACL capture
│   ├── targets/
│   │   ├── lancedb_target.py            # S3/MinIO LanceDB chunk upsert/delete & vector+FTS indexing
│   │   └── age_mirror_target.py         # Atomic AGE + graph_mirror vertex/edge/alias writer & pruner
│   ├── flows/
│   │   ├── iceberg_flow.py              # CocoIndex flow for Iceberg tables
│   │   ├── gdrive_flow.py               # CocoIndex flow for Docs/Sheets/Slides
│   │   ├── gchat_flow.py                # CocoIndex flow for Google Chat threads
│   │   └── runner.py                    # Sync orchestration, status, lag, watch loop
│   ├── extraction/
│   │   ├── dictionary.py                # Fast alias/name pre-pass (Aho-Corasick / trigram)
│   │   ├── extractor.py                 # Schema-guided LLM extraction via LiteLLM gateway + chunk_cache
│   │   └── mention_linker.py            # Mention -> entity resolution, MENTIONS edges, alias learning
│   ├── linkage/
│   │   ├── interface.py                 # Pluggable LinkageEngine protocol
│   │   ├── sql_engine.py                # Default PostgreSQL pg_trgm + fuzzystrmatch incremental engine
│   │   ├── splink_engine.py             # Optional Splink (DuckDB Fellegi-Sunter) adapter
│   │   ├── ledger.py                    # linkage.decision & review_queue with human-override precedence
│   │   ├── clusters.py                  # SAME_AS edges & incremental connected-component union/split
│   │   └── survivorship.py              # Resolved-view golden record assembly (mapped > extracted default)
│   ├── acl/
│   │   ├── sync.py                      # Source ACL snapshots & principal_group mapping + cache invalidation
│   │   └── auth.py                      # OIDC/JWT JWKS verification (FR-058)
│   ├── query/
│   │   ├── service.py                   # Pure-Python read-only QueryService (all 9 tools, ACL pushdown, audit log)
│   │   ├── cypher_templates.py          # Ontology-generated parameterized Cypher/SQL templates + optional read-only validator
│   │   ├── context_assembler.py         # GraphRAG get_context ranking, dedup & token-budget packing
│   │   ├── mcp_server.py                # FastMCP server (stdio + streamable HTTP)
│   │   └── http_api.py                  # FastAPI HTTP/JSON app (/v1/*, /healthz, /metrics)
│   ├── eval/
│   │   └── harness.py                   # Question-set runner (recall@k, MRR, path-hit) & run comparison
│   └── cli/
│       └── main.py                      # Typer kubo-ctx CLI wiring all subcommands
└── tests/
    ├── unit/                            # Schemas, transforms, comparators, clusters, survivorship, Cypher safety
    ├── contract/                        # MCP tool schemas, HTTP OpenAPI, CLI exit codes & JSON envelopes
    ├── integration/                     # Live kubo-datastack (PG+AGE, Lakekeeper, LanceDB) + mocked Drive/Chat/Gateway
    ├── security/                        # End-user JWT rejection, ACL pushdown & zero-leakage tests
    └── e2e/                             # Scripted reference knowledge agent + eval harness CI gate
```

**Repository 2: `kubo-datastack/`** (shared data platform infrastructure)
```text
kubo-datastack/
├── docker/
│   └── postgres/
│       ├── Dockerfile                   # PostgreSQL 16 + Apache AGE + pg_trgm + fuzzystrmatch
│       ├── init-lakekeeper.sql          # Existing Lakekeeper DB init (preserved)
│       └── init-context-engine.sql      # New context_engine DB, extensions, AGE graph, context_engine_ro role
├── config/
│   └── postgres/
│       └── postgresql.conf              # Add shared_preload_libraries = 'age'; preserve wal_level = logical
├── docker-compose.yml                   # Use custom PG+AGE image; add context-engine-query service (optional profile)
├── docker-compose.cloud.yml             # Same PG+AGE upgrade & cloud query service
├── scripts/
│   └── check_context_engine.sh          # Smoke check for AGE, pg_trgm, fuzzystrmatch, ro role, LanceDB bucket
└── Makefile                             # Add context-engine-init, context-engine-status, test-age targets
```

**Structure Decision**: Keep infrastructure provisioning (PostgreSQL + AGE, Lakekeeper, MinIO/S3, LanceDB, Docker Compose) in `kubo-datastack` and all Python application code (CocoIndex flows, CLI, mapping/linkage/extraction engines, MCP/HTTP query service) in `kubo-contextengine`. This avoids circular dependencies and keeps `kubo-datastack` usable by all sibling projects (`elderly-*`, `kubo-agents`, `kubo-contextengine`).

## Complexity Tracking

No constitution violations requiring waiver. Key intentional design choices and their justification:

| Choice | Why Needed | Simpler Alternative Rejected Because |
|--------|------------|-------------------------------------|
| Dual Apache AGE + `graph_mirror` SQL tables in same PG DB | Sub-3s p95 ACL-filtered queries and sub-quadratic blocking at 10M rows require GIN (`pg_trgm`, `allowed_principals`) indexes alongside Cypher traversals | AGE-only cannot use Postgres GIN/trigram indexes for fuzzy blocking or array ACL pushdown |
| Dynamic resolved view at query time (not pre-materialized `Resolved<Type>` vertices) | FR-046 requires omitting restricted cluster members per requesting user | Pre-materialized golden vertices would leak attributes from restricted sources |
| Pluggable `LinkageEngine` (SQL default + optional Splink adapter) | SQL handles incremental single-node updates at 10M rows with zero extra infra; Splink supports EM-trained weights when needed | Splink-only adds DuckDB sync overhead on every incremental row change |


---

## Security, RLS & Implementation Hardening Sync (Migrations 002–004)

The following refinements from multi-persona security/systems audits are active on branch `016-context-engine`:

- **PostgreSQL Fail-Closed RLS (`migrations/002..004`)**:
  - `FORCE ROW LEVEL SECURITY` enabled on `graph_mirror.{vertex,edge,alias}` and `extraction.mention` using the GIN-indexable predicate `allowed_principals && acl.current_principals()`.
  - `pg_catalog.set_config(text, text, boolean)` is revoked from `PUBLIC` and `context_engine_ro`; read-only sessions bind per-request principals via `SECURITY DEFINER` `acl.set_request_principals(TEXT[])` inside `PostgresDatabase.ro_connection()`.
  - `context_engine_ro` has column-level `SELECT` on non-secret `registry.source` metadata and `EXECUTE` on `SECURITY DEFINER` `acl.resolve_user_principals(TEXT, TEXT)`, while `acl.*`, `query.audit_log`, `linkage.{decision,review_queue}`, `extraction.chunk_cache`, and `graph_mirror.identity_cluster` are revoked.
  - `linkage.decision.ruleset_id` is nullable to accommodate manual human adjudication decisions.
- **HTTP & Streamable HTTP MCP Auth (`MCPAuthMiddleware`)**:
  - `kubo-ctx serve --api --mcp http` mounts `/mcp` behind `MCPAuthMiddleware` (offloading JWT/JWKS verification via `anyio.to_thread.run_sync`, rejecting missing/duplicate `Authorization` headers, propagating `VerifiedPrincipal` via `ContextVar`) and runs `mcp_server.session_manager.run()` inside the parent FastAPI `AsyncExitStack` lifespan.
  - Ambient `CONTEXTENGINE_AUTH_TOKEN` is restricted to `stdio` transport only; CLI `--as` impersonation, `.env` loading, and Swagger `/docs` are restricted to `CONTEXTENGINE_ENV=dev`.
  - `METRICS_AUTH_REQUIRED=true` enforces OIDC Bearer auth on `/metrics`.
- **Secret Hygiene & Concurrency**:
  - `RegistryStore.register_source()` rejects literal secrets, URI-embedded passwords, and secret value patterns (`AKIA...`, `sk-...`, PEM private keys), requiring `env://` or `vault://` references.
  - All `InMemoryStore` mutations, linkage evaluations, and cluster recomputations are guarded by `store.lock`; `AclSyncManager` serializes external LanceDB ACL callbacks per `(source_id, source_item_id)` to prevent out-of-order re-grants; `SyncRunner` prunes only stale chunk IDs on document shrink and cleans modified chunks prior to re-linking.
- **CocoIndex v1.3 Flows, Live Source Connectors & Dual-Target Write-Through**:
  - `cocoindex>=1.3.0` (`Environment` + LMDB state at `COCOINDEX_DB_PATH`, `@cocoindex.fn(memo=True)`, `cocoindex.mount`, `cocoindex.App.update_blocking()`) powers all 3 source-family flows: `src/contextengine/flows/iceberg_flow.py`, `gdrive_flow.py`, and `gchat_flow.py`, orchestrated via `CocoIndexFlowOrchestrator` (`coco_runtime.py`) and wired to `kubo-ctx sync run` / `sync watch`.
  - Live source connectors: `IcebergSourceConnector` (PyIceberg + Lakekeeper + `SecretStr` + `refresh_credentials()` + streaming `iter_batches()`), `GoogleDriveSourceConnector` (Drive API v3, Service Account/OAuth2, `changes.list` page tokens, Docs/Sheets/Slides export + `permissions.list`), and `GoogleChatSourceConnector` (Chat API v1, `space_allowlist`, incremental `createTime` polling, `spaces.members.list`), instantiated via `connectors/factory.py`.
  - Live dual targets: `LanceDBTarget` persists to real `lancedb.connect(uri)` table `context_chunks` (supporting local paths and `s3://lancedb/...`) with startup hydration and idempotent upserts/deletes; `AgeMirrorTarget` writes atomically to PostgreSQL `graph_mirror.{vertex,edge,alias}` and Apache AGE (`AgeGraphClient` parameterized `ag_catalog.cypher(...)` `MERGE`/`DETACH DELETE`) when backed by `PostgresDatabase`.
