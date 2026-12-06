# kubo-contextengine Blueprint

**Status**: Living document — the authoritative backlog + architecture map for this project.

<!--
  HOW THIS DOCUMENT WORKS
  =======================
  Decreasing-detail map. Sections are DETAILED (backlog: design pending), SETTLED
  (digest + pointer; owner is a feature spec specs/<slug> or the CODE itself —
  brownfield), or CONTEXT (framing; never backlog). Ground truth is the filesystem;
  the machine-readable provenance markers under each heading are what the oracle
  reads — banners and prose are cosmetic. To change a code-owned slice:
  /speckit.specify it as usual; distill collapses its section when the spec ships.
  STRUCTURE IS COMPUTED (blueprint-slice.sh scaffold), never improvised: to change
  the cut, edit blueprint-config.yml and re-derive; the check gate validates
  structural conformance.
-->

## Table of Contents

- `examples` — End-to-end Lakekeeper Iceberg + Google Drive demo script, sample executive notes, and dual MCP server configuration (`kubo-contextengine` + `kubo-lakehouse-sql`); **distilled** → `specs/000-product-baseline`
- `migrations` — Ordered PostgreSQL 16 + Apache AGE SQL migrations (`001`–`007`) defining registry, graph mirror, linkage, extraction, ACL, audit, eval schemas, and tamper-proof HMAC-signed FORCE RLS; **distilled** → `specs/000-product-baseline`
- `src` — Core Python package (`contextengine`) implementing ontology registry, Iceberg/Drive/Chat connectors, CocoIndex v1.3 flows, LLM extraction & mention linking, record linkage, PG+AGE & LanceDB targets, read-only HTTP/MCP QueryService, and Lakehouse SQL MCP server; **distilled** → `specs/000-product-baseline`
- `tests` — Unit, contract, integration, security, and end-to-end test suites covering ontology, mappings, PG+AGE persistence, SQL MCP guardrails, ACL zero-leakage, and GraphRAG retrieval; **distilled** → `specs/000-product-baseline`

---

## examples
<!-- blueprint:section state=distilled owner=specs/000-product-baseline -->
> **Distilled — owned by `specs/000-product-baseline` (implemented at `examples/`).** The full behavioral detail lives in that canonical baseline spec, which is the source of truth. This section is a summary + index.
<!-- blueprint:code path=examples sha=f592d307f3403a2fc4446d8162c9c6f73335a97f -->

End-to-end demonstration assets and MCP client configuration showing Iceberg relational mapping, unstructured Google Drive extraction, LanceDB retrieval, and separate Lakehouse SQL MCP queries for unmapped columns. At a glance:

- **End-to-end demo (`demo_lakekeeper_gdrive.py`)** — Seeds `crm.customers` (11 cols; 3 mapped, 5 unmapped) and `crm.contracts` (10 cols; 3 mapped, 4 unmapped) in Lakekeeper, runs CocoIndex v1.3 flows into PG+AGE and LanceDB, and executes correlated GraphRAG + Lakehouse SQL MCP Q&A.
- **Sample documents & configs** — Bundled Acme, Globex, and Initech markdown notes, sample ontology/ruleset YAML, and `mcp_config.json` configuring both `kubo-contextengine` and `kubo-lakehouse-sql`.

For behavioral requirements and acceptance scenarios, see `specs/000-product-baseline/spec.md` (FR-003–FR-007, FR-014–FR-015). Do not restate those details here — this section indexes the spec.
---

## migrations
<!-- blueprint:section state=distilled owner=specs/000-product-baseline -->
> **Distilled — owned by `specs/000-product-baseline` (implemented at `migrations/`).** The full behavioral detail lives in that canonical baseline spec, which is the source of truth. This section is a summary + index.
<!-- blueprint:code path=migrations sha=dc1a1c4fb66f3f00829e67621459b684d371d243 -->

Ordered, idempotent PostgreSQL 16 + Apache AGE migrations (`001`–`007`) applied under advisory locking. At a glance:

