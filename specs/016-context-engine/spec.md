# Feature Specification: Context Engine

**Feature Branch**: `016-context-engine`

**Created**: 2026-11-30

**Status**: Draft

**Input**: User description: "Build a Context Engine that turns structured tabular records and unstructured workspace knowledge into a unified, queryable context layer consisting of searchable document chunks and a typed entity relationship graph, links the entities found in unstructured content to the entities defined by relational data, and exposes this context to knowledge agents so they can answer questions with cited evidence."

## Clarifications

### Session 2026-11-30

- Q: When an entity or relationship is supported by several sources and the requesting user can see only some of them, what should that user see? → A: Visible if the user can see at least one contributing source; properties, mentions, and evidence that come only from restricted sources are hidden.
- Q: Roughly how much data should the first release handle? → A: Medium scale: up to about 10 million table rows, 100 thousand documents, and 5 million chat messages.
- Q: May document and chat text be sent to an externally hosted language-model service, or must it stay in-house? → A: All language-model and embedding requests go through an organization-operated, LiteLLM-backed AI gateway; which models and providers are reachable (hosted or in-house) is governed by the gateway's configuration.
- Q: How should a human reviewer's decision on a possible match or ambiguous mention be limited? → A: Any authorized operator can decide; each decision records the named reviewer and time, with no second-person approval required.
- Q: How should the engine learn who is asking when an agent queries on a user's behalf? → A: The agent presents the end user's verified credential on each request; the engine validates it and maps it to that user's source permissions.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Define the ontology and map relational data into a graph (Priority: P1)

An operator defines entity types (e.g., Customer, Person, Project, Incident) and relationship types through the Context Engine's command line, then declaratively maps relational tables (lakehouse tables and spreadsheet tabs) to graph nodes and edges: tables to nodes, foreign keys to edges, join tables to edges with properties, and columns promoted to nodes. The operator previews the result on sample rows before activating.

**Why this priority**: Every other capability (linking, extraction, querying) depends on an ontology and a populated entity graph. This slice alone delivers a typed, queryable graph of the organization's structured data.

**Independent Test**: Define a Customer type and a mapping for a customers table and an orders table with a foreign key; preview; activate; ingest. The graph contains the expected nodes and edges with provenance, and no engine code was modified.

**Acceptance Scenarios**:

1. **Given** no entity types exist, **When** the operator defines, validates, and activates a Customer type with a natural key and aliases, **Then** the type is versioned, persisted, and available to ingestion.
2. **Given** an active ontology and a draft mapping, **When** the operator runs preview on sample rows, **Then** the proposed nodes and edges are shown along with violations (missing keys, dangling references, type mismatches) and nothing is written.
3. **Given** an activated mapping, **When** a source row is updated or deleted, **Then** the nodes and edges derived from it are updated or removed consistently.
4. **Given** a source table with primary and foreign keys, **When** the operator requests suggestions, **Then** a draft mapping is proposed that the operator can accept or edit.
5. **Given** an invalid or breaking schema change, **When** the operator attempts to activate it, **Then** validation blocks activation with an actionable message.

---

### User Story 2 - Ingest workspace knowledge and link it to relational entities (Priority: P1)

The engine continuously and incrementally ingests documents, spreadsheets, presentations, and chat conversations, chunks and indexes them for search, detects mentions of entities (and relationships between them), and links each mention to the matching entity from the relational data, so a document or chat about a customer attaches to that customer's node rather than creating a duplicate.

**Why this priority**: This is the core value proposition: unifying relational and unstructured knowledge about the same real-world entities.

**Independent Test**: With a Customer in a lakehouse table, a document, and a chat thread that discuss that customer by name or alias, run ingestion; both the document and chat chunks are connected to the existing Customer node, and a query for that customer returns its attributes alongside the related passages with citations.

**Acceptance Scenarios**:

