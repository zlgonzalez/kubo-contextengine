---
description: "Dependency-ordered implementation tasks for Context Engine (016-context-engine) across kubo-contextengine and kubo-datastack"
---

# Tasks: Context Engine (`016-context-engine`)

**Input**: Design documents from `specs/016-context-engine/` (`spec.md`, `plan.md`, `research.md`, `data-model.md`, `quickstart.md`, `contracts/`)

**Path Conventions**:
- Primary repository (`kubo-contextengine`): repo-relative paths (`src/contextengine/...`, `migrations/...`, `tests/...`, `examples/...`)
- Infrastructure repository (`kubo-datastack`): prefixed with `../kubo-datastack/`

## Format: `[ID] [P?] [Story] Description`

- **[P]**: Can run in parallel (different files, no dependencies on incomplete tasks)
- **[Story]**: User story label (`[US1]`–`[US5]`) for story phases only

---

## Phase 1: Setup (Shared Multi-Repo Infrastructure)

**Purpose**: Initialize the `kubo-contextengine` Python 3.12+ project and upgrade `kubo-datastack` PostgreSQL 16 with Apache AGE, `pg_trgm`, and `fuzzystrmatch`.

- [X] T001 Create `kubo-contextengine` package layout and `pyproject.toml` (`uv`, Python 3.12+, `kubo-ctx` console script, dependencies from `plan.md`) in `pyproject.toml` and `src/contextengine/__init__.py`
- [X] T002 [P] Configure Ruff, mypy, and pytest settings (`tests/unit`, `tests/contract`, `tests/integration`, `tests/security`, `tests/e2e`) in `pyproject.toml` and `tests/conftest.py`
- [X] T003 [P] Create custom PostgreSQL 16 + Apache AGE + `pg_trgm` + `fuzzystrmatch` image in `../kubo-datastack/docker/postgres/Dockerfile`
- [X] T004 [P] Update PostgreSQL config to add `shared_preload_libraries = 'age'` while preserving `wal_level = logical`, `max_wal_senders`, and `max_replication_slots` in `../kubo-datastack/config/postgres/postgresql.conf`
- [X] T005 [P] Create `context_engine` database initialization script enabling `age`, `pg_trgm`, `fuzzystrmatch`, AGE graph `context_graph`, `cocoindex_state` schema, and read-only role `context_engine_ro` (`default_transaction_read_only = on`) in `../kubo-datastack/docker/postgres/init-context-engine.sql`
- [X] T006 Update `../kubo-datastack/docker-compose.yml` and `../kubo-datastack/docker-compose.cloud.yml` to build/use the PG+AGE image and mount `init-context-engine.sql`
- [X] T007 [P] Add `check_context_engine.sh` smoke test (verifying AGE, `pg_trgm`, `fuzzystrmatch`, `context_engine_ro` read-only enforcement, and LanceDB bucket) and `context-engine-init`, `context-engine-status`, `test-age` targets in `../kubo-datastack/scripts/check_context_engine.sh` and `../kubo-datastack/Makefile`

---

## Phase 2: Foundational (Blocking Prerequisites)

**Purpose**: Core database migrations, connection pools, AGE helper, LiteLLM gateway client, OIDC verifier, and CLI entrypoint required before any user story.

**⚠️ CRITICAL**: Complete this phase before starting User Story phases.

