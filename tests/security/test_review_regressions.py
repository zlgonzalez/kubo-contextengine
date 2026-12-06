"""Regression tests locking in all security, concurrency, and correctness fixes from Pass 1 review."""

from __future__ import annotations

import threading
import time
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from contextengine.acl.auth import AuthError, OIDCVerifier, VerifiedPrincipal
from contextengine.acl.sync import AclSyncManager
from contextengine.config import Settings
from contextengine.db.age import build_cypher_sql
from contextengine.db.backend import InMemoryStore
from contextengine.extraction.mention_linker import MentionLinker
from contextengine.linkage.clusters import ClusterManager
from contextengine.linkage.interface import (
    BlockingRuleSpec,
    ComparisonRuleSpec,
    LinkageRulesetSpec,
    ThresholdsSpec,
)
from contextengine.linkage.ledger import LinkageLedger
from contextengine.linkage.sql_engine import PostgresSqlLinkageEngine
from contextengine.linkage.survivorship import resolve_cluster_attributes
from contextengine.mapping.engine import MappingEngine, ProjectedVertex
from contextengine.mapping.transforms import apply_transform
from contextengine.query.cypher_templates import (
    RawQueryValidationError,
    validate_readonly_raw_query,
)
from contextengine.query.http_api import create_http_app
from contextengine.query.service import QueryError, QueryService
from contextengine.registry.models import (
    EntityTypeSpec,
    MappingSpec,
    NodeMappingSpec,
    SourceSpec,
)
from contextengine.registry.store import (
    RegistryStore,
    SchemaValidationError,
    redact_source_config,
)
from contextengine.targets.age_mirror_target import AgeMirrorTarget
from contextengine.targets.lancedb_target import ChunkRecord, LanceDBTarget


def _rsa_keypair() -> tuple[bytes, bytes]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    priv = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    pub = key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return priv, pub


def _put_vertex(
    mirror: AgeMirrorTarget,
    *,
    node_id: str,
    entity_type: str = "Customer",
    label: str = "Node",
    source_system: str = "crm",
    source_item_id: str = "item",
    properties: dict[str, Any] | None = None,
    allowed_principals: list[str] | None = None,
) -> None:
    mirror.upsert_projection(
        source_id=source_system,
        mapping_id="m1",
        mapping_version=1,
        nodes=[
            ProjectedVertex(
                node_id=node_id,
                entity_type=entity_type,
                label=label,
                normalized_key=node_id,
                source_system=source_system,
                source_item_id=source_item_id,
                origin="mapped",
                properties=properties or {},
                allowed_principals=allowed_principals if allowed_principals is not None else [],
            )
        ],
        edges=[],
        prune_missing_for_mapping=False,
    )


def test_age_dollar_quote_and_raw_query_injection_blocked() -> None:
    with pytest.raises(ValueError, match="Dollar-quote"):
        build_cypher_sql("context_graph", "MATCH (n) RETURN n $$ ; DROP TABLE x; --", ("v",))
    with pytest.raises(ValueError, match="Dollar-quote"):
        build_cypher_sql("context_graph", "MATCH (n) RETURN n $cypher$ ; DROP TABLE x; --", ("v",))

    for bad in [
        "MATCH (n) RETURN n -- comment\nLIMIT 5",
        "MATCH (n) /* comment */ RETURN n LIMIT 5",
        "MATCH (n) RETURN pg_sleep(10) LIMIT 5",
        "MATCH (n) RETURN n LIMIT 5 LIMIT 1000",
        "MATCH (n) RETURN n $$ ; DO $$ BEGIN END $$ LIMIT 5",
    ]:
        with pytest.raises(RawQueryValidationError):
            validate_readonly_raw_query(bad, max_limit=50)