1. **Given** a Customer record and a document mentioning it by alias, **When** ingestion runs, **Then** a mention link from the document chunk to the existing Customer node is created with text span, extraction confidence, and link score, and no duplicate entity is created.
2. **Given** a mention with several plausible matches or low confidence, **When** ingestion runs, **Then** it is routed to the review queue and excluded from default traversals until resolved.
3. **Given** a reviewer corrects a mention link, **When** the source is re-extracted, **Then** the correction persists.
4. **Given** a mention with no confident match, **When** ingestion runs, **Then** a new unstructured-origin entity is created and is later linked if a matching relational record arrives.
5. **Given** a document is edited or deleted, **When** the next incremental sync runs, **Then** only that item is reprocessed and its chunks, mentions, extracted relationships, and links are updated or removed.
6. **Given** a relationship stated in text (e.g., "Jane manages the Acme account"), **When** extraction runs, **Then** a typed relationship is created with provenance and confidence, distinguishable from relational-derived relationships.

---

### User Story 3 - A knowledge agent answers questions with cited evidence (Priority: P1)

A knowledge agent connects to the Context Engine's read-only query interface, discovers the ontology, and answers questions (including multi-hop ones) using hybrid search, entity lookup, graph traversal, and assembled context bundles, citing sources and respecting access permissions.

**Why this priority**: Exposing the context to agents is the stated purpose of the whole system.

**Independent Test**: Ask "Which projects does the customer that Jane Doe works for have open incidents on?" The agent discovers the ontology, finds the entities, traverses relationships, retrieves supporting passages, and answers with every claim traceable to a cited source.

**Acceptance Scenarios**:

1. **Given** an ingested corpus, **When** an agent requests the ontology description, **Then** it receives entity types, attributes, relationship types, identity and mention semantics, sources, and per-source freshness.
2. **Given** a natural-language question, **When** the agent requests an assembled context bundle with a size budget, **Then** it receives a ranked, deduplicated bundle of passages, entities, and the connecting subgraph with citations, freshness, and a truncation indicator.
3. **Given** an ambiguous entity name, **When** the agent looks it up, **Then** it receives candidates with scores rather than a silent guess.
4. **Given** a request that exceeds time, size, hop, or rate limits, **When** it runs, **Then** a clear actionable error or truncation indicator is returned.
5. **Given** a user lacking access to a restricted file or chat space, **When** the agent queries on that user's behalf, **Then** no restricted content, derived entities, counts, paths, or neighbors are disclosed.
6. **Given** any query, **When** it completes, **Then** an audit record (caller, parameters, result counts, latency) is logged and the interface remained strictly read-only.

---

### User Story 4 - Resolve duplicate entities across sources (Priority: P2)

An operator defines record-linkage rules (exact, fuzzy, weighted, blocking, optional semantic similarity) with match / possible-match / non-match thresholds, tests them on a labeled sample, activates them, and reviews uncertain pairs. Matched records are joined by explicit identity edges (same-as) that form identity clusters, without merging or destroying the original nodes.

**Why this priority**: Resolving duplicates between sources (e.g., a customer in the lakehouse and a contact in a spreadsheet) makes answers coherent, but US1-US3 already work without it.

**Independent Test**: Load a customer in the lakehouse and a contact in a spreadsheet with a variant name and the same email; run linkage; the two nodes are joined by an identity edge with score and rule provenance, and the resolved view shows one entity with both source records.

**Acceptance Scenarios**:

1. **Given** a labeled sample of known matches and non-matches, **When** the operator tests a rule set, **Then** precision, recall, and outcome counts are reported before activation.
2. **Given** an active rule set, **When** two records score above the match threshold, **Then** an identity edge is created carrying score, outcome, rule set and version, and decision time, linked to the decision record.
3. **Given** a pair scoring in the possible-match band, **When** linkage runs, **Then** it appears in the review queue and is excluded from default traversals and the resolved view.
4. **Given** a reviewer accepts a possible match, **When** the decision is saved, **Then** the identity edge is created; **Given** a reviewer rejects it, **Then** the pair is not re-proposed on later runs.
5. **Given** A same-as B and B same-as C, **When** clusters are computed, **Then** A, B, and C share one stable cluster identifier.
6. **Given** a decision is rejected, undone, or invalidated (e.g., a source record is deleted), **When** the change is applied, **Then** the identity edge is removed or demoted and the cluster is recomputed, splitting if needed.
7. **Given** survivorship rules, **When** the resolved view is requested, **Then** combined attributes follow the configured rule (e.g., most recent, most trusted source, most complete) and retain per-attribute provenance.

---

### User Story 5 - Evaluate and tune retrieval quality (Priority: P3)

An operator defines a question set with expected supporting sources and entities, runs it against the query interface, and compares quality metrics before and after changes to mappings, extraction, or linkage rules.

**Why this priority**: Enables confident iteration but is not needed to deliver core value.

**Independent Test**: Run a question set twice, before and after changing a linkage rule, and see a comparison of retrieval metrics.

**Acceptance Scenarios**:

1. **Given** a question set with expected evidence, **When** the operator runs an evaluation, **Then** metrics showing whether expected evidence is returned within the top results are reported.
2. **Given** two evaluation runs, **When** the operator compares them, **Then** differences per question and in aggregate are shown.

---

### Edge Cases

- A mapping references a missing entity type, a missing column, or a dangling foreign key target (policy options: skip, create a placeholder node, or error).
- The same real-world entity appears with different spellings, aliases, or identifiers across sources, or two different entities share a name (homonyms).
- A mention appears inside a restricted document: entities, relationships, and counts supported only by that document must not leak to unauthorized users, while an entity also supported by a visible source remains visible with only its visible evidence.
- A source permission changes after ingestion (access revoked or granted): visibility updates without waiting for full re-ingestion.
- A document is deleted, moved, or its sharing is revoked; a chat message is edited or removed.
- The entity type schema changes (type renamed, attribute removed, alias added): affected mappings, mentions, and links are re-evaluated; breaking changes are blocked or require explicit migration.
- Large blocks of candidate pairs (very common names or values) must not cause quadratic comparison blowup.
- Transitive identity chains create over-merged clusters; a single bad link must be undoable with a correct split.
- Conflicting attribute values between sources, or between mapped and extracted values.
- The AI gateway is unreachable, rate limited, or returns malformed output mid-sync: affected items stay pending and are retried, and no unverified entities or links are created.
- Source temporarily unavailable or rate limited mid-sync: partial progress is retained and resumed without duplicates.
- A human review decision conflicts with a newer automatic result: the human decision wins.
- A request arrives with a missing, expired, or invalid user credential, or one whose user has no mapped source permissions: it is rejected or returns only content with no permission restrictions, never an elevated view.
- Agent asks for an entity type, relationship, or view that does not exist: a corrective error lists valid options.
- Query returns no results or too many results: explicit "no results" or "truncated" indicators with narrowing guidance.
- Re-running sync, extraction, or linkage with no source changes produces no new writes and no duplicate records.

## Requirements *(mandatory)*

### Functional Requirements

**Ontology management**

- **FR-001**: Operators MUST be able to create, list, inspect, update, validate, and deprecate entity types and relationship types through the Context Engine's command line.
- **FR-002**: Each entity type MUST support typed attributes, required and optional fields, unique/natural key identifiers, aliases, and optional extraction guidance and examples.
- **FR-003**: Schema changes MUST be versioned, validated before activation (blocking breaking or malformed definitions), and persisted so ingestion automatically uses the active schema.

**Relational-to-graph mapping**