- [X] T008 Implement Pydantic settings (`PG_RW_DSN`, `PG_RO_DSN`, `LAKEKEEPER_URI`, `S3_ENDPOINT`, `LANCEDB_URI`, `AI_GATEWAY_BASE_URL`, `AI_GATEWAY_API_KEY`, per-purpose model names, `OIDC_JWKS_URL`, query limits) in `src/contextengine/config.py`
- [X] T009 Create ordered SQL migrations for all schemas and indexes (`registry.entity_type`, `registry.relationship_type`, `registry.source`, `registry.mapping`, `registry.linkage_ruleset`, `graph_mirror.vertex`, `graph_mirror.edge`, `graph_mirror.alias`, `graph_mirror.identity_cluster`, `linkage.decision`, `linkage.review_queue`, `extraction.chunk_cache`, `extraction.mention`, `acl.item_acl`, `acl.principal_group`, `query.audit_log`, `eval.question_set`, `eval.run_result`) enforcing all constraints in `data-model.md` (`registry.entity_type.status`, `registry.relationship_type.status`, `registry.mapping.status`, `registry.linkage_ruleset.kind`, `registry.linkage_ruleset.status`, `registry.source.source_type`, `graph_mirror.vertex.origin`, `graph_mirror.vertex.source_system`, `graph_mirror.edge.origin`, `graph_mirror.alias.source`, `linkage.decision.kind`, `linkage.decision.outcome`, `linkage.decision.status`, `linkage.decision.decided_by`, `linkage.review_queue.kind`, `linkage.review_queue.status`, `extraction.mention.link_status`) in `migrations/001_initial_schema.sql`
- [X] T010 Implement PostgreSQL connection pools (read-write and read-only with `statement_timeout`) and SQL migration runner (`kubo-ctx db migrate`) in `src/contextengine/db/postgres.py`
- [X] T011 [P] Implement parameterized Apache AGE helper (`LOAD 'age'`, `search_path = ag_catalog, "$user", public`, safe parameter binding, dynamic vertex/edge label provisioning for `context_graph`) in `src/contextengine/db/age.py`
- [X] T012 [P] Implement LiteLLM-compatible AI gateway client (OpenAI-compatible chat + embeddings, per-purpose model selection, model/version tracking per FR-056, exponential backoff with jitter, strict Pydantic response validation per FR-055/FR-057) in `src/contextengine/gateway/client.py`
- [X] T013 [P] Implement OIDC/JWT JWKS credential validator and principal-group resolver (`acl.principal_group`, rejecting missing/expired/invalid tokens per FR-058) in `src/contextengine/acl/auth.py`
- [X] T014 Create Typer `kubo-ctx` CLI root with global `--json`, `--dry-run`, `--config`, and contract exit codes (`0`, `1`, `2`, `3`, `4`) in `src/contextengine/cli/main.py`

**Checkpoint**: Foundation ready — user story phases can now proceed.

---

## Phase 3: User Story 1 - Define Ontology & Map Relational Data into Graph (Priority: P1) 🎯 MVP

**Goal**: Operators define versioned entity/relationship types and declarative relational-to-graph mappings via CLI, preview them on sample rows, and ingest Apache Iceberg tables into Apache AGE + SQL mirror via CocoIndex.

**Independent Test**: Define `Customer` and `Order` entity types and a mapping with a foreign-key edge, preview on sample Iceberg rows, activate, run `kubo-ctx sync run`, and verify nodes/edges with provenance and incremental update/delete cleanup.

### Tests for User Story 1

- [X] T015 [P] [US1] Write unit tests for `EntityType`, `RelationshipType`, and `MappingSpec` validation (including reserved names, breaking-change detection, deterministic transforms, and deterministic `node_id` generation) in `tests/unit/test_registry_and_mapping.py`
- [X] T016 [P] [US1] Write unit tests for FK, join-table, and column-to-node projection (`on_missing_target`: `skip | create_stub_node | error`) and parameterized AGE Cypher generation in `tests/unit/test_mapping_engine.py`
- [X] T017 [P] [US1] Write integration test against live `kubo-datastack` (Lakekeeper + MinIO Iceberg fixture + PG/AGE) verifying initial sync, incremental update, deletion cleanup, and zero-write idempotent re-run in `tests/integration/test_iceberg_mapping_sync.py`

### Implementation for User Story 1

