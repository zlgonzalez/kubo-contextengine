-- Context Engine Migration 005: Explicit least-privilege SELECT grants for context_engine_ro
-- on tables created by context_engine_rw (protected by FORCE ROW LEVEL SECURITY).

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'context_engine_ro') THEN
        GRANT SELECT ON TABLE
            registry.entity_type,
            registry.relationship_type,
            registry.mapping,
            registry.linkage_ruleset,
            graph_mirror.vertex,
            graph_mirror.edge,
            graph_mirror.alias,
            extraction.mention
        TO context_engine_ro;

        GRANT SELECT (id, name, source_type, enabled, last_sync_at, last_sync_status)
            ON TABLE registry.source TO context_engine_ro;
    END IF;
END
$$;