- **FR-004**: Operators MUST be able to declare, without changing engine code, named, versioned, validated, and previewable mappings from relational sources (lakehouse tables and spreadsheet tabs) to graph nodes and edges.
- **FR-005**: Mappings MUST support table-to-node projection (key, label, aliases, attributes, row filters, and column transformations).
- **FR-059**: Mappings MUST support foreign-key-to-edge projection with configurable direction, edge type, and edge properties.
- **FR-060**: Mappings MUST support many-to-many join-table-to-edge projection with join-table columns mapped to edge properties.
- **FR-061**: Mappings MUST support column-to-node value promotion with deduplication by normalized value and an edge linking the promoted node to the row's node.
- **FR-006**: The system MUST suggest draft mappings by introspecting table schemas, primary keys, and foreign keys, which operators can accept or edit.
- **FR-007**: Preview MUST show the nodes and edges a mapping would produce from sample rows and report violations (missing keys, dangling references, type mismatches, unresolved endpoints) without writing data.
- **FR-008**: Updates and deletions of source rows MUST update or remove their derived nodes and edges consistently.
- **FR-009**: Mappings MUST offer a configurable policy for edges whose target does not exist (skip, create placeholder, or fail).

**Record linkage and identity**

- **FR-010**: Operators MUST be able to define versioned linkage rule sets that determine whether two entity records (same or compatible types; same or different sources; relational or unstructured origin) are the same entity, supporting exact, normalized, fuzzy, weighted multi-field, and optional semantic-similarity comparisons, plus candidate-generation (blocking) criteria.
- **FR-011**: Each rule set MUST classify pairs as match, possible match, or non-match using configurable thresholds.
- **FR-012**: Every linkage decision MUST record the entity pair, rule set and version, per-field scores, overall score, outcome, time, and decider (rule or named human).
- **FR-013**: Operators MUST be able to list, inspect, accept, reject, and undo linkage decisions via the CLI.
- **FR-062**: Human linkage decisions MUST override and persist over automatic rule decisions across re-runs, and rejected pairs MUST NOT be re-proposed.
- **FR-063**: Any authorized operator MAY decide a review item; each human decision MUST record the named reviewer and timestamp, with no second-person approval required.
- **FR-014**: Linkage MUST run incrementally, re-evaluating only candidate pairs of added or changed entities.
- **FR-015**: Rule sets MUST be testable against a labeled sample, reporting precision, recall, and outcome counts before activation.
- **FR-016**: A match MUST create a non-destructive identity edge carrying score, outcome, rule set and version, and decision time, linked to its decision record; original nodes MUST be preserved.
- **FR-017**: Identity MUST be transitive via identity clusters with stable cluster identifiers; possible matches MUST be represented distinctly and excluded from default traversals and resolved views until accepted.
- **FR-018**: Rejecting, undoing, or invalidating a decision MUST remove or demote the identity edge and recompute affected clusters, including splitting.
- **FR-019**: The system MUST offer a resolved view unifying each identity cluster, with operator-configurable attribute survivorship (e.g., most recent, most trusted source, most complete) and per-attribute provenance.

**Extraction and linking from unstructured content**

- **FR-020**: The system MUST detect mentions of defined entity types and relationships between them in documents, spreadsheets, presentations, and chat conversations, guided by each type's extraction guidance, aliases, and examples.
- **FR-021**: Each mention MUST be resolved against the existing entity graph, including relational-origin entities, so that mentions of an existing entity attach to it rather than creating a duplicate; unmatched mentions MUST create unstructured-origin entities that remain eligible for later linking.
- **FR-022**: Each mention MUST produce a mention link from the source chunk or message to the entity, recording text span, extraction confidence, link score, and whether the target is relational or unstructured-origin.
- **FR-023**: Ambiguous or low-confidence mentions, extractions, and links MUST be routed to the review queue shared with possible record matches and excluded from default traversals until resolved; human corrections MUST persist across re-extraction. Mention review decisions follow the same single-reviewer rule as record-match decisions (FR-013).
- **FR-024**: Relationships detected in text MUST be created as typed edges with provenance to the supporting passage and a confidence score, distinguishable from relationships derived from relational data.
- **FR-025**: Aliases discovered through confirmed links MUST be retained to improve future linking.
- **FR-026**: Changes or deletions of a source item, or changes to the entity schema, MUST trigger consistent re-evaluation and cleanup of affected mentions, extracted relationships, and links.
- **FR-027**: Operators MUST be able to preview extraction and linking on sample content and measure extraction/linking precision and recall against a labeled sample.