- [X] T018 [P] [US1] Implement Pydantic registry models (`EntityTypeSpec`, `RelationshipTypeSpec`, `SourceSpec`, `MappingSpec`) matching `contracts/specs-schema.md` and `data-model.md` (`registry.entity_type.name`, `registry.entity_type.key_fields`, `registry.entity_type.survivorship`, `registry.relationship_type.name`, `registry.source.source_type`) in `src/contextengine/registry/models.py`
- [X] T019 [US1] Implement versioned registry store (CRUD, single-active-version enforcement, breaking-change validator, YAML/JSON import/export, AGE label provisioning on activation) in `src/contextengine/registry/store.py`
- [X] T020 [P] [US1] Implement closed deterministic transform evaluator (`rename`, `cast`, `trim`, `lower`, `upper`, `regex_extract`, `concat`, `constant`, `coalesce`) in `src/contextengine/mapping/transforms.py`
- [X] T021 [US1] Implement relational-to-graph mapping engine (`node_mapping`, `edge_mapping`, `join_table_mapping`, `column_to_node`, deterministic `node_id`, `on_missing_target` policies, `(mapping_id, source_row_key)` provenance tagging) in `src/contextengine/mapping/engine.py`
- [X] T022 [US1] Implement PyIceberg + optional Postgres `information_schema` schema introspection for `mapping suggest` and non-mutating `mapping preview` violation reporting in `src/contextengine/mapping/introspect.py`
- [X] T023 [US1] Implement custom CocoIndex PyIceberg source connector (Lakekeeper REST catalog, `snapshot_id` watermark tracking, incremental snapshot diffs) in `src/contextengine/connectors/iceberg.py`
- [X] T024 [US1] Implement atomic AGE + `graph_mirror` target exporter writing `graph_mirror.vertex` (`graph_mirror.vertex.origin`, `graph_mirror.vertex.source_system`, `graph_mirror.vertex.cluster_id`, `graph_mirror.vertex.allowed_principals`, `graph_mirror.vertex.property_provenance` per `data-model.md`), `graph_mirror.edge` (`graph_mirror.edge.origin`), `graph_mirror.alias` (`graph_mirror.alias.source` per `data-model.md`), and AGE `context_graph` vertices/edges in one transaction with tombstone pruning in `src/contextengine/targets/age_mirror_target.py`
- [X] T025 [US1] Wire Iceberg CocoIndex flow and sync runner (`sync run`, `sync status`, `sync watch`) in `src/contextengine/flows/iceberg_flow.py` and `src/contextengine/flows/runner.py`
- [X] T026 [US1] Implement `entity-type`, `relationship-type`, `source`, `mapping`, and `sync` CLI subcommands per `contracts/cli-contract.md` in `src/contextengine/cli/main.py`
- [X] T027 [P] [US1] Add sample entity types (`customer.yaml`, `person.yaml`, `project.yaml`, `incident.yaml`) and Iceberg mapping YAMLs in `examples/entity_types/` and `examples/mappings/`

**Checkpoint**: User Story 1 (MVP) is independently functional and testable.

---

## Phase 4: User Story 2 - Ingest Workspace Knowledge & Link to Relational Entities (Priority: P1)

**Goal**: Continuously ingest Google Drive (Docs, Sheets, Slides) and Google Chat with ACL capture, store searchable chunks in LanceDB, extract entities/relationships via the LiteLLM gateway (cached by chunk hash + model/schema version), and link mentions directly to existing relational entities via `MENTIONS` edges.

**Independent Test**: With an Iceberg `Customer` plus a mocked Google Doc and Chat thread mentioning that customer by name and alias, run `kubo-ctx sync run`; verify `MENTIONS` edges attach to the existing `Customer` node (no duplicate), ambiguous mentions go to review, and editing/deleting the doc cleans up both LanceDB and AGE.

### Tests for User Story 2

- [X] T028 [P] [US2] Write unit tests for Drive Docs/Sheets/Slides parsers, Chat thread chunking, dictionary alias pre-pass, LLM extraction output validation (including FR-057 gateway 429/503/malformed-output retries and zero unverified writes), and chunk-hash caching in `tests/unit/test_extraction_and_connectors.py`
- [X] T029 [P] [US2] Write integration test with Iceberg `customers` + mocked Google Doc & Chat fixtures asserting `MENTIONS` edges to Iceberg nodes (zero duplicates), ambiguous mention queued in `linkage.review_queue`, human correction persistence across re-extraction, `origin='extracted'` edges, doc edit/delete cleanup, and zero LLM calls on no-op re-run in `tests/integration/test_unstructured_linking.py`

