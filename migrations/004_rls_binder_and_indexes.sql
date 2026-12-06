-- Context Engine Migration 004: Write-once SECURITY DEFINER RLS binder, GIN-indexable && RLS policies,
-- sensitive table lockdown, and hot-path indexes.

-- 1. Write-once SECURITY DEFINER principal binder for context_engine_ro (fixes SEC-01 / BLAST-01)
CREATE OR REPLACE FUNCTION acl.set_request_principals(p_principals TEXT[])
RETURNS VOID
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, acl
AS $$
BEGIN
    IF current_setting('contextengine.principals_locked', true) = 'on' THEN
        RAISE EXCEPTION 'Request principals are already bound for this transaction'
            USING ERRCODE = '42501';
    END IF;
    PERFORM pg_catalog.set_config('contextengine.principals_locked', 'on', true);
    PERFORM pg_catalog.set_config(
        'contextengine.principals_json',
        COALESCE(to_jsonb(p_principals), '[]'::jsonb)::text,
        true
    );
END;
$$;

-- STABLE helper returning TEXT[] so PostgreSQL uses GIN indexes on allowed_principals (fixes DBA-01)
CREATE OR REPLACE FUNCTION acl.current_principals()
RETURNS TEXT[]
LANGUAGE sql
STABLE
AS $$
    SELECT COALESCE(array_agg(elem), '{}'::text[])
    FROM jsonb_array_elements_text(
        COALESCE(NULLIF(current_setting('contextengine.principals_json', true), ''), '[]')::jsonb
    ) AS elem;
$$;

-- SECURITY DEFINER principal-group lookup against scalar acl.principal_group.principal (fixes BLAST-01)
CREATE INDEX IF NOT EXISTS idx_principal_group_lower_user_id
    ON acl.principal_group (lower(user_id));

CREATE OR REPLACE FUNCTION acl.resolve_user_principals(p_sub TEXT, p_email TEXT DEFAULT NULL)
RETURNS TEXT[]
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, acl
AS $$
    SELECT COALESCE(array_agg(DISTINCT pg.principal), '{}'::text[])
    FROM acl.principal_group pg
    WHERE lower(pg.user_id) = lower(p_sub)
       OR (p_email IS NOT NULL AND lower(pg.user_id) = lower(p_email));
$$;

-- 2. Add allowed_principals + GIN + FORCE RLS on extraction.mention (SEC-06)
ALTER TABLE extraction.mention
    ADD COLUMN IF NOT EXISTS allowed_principals TEXT[] NOT NULL DEFAULT '{}';

CREATE INDEX IF NOT EXISTS idx_mention_allowed_principals
    ON extraction.mention USING GIN (allowed_principals);

ALTER TABLE extraction.mention ENABLE ROW LEVEL SECURITY;
ALTER TABLE extraction.mention FORCE ROW LEVEL SECURITY;

-- 3. Replace non-indexable (jsonb ?| text[]) RLS predicates with GIN-indexable (allowed_principals && acl.current_principals())
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'context_engine_ro') THEN
        REVOKE ALL ON FUNCTION acl.set_request_principals(TEXT[]) FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION acl.set_request_principals(TEXT[]) TO context_engine_ro;

        REVOKE ALL ON FUNCTION acl.current_principals() FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION acl.current_principals() TO context_engine_ro;

        REVOKE ALL ON FUNCTION acl.resolve_user_principals(TEXT, TEXT) FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION acl.resolve_user_principals(TEXT, TEXT) TO context_engine_ro;

        DROP POLICY IF EXISTS vertex_acl_ro_policy ON graph_mirror.vertex;
        CREATE POLICY vertex_acl_ro_policy ON graph_mirror.vertex
            FOR SELECT TO context_engine_ro
            USING (allowed_principals && acl.current_principals());

        DROP POLICY IF EXISTS edge_acl_ro_policy ON graph_mirror.edge;
        CREATE POLICY edge_acl_ro_policy ON graph_mirror.edge
            FOR SELECT TO context_engine_ro
            USING (allowed_principals && acl.current_principals());

        DROP POLICY IF EXISTS alias_acl_ro_policy ON graph_mirror.alias;
        CREATE POLICY alias_acl_ro_policy ON graph_mirror.alias
            FOR SELECT TO context_engine_ro
            USING (allowed_principals && acl.current_principals());

        DROP POLICY IF EXISTS mention_acl_ro_policy ON extraction.mention;
        CREATE POLICY mention_acl_ro_policy ON extraction.mention
            FOR SELECT TO context_engine_ro
            USING (allowed_principals && acl.current_principals());

        -- Revoke cross-tenant unprotected tables & raw AGE schema from context_engine_ro (SEC-02 / SEC-06)
        REVOKE ALL ON TABLE graph_mirror.identity_cluster FROM context_engine_ro;
        REVOKE ALL ON TABLE linkage.decision FROM context_engine_ro;
        IF EXISTS (SELECT 1 FROM information_schema.schemata WHERE schema_name = 'context_graph') THEN
            REVOKE ALL ON SCHEMA context_graph FROM context_engine_ro;
            REVOKE ALL ON ALL TABLES IN SCHEMA context_graph FROM context_engine_ro;
            ALTER DEFAULT PRIVILEGES IN SCHEMA context_graph REVOKE ALL ON TABLES FROM context_engine_ro;
        END IF;
    END IF;

    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'context_engine_rw') THEN
        DROP POLICY IF EXISTS mention_acl_rw_policy ON extraction.mention;
        CREATE POLICY mention_acl_rw_policy ON extraction.mention
            FOR ALL TO context_engine_rw USING (true) WITH CHECK (true);
    END IF;
END
$$;

-- 4. Hot-path indexes & drop redundant index (DBA-05)
DROP INDEX IF EXISTS graph_mirror.idx_vertex_type_norm_key;

CREATE INDEX IF NOT EXISTS idx_edge_same_as_to
    ON graph_mirror.edge (to_node_id, from_node_id)
    WHERE edge_type = 'SAME_AS';

CREATE INDEX IF NOT EXISTS idx_mention_chunk_surface
    ON extraction.mention (chunk_id, lower(surface_text));

CREATE INDEX IF NOT EXISTS idx_mention_review
    ON extraction.mention (chunk_id)
    WHERE link_status = 'review';