**Ingestion**

- **FR-028**: The system MUST ingest records and incremental changes from lakehouse tables and apply the active mappings, optionally producing descriptive text chunks.
- **FR-029**: The system MUST ingest and track changes in word-processing documents, spreadsheets, and presentations from the workspace drive (including shared drives and folder scoping), preserving structure (headings, tabs, slide numbers) and metadata (title, link, owners, modified time); spreadsheet tabs MUST be mappable using the same relational-to-graph mappings.
- **FR-030**: The system MUST ingest messages, threads, and space metadata from configured chat spaces, preserving thread grouping, sender identity, timestamps, and attachments/links.
- **FR-031**: All sources MUST support initial backfill, incremental updates (reprocessing only new or changed items), and deletion propagation that removes chunks, derived nodes, edges, mentions, linkage decisions, and identity edges from all stores.
- **FR-032**: Source-level access permissions (file sharing, chat space membership) MUST be captured during ingestion and kept current.

**Storage and provenance**

- **FR-033**: The system MUST persist chunked, embedded, full-text-searchable content with source metadata and provenance (source type, link, timestamp, chunk index, linked entity identifiers).
- **FR-034**: The system MUST persist entities, typed relationships, mention links, and identity edges conforming to the active ontology, supporting multi-hop traversal.
- **FR-035**: Every entity, relationship, mention, and identity edge MUST retain provenance to its source items, the mapping, extraction, or linkage rule that produced it, and related chunks.

**Knowledge agent query interface**

- **FR-036**: The system MUST provide a strictly read-only query interface for knowledge agents, with no ability to modify data.
- **FR-037**: The interface MUST let agents discover the active ontology (types, attributes, relationships, identity and mention semantics, sources, per-source freshness).
- **FR-038**: The interface MUST provide hybrid (semantic + keyword) search over unstructured content, filterable by source type, entity, entity type, owner, and time range, returning cited passages.
- **FR-039**: The interface MUST provide entity lookup by type, key, name, alias, or attribute with fuzzy matching, and entity detail retrieval including attributes (labeled mapped vs. extracted), source records, cluster members, mentioning documents and messages, and relationship counts.
- **FR-040**: The interface MUST provide graph traversal (neighbors, multi-hop paths, shortest path) constrained by relationship type, direction, hop limit, and result limit, including paths through documents and messages via mention links.
- **FR-041**: The interface MUST assemble, for a natural-language question and optional seed entities, a ranked, deduplicated context bundle (passages, entities, connecting subgraph) within a caller-specified size budget.
- **FR-042**: The interface MUST support bounded structured queries (aggregates and filters) through constrained templates or validated read-only queries with enforced time and result limits.
- **FR-043**: Every retrieval capability MUST accept a raw or resolved view selector and state which view was used.
- **FR-044**: Every returned passage, entity, relationship, and attribute MUST include provenance sufficient for citation (source system, link, timestamp, and producing rule), plus scores and confidence where identity or mention links were involved.
- **FR-045**: Responses MUST include per-source freshness, confidence signals (identity scores, link scores, extracted vs. mapped origin), and explicit no-results and truncation indicators with narrowing guidance.
- **FR-046**: Results MUST honor source-level permissions for the requesting identity, and the system MUST NOT reveal the existence of restricted items through content, counts, paths, neighbors, or provenance. An entity or relationship supported by multiple sources MUST be visible if the requester can see at least one contributing source, while its properties, mentions, extracted relationships, citations, and cluster members that come only from sources the requester cannot see MUST be hidden; counts and paths MUST be computed only over visible evidence.
- **FR-047**: The interface MUST enforce per-request time, size, hop, and rate limits and return machine-readable errors with corrective hints (e.g., unknown type, ambiguous name with candidates).
- **FR-048**: Each call MUST be audit-logged (caller, parameters, result counts, latency).
- **FR-049**: The interface MUST be exposed in a standard agent tool-calling form and a network API, and the CLI MUST offer equivalent commands for operators.
- **FR-050**: Operators MUST be able to define question sets with expected evidence, run them, and compare retrieval-quality metrics across runs.