def test_fail_closed_acls_and_no_filter_or_hidden_bridge_leak() -> None:
    store = InMemoryStore()
    lancedb = LanceDBTarget()
    mirror = AgeMirrorTarget(store)
    clusters = ClusterManager(store)
    reg = RegistryStore(store)
    reg.create_entity_type(EntityTypeSpec(name="Customer", key_fields=["id"]), activate=True)

    # Mapping with no explicit allowed_principals defaults to fail-closed []
    spec = NodeMappingSpec(
        source="t",
        entity_type="Customer",
        key=["id"],
        label="name",
        properties={"name": "name"},
    )
    engine = MappingEngine()
    res = engine.project_rows(
        MappingSpec(name="m", source="t", table="customers", node_mapping=spec),
        [{"id": "1", "name": "Secret"}],
        source_system="s",
    )
    assert res.nodes[0].allowed_principals == []

    # Hidden-bridge cluster: A (alice) --SAME_AS-- B (exec only) --SAME_AS-- C (alice)
    _put_vertex(
        mirror,
        node_id="nA",
        label="Alpha",
        source_system="crm",
        source_item_id="a",
        properties={"secret_tier": "bronze", "name": "Alpha"},
        allowed_principals=["user:alice@acme.com"],
    )
    _put_vertex(
        mirror,
        node_id="nB",
        label="BetaBridge",
        source_system="hr",
        source_item_id="b",
        properties={"secret_tier": "top_secret", "name": "BetaBridge"},
        allowed_principals=["group:exec"],
    )
    _put_vertex(
        mirror,
        node_id="nC",
        label="Gamma",
        source_system="erp",
        source_item_id="c",
        properties={"secret_tier": "gold", "name": "Gamma"},
        allowed_principals=["user:alice@acme.com"],
    )
    clusters.upsert_same_as_edge("nA", "nB", decision_id="d1", score=0.99, outcome="match", ruleset_id="r1", ruleset_version=1)
    clusters.upsert_same_as_edge("nB", "nC", decision_id="d2", score=0.99, outcome="match", ruleset_id="r1", ruleset_version=1)
    # Restricted alias on nA should not be visible to alice
    store.aliases[("nA", "project omega")] = {
        "node_id": "nA",
        "alias": "Project Omega",
        "normalized_alias": "project omega",
        "source": "extracted",
        "confidence": 0.9,
        "allowed_principals": ["group:exec"],
    }

    alice = VerifiedPrincipal(user_id="alice", email="alice@acme.com", principals=("user:alice@acme.com",))
    exec_user = VerifiedPrincipal(user_id="ceo", email="ceo@acme.com", principals=("group:exec", "user:alice@acme.com"))
    svc = QueryService(store, lancedb)

    # Alice MUST NOT see nA and nC merged via hidden bridge nB
    ent_a = svc.get_entity(principal=alice, entity_id="nA", view="resolved").data["entity"]
    assert ent_a["cluster_members"] == ["nA"]

    # Exec CAN see all three merged (only when SAME_AS edges are visible to exec)
    store.vertices["nA"]["allowed_principals"] = ["user:alice@acme.com", "group:exec"]
    store.vertices["nC"]["allowed_principals"] = ["user:alice@acme.com", "group:exec"]
    clusters.upsert_same_as_edge("nA", "nB", decision_id="d1", score=0.99, outcome="match", ruleset_id="r1", ruleset_version=1)
    clusters.upsert_same_as_edge("nB", "nC", decision_id="d2", score=0.99, outcome="match", ruleset_id="r1", ruleset_version=1)
    ent_exec = svc.get_entity(principal=exec_user, entity_id="nA", view="resolved").data["entity"]
    assert set(ent_exec["cluster_members"]) == {"nA", "nB", "nC"}

    # Alice STILL cannot see nA and nC merged because nB is hidden from alice
    ent_a_again = svc.get_entity(principal=alice, entity_id="nA", view="resolved").data["entity"]
    assert ent_a_again["cluster_members"] == ["nA"]

    # Alice cannot discover nA via exec-only alias
    found_alias = svc.find_entities(principal=alice, query="Project Omega").data["entities"]
    assert found_alias == []

    # find_paths IDOR check: searching to hidden endpoint nB returns empty paths
    paths = svc.find_paths(principal=alice, from_entity_id="nA", to_entity_id="nB").data["paths"]
    assert paths == []

    # Survivorship resolves ACL-visible value directly from provenance (not leaking restricted value)
    store.vertices["nA"]["property_provenance"]["secret_tier"] = [
        {
            "value": "bronze",
            "source_item_id": "a",
            "origin": "mapped",
            "updated_at": "2026-01-01T00:00:00Z",
            "allowed_principals": ["user:alice@acme.com"],
        },
        {
            "value": "exec_override",
            "source_item_id": "b",
            "origin": "mapped",
            "updated_at": "2026-02-01T00:00:00Z",
            "allowed_principals": ["group:exec"],
        },
    ]
    attrs_alice = resolve_cluster_attributes([store.vertices["nA"]], {"user:alice@acme.com"})
    assert attrs_alice["secret_tier"]["value"] == "bronze"