### Implementation for User Story 2

- [X] T030 [P] [US2] Implement Google Drive API v3 connector (OAuth2/service account, `changes.list` page tokens, Docs→Markdown, Sheets→tabular rows + text, Slides→per-slide + notes, `permissions.list` ACL capture) in `src/contextengine/connectors/gdrive.py`
- [X] T031 [P] [US2] Implement Google Chat API connector (`spaces.messages.list`, thread grouping, timestamp watermark, space allowlist, `spaces.members.list` ACL capture) in `src/contextengine/connectors/gchat.py`
- [X] T032 [P] [US2] Implement source ACL snapshot & principal-group sync (`acl.item_acl`, `acl.principal_group`, denormalized `allowed_principals` propagation, cache invalidation on ACL change) in `src/contextengine/acl/sync.py`
- [X] T033 [US2] Implement LanceDB target exporter writing `context_chunks` (`context_chunks.chunk_id`, `context_chunks.source_type`, `context_chunks.text`, `context_chunks.vector`, `context_chunks.embedding_model`, `context_chunks.linked_entity_ids`, `context_chunks.linked_cluster_ids`, `context_chunks.allowed_principals` per `data-model.md`) with vector + Tantivy FTS indexing and idempotent upsert/delete in `src/contextengine/targets/lancedb_target.py`
- [X] T034 [P] [US2] Implement fast Aho-Corasick / trigram dictionary pre-pass over `graph_mirror.alias` in `src/contextengine/extraction/dictionary.py`
- [X] T035 [US2] Implement schema-guided LLM entity & relationship extractor using LiteLLM gateway client and `extraction.chunk_cache` keyed by `(chunk_hash, schema_version, model_name, model_version)` per `data-model.md` in `src/contextengine/extraction/extractor.py`
- [X] T036 [US2] Implement mention-to-entity linker (depends on shared linkage core `T052`, `T053`, `T055`) writing `extraction.mention` (`extraction.mention.link_status` per `data-model.md`), `Chunk` vertices + `MENTIONS` edges, `origin='extracted'` relationship edges, `linkage.review_queue` (`linkage.review_queue.kind` = `mention` per `data-model.md`) for ambiguous/low-confidence mentions, unstructured-origin vertices for unmatched mentions, and confirmed-link alias learning (`graph_mirror.alias.source` = `confirmed_mention` per `data-model.md`) in `src/contextengine/extraction/mention_linker.py`
- [X] T037 [US2] Wire Google Drive and Google Chat CocoIndex flows (feeding Sheets tabs into `MappingEngine` and text chunks into LanceDB + extraction/linking) in `src/contextengine/flows/gdrive_flow.py` and `src/contextengine/flows/gchat_flow.py`
- [X] T038 [US2] Add `extract preview`, `extract test`, and `extract run` CLI subcommands per `contracts/cli-contract.md` in `src/contextengine/cli/main.py`

**Checkpoint**: User Stories 1 and 2 together unify relational and unstructured knowledge on the same graph nodes.

---

## Phase 5: User Story 3 - Knowledge Agent Query Interface (Priority: P1)

**Goal**: Expose a strictly read-only MCP + FastAPI + CLI query interface backed by `context_engine_ro` that enforces verified end-user OIDC JWTs (FR-058) and source-level ACL pushdown (FR-046), supporting ontology discovery, hybrid search, fuzzy entity lookup, multi-hop traversal, GraphRAG context assembly, bounded structured templates, and provenance explanation.

**Independent Test**: Connect a scripted knowledge agent via MCP with a verified user token and ask a 2-hop question spanning Iceberg + Doc + Chat; verify cited answers, zero leakage for an unauthorized user, rejection of missing/invalid JWTs, and read-only enforcement.

### Tests for User Story 3