**Operations**

- **FR-051**: The CLI MUST manage data sources and sync scopes (register, list, test, remove).
- **FR-064**: The CLI MUST manage graph mappings and record-linkage rule sets (create, list, show, test, activate, deprecate).
- **FR-065**: The CLI MUST support extraction preview and precision/recall testing on sample content, as well as on-demand extraction and linkage execution.
- **FR-066**: The CLI MUST support review-queue handling (list, show, accept, reject, undo) and identity cluster inspection (list, show, explain).
- **FR-052**: The CLI MUST report ingestion, extraction, and linkage status and lag, and allow inspection of extracted entities and relationships.
- **FR-053**: Mutating CLI commands MUST support a dry-run mode and machine-readable output.
- **FR-054**: Re-running sync, extraction, and linkage with no source changes MUST produce no new writes and no duplicate records.
- **FR-055**: All language-model and embedding requests (entity and relationship extraction, semantic similarity, query-time embeddings) MUST be sent through a single configurable, organization-operated AI gateway that is LiteLLM-compatible, so the engine does not call model providers directly and the gateway governs which models and providers are reachable, credentials, and usage limits.
- **FR-056**: Model and embedding choices MUST be operator-configurable per purpose (extraction, linking similarity, search embeddings) by gateway model name, and the engine MUST record which model and embedding version produced each extraction and embedding so that changing a model triggers targeted re-processing.
- **FR-057**: When the gateway is unavailable, rate limited, or returns invalid output, ingestion MUST retry with backoff, retain partial progress, mark affected items as pending, and never create unverified entities, mentions, or links from invalid output; read-only queries that need only stored data MUST continue to work.
- **FR-058**: Every query MUST carry the requesting end user's verified credential, which the engine MUST validate and map to that user's source permissions; requests with a missing, invalid, or expired credential MUST be rejected with a clear error, the engine MUST NOT accept an identity merely asserted by the calling agent, and each audit record MUST include the verified user identity.

### Key Entities