def test_oidc_email_verified_and_http_error_contract() -> None:
    priv, pub = _rsa_keypair()
    settings = Settings(oidc_issuer="https://idp.example.com", oidc_audience="ctx-api", query_rate_limit_per_min=2)
    verifier = OIDCVerifier(settings, public_key=pub)

    # Unverified email MUST NOT grant user:<email> or domain:<domain>
    tok_unverified = jwt.encode(
        {
            "sub": "u-123",
            "email": "spoof@acme.com",
            "email_verified": False,
            "iss": "https://idp.example.com",
            "aud": "ctx-api",
            "exp": int(time.time()) + 300,
        },
        priv,
        algorithm="RS256",
    )
    p = verifier.verify_token(tok_unverified)
    assert "user:spoof@acme.com" not in p.principals
    assert "domain:acme.com" not in p.principals
    assert "user:u-123" in p.principals
    assert p.email is None

    # HTTP API returns top-level {"error": ...} with WWW-Authenticate on 401 and 429 on LIMIT_EXCEEDED
    store = InMemoryStore()
    lancedb = LanceDBTarget()
    svc = QueryService(store, lancedb, settings=settings)
    app = create_http_app(svc, verifier)
    client = TestClient(app)

    r401 = client.get("/v1/ontology")
    assert r401.status_code == 401
    assert r401.headers.get("www-authenticate") == "Bearer"
    assert "error" in r401.json()
    assert "detail" not in r401.json()

    tok_ok = jwt.encode(
        {
            "sub": "u-ok",
            "email": "ok@acme.com",
            "email_verified": True,
            "iss": "https://idp.example.com",
            "aud": "ctx-api",
            "exp": int(time.time()) + 300,
        },
        priv,
        algorithm="RS256",
    )
    hdr = {"Authorization": f"Bearer {tok_ok}"}
    assert client.get("/v1/ontology", headers=hdr).status_code == 200
    assert client.get("/v1/ontology", headers=hdr).status_code == 200
    r429 = client.get("/v1/ontology", headers=hdr)
    assert r429.status_code == 429
    assert r429.json()["error"]["code"] == "LIMIT_EXCEEDED"


