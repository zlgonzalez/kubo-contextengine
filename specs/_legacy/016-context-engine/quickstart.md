# Quickstart & Validation Guide: Context Engine (`016-context-engine`)

This guide validates the end-to-end Context Engine workflow across `kubo-datastack` and `kubo-contextengine`.

## Prerequisites

- Docker & Docker Compose v2.20+, GNU Make, `uv` (Python 3.12+)
- Both repositories checked out as siblings on branch `016-context-engine`:
  - `../kubo-datastack`
  - `../kubo-contextengine`
- A reachable LiteLLM-compatible AI gateway (`AI_GATEWAY_BASE_URL`, `AI_GATEWAY_API_KEY`) or recorded test fixtures for CI.
- OIDC JWKS URL (`OIDC_JWKS_URL`) for verified end-user tokens (or local dev test keypair).

---

## 1. Start & Verify `kubo-datastack` Infrastructure

```bash
cd ../kubo-datastack
make up
make init
make lancedb-ensure
make test-age          # Verifies PostgreSQL 16 + Apache AGE + pg_trgm + fuzzystrmatch + context_engine_ro role
```

**Expected outcome**:
- PostgreSQL serves `oltp`, `lakekeeper`, and `context_engine` with `wal_level = logical` and `age`, `pg_trgm`, `fuzzystrmatch` installed.
- Lakekeeper (`http://localhost:8181/catalog`) and MinIO (`s3://warehouse`, `s3://lancedb`) are healthy.
- `context_engine_ro` cannot execute `INSERT`/`UPDATE`/`DELETE`/`CREATE` (`default_transaction_read_only = on`).

---

## 2. Initialize `kubo-contextengine` & Define Ontology + Mappings (US1)

```bash
cd ../kubo-contextengine
uv sync
uv run kubo-ctx db migrate

# Define & activate entity and relationship types
uv run kubo-ctx entity-type create --file examples/entity_types/customer.yaml
uv run kubo-ctx entity-type create --file examples/entity_types/person.yaml
uv run kubo-ctx entity-type create --file examples/entity_types/project.yaml
uv run kubo-ctx entity-type create --file examples/entity_types/incident.yaml

# Register Iceberg source and preview/activate relational-to-graph mapping
uv run kubo-ctx source add --name iceberg_crm --type iceberg --config examples/sources/iceberg_crm.yaml
uv run kubo-ctx source test iceberg_crm
uv run kubo-ctx mapping suggest --source iceberg_crm --table lakehouse.public.customers
uv run kubo-ctx mapping preview --file examples/mappings/crm_customers.yaml --sample-rows 10
uv run kubo-ctx mapping create --file examples/mappings/crm_customers.yaml
uv run kubo-ctx mapping activate crm_customers --version 1
```

**Expected outcome**: Preview displays nodes, edges, and zero violations without writing; activation persists version 1 in `registry.mapping`.

---

## 3. Ingest Relational + Unstructured Sources & Verify Mention Linking (US2)

```bash
# Register Drive and Chat sources (or mock fixtures in test mode)
uv run kubo-ctx source add --name gdrive_sales --type gdrive --config examples/sources/gdrive_sales.yaml
uv run kubo-ctx source add --name gchat_support --type gchat --config examples/sources/gchat_support.yaml

# Preview extraction & mention linking on a sample doc before full sync
uv run kubo-ctx extract preview --source gdrive_sales --item sample_acme_doc

# Run incremental sync (Iceberg + Drive + Chat -> LanceDB + AGE + SQL mirror)
uv run kubo-ctx sync run
uv run kubo-ctx sync status
```

**Expected outcome**:
- Iceberg `customers` rows become `Customer` vertices.
- Unambiguous mentions of `"Acme"` in the Google Doc and Chat thread link via `MENTIONS` edges to the existing Iceberg `Customer` vertex (no duplicate node).
- Ambiguous mentions appear in `kubo-ctx linkage review list --kind mention`.
- Re-running `kubo-ctx sync run` with no source changes reports zero writes and zero LLM calls (chunk cache hits).

---

## 4. Record Linkage, `SAME_AS` Edges & Cluster Splitting (US4)

```bash
uv run kubo-ctx linkage ruleset create --file examples/rulesets/customer_cross_source.yaml
uv run kubo-ctx linkage ruleset test customer_cross_source --sample examples/eval/customer_pairs.jsonl
uv run kubo-ctx linkage ruleset activate customer_cross_source --version 1
uv run kubo-ctx linkage run --incremental

# Inspect review queue and clusters
uv run kubo-ctx linkage review list --status pending
uv run kubo-ctx linkage review accept <review_id> --note "Confirmed same customer"
uv run kubo-ctx linkage cluster list --min-size 2
uv run kubo-ctx linkage cluster explain <node_a_id> <node_b_id>
```

**Expected outcome**: Matched cross-source records are joined by `SAME_AS` edges and share one `cluster_id`; undoing a decision (`kubo-ctx linkage review undo <decision_id>`) removes the edge and splits the cluster cleanly.

---

## 5. Agent Query Interface, ACL Enforcement & Evaluation (US3, US5)

```bash
# Start MCP (streamable HTTP) + FastAPI query service
uv run kubo-ctx serve --mcp http --api --port 8080

# Test CLI queries mirroring MCP tools (resolved vs raw view)
uv run kubo-ctx query ontology --as user:alice@example.com --json
uv run kubo-ctx query context "Which projects does the customer that Jane Doe works for have open incidents on?" \
  --view resolved --as user:alice@example.com --json

# Run retrieval evaluation harness
uv run kubo-ctx eval run examples/eval/core_customer_qa.yaml --as user:alice@example.com
```

**Expected outcome**:
- `alice@example.com` receives cited passages, resolved entities, and 2-hop graph paths.
- A user without access to a restricted Drive file or Chat space receives none of its passages, exclusively derived entities, counts, or provenance.
- Requests without a valid OIDC Bearer JWT to `http://localhost:8080/v1/*` return `401`/`FORBIDDEN`.

---

## 6. Automated Test Suite

```bash
cd ../kubo-contextengine
uv run pytest tests/unit tests/contract
uv run pytest tests/integration tests/security tests/e2e   # Requires running kubo-datastack
```
