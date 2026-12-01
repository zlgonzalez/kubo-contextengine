-- Context Engine Migration 003: Schema alignment, fail-closed RLS, set_config lockdown, and composite indexes

-- 1. Align graph_mirror.alias and linkage.decision schemas (DBA-01)
ALTER TABLE graph_mirror.alias
    ADD COLUMN IF NOT EXISTS source_id UUID,
    ADD COLUMN IF NOT EXISTS source_item_id TEXT,
    ADD COLUMN IF NOT EXISTS confidence DOUBLE PRECISION;

ALTER TABLE linkage.decision
    ALTER COLUMN ruleset_id DROP NOT NULL;

-- 2. Drop redundant B-tree indexes covered by composite leftmost prefixes (DBA-04)
DROP INDEX IF EXISTS graph_mirror.idx_edge_from;
DROP INDEX IF EXISTS graph_mirror.idx_edge_to;

-- 3. Add missing composite, expression, partial, and GIN indexes (DBA-02)
CREATE INDEX IF NOT EXISTS idx_alias_source_item
    ON graph_mirror.alias (source_id, source_item_id);

CREATE INDEX IF NOT EXISTS idx_vertex_lower_norm_key
    ON graph_mirror.vertex (entity_type, lower(normalized_key));

CREATE INDEX IF NOT EXISTS idx_decision_active_ruleset
    ON linkage.decision (ruleset_id, ruleset_version)
    WHERE status = 'active';

CREATE INDEX IF NOT EXISTS idx_mapping_active_source
    ON registry.mapping (source_id)
    WHERE status = 'active';

CREATE INDEX IF NOT EXISTS idx_item_acl_principals_gin
    ON acl.item_acl USING GIN (allowed_principals);

-- 4. Fail-closed PostgreSQL Row-Level Security with FORCE RLS and JSONB principals (SEC-05)
ALTER TABLE graph_mirror.vertex ENABLE ROW LEVEL SECURITY;
ALTER TABLE graph_mirror.vertex FORCE ROW LEVEL SECURITY;
ALTER TABLE graph_mirror.edge ENABLE ROW LEVEL SECURITY;
ALTER TABLE graph_mirror.edge FORCE ROW LEVEL SECURITY;
ALTER TABLE graph_mirror.alias ENABLE ROW LEVEL SECURITY;
ALTER TABLE graph_mirror.alias FORCE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS vertex_acl_policy ON graph_mirror.vertex;
DROP POLICY IF EXISTS edge_acl_policy ON graph_mirror.edge;
DROP POLICY IF EXISTS alias_acl_policy ON graph_mirror.alias;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'context_engine_ro') THEN
        DROP POLICY IF EXISTS vertex_acl_ro_policy ON graph_mirror.vertex;
        CREATE POLICY vertex_acl_ro_policy ON graph_mirror.vertex
            FOR SELECT TO context_engine_ro
            USING (
                COALESCE(NULLIF(current_setting('contextengine.principals_json', true), ''), '[]')::jsonb
                    ?| allowed_principals
            );

        DROP POLICY IF EXISTS edge_acl_ro_policy ON graph_mirror.edge;
        CREATE POLICY edge_acl_ro_policy ON graph_mirror.edge
            FOR SELECT TO context_engine_ro
            USING (
                COALESCE(NULLIF(current_setting('contextengine.principals_json', true), ''), '[]')::jsonb
                    ?| allowed_principals
            );

        DROP POLICY IF EXISTS alias_acl_ro_policy ON graph_mirror.alias;
        CREATE POLICY alias_acl_ro_policy ON graph_mirror.alias
            FOR SELECT TO context_engine_ro
            USING (
                COALESCE(NULLIF(current_setting('contextengine.principals_json', true), ''), '[]')::jsonb
                    ?| allowed_principals
            );

        -- Prevent read-only sessions from mutating session GUCs / RLS / timeouts via set_config() (SEC-06)
        REVOKE EXECUTE ON FUNCTION pg_catalog.set_config(text, text, boolean) FROM PUBLIC, context_engine_ro;

        -- Column-level safe grant on registry.source for describe_ontology & freshness (SPEC-06)
        GRANT SELECT (id, name, source_type, enabled, last_sync_at, last_sync_status)
            ON registry.source TO context_engine_ro;

        -- Restrict sensitive internal tables from context_engine_ro (DBA-04)
        REVOKE ALL ON TABLE acl.item_acl FROM context_engine_ro;
        REVOKE ALL ON TABLE acl.principal_group FROM context_engine_ro;
        REVOKE ALL ON TABLE query.audit_log FROM context_engine_ro;
        REVOKE ALL ON TABLE linkage.review_queue FROM context_engine_ro;
        REVOKE ALL ON TABLE extraction.chunk_cache FROM context_engine_ro;

        ALTER DEFAULT PRIVILEGES IN SCHEMA registry, graph_mirror, linkage, extraction, acl, query, eval
            REVOKE ALL ON TABLES FROM context_engine_ro;
    END IF;

    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'context_engine_rw') THEN
        DROP POLICY IF EXISTS vertex_acl_rw_policy ON graph_mirror.vertex;
        CREATE POLICY vertex_acl_rw_policy ON graph_mirror.vertex
            FOR ALL TO context_engine_rw USING (true) WITH CHECK (true);

        DROP POLICY IF EXISTS edge_acl_rw_policy ON graph_mirror.edge;
        CREATE POLICY edge_acl_rw_policy ON graph_mirror.edge
            FOR ALL TO context_engine_rw USING (true) WITH CHECK (true);

        DROP POLICY IF EXISTS alias_acl_rw_policy ON graph_mirror.alias;
        CREATE POLICY alias_acl_rw_policy ON graph_mirror.alias
            FOR ALL TO context_engine_rw USING (true) WITH CHECK (true);
    END IF;
END
$$;
