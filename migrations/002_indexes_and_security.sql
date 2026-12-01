-- 002_indexes_and_security.sql
-- High-traffic indexes, alias ACL scoping, least-privilege roles, and PostgreSQL RLS

-- 1. Scope graph_mirror.alias by allowed_principals (prevents cross-ACL alias leakage)
ALTER TABLE graph_mirror.alias
    ADD COLUMN IF NOT EXISTS allowed_principals TEXT[] NOT NULL DEFAULT '{}';
CREATE INDEX IF NOT EXISTS idx_alias_allowed_principals
    ON graph_mirror.alias USING GIN (allowed_principals);

-- 2. Missing high-traffic B-tree, partial, and GIN indexes
CREATE INDEX IF NOT EXISTS idx_vertex_source_item
    ON graph_mirror.vertex (source_id, source_item_id);
CREATE INDEX IF NOT EXISTS idx_vertex_mapping_id
    ON graph_mirror.vertex (mapping_id) WHERE mapping_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_vertex_properties_gin
    ON graph_mirror.vertex USING GIN (properties jsonb_path_ops);

CREATE INDEX IF NOT EXISTS idx_edge_from_type
    ON graph_mirror.edge (from_node_id, edge_type);
CREATE INDEX IF NOT EXISTS idx_edge_to_type
    ON graph_mirror.edge (to_node_id, edge_type);
CREATE INDEX IF NOT EXISTS idx_edge_same_as
    ON graph_mirror.edge (from_node_id, to_node_id) WHERE edge_type = 'SAME_AS';
CREATE INDEX IF NOT EXISTS idx_edge_source_item
    ON graph_mirror.edge (source_id, source_item_id);
CREATE INDEX IF NOT EXISTS idx_edge_mapping_id
    ON graph_mirror.edge (mapping_id) WHERE mapping_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_edge_decision_id
    ON graph_mirror.edge (decision_id) WHERE decision_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_decision_node_a ON linkage.decision (node_a_id);
CREATE INDEX IF NOT EXISTS idx_decision_node_b ON linkage.decision (node_b_id);
CREATE INDEX IF NOT EXISTS idx_decision_mention_id
    ON linkage.decision (mention_id) WHERE mention_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_review_decision_id ON linkage.review_queue (decision_id);
CREATE INDEX IF NOT EXISTS idx_review_mention_id ON linkage.review_queue (mention_id);
CREATE INDEX IF NOT EXISTS idx_review_status_kind_created
    ON linkage.review_queue (status, kind, created_at);

CREATE INDEX IF NOT EXISTS idx_mention_source_item ON extraction.mention (source_item_id);
CREATE INDEX IF NOT EXISTS idx_mention_decision_id
    ON extraction.mention (decision_id) WHERE decision_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_mention_link_status ON extraction.mention (link_status);

CREATE INDEX IF NOT EXISTS idx_mapping_source_id ON registry.mapping (source_id);
CREATE INDEX IF NOT EXISTS idx_eval_run_qset_created
    ON eval.run_result (question_set_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_principal_group_principal ON acl.principal_group (principal);
CREATE INDEX IF NOT EXISTS idx_audit_log_created_at ON query.audit_log (created_at DESC);

-- 3. Scoped least-privilege roles & Row-Level Security (RLS) on graph_mirror.*
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'context_engine_ro') THEN
        REVOKE ALL ON TABLE registry.source FROM context_engine_ro;
        REVOKE ALL ON SCHEMA cocoindex_state FROM context_engine_ro;
    END IF;
END
$$;

ALTER TABLE graph_mirror.vertex ENABLE ROW LEVEL SECURITY;
ALTER TABLE graph_mirror.edge ENABLE ROW LEVEL SECURITY;
ALTER TABLE graph_mirror.alias ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS vertex_acl_policy ON graph_mirror.vertex;
CREATE POLICY vertex_acl_policy ON graph_mirror.vertex
    FOR SELECT
    USING (
        current_setting('contextengine.principals', true) IS NULL
        OR allowed_principals && string_to_array(current_setting('contextengine.principals', true), ',')
    );

DROP POLICY IF EXISTS edge_acl_policy ON graph_mirror.edge;
CREATE POLICY edge_acl_policy ON graph_mirror.edge
    FOR SELECT
    USING (
        current_setting('contextengine.principals', true) IS NULL
        OR allowed_principals && string_to_array(current_setting('contextengine.principals', true), ',')
    );

DROP POLICY IF EXISTS alias_acl_policy ON graph_mirror.alias;
CREATE POLICY alias_acl_policy ON graph_mirror.alias
    FOR SELECT
    USING (
        current_setting('contextengine.principals', true) IS NULL
        OR allowed_principals && string_to_array(current_setting('contextengine.principals', true), ',')
    );