def test_get_context_single_rate_limit_charge_and_mention_provenance() -> None:
    store = InMemoryStore()
    lancedb = LanceDBTarget()
    mirror = AgeMirrorTarget(store)
    _put_vertex(
        mirror,
        node_id="n1",
        label="Acme",
        source_system="crm",
        source_item_id="c1",
        allowed_principals=["user:alice@acme.com"],
    )
    lancedb.upsert_chunks(
        [
            ChunkRecord(
                chunk_id="ch1",
                source_id="s1",
                source_type="gdrive_doc",
                source_item_id="doc1",
                source_uri="gdrive://doc1",
                title="Acme Q3",
                owner="alice@acme.com",
                structure_path="section-1",
                chunk_index=0,
                embedding_model="test-embed",
                text="Acme signed a renewal.",
                vector=[0.1, 0.2],
                allowed_principals=["user:alice@acme.com"],
                linked_entity_ids=["n1"],
                linked_cluster_ids=["n1"],
            )
        ]
    )
    store.mentions["m1"] = {
        "mention_id": "m1",
        "chunk_id": "ch1",
        "source_item_id": "doc1",
        "entity_type": "Customer",
        "surface_text": "Acme",
        "span_start": 0,
        "span_end": 4,
        "extraction_confidence": 0.95,
        "extraction_version": "v1",
        "linked_node_id": "n1",
        "link_score": 0.98,
        "created_at": "2026-01-01T00:00:00Z",
    }

    settings = Settings(query_rate_limit_per_min=1)
    svc = QueryService(store, lancedb, settings=settings)
    alice = VerifiedPrincipal(user_id="alice", email="alice@acme.com", principals=("user:alice@acme.com",))

    # Even with rate_limit=1, get_context succeeds (no internal double-charging!)
    env = svc.get_context(principal=alice, question="Acme renewal")
    assert len(env.data["passages"]) == 1
    assert len(store.audit_logs) == 1

    # Second call hits rate limit cleanly
    with pytest.raises(QueryError) as exc_info:
        svc.explain_provenance(principal=alice, target_id="m1", target_kind="mention")
    assert exc_info.value.code == "LIMIT_EXCEEDED"

    # Fresh service verifies mention provenance works and respects ACL
    svc2 = QueryService(store, lancedb)
    prov = svc2.explain_provenance(principal=alice, target_id="m1", target_kind="mention").data
    assert prov["span"] == [0, 4]
    assert prov["scores"]["extraction_confidence"] == 0.95

    bob = VerifiedPrincipal(user_id="bob", email="bob@other.com", principals=("user:bob@other.com",))
    prov_bob = svc2.explain_provenance(principal=bob, target_id="m1", target_kind="mention").data
    assert prov_bob == {}


def test_delete_vertex_cascade_splits_cluster_and_cleanup_prevents_keyerror() -> None:
    store = InMemoryStore()
    mirror = AgeMirrorTarget(store)
    clusters = ClusterManager(store)
    acl = AclSyncManager(store)

    for nid in ("n1", "n2", "n3"):
        _put_vertex(
            mirror,
            node_id=nid,
            label=f"Node {nid}",
            source_system="crm",
            source_item_id=nid,
            allowed_principals=["user:alice@acme.com"],
        )
    clusters.upsert_same_as_edge("n1", "n2", decision_id="d1", score=0.99, outcome="match", ruleset_id="r1", ruleset_version=1)
    clusters.upsert_same_as_edge("n2", "n3", decision_id="d2", score=0.99, outcome="match", ruleset_id="r1", ruleset_version=1)
    assert store.vertices["n1"]["cluster_id"] == store.vertices["n3"]["cluster_id"]

    # Deleting bridge n2 MUST split n1 and n3 into separate clusters
    mirror.delete_vertex_cascade("n2")
    assert store.vertices["n1"]["cluster_id"] != store.vertices["n3"]["cluster_id"]

    # ACL change propagates to aliases and SAME_AS edge intersections
    clusters.upsert_same_as_edge("n1", "n3", decision_id="d3", score=0.99, outcome="match", ruleset_id="r1", ruleset_version=1)
    acl.set_item_acl("crm", "n1", ["user:only_one@acme.com"])
    same_as = [e for e in store.edges.values() if e["edge_type"] == "SAME_AS"][0]
    assert same_as["allowed_principals"] == []

    # cleanup_source_item purges aliases + pending reviews for deleted extracted vertices
    linker = MentionLinker(store)
    store.vertices["ext1"] = {
        "node_id": "ext1",
        "entity_type": "Customer",
        "label": "OrphanCo",
        "normalized_key": "orphanco",
        "source_system": "gdrive_doc",
        "source_item_id": "doc-del",
        "origin": "extracted",
        "properties": {},
        "property_provenance": {},
        "allowed_principals": ["user:alice@acme.com"],
        "cluster_id": "ext1",
        "updated_at": "2026-01-01T00:00:00Z",
    }
    store.aliases[("ext1", "orphanco")] = {
        "node_id": "ext1",
        "alias": "OrphanCo",
        "normalized_alias": "orphanco",
        "source": "extracted",
        "confidence": 0.9,
        "allowed_principals": ["user:alice@acme.com"],
    }
    linker.cleanup_source_item("doc-del")
    assert "ext1" not in store.vertices
    assert ("ext1", "orphanco") not in store.aliases


