-- Context Engine Migration 007: Cryptographically authenticated RLS principal binder (SEC-02),
-- unconditional set_config revoke, redundant index cleanup (DBA-03), and source_id FKs (DBA-05).

-- 1. Private per-database HMAC key table (readable ONLY by SECURITY DEFINER functions; works in READ ONLY tx!)
CREATE TABLE IF NOT EXISTS acl.rls_hmac_key (
    id SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    secret TEXT NOT NULL
);

INSERT INTO acl.rls_hmac_key (id, secret)
VALUES (
    1,
    encode(sha256((random()::text || ':' || clock_timestamp()::text || ':' || pg_backend_pid()::text)::bytea), 'hex')
)
ON CONFLICT (id) DO NOTHING;

REVOKE ALL ON TABLE acl.rls_hmac_key FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION pg_catalog.set_config(TEXT, TEXT, BOOLEAN) FROM PUBLIC;

-- Write-once SECURITY DEFINER binder signing principals with private DB secret + backend PID
CREATE OR REPLACE FUNCTION acl.set_request_principals(p_principals TEXT[])
RETURNS VOID
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, acl
AS $$
DECLARE
    v_secret TEXT;
    v_payload TEXT;
    v_sig TEXT;
BEGIN
    IF current_setting('contextengine.principals_locked', true) = 'on' THEN
        RAISE EXCEPTION 'Request principals are already bound for this transaction'
            USING ERRCODE = '42501';
    END IF;
    SELECT secret INTO v_secret FROM acl.rls_hmac_key WHERE id = 1;
    v_payload := COALESCE(to_jsonb(p_principals), '[]'::jsonb)::text;
    v_sig := encode(sha256((v_secret || ':' || pg_backend_pid()::text || ':' || v_payload)::bytea), 'hex');
    PERFORM pg_catalog.set_config('contextengine.principals_locked', 'on', true);
    PERFORM pg_catalog.set_config('contextengine.principals_json', v_sig || '|' || v_payload, true);
END;
$$;

-- SECURITY DEFINER reader verifying cryptographic signature before returning principals
CREATE OR REPLACE FUNCTION acl.current_principals()
RETURNS TEXT[]
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, acl
AS $$
DECLARE
    v_raw TEXT := current_setting('contextengine.principals_json', true);
    v_sep INT;
    v_sig TEXT;
    v_payload TEXT;
    v_secret TEXT;
    v_expected TEXT;
    v_out TEXT[];
BEGIN
    IF v_raw IS NULL OR v_raw = '' THEN
        RETURN '{}'::text[];
    END IF;
    v_sep := strpos(v_raw, '|');
    IF v_sep <= 1 THEN
        RETURN '{}'::text[];
    END IF;
    v_sig := substr(v_raw, 1, v_sep - 1);
    v_payload := substr(v_raw, v_sep + 1);
    SELECT secret INTO v_secret FROM acl.rls_hmac_key WHERE id = 1;
    v_expected := encode(sha256((v_secret || ':' || pg_backend_pid()::text || ':' || v_payload)::bytea), 'hex');
    IF v_sig <> v_expected THEN
        RETURN '{}'::text[];
    END IF;
    SELECT COALESCE(array_agg(elem), '{}'::text[])
      INTO v_out
      FROM jsonb_array_elements_text(v_payload::jsonb) AS elem;
    RETURN v_out;
END;
$$;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'context_engine_ro') THEN
        REVOKE ALL ON TABLE acl.rls_hmac_key FROM context_engine_ro;
        REVOKE ALL ON FUNCTION acl.set_request_principals(TEXT[]) FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION acl.set_request_principals(TEXT[]) TO context_engine_ro;
        REVOKE ALL ON FUNCTION acl.current_principals() FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION acl.current_principals() TO context_engine_ro;
    END IF;
END
$$;

-- 2. Drop duplicate trigram & redundant prefix indexes (DBA-03)
DROP INDEX IF EXISTS graph_mirror.idx_vertex_label_trgm;
DROP INDEX IF EXISTS graph_mirror.idx_alias_trgm;
DROP INDEX IF EXISTS extraction.idx_mention_chunk;

-- 3. Add missing source_id foreign keys on graph_mirror.edge and graph_mirror.alias (DBA-05)
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'edge_source_id_fkey'
    ) THEN
        ALTER TABLE graph_mirror.edge
            ADD CONSTRAINT edge_source_id_fkey
            FOREIGN KEY (source_id) REFERENCES registry.source(id) ON DELETE SET NULL;
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'alias_source_id_fkey'
    ) THEN
        ALTER TABLE graph_mirror.alias
            ADD CONSTRAINT alias_source_id_fkey
            FOREIGN KEY (source_id) REFERENCES registry.source(id) ON DELETE SET NULL;
    END IF;
END
$$;