- [X] T039 [P] [US3] Write contract tests for all 9 MCP tools (`contracts/mcp-tools-contract.md`), FastAPI OpenAPI endpoints (`contracts/http-api-openapi.yaml`), shared response envelope, error codes, and limit truncation in `tests/contract/test_query_contracts.py`
- [X] T040 [P] [US3] Write security and ACL tests verifying: OIDC JWT rejection on missing/expired/invalid tokens, zero-leakage ACL pushdown (public/shared/restricted Drive & private Chat across content, entities, counts, neighbors, paths, resolved clusters, provenance), Cypher parameter injection resistance, DB read-only write refusal, and FR-057 degraded read-only query continuity when the AI gateway is unavailable in `tests/security/test_acl_and_readonly.py`
- [X] T041 [P] [US3] Write end-to-end scripted knowledge agent test answering multi-hop questions via MCP tools and asserting citations and raw vs. resolved views in `tests/e2e/test_knowledge_agent.py`

### Implementation for User Story 3

- [X] T042 [P] [US3] Implement ontology-generated parameterized Cypher/SQL template library (`count_by`, `filter_entities`, `top_connected`, `relationship_breakdown`) plus disabled-by-default read-only raw query allowlist validator (`LIMIT` injection, single-statement check) in `src/contextengine/query/cypher_templates.py`
- [X] T043 [P] [US3] Implement GraphRAG `get_context` context assembler (mirror/alias entity matching, hybrid LanceDB RRF search, 1–2 hop expansion including `MENTIONS`, ranking, dedup, token-budget packing, citation assembly, `truncated` flag) in `src/contextengine/query/context_assembler.py`
- [X] T044 [US3] Implement pure-Python read-only `QueryService` (all 9 tools, ACL pushdown on `graph_mirror` and LanceDB `WHERE`, per-source attribute filtering per FR-046, `raw`/`resolved` view switching, short-TTL principal-scoped cache, per-principal rate limiting, `query.audit_log` writer) in `src/contextengine/query/service.py`
- [X] T045 [P] [US3] Implement FastMCP server (`stdio` and streamable HTTP with OIDC Bearer JWT verification) wrapping `QueryService` in `src/contextengine/query/mcp_server.py`
- [X] T046 [P] [US3] Implement FastAPI HTTP/JSON app (`/v1/*`, `/healthz`, `/metrics`, OIDC Bearer JWT dependency) matching `contracts/http-api-openapi.yaml` in `src/contextengine/query/http_api.py`
- [X] T047 [US3] Add `kubo-ctx serve`, `kubo-ctx query ...` (all 9 tools + `audit list|show`) CLI subcommands in `src/contextengine/cli/main.py`
- [X] T048 [P] [US3] Add `context-engine-query` Docker Compose service (optional profile, microVM memory limits) in `../kubo-datastack/docker-compose.yml` and `../kubo-datastack/docker-compose.cloud.yml`
- [X] T049 [P] [US3] Author `AGENT_GUIDE.md` (tool-use flow and system prompt snippet) and example MCP client config in `AGENT_GUIDE.md` and `examples/mcp_config.json`

**Checkpoint**: Core P1 scope (US1 + US2 + US3) is end-to-end usable by knowledge agents.

---

## Phase 6: User Story 4 - Resolve Duplicate Entities Across Sources (Priority: P2)

**Goal**: Provide a pluggable record-linkage engine (PostgreSQL SQL default + optional Splink adapter), human-override decision ledger, review queue for pairs and mentions, non-destructive `SAME_AS` edges, incremental transitive identity clusters (with union & split), and configurable survivorship for the resolved view.

**Independent Test**: Load a `Customer` in Iceberg and a variant contact in Google Sheets, run `linkage ruleset test` and `linkage run`, verify `SAME_AS` edge and unified resolved view, test review accept/reject persistence, and verify `undo` splits the cluster.

### Tests for User Story 4