def test_linkage_downgrade_removes_same_as_and_double_adjudication_blocked() -> None:
    store = InMemoryStore()
    mirror = AgeMirrorTarget(store)
    ledger = LinkageLedger(store)
    engine = PostgresSqlLinkageEngine(store)

    _put_vertex(
        mirror,
        node_id="a",
        label="Acme Corp",
        source_system="s1",
        source_item_id="1",
        properties={"name": "Acme Corp", "domain": "acme.com"},
        allowed_principals=["user:alice@acme.com"],
    )
    _put_vertex(
        mirror,
        node_id="b",
        label="Acme Corp",
        source_system="s2",
        source_item_id="2",
        properties={"name": "Acme Corp", "domain": "acme.com"},
        allowed_principals=["user:alice@acme.com"],
    )
    rs = LinkageRulesetSpec(
        name="cust",
        entity_types=["Customer"],
        blocking=[BlockingRuleSpec(type="normalized_exact", field="domain")],
        comparisons=[ComparisonRuleSpec(field="name", comparator="normalized_exact", weight=1.0)],
        thresholds=ThresholdsSpec(match=0.8, possible=0.5),
    )
    engine.run_incremental(rs, ["a"])
    assert any(e["edge_type"] == "SAME_AS" for e in store.edges.values())

    # Mutate b so it no longer matches; re-evaluation removes SAME_AS
    store.vertices["b"]["properties"]["name"] = "Completely Different Inc"
    engine.run_incremental(rs, ["b"])
    assert not any(e["edge_type"] == "SAME_AS" for e in store.edges.values())

    # Double adjudication of a review item raises ValueError
    rev = ledger.enqueue_review(kind="pair", candidates=[{"node_a_id": "a", "node_b_id": "b", "score": 0.6}])
    ledger.accept_review(rev["review_id"], decided_by="alice")
    with pytest.raises(ValueError, match="already"):
        ledger.accept_review(rev["review_id"], decided_by="bob")


def test_source_secret_rejection_redaction_and_redos_guard() -> None:
    store = InMemoryStore()
    reg = RegistryStore(store)

    with pytest.raises(SchemaValidationError, match="Raw credential"):
        reg.register_source(
            SourceSpec(name="s1", source_type="iceberg", config={"api_key": "sk-literal-secret"})
        )

    rec = reg.register_source(
        SourceSpec(name="s1", source_type="iceberg", config={"api_key": "env://MY_KEY", "warehouse": "lakehouse"})
    )
    assert rec.config["api_key"] == "env://MY_KEY"
    assert redact_source_config({"password": "raw", "api_key": "env://K"}) == {
        "password": "***REDACTED***",
        "api_key": "env://K",
    }

    with pytest.raises(ValueError, match="ReDoS safety limit"):
        apply_transform("abc", {"op": "regex_extract", "pattern": "(" + "a" * 300 + ")"}, {})

    with pytest.raises(ValueError, match="https://"):
        Settings(ai_gateway_base_url="http://remote-gateway.example.com/v1")