- **Core schemas (`001`–`003`)** — Provisions `registry`, `graph_mirror`, `linkage`, `extraction`, `acl`, `query`, and `eval` tables, trigram/GIN indexes, and least-privilege role separation (`context_engine_rw` vs `context_engine_ro`).
- **Tamper-proof FORCE RLS & hardening (`004`–`007`)** — Enforces `FORCE ROW LEVEL SECURITY` on `graph_mirror.{vertex,edge,alias}` and `extraction.mention`, binds per-transaction principals via cryptographically HMAC-signed `acl.set_request_principals` / `acl.current_principals` (`acl.rls_hmac_key`), adds `extraction.mention.source_id`, provisions `context_graph`, and cleans up redundant indexes.

For behavioral requirements and acceptance scenarios, see `specs/000-product-baseline/spec.md` (FR-007, FR-012–FR-013). Do not restate those details here — this section indexes the spec.
---

## src
<!-- blueprint:section state=distilled owner=specs/000-product-baseline -->
> **Distilled — owned by `specs/000-product-baseline` (implemented at `src/`).** The full behavioral detail lives in that canonical baseline spec, which is the source of truth. This section is a summary + index.
<!-- blueprint:code path=src sha=961fd00c029cb21d0baedb5a6cffd693c885d6cf -->

Core `contextengine` Python 3.12 package implementing ingestion, graph projection, unstructured extraction, record linkage, and read-only agent query surfaces. At a glance:

- **Control plane & ingestion (`registry/`, `connectors/`, `mapping/`, `flows/`)** — Versioned ontology & mapping specs, Iceberg/Google Drive/Google Chat connectors, closed-allowlist transforms, and CocoIndex v1.3 incremental flows (`iceberg_flow`, `gdrive_flow`, `gchat_flow`).
- **Extraction, linkage & storage (`extraction/`, `linkage/`, `db/`, `targets/`, `acl/`)** — Schema-guided LLM extraction, `MentionLinker` atomic PG+AGE persistence for arbitrary entity/edge types, `AgeGraphClient` functional property indexing, `PostgresBackedStore` per-request RLS snapshots, `LanceDBTarget`, and `AclSyncManager`.
- **Query, MCP & CLI (`query/`, `eval/`, `cli/`, `gateway/`)** — Read-only `QueryService` (9 tools), FastAPI `/v1/*`, stateless HTTP/stdio `ContextEngineMCPServer` with `MCPAuthMiddleware`, separate read-only `LakehouseSQLMCPServer` (`kubo-ctx serve-sql`), `EvalHarness`, and `kubo-ctx` Typer CLI.

For behavioral requirements and acceptance scenarios, see `specs/000-product-baseline/spec.md` (FR-001–FR-016). Do not restate those details here — this section indexes the spec.
---

## tests
<!-- blueprint:section state=distilled owner=specs/000-product-baseline -->
> **Distilled — owned by `specs/000-product-baseline` (implemented at `tests/`).** The full behavioral detail lives in that canonical baseline spec, which is the source of truth. This section is a summary + index.
<!-- blueprint:code path=tests sha=747b29690c281b0e4b21480f67f1930dbd1f728f -->

Automated pytest suite (`unit/`, `contract/`, `integration/`, `security/`, `e2e/`) verifying functional, security, and performance invariants. At a glance:

- **Unit & contract tests** — Validates ontology/mapping transforms, generic `MentionLinker` PG+AGE persistence, `LakehouseSQLMCPServer` read-only/DDL-injection/ACL guardrails, `get_context` seed discovery, and all 9 MCP/HTTP contracts.
- **Integration, security & e2e tests** — Exercises CocoIndex flows with live LanceDB, record linkage & cluster splits, OIDC JWT verification, ACL zero-leakage, rate limiting, and retrieval evaluation harness.

For behavioral requirements and acceptance scenarios, see `specs/000-product-baseline/spec.md` (FR-001–FR-016). Do not restate those details here — this section indexes the spec.
---