- [X] T050 [P] [US4] Write unit tests for comparators (`exact`, `normalized_exact`, `jaro_winkler`, `trigram`, `levenshtein`, `numeric_tolerance`, `date_proximity`, `embedding_cosine`), threshold classification, human-override precedence, cluster union/split BFS, and survivorship rules in `tests/unit/test_linkage_and_clusters.py`
- [X] T051 [P] [US4] Write integration tests for cross-source `SAME_AS` linkage (Iceberg + Sheets), review-queue accept/reject persistence, cluster split on undo/invalidation, labeled linkage quality gate (`precision >= 0.90`, `recall >= 0.85`, `F1 >= 0.85`), and sub-quadratic blocking scale check in `tests/integration/test_record_linkage.py`

### Implementation for User Story 4

- [X] T052 [P] [US4] Define `LinkageEngine` protocol and `LinkageRulesetSpec` (`registry.linkage_ruleset.kind`, `registry.linkage_ruleset.status` per `data-model.md`) / `CandidatePair` / `ScoreBreakdown` models in `src/contextengine/linkage/interface.py`
- [X] T053 [US4] Implement default `PostgresSqlLinkageEngine` (`pg_trgm` GIN blocking with `max_block_size`, `fuzzystrmatch` comparators, incremental single-node re-blocking, optional gateway embedding cosine, `ruleset test` precision/recall/F1 + threshold sweep) in `src/contextengine/linkage/sql_engine.py`
- [X] T054 [P] [US4] Implement optional `SplinkLinkageEngine` (Fellegi-Sunter on DuckDB) adapter conforming to `LinkageEngine` in `src/contextengine/linkage/splink_engine.py`
- [X] T055 [US4] Implement `linkage.decision` (`linkage.decision.kind`, `linkage.decision.outcome`, `linkage.decision.status`, `linkage.decision.decided_by` per `data-model.md`) and `linkage.review_queue` (`linkage.review_queue.kind`, `linkage.review_queue.status` per `data-model.md`) ledger (human-override precedence, `human_non_match` suppression, single-reviewer audit with verified operator ID per FR-013/FR-023, invalidation on source edit/delete) in `src/contextengine/linkage/ledger.py`
- [X] T056 [US4] Implement `SAME_AS` / `POSSIBLE_SAME_AS` AGE edge manager and incremental connected-components cluster manager (`graph_mirror.identity_cluster`, union on add, bounded BFS split on remove, `cluster_id` propagation) in `src/contextengine/linkage/clusters.py`
- [X] T057 [US4] Implement query-time resolved-view survivorship engine (`mapped_first` default, `most_recent`, `source_priority`, `most_complete`, `longest`, ACL-filtered cluster member projection) in `src/contextengine/linkage/survivorship.py` and integrate into `src/contextengine/query/service.py`
- [X] T058 [US4] Add `linkage ruleset`, `linkage run`, `linkage review` (accept/reject/undo for pairs & mentions), and `linkage cluster` (list/show/explain) CLI subcommands in `src/contextengine/cli/main.py`
- [X] T059 [P] [US4] Add sample linkage rulesets (`customer_cross_source.yaml`, `mention_linking.yaml`) and labeled test fixture (`customer_pairs.jsonl`) in `examples/rulesets/` and `examples/eval/`

**Checkpoint**: Cross-source duplicate resolution, `SAME_AS` identity clusters, and resolved-view queries are complete.

---

## Phase 7: User Story 5 - Evaluate & Tune Retrieval Quality (Priority: P3)

**Goal**: Enable operators and CI to run labeled question sets against `QueryService`, compute `recall@k`, MRR, and path-hit rate, and compare runs before/after mapping, extraction, or linkage changes.

**Independent Test**: Run `kubo-ctx eval run examples/eval/core_customer_qa.yaml` twice (before and after activating a linkage ruleset) and verify `kubo-ctx eval compare` reports per-question and aggregate metric deltas.

### Tests for User Story 5

- [X] T060 [P] [US5] Write unit and e2e tests for evaluation metric calculations (`recall@k`, MRR, path-hit rate), run diffing, and CI threshold gate failure (`recall@k >= 0.80`, `MRR >= 0.70` per `SC-008`) in `tests/e2e/test_eval_harness.py`

### Implementation for User Story 5

