-- 001_initial_schema.sql
-- Context Engine initial schema for PostgreSQL 16 + Apache AGE + pg_trgm + fuzzystrmatch

CREATE EXTENSION IF NOT EXISTS age;
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION IF NOT EXISTS fuzzystrmatch;

CREATE SCHEMA IF NOT EXISTS cocoindex_state;
CREATE SCHEMA IF NOT EXISTS registry;
CREATE SCHEMA IF NOT EXISTS graph_mirror;
CREATE SCHEMA IF NOT EXISTS linkage;
CREATE SCHEMA IF NOT EXISTS extraction;
CREATE SCHEMA IF NOT EXISTS acl;
CREATE SCHEMA IF NOT EXISTS query;
CREATE SCHEMA IF NOT EXISTS eval;

-- 1. Registry Schema
CREATE TABLE IF NOT EXISTS registry.entity_type (
    id UUID PRIMARY KEY,
    name TEXT NOT NULL CHECK (name ~ '^[A-Z][A-Za-z0-9_]{1,63}$' AND name <> 'Chunk' AND name !~ '^Resolved'),
    version INT NOT NULL CHECK (version >= 1),
    status TEXT NOT NULL CHECK (status IN ('draft', 'active', 'deprecated')),
    attributes JSONB NOT NULL,
    key_fields TEXT[] NOT NULL CHECK (array_length(key_fields, 1) >= 1),
    aliases TEXT[] NOT NULL DEFAULT '{}',
    extraction_guidance TEXT,
    examples JSONB NOT NULL DEFAULT '[]',
    survivorship JSONB NOT NULL DEFAULT '{}',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by TEXT NOT NULL,
    UNIQUE (name, version)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_entity_type_active ON registry.entity_type (name) WHERE status = 'active';

CREATE TABLE IF NOT EXISTS registry.relationship_type (
    id UUID PRIMARY KEY,
    name TEXT NOT NULL CHECK (
        name ~ '^[A-Z][A-Z0-9_]{1,63}$'
        AND name NOT IN ('SAME_AS', 'POSSIBLE_SAME_AS', 'MENTIONS')
    ),
    version INT NOT NULL CHECK (version >= 1),
    status TEXT NOT NULL CHECK (status IN ('draft', 'active', 'deprecated')),
    from_types TEXT[] NOT NULL,
    to_types TEXT[] NOT NULL,
    attributes JSONB NOT NULL DEFAULT '[]',
    extraction_guidance TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by TEXT NOT NULL,
    UNIQUE (name, version)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_relationship_type_active ON registry.relationship_type (name) WHERE status = 'active';

CREATE TABLE IF NOT EXISTS registry.source (
    id UUID PRIMARY KEY,
    name TEXT UNIQUE NOT NULL,
    source_type TEXT NOT NULL CHECK (source_type IN ('iceberg', 'gdrive', 'gchat')),
    config JSONB NOT NULL,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    last_sync_at TIMESTAMPTZ,
    last_sync_status TEXT,
    watermark JSONB NOT NULL DEFAULT '{}',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS registry.mapping (
    id UUID PRIMARY KEY,
    name TEXT NOT NULL,
    version INT NOT NULL CHECK (version >= 1),
    status TEXT NOT NULL CHECK (status IN ('draft', 'active', 'deprecated')),
    source_id UUID NOT NULL REFERENCES registry.source(id) ON DELETE CASCADE,
    spec JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by TEXT NOT NULL,
    UNIQUE (name, version)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_mapping_active ON registry.mapping (name) WHERE status = 'active';

CREATE TABLE IF NOT EXISTS registry.linkage_ruleset (
    id UUID PRIMARY KEY,
    name TEXT NOT NULL,
    version INT NOT NULL CHECK (version >= 1),
    status TEXT NOT NULL CHECK (status IN ('draft', 'active', 'deprecated')),
    kind TEXT NOT NULL CHECK (kind IN ('pair', 'mention')),
    entity_types TEXT[] NOT NULL,
    spec JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by TEXT NOT NULL,
    UNIQUE (name, version)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_linkage_ruleset_active ON registry.linkage_ruleset (name) WHERE status = 'active';

-- 2. Graph Mirror Schema
CREATE TABLE IF NOT EXISTS graph_mirror.vertex (
    node_id TEXT PRIMARY KEY,
    entity_type TEXT NOT NULL,
    source_system TEXT NOT NULL CHECK (source_system IN ('iceberg', 'gdrive', 'gchat', 'extracted')),
    source_id UUID REFERENCES registry.source(id) ON DELETE SET NULL,
    source_item_id TEXT NOT NULL,
    origin TEXT NOT NULL CHECK (origin IN ('mapped', 'extracted', 'stub')),
    label TEXT NOT NULL,
    normalized_key TEXT,
    properties JSONB NOT NULL DEFAULT '{}',
    property_provenance JSONB NOT NULL DEFAULT '{}',
    cluster_id TEXT NOT NULL,
    mapping_id UUID,
    mapping_version INT,
    extraction_version TEXT,
    allowed_principals TEXT[] NOT NULL DEFAULT '{}',
    source_modified_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_vertex_entity_type ON graph_mirror.vertex (entity_type);
CREATE INDEX IF NOT EXISTS idx_vertex_type_norm_key ON graph_mirror.vertex (entity_type, normalized_key);
CREATE INDEX IF NOT EXISTS idx_vertex_cluster_id ON graph_mirror.vertex (cluster_id);
CREATE INDEX IF NOT EXISTS idx_vertex_label_trgm ON graph_mirror.vertex USING GIN (label gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_vertex_allowed_principals ON graph_mirror.vertex USING GIN (allowed_principals);

CREATE TABLE IF NOT EXISTS graph_mirror.edge (
    edge_id TEXT PRIMARY KEY,
    edge_type TEXT NOT NULL,
    from_node_id TEXT NOT NULL REFERENCES graph_mirror.vertex(node_id) ON DELETE CASCADE,
    to_node_id TEXT NOT NULL REFERENCES graph_mirror.vertex(node_id) ON DELETE CASCADE,
    origin TEXT NOT NULL CHECK (origin IN ('mapped', 'extracted', 'linkage')),
    properties JSONB NOT NULL DEFAULT '{}',
    confidence DOUBLE PRECISION,
    source_id UUID,
    source_item_id TEXT,
    mapping_id UUID,
    mapping_version INT,
    extraction_version TEXT,
    decision_id UUID,
    allowed_principals TEXT[] NOT NULL DEFAULT '{}',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_edge_type ON graph_mirror.edge (edge_type);
CREATE INDEX IF NOT EXISTS idx_edge_from ON graph_mirror.edge (from_node_id);
CREATE INDEX IF NOT EXISTS idx_edge_to ON graph_mirror.edge (to_node_id);
CREATE INDEX IF NOT EXISTS idx_edge_allowed_principals ON graph_mirror.edge USING GIN (allowed_principals);

CREATE TABLE IF NOT EXISTS graph_mirror.alias (
    id BIGSERIAL PRIMARY KEY,
    node_id TEXT NOT NULL REFERENCES graph_mirror.vertex(node_id) ON DELETE CASCADE,
    entity_type TEXT NOT NULL,
    alias TEXT NOT NULL,
    normalized_alias TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('mapping', 'schema', 'confirmed_mention', 'manual')),
    UNIQUE (node_id, normalized_alias)
);
CREATE INDEX IF NOT EXISTS idx_alias_type_norm ON graph_mirror.alias (entity_type, normalized_alias);
CREATE INDEX IF NOT EXISTS idx_alias_trgm ON graph_mirror.alias USING GIN (alias gin_trgm_ops);

CREATE TABLE IF NOT EXISTS graph_mirror.identity_cluster (
    node_id TEXT PRIMARY KEY REFERENCES graph_mirror.vertex(node_id) ON DELETE CASCADE,
    cluster_id TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_identity_cluster_id ON graph_mirror.identity_cluster (cluster_id);

-- 3. Linkage Schema
CREATE TABLE IF NOT EXISTS linkage.decision (
    decision_id UUID PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('pair', 'mention')),
    node_a_id TEXT NOT NULL,
    node_b_id TEXT,
    mention_id UUID,
    ruleset_id UUID NOT NULL,
    ruleset_version INT NOT NULL,
    field_scores JSONB NOT NULL DEFAULT '{}',
    total_score DOUBLE PRECISION NOT NULL,
    outcome TEXT NOT NULL CHECK (outcome IN ('match', 'possible', 'non_match', 'human_match', 'human_non_match')),
    decided_by TEXT NOT NULL CHECK (decided_by = 'rule' OR decided_by LIKE 'human:%'),
    decided_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    status TEXT NOT NULL CHECK (status IN ('active', 'overridden', 'invalidated'))
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_linkage_decision_active
    ON linkage.decision (kind, node_a_id, COALESCE(node_b_id, ''))
    WHERE status = 'active';

CREATE TABLE IF NOT EXISTS linkage.review_queue (
    review_id UUID PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('pair', 'mention')),
    decision_id UUID REFERENCES linkage.decision(decision_id) ON DELETE SET NULL,
    mention_id UUID,
    candidates JSONB NOT NULL DEFAULT '[]',
    status TEXT NOT NULL CHECK (status IN ('pending', 'accepted', 'rejected', 'invalidated')),
    resolved_by TEXT,
    resolved_at TIMESTAMPTZ,
    resolution_note TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_review_queue_status ON linkage.review_queue (kind, status);

-- 4. Extraction Schema
CREATE TABLE IF NOT EXISTS extraction.chunk_cache (
    chunk_hash TEXT NOT NULL,
    schema_version TEXT NOT NULL,
    model_name TEXT NOT NULL,
    model_version TEXT NOT NULL,
    extracted_payload JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (chunk_hash, schema_version, model_name, model_version)
);

CREATE TABLE IF NOT EXISTS extraction.mention (
    mention_id UUID PRIMARY KEY,
    chunk_id TEXT NOT NULL,
    source_item_id TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    surface_text TEXT NOT NULL,
    span_start INT NOT NULL,
    span_end INT NOT NULL,
    extracted_attributes JSONB NOT NULL DEFAULT '{}',
    extraction_confidence DOUBLE PRECISION NOT NULL,
    linked_node_id TEXT REFERENCES graph_mirror.vertex(node_id) ON DELETE SET NULL,
    link_score DOUBLE PRECISION,
    link_status TEXT NOT NULL CHECK (link_status IN ('linked', 'review', 'new_entity', 'rejected')),
    decision_id UUID REFERENCES linkage.decision(decision_id) ON DELETE SET NULL,
    extraction_version TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_mention_chunk ON extraction.mention (chunk_id);
CREATE INDEX IF NOT EXISTS idx_mention_linked_node ON extraction.mention (linked_node_id);

-- 5. ACL, Query Audit & Eval Schemas
CREATE TABLE IF NOT EXISTS acl.item_acl (
    source_id UUID NOT NULL REFERENCES registry.source(id) ON DELETE CASCADE,
    source_item_id TEXT NOT NULL,
    allowed_principals TEXT[] NOT NULL,
    synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (source_id, source_item_id)
);

CREATE TABLE IF NOT EXISTS acl.principal_group (
    user_id TEXT NOT NULL,
    principal TEXT NOT NULL,
    synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (user_id, principal)
);

CREATE TABLE IF NOT EXISTS query.audit_log (
    request_id UUID PRIMARY KEY,
    principal TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    params_hash TEXT NOT NULL,
    view_mode TEXT NOT NULL,
    result_count INT NOT NULL,
    latency_ms INT NOT NULL,
    truncated BOOLEAN NOT NULL DEFAULT FALSE,
    error_code TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_audit_log_principal_time ON query.audit_log (principal, created_at DESC);

CREATE TABLE IF NOT EXISTS eval.question_set (
    id UUID PRIMARY KEY,
    name TEXT UNIQUE NOT NULL,
    questions JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS eval.run_result (
    run_id UUID PRIMARY KEY,
    question_set_id UUID NOT NULL REFERENCES eval.question_set(id) ON DELETE CASCADE,
    config_snapshot JSONB NOT NULL DEFAULT '{}',
    metrics JSONB NOT NULL,
    per_question JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