def test_concurrent_query_service_rate_limit_thread_safety() -> None:
    store = InMemoryStore()
    lancedb = LanceDBTarget()
    settings = Settings(query_rate_limit_per_min=5)
    svc = QueryService(store, lancedb, settings=settings)
    alice = VerifiedPrincipal(user_id="alice", email="alice@acme.com", principals=("user:alice@acme.com",))

    results: list[str] = []
    lock = threading.Lock()

    def worker() -> None:
        try:
            svc.describe_ontology(principal=alice)
            with lock:
                results.append("ok")
        except QueryError as exc:
            with lock:
                results.append(exc.code)

    threads = [threading.Thread(target=worker) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert results.count("ok") == 5
    assert results.count("LIMIT_EXCEEDED") == 7


def test_oidc_jwks_error_raises_auth_error() -> None:
    settings = Settings(
        oidc_issuer="https://idp.example.com",
        oidc_audience="ctx-api",
        oidc_jwks_url="https://127.0.0.1:1/nonexistent-jwks.json",
    )
    verifier = OIDCVerifier(settings)
    with pytest.raises(AuthError):
        verifier.verify_token("eyJhbGciOiJSUzI1NiIsImtpZCI6IjEifQ.eyJzdWIiOiJ1In0.sig")


def test_pass2_mcp_http_auth_set_config_shrink_undo_and_hygiene(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from contextengine.flows.runner import SyncRunner, UnstructuredItem
    from contextengine.query.mcp_server import ContextEngineMCPServer, MCPAuthMiddleware

    # 1. set_config / dblink / generate_series / LIMIT ALL blocked in raw query validator (SEC-06)
    for bad in [
        "SELECT set_config('contextengine.principals', 'group:exec', false) LIMIT 1",
        "SELECT pg_read_binary_file('/etc/passwd') LIMIT 1",
        "SELECT * FROM dblink('host=evil', 'SELECT 1') LIMIT 1",
        "SELECT * FROM generate_series(1, 1000000) LIMIT 10",
        "MATCH (n) RETURN n LIMIT ALL",
    ]:
        with pytest.raises(RawQueryValidationError):
            validate_readonly_raw_query(bad, max_limit=50)

    # 2. HTTP MCP transport MUST NOT fall back to ambient CONTEXTENGINE_AUTH_TOKEN (SEC-01)
    priv, pub = _rsa_keypair()
    settings = Settings(oidc_issuer="https://idp.example.com", oidc_audience="ctx-api")
    verifier = OIDCVerifier(settings, public_key=pub)
    tok = jwt.encode(
        {
            "sub": "u-http",
            "email": "u@acme.com",
            "email_verified": True,
            "iss": "https://idp.example.com",
            "aud": "ctx-api",
            "exp": int(time.time()) + 300,
        },
        priv,
        algorithm="RS256",
    )
    monkeypatch.setenv("CONTEXTENGINE_AUTH_TOKEN", tok)
    store = InMemoryStore()
    lancedb = LanceDBTarget()
    svc = QueryService(store, lancedb, settings=settings)
    mcp_http = ContextEngineMCPServer(svc, verifier=verifier, transport="http")
    res_unauth = mcp_http.call_tool("describe_ontology", {})
    assert res_unauth["error"]["code"] == "FORBIDDEN"

    # MCPAuthMiddleware rejects missing Authorization header with 401 + WWW-Authenticate: Bearer
    sent: list[dict[str, Any]] = []

    async def fake_app(_scope: Any, _receive: Any, _send: Any) -> None:
        sent.append({"called": True})

    async def fake_receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b""}

    async def fake_send(msg: dict[str, Any]) -> None:
        sent.append(msg)

    mw = MCPAuthMiddleware(fake_app, verifier)
    asyncio.run(mw({"type": "http", "headers": []}, fake_receive, fake_send))
    assert sent[0]["status"] == 401

    # 3. Document shrink preserves unchanged chunks and removes ONLY trailing chunks (SYS-03)
    reg = RegistryStore(store)
    src = reg.register_source(SourceSpec(name="docs", source_type="gdrive", config={}))
    runner = SyncRunner(db_pool=store, lancedb_target=lancedb)
    from contextengine.flows.runner import SyncStats

    item3 = UnstructuredItem(
        source_name="docs",
        source_type="gdrive_doc",
        source_item_id="doc-shrink",
        source_uri="gdrive://doc-shrink",
        title="Doc",
        owner="alice@acme.com",
        modified_at="2026-01-01T00:00:00Z",
        allowed_principals=["user:alice@acme.com"],
        sections=[("s1", "First paragraph"), ("s2", "Second paragraph"), ("s3", "Third paragraph")],
    )
    runner._sync_unstructured_item(store.sources[src.name], item3, SyncStats())
    assert len(lancedb.list_chunks("doc-shrink", source_id=src.id)) == 3

    item2 = UnstructuredItem(
        source_name="docs",
        source_type="gdrive_doc",
        source_item_id="doc-shrink",
        source_uri="gdrive://doc-shrink",
        title="Doc",
        owner="alice@acme.com",
        modified_at="2026-01-02T00:00:00Z",
        allowed_principals=["user:alice@acme.com"],
        sections=[("s1", "First paragraph"), ("s2", "Second paragraph")],
    )
    runner._sync_unstructured_item(store.sources[src.name], item2, SyncStats())
    remaining = lancedb.list_chunks("doc-shrink", source_id=src.id)
    assert len(remaining) == 2
    assert {c.text for c in remaining} == {"First paragraph", "Second paragraph"}

    # 4. accept_review creates SAME_AS between u1 and u2 (from candidates), and undo_decision splits cluster (SYS-06 / SPEC-05)
    mirror = AgeMirrorTarget(store)
    _put_vertex(mirror, node_id="u1", label="U1", allowed_principals=["user:alice@acme.com"])
    _put_vertex(mirror, node_id="u2", label="U2", allowed_principals=["user:alice@acme.com"])
    ledger = LinkageLedger(store)
    rev = ledger.enqueue_review(kind="pair", candidates=[{"node_a_id": "u1", "node_b_id": "u2", "score": 0.7}])
    dec = ledger.accept_review(rev["review_id"], decided_by="alice")
    assert store.vertices["u1"]["cluster_id"] == store.vertices["u2"]["cluster_id"]
    # Human precedence blocks rule overwrite
    dec2, _ = ledger.record_rule_decision(
        kind="pair",
        node_a_id="u1",
        node_b_id="u2",
        ruleset_id=None,
        ruleset_version=1,
        field_scores={"name": 1.0},
        total_score=1.0,
        outcome="match",
    )
    assert dec2 is None
    # Undo removes SAME_AS and splits cluster
    ledger.undo_decision(dec["decision_id"], decided_by="alice")
    assert store.vertices["u1"]["cluster_id"] != store.vertices["u2"]["cluster_id"]

    # 5. Secret validation blocks URI passwords & list-nested secrets; TLS check is case-insensitive (HYG-02/03)
    with pytest.raises(SchemaValidationError, match="embedded password"):
        reg.register_source(
            SourceSpec(name="pgbad", source_type="iceberg", config={"url": "postgresql://u:secret@db.prod/app"})
        )
    with pytest.raises(SchemaValidationError, match="secret pattern"):
        reg.register_source(
            SourceSpec(name="awsbad", source_type="iceberg", config={"note": "AKIAIOSFODNN7EXAMPLE"})
        )
    with pytest.raises(ValueError, match="https://"):
        Settings(ai_gateway_base_url="HTTP://remote.example.com/v1")
    with pytest.raises(ValueError, match="sslmode"):
        Settings(pg_rw_dsn="postgresql://u:p@db.prod.example.com:5432/ctx")

    # 6. METRICS_AUTH_REQUIRED enforces Bearer auth on /metrics (SEC-02)
    sec_settings = Settings(
        oidc_issuer="https://idp.example.com",
        oidc_audience="ctx-api",
        metrics_auth_required=True,
    )
    sec_app = create_http_app(QueryService(store, lancedb, settings=sec_settings), verifier)
    sec_client = TestClient(sec_app)
    assert sec_client.get("/metrics").status_code == 401
    assert sec_client.get("/metrics", headers={"Authorization": f"Bearer {tok}"}).status_code == 200
    assert sec_client.get("/docs").status_code == 404

    # 7. Duplicate Authorization headers rejected by MCPAuthMiddleware (SEC-02)
    sent_dup: list[dict[str, Any]] = []

    async def fake_send_dup(msg: dict[str, Any]) -> None:
        sent_dup.append(msg)

    asyncio.run(
        mw(
            {
                "type": "http",
                "headers": [
                    (b"authorization", f"Bearer {tok}".encode()),
                    (b"authorization", f"Bearer {tok}".encode()),
                ],
            },
            fake_receive,
            fake_send_dup,
        )
    )
    assert sent_dup[0]["status"] == 401

    # 8. acl.* functions blocked in validate_readonly_raw_query (SEC-01)
    for bad_acl in [
        "SELECT acl.set_request_principals(ARRAY['group:exec']) LIMIT 1",
        "SELECT acl.resolve_user_principals('admin', NULL) LIMIT 1",
    ]:
        with pytest.raises(RawQueryValidationError):
            validate_readonly_raw_query(bad_acl, max_limit=10)

    # 9. source_id ACL revocation propagates to mapped aliases & mentions, and preserve_human keeps human mentions
    acl_mgr = AclSyncManager(store)
    _put_vertex(
        mirror,
        node_id="rev-node",
        label="RevCo",
        source_system="crm-rev",
        source_item_id="rev-1",
        allowed_principals=["USER:Alice@Acme.com"],
    )
    assert store.aliases[("rev-node", "revco")]["source_id"] == "crm-rev"
    assert store.aliases[("rev-node", "revco")]["allowed_principals"] == ["user:alice@acme.com"]
    acl_mgr.set_item_acl("crm-rev", "rev-1", ["user:only_bob@acme.com"])
    assert store.aliases[("rev-node", "revco")]["allowed_principals"] == ["user:only_bob@acme.com"]

    # Human mention survives cleanup_chunks(preserve_human=True)
    store.decisions["hdec-1"] = {
        "decision_id": "hdec-1",
        "status": "active",
        "decided_by": "human:reviewer",
    }
    store.mentions["hm-1"] = {
        "mention_id": "hm-1",
        "chunk_id": "ch-keep",
        "source_id": "docs",
        "source_item_id": "doc-h",
        "decision_id": "hdec-1",
        "allowed_principals": ["user:alice@acme.com"],
    }
    MentionLinker(store).cleanup_chunks(["ch-keep"], preserve_human=True)
    assert "hm-1" in store.mentions
    MentionLinker(store).cleanup_chunks(["ch-keep"], preserve_human=False)
    assert "hm-1" not in store.mentions

    # 10. MCPAuthMiddleware blocks cross-user mcp-session-id hijacking (SYS-C1)
    tok_bob = jwt.encode(
        {
            "sub": "u-bob",
            "email": "bob@acme.com",
            "email_verified": True,
            "iss": "https://idp.example.com",
            "aud": "ctx-api",
            "exp": int(time.time()) + 300,
        },
        priv,
        algorithm="RS256",
    )
    sent_s1: list[dict[str, Any]] = []
    sent_s2: list[dict[str, Any]] = []

    async def _send_s1(msg: dict[str, Any]) -> None:
        sent_s1.append(msg)

    async def _send_s2(msg: dict[str, Any]) -> None:
        sent_s2.append(msg)

    asyncio.run(
        mw(
            {
                "type": "http",
                "headers": [
                    (b"authorization", f"Bearer {tok}".encode()),
                    (b"mcp-session-id", b"sess-123"),
                ],
            },
            fake_receive,
            _send_s1,
        )
    )
    asyncio.run(
        mw(
            {
                "type": "http",
                "headers": [
                    (b"authorization", f"Bearer {tok_bob}".encode()),
                    (b"mcp-session-id", b"sess-123"),
                ],
            },
            fake_receive,
            _send_s2,
        )
    )
    assert sent_s2[0]["status"] == 403

    # 11. Settings.lancedb_storage_options builds S3/MinIO options cleanly (BLAST-02)
    s3_settings = Settings(
        lancedb_uri="s3://lancedb/context_engine",
        s3_endpoint="http://localhost:9000",
        aws_access_key_id="minioadmin",
        aws_secret_access_key="minioadmin",
    )
    opts = s3_settings.lancedb_storage_options()
    assert opts["aws_endpoint"] == "http://localhost:9000"
    assert opts["allow_http"] == "true"
    assert opts["aws_access_key_id"] == "minioadmin"

