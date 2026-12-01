# Kubo Context Engine Constitution

## Core Principles

### I. Library-First Architecture
Every core capability (ontology registry, relational-to-graph mapping, record linkage, entity extraction, ACL enforcement, and agent query service) MUST be implemented as a self-contained, independently testable Python package under `src/contextengine/` before exposing it through CLI, MCP, or HTTP wrappers.

### II. CLI & Machine-Readable Interfaces
All operator workflows MUST be accessible via the `kubo-ctx` CLI. Mutating commands MUST support `--dry-run`, all commands MUST support `--json` machine-readable output to `stdout` (with diagnostics to `stderr`), and exit codes MUST follow `contracts/cli-contract.md`.

### III. Test-First & Contract Verification (NON-NEGOTIABLE)
Unit, contract, security/ACL, and integration tests MUST be written and verified against `spec.md` and `contracts/` for every user story. Every MCP tool, HTTP endpoint, Cypher query template, and database constraint MUST have automated contract and injection-safety tests.

### IV. Zero-Leakage Security & Read-Only Query Isolation
The agent query layer MUST connect strictly via a read-only database role (`default_transaction_read_only = on`), MUST validate verified end-user credentials on every request, MUST push source-level ACL filters down into storage queries with zero existence leakage, and MUST route all LLM/embedding requests through the configured AI gateway.

### V. Idempotent, Observable & Incremental Operations
Ingestion, extraction, and linkage pipelines MUST be incremental and idempotent (no-change re-runs produce zero writes and zero duplicate records). Every query MUST be audit-logged, and services MUST emit structured logs, Prometheus metrics, and OpenTelemetry traces.

## Multi-Repo Constraints & Data Platform Standards

- `kubo-datastack` owns shared infrastructure (PostgreSQL 16 + Apache AGE + `pg_trgm` + `fuzzystrmatch`, Lakekeeper, MinIO/S3, LanceDB, Docker Compose) and MUST preserve `wal_level = logical` for existing RisingWave CDC pipelines within the microVM memory envelope (2.5–4 GB RAM).
- `kubo-contextengine` owns all Python 3.12+ (`uv`) application code, SQL migrations, CocoIndex flows, CLI, MCP/HTTP query service, and evaluation harness.
- Feature branches MUST stay synchronized across both repositories via `.specify/multirepo.json`.

## Development Workflow & Quality Gates

- All feature work follows the Spec Kit lifecycle (`/speckit-specify` → `/speckit-clarify` → `/speckit-plan` → `/speckit-tasks` → `/speckit-implement`).
- Before merge, all unit, contract, security/ACL, integration, and retrieval evaluation CI gates MUST pass.

## Governance

This constitution supersedes ad-hoc conventions. Amendments require explicit review, a version bump (MAJOR for breaking principle changes, MINOR for new principles/sections, PATCH for clarifications), and updating `Last Amended` below.

**Version**: 1.0.0 | **Ratified**: 2026-11-30 | **Last Amended**: 2026-11-30

<!-- KUBO_SPEC_SYNC_RULE_START -->
## Open Feature Spec Synchronization (NON-NEGOTIABLE)

Before merging or archiving (for example, distilling via `/speckit.blueprint-index.distill`) any branch with an open feature spec under `specs/<feature>/`, every surgical or out-of-band code change made during implementation, debugging, or review **MUST** be reflected back into the open feature's `spec.md` (and `plan.md`, `data-model.md`, `contracts/`, or `tasks.md` when affected).

- **No silent drift:** Never merge or archive a feature when the implemented behavior, interfaces, edge cases, constraints, or data models diverge from its open `spec.md`.
- **Update in the same branch:** Whenever a surgical code change alters behavior, constraints, edge cases, or contracts, update the currently open feature spec before merging and archiving.
- **Pre-merge verification:** Confirm the open feature spec accurately reflects the final code diff before merging and archiving.

## Canonical Spec-Code Synchronization (Mandatory)

1. **Canonical Sources of Truth:** `.specify/memory/blueprint.md` is the canonical architectural map ("How") and `specs/000-product-baseline/spec.md` is the canonical behavioral baseline ("What"). Consult both before designing new features or modifying existing domains.
2. **Standard Feature Entry:** Start new features with `/speckit.specify` in `specs/<###-feature>/` so existing Spec Kit workflows remain intact.
3. **Surgical Edit Lockstep:** Whenever a prompt requests a behavioral, contract, data-model, or architectural change outside `/speckit.implement`, locate the active branch's `specs/<###-feature>/` folder (or `specs/000-product-baseline/` if patching a baseline domain directly) and update `spec.md`, `plan.md`, and `contracts/` in the **same turn** as the code change. Preserve existing `FR-###` IDs.
4. **Pre-Merge Canonical Rollup:** Before merging any feature branch, run `/speckit.blueprint-index.distill` on the active feature folder, fold added/modified behavioral requirements into `specs/000-product-baseline/spec.md`, commit all changes, and confirm `git diff --quiet && git diff --cached --quiet && bash .specify/extensions/blueprint-index/scripts/bash/blueprint-state.sh check --strict` exits 0 with zero drift.
<!-- KUBO_SPEC_SYNC_RULE_END -->