- **Entity Type / Relationship Type**: Operator-defined schema elements with versioned attributes, keys, aliases, and extraction guidance.
- **Mapping**: A versioned declaration of how a relational structure becomes nodes and edges.
- **Entity (Node)**: A real-world thing record with type, key, attributes, aliases, origin (relational or unstructured), source, and provenance.
- **Relationship (Edge)**: A typed connection between entities with properties, origin (mapped or extracted), confidence, and provenance.
- **Chunk**: A searchable passage of a document or chat conversation with source metadata, structure position, and linked entities.
- **Mention**: A link from a chunk to an entity with text span, extraction confidence, link score, and resolution status.
- **Linkage Rule Set**: A versioned set of blocking criteria, comparisons, weights, and thresholds.
- **Linkage Decision**: A recorded outcome for an entity pair or mention, with scores, rule version, decider, and status.
- **Identity Edge and Identity Cluster**: A same-as link between nodes and the transitive group they form, with a stable cluster identifier and resolved view.
- **Review Queue Item**: A pending possible match or ambiguous mention awaiting human decision.
- **Source and Access Permission**: A registered data source and the permissions captured per item.
- **Query Audit Record**: A log of each agent query with caller, parameters, counts, and latency.
- **Evaluation Question Set / Run**: Questions with expected evidence and the metrics from running them.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: An operator can define a new entity type and a table/foreign-key/join-table mapping, preview results, and see newly ingested rows conform, with zero engine code changes.
- **SC-002**: An operator can define, test, and activate a linkage rule set, and matched cross-source pairs are joined by identity edges within one sync cycle.
- **SC-003**: For a customer present in relational data and discussed in at least one document and one chat thread, 100% of the unambiguous mentions in test fixtures link to the single existing customer node (no duplicate entities), and a query for that customer returns its attributes, related documents, and chat messages with citations.
- **SC-004**: Ambiguous and low-confidence mentions appear in the review queue instead of being silently linked, and 100% of human corrections survive re-extraction in tests.
- **SC-005**: Accepting a possible match creates its identity edge and rejecting it prevents re-proposal in 100% of subsequent runs; undoing a decision removes the edge and correctly splits the affected cluster.
- **SC-006**: After editing a single document, chat thread, or table row, only the affected item and its candidate links are reprocessed and both stores remain consistent; a no-change re-run produces zero new writes.
- **SC-007**: Deleting or revoking a source item removes all its derived chunks, nodes, edges, mentions, decisions, and identity edges from both stores.
- **SC-008**: A knowledge agent can discover the ontology and answer a defined set of multi-hop questions (e.g., "Which projects does the customer that Jane Doe works for have open incidents on?") with 100% claim-to-citation traceability and at least 80% `recall@k` (`MRR ≥ 0.70`) on the reference evaluation question set.
- **SC-009**: The same question yields consistent answers in the resolved view when entities exist as separate records linked by identity edges, and per-source records in the raw view.
- **SC-010**: A user without access to a restricted file or chat space receives none of its content, exclusively derived entities, or any indication of its existence, in 100% of access-control test cases.
- **SC-011**: Over-limit and ambiguous queries return a clear actionable error or truncation indicator in 100% of test cases, and no query can modify data.
- **SC-012**: At the supported scale (up to about 10 million table rows, 100 thousand documents, and 5 million chat messages), typical agent context queries return within 3 seconds at the 95th percentile, and incremental sync and linkage of a single changed item complete within 1 minute under normal load.
- **SC-013**: A retrieval evaluation set runs end-to-end and produces comparable metrics before and after a mapping, extraction, or linkage change.

## Assumptions

- Operators are technical users comfortable with a command-line interface; a graphical administration interface is out of scope for this feature.
- The lakehouse tables, workspace drive, and chat spaces are accessible to the system through credentials the operator provides, and the existing data platform already supplies the lakehouse tables and shared storage.
- The context graph and the unstructured store are built on the organization's existing data platform infrastructure; specific technology choices are deferred to planning.
- Natural-language understanding for extraction and semantic similarity is provided through an organization-operated, LiteLLM-backed AI gateway; the gateway is deployed and governed outside this feature, including provider selection and any policy about which content may reach hosted models. Quality thresholds are tunable by operators.
- Default behavior prioritizes precision: low-confidence links go to review rather than auto-link.
- Mapped (relational) attribute values take precedence over extracted values by default in the resolved view, unless survivorship rules say otherwise.
- Source permissions are the authoritative access policy; the engine does not define its own separate permission model beyond mapping the verified requesting identity to source permissions. Operators who run the CLI and review queue are authorized through the organization's existing identity provider.
- Initial scope covers text content of documents, spreadsheets, presentations, and chats; images, audio, video, and binary attachments are out of scope.
- Real-time (sub-second) propagation is not required; near-real-time incremental sync on a schedule or on demand is sufficient.
- A single organization/tenant is served per deployment.
- Supported scale for the first release is up to about 10 million table rows, 100 thousand documents, and 5 million chat messages; larger volumes are out of scope.
- The feature spans both repositories in this workspace; the same feature branch is created in each.
