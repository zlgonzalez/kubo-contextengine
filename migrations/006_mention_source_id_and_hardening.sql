-- Context Engine Migration 006: extraction.mention.source_id for ACL revocation,
-- case-aligned trigram indexes, redundant index cleanup, and deterministic AGE graph/schema grants.

-- 1. Add source_id to extraction.mention so PG-hydrated mentions match AclSyncManager revocation (BLAST-03)
ALTER TABLE extraction.mention
    ADD COLUMN IF NOT EXISTS source_id UUID REFERENCES registry.source(id) ON DELETE CASCADE;

UPDATE extraction.mention m
   SET source_id = v.source_id
  FROM graph_mirror.vertex v
 WHERE v.node_id = m.chunk_id
   AND m.source_id IS NULL;

CREATE INDEX IF NOT EXISTS idx_mention_source_item_scoped
    ON extraction.mention (source_id, source_item_id);

-- 2. Drop redundant B-tree prefix index & align trigram indexes with lowercase predicates (DBA-03)
DROP INDEX IF EXISTS graph_mirror.idx_vertex_entity_type;

CREATE INDEX IF NOT EXISTS idx_vertex_lower_label_trgm
    ON graph_mirror.vertex USING GIN (lower(label) gin_trgm_ops);

CREATE INDEX IF NOT EXISTS idx_alias_norm_trgm
    ON graph_mirror.alias USING GIN (normalized_alias gin_trgm_ops);

-- 3. Deterministically provision context_graph and schema USAGE grants for context_engine_ro (SEC-07)
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM ag_catalog.ag_graph WHERE name = 'context_graph') THEN
        PERFORM ag_catalog.create_graph('context_graph');
    END IF;

    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'context_engine_ro') THEN
        GRANT USAGE ON SCHEMA registry, graph_mirror, extraction, acl TO context_engine_ro;
        REVOKE ALL ON SCHEMA context_graph FROM context_engine_ro;
        REVOKE ALL ON ALL TABLES IN SCHEMA context_graph FROM context_engine_ro;
    END IF;
END
$$;