- [X] T061 [US5] Implement retrieval evaluation harness (`eval.question_set`, `eval.run_result` per `data-model.md`, JSON/Markdown reports, run comparison, CI threshold exit code) in `src/contextengine/eval/harness.py`
- [X] T062 [US5] Add `eval run` and `eval compare` CLI subcommands per `contracts/cli-contract.md` in `src/contextengine/cli/main.py`
- [X] T063 [P] [US5] Add sample `core_customer_qa.yaml` evaluation question set in `examples/eval/core_customer_qa.yaml`

---

## Phase 8: Polish & Cross-Cutting Concerns

**Purpose**: Observability, container packaging, security hardening, and full quickstart validation across both repos.

- [X] T064 [P] Add Prometheus metrics (`request_count`, `latency_seconds`, `empty_result_total`, `limit_hit_total`) and OpenTelemetry tracing spans across PostgreSQL/AGE and LanceDB calls in `src/contextengine/query/service.py` and `src/contextengine/query/http_api.py`
- [X] T065 [P] Create production multi-stage `Dockerfile` for the `kubo-contextengine` query server in `Dockerfile`
- [X] T066 [P] Add performance benchmark verifying SC-012 targets (≤ 3s p95 agent context query latency and ≤ 1 minute single-item incremental sync & linkage on scaled fixture) in `tests/e2e/test_performance_benchmarks.py`
- [X] T067 Run full end-to-end validation following `specs/016-context-engine/quickstart.md` across `kubo-datastack` and `kubo-contextengine`, verifying idempotency, ACL zero-leakage, and `pytest` green across all suites

---

## Dependencies & Execution Order

### Phase Dependencies

- **Phase 1 (Setup)** → blocks **Phase 2 (Foundational)**
- **Phase 2 (Foundational)** → blocks **Phases 3–7 (User Stories)**
- **Phase 3 (US1, P1)** → foundational ontology & mapping; **US2 (Phase 4)** and **US4 (Phase 6)** build on US1's `graph_mirror` and registry
- **Shared Linkage Core (`T052`, `T053`, `T055`)**: Complete before `T036` (`mention_linker.py`) when implementing Phase 4 so mention linking reuses the same engine and review ledger
- **Phase 5 (US3, P1)** → reads `graph_mirror`, AGE, and LanceDB; integrates US4's survivorship module when Phase 6 lands
- **Phase 7 (US5, P3)** → depends on Phase 5 (`QueryService`)
- **Phase 8 (Polish)** → depends on all desired user story phases

### Parallel Opportunities

- **Phase 1**: `T002`, `T003`, `T004`, `T005`, `T007` can run in parallel.
- **Phase 2**: `T011`, `T012`, `T013` can run in parallel after `T008`–`T010`.
- **Phase 3 (US1)**: `T015`, `T016`, `T017` (tests) and `T018`, `T020`, `T027` can run in parallel.
- **Phase 4 (US2)**: `T030` (Drive), `T031` (Chat), `T032` (ACL sync), and `T034` (dictionary pre-pass) can run in parallel.
- **Phase 5 (US3)**: `T042` (Cypher templates), `T043` (context assembler), `T045` (MCP), `T046` (HTTP API), `T048` (Compose), `T049` (docs) can run in parallel.
- **Phase 6 (US4)**: `T052`, `T054` (Splink adapter), and `T059` (sample rulesets) can run in parallel.

## Implementation Strategy

- **MVP First**: Complete Phases 1–3 (**Setup + Foundational + US1**) for an immediately demonstrable CLI-driven ontology + Iceberg-to-AGE graph pipeline.
- **Core P1 Release**: Add Phase 4 (**US2**: Drive/Chat + LanceDB + mention linking) and Phase 5 (**US3**: MCP/HTTP/CLI agent query interface with verified OIDC auth + ACL pushdown).
- **Full Release**: Add Phase 6 (**US4**: cross-source record linkage & `SAME_AS` clusters), Phase 7 (**US5**: retrieval eval harness), and Phase 8 (**Polish**).
