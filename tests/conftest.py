"""Shared pytest fixtures for integration, contract, security, and e2e tests."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from contextengine.acl.auth import OIDCVerifier, VerifiedPrincipal
from contextengine.config import Settings
from contextengine.connectors.gchat import group_chat_messages_into_threads
from contextengine.connectors.gdrive import UnstructuredItem, parse_drive_doc
from contextengine.connectors.iceberg import TabularBatch
from contextengine.db.backend import InMemoryStore
from contextengine.eval.harness import EvalHarness
from contextengine.extraction.extractor import (
    ExtractedMention,
    ExtractedRelationship,
    ExtractionPayload,
)
from contextengine.gateway.client import (
    EmbeddingResult,
    GatewayError,
    StructuredResult,
    deterministic_test_embedding,
)
from contextengine.linkage.interface import (
    BlockingRuleSpec,
    ComparisonRuleSpec,
    LinkageRulesetSpec,
    ThresholdsSpec,
)
from contextengine.linkage.ledger import LinkageLedger
from contextengine.mapping.engine import derive_edge_id, derive_node_id
from contextengine.query.http_api import create_http_app
from contextengine.query.mcp_server import ContextEngineMCPServer
from contextengine.query.service import QueryService
from contextengine.registry.models import (
    EntityTypeSpec,
    MappingSpec,
    RelationshipTypeSpec,
    SourceSpec,
)
from contextengine.registry.store import RegistryStore
from contextengine.targets.lancedb_target import ChunkRecord, LanceDBTarget


class FakeIcebergConnector:
    def __init__(self, source_name: str, table: str, rows: list[dict[str, Any]]) -> None:
        self.source_name = source_name
        self.table = table
        self._rows = list(rows)
        self._version = 1

    def delete_row(self, key_field: str, key_val: str) -> None:
        self._rows = [r for r in self._rows if r.get(key_field) != key_val]
        self._version += 1

    def read_incremental(self, last_snapshot_id: str | None = None) -> TabularBatch | None:
        snap = f"snap-{self._version}"
        if last_snapshot_id == snap:
            return None
        return TabularBatch(
            source_name=self.source_name,
            table=self.table,
            snapshot_id=snap,
            rows=list(self._rows),
            allowed_principals=["public"],
        )


class FakeUnstructuredConnector:
    def __init__(self, items: list[UnstructuredItem]) -> None:
        self._items = {i.source_item_id: i for i in items}
        self._token = 1

    def mark_deleted(self, item_id: str) -> None:
        if item_id in self._items:
            self._items[item_id].deleted = True
            self._token += 1

    def fetch_items(self, page_token: str | None = None) -> tuple[list[UnstructuredItem], str]:
        tok = f"tok-{self._token}"
        if page_token == tok:
            return [], tok
        return list(self._items.values()), tok


class RecordedGatewayClient:
    """Deterministic recorded AI gateway for CI tests (FR-055..FR-057)."""

    def __init__(self) -> None:
        self.settings = Settings(EXTRACTION_MODEL="recorded-llm-v1", EMBEDDING_MODEL="recorded-emb-v1")
        self.call_count = 0
        self.disabled = False

    def close(self) -> None:
        pass

    def embed(
        self, text: str, purpose: str = "search", *, max_retries_override: int | None = None
    ) -> EmbeddingResult:
        _ = max_retries_override
        if self.disabled:
            raise GatewayError("Gateway offline", retryable=True)
        self.call_count += 1
        return EmbeddingResult(
            vector=deterministic_test_embedding(text),
            model_name=self.settings.embedding_model,
            model_version="v1",
        )

    def extract_structured(
        self, prompt: str, system_prompt: str, response_model: Any, model_override: str | None = None
    ) -> StructuredResult:
        if self.disabled:
            raise GatewayError("Gateway offline", retryable=True)
        self.call_count += 1
        mentions: list[ExtractedMention] = []
        rels: list[ExtractedRelationship] = []
        if "Acme" in prompt:
            idx = prompt.find("Acme")
            mentions.append(
                ExtractedMention(
                    entity_type="Customer",
                    surface_text="Acme",
                    span_start=idx,
                    span_end=idx + 4,
                    confidence=0.95,
                )
            )
        if "Jane Doe" in prompt:
            idx = prompt.find("Jane Doe")
            mentions.append(
                ExtractedMention(
                    entity_type="Person",
                    surface_text="Jane Doe",
                    span_start=idx,
                    span_end=idx + 8,
                    confidence=0.94,
                )
            )
            if "Acme" in prompt:
                rels.append(
                    ExtractedRelationship(
                        subject="Jane Doe",
                        predicate="MANAGES",
                        object="Acme",
                        confidence=0.91,
                    )
                )
        if "Beta" in prompt:
            idx = prompt.find("Beta")
            mentions.append(
                ExtractedMention(
                    entity_type="Customer",
                    surface_text="Beta",
                    span_start=idx,
                    span_end=idx + 4,
                    confidence=0.50,  # Low confidence -> triggers review queue
                )
            )
        payload = ExtractionPayload(mentions=mentions, relationships=rels)
        return StructuredResult(payload=payload, model_name="recorded-llm-v1", model_version="v1")


@pytest.fixture
def db_pool() -> InMemoryStore:
    return InMemoryStore()


@pytest.fixture
def age_graph(db_pool: InMemoryStore) -> InMemoryStore:
    return db_pool


@pytest.fixture
def lancedb_target() -> LanceDBTarget:
    return LanceDBTarget()


@pytest.fixture
def recorded_gateway() -> RecordedGatewayClient:
    return RecordedGatewayClient()


@pytest.fixture
def iceberg_fixture() -> dict[str, Any]:
    rows = [
        {"customer_id": "cust-1", "name": "Acme Corp", "region": "US", "alias": "Acme"},
        {"customer_id": "cust-2", "name": "Globex Inc", "region": "EU", "alias": "Globex"},
    ]
    conn = FakeIcebergConnector("iceberg_crm", "lakehouse.public.customers", rows)
    mapping = {
        "name": "crm_customers",
        "source": "iceberg_crm",
        "table": "lakehouse.public.customers",
        "node_mapping": {
            "entity_type": "Customer",
            "key": ["customer_id"],
            "label": "name",
            "aliases": ["alias"],
            "properties": {"customer_id": "customer_id", "name": "name", "region": "region"},
        },
        "column_to_node": [
            {"column": "region", "entity_type": "Region", "edge_type": "IN_REGION", "transforms": ["trim", "upper"]}
        ],
    }
    return {
        "source": SourceSpec(name="iceberg_crm", source_type="iceberg", config={"table": "lakehouse.public.customers"}),
        "customer_mapping": mapping,
        "customer_rows": rows,
        "connectors": {"iceberg_crm": conn},
        "delete_customer": lambda cid: conn.delete_row("customer_id", cid),
    }


@pytest.fixture
def workspace_fixture(db_pool: InMemoryStore) -> dict[str, Any]:
    store = RegistryStore(db_pool)
    store.create_entity_type(
        EntityTypeSpec(
            name="Customer",
            key_fields=["customer_id"],
            aliases=["Client"],
            attributes=[
                {"name": "customer_id", "type": "string", "required": True},
                {"name": "name", "type": "string", "required": True},
            ],
        ),
        activate=True,
    )
    store.create_entity_type(
        EntityTypeSpec(
            name="Person",
            key_fields=["email"],
            attributes=[
                {"name": "email", "type": "string", "required": True},
                {"name": "name", "type": "string", "required": True},
            ],
        ),
        activate=True,
    )
    store.create_relationship_type(
        RelationshipTypeSpec(name="MANAGES", from_types=["Person"], to_types=["Customer"]),
        activate=True,
    )

    iceberg_src = store.register_source(SourceSpec(name="iceberg_crm", source_type="iceberg"))
    gdrive_src = store.register_source(SourceSpec(name="gdrive_sales", source_type="gdrive"))
    gchat_src = store.register_source(SourceSpec(name="gchat_support", source_type="gchat"))

    store.create_mapping(
        MappingSpec.model_validate(
            {
                "name": "crm_customers",
                "source": "iceberg_crm",
                "table": "lakehouse.public.customers",
                "node_mapping": {
                    "entity_type": "Customer",
                    "key": ["customer_id"],
                    "label": "name",
                    "aliases": ["alias"],
                    "properties": {"customer_id": "customer_id", "name": "name"},
                },
            }
        ),
        source_id=iceberg_src.id,
        activate=True,
    )

    iceberg_conn = FakeIcebergConnector(
        "iceberg_crm",
        "lakehouse.public.customers",
        [{"customer_id": "cust-1", "name": "Acme Corp", "alias": "Acme"}],
    )
    doc_item = parse_drive_doc(
        source_name=gdrive_src.name,
        file_meta={
            "id": "doc-acme-q4",
            "name": "Q4 Acme Renewal",
            "modifiedTime": "2026-11-28T10:00:00Z",
            "owners": [{"emailAddress": "alice@example.com"}],
        },
        markdown_text="# Renewal\nJane Doe manages Acme renewal. Also check Beta.",
        permissions=[{"type": "anyone"}],
    )
    chat_items = group_chat_messages_into_threads(
        source_name=gchat_src.name,
        space_id="space-support",
        space_name="Support",
        messages=[
            {
                "name": "m1",
                "thread": {"name": "t1"},
                "createTime": "2026-11-29T12:00:00Z",
                "sender": {"email": "alice@example.com"},
                "text": "Acme reported a login latency issue today.",
            }
        ],
        member_emails=["alice@example.com"],
    )
    drive_conn = FakeUnstructuredConnector([doc_item])
    chat_conn = FakeUnstructuredConnector(chat_items)

    return {
        "connectors": {
            "iceberg_crm": iceberg_conn,
            "gdrive_sales": drive_conn,
            "gchat_support": chat_conn,
        },
        "delete_doc": drive_conn.mark_deleted,
        "query_vertices": lambda et: [v for v in db_pool.vertices.values() if v["entity_type"] == et],
        "query_mentions": lambda nid: [
            e["properties"]
            for e in db_pool.edges.values()
            if e["edge_type"] == "MENTIONS" and e["to_node_id"] == nid
        ],
        "query_edges": lambda origin: [e for e in db_pool.edges.values() if e["origin"] == origin],
    }


@pytest.fixture
def linkage_fixture(db_pool: InMemoryStore) -> dict[str, Any]:
    now = datetime.now(UTC).isoformat()
    n_a = derive_node_id("Customer", "iceberg", ["cust-1"])
    n_b = derive_node_id("Customer", "gdrive", ["sheet-1"])
    n_c = derive_node_id("Customer", "gdrive", ["sheet-2"])
    for nid, src, label, domain in (
        (n_a, "iceberg", "Acme Corporation", "acme.com"),
        (n_b, "gdrive", "Acme Corp", "acme.com"),
        (n_c, "gdrive", "Acme Corp LLC", "acme-other.com"),
    ):
        db_pool.vertices[nid] = {
            "node_id": nid,
            "entity_type": "Customer",
            "source_system": src,
            "source_id": "src-1",
            "source_item_id": nid,
            "origin": "mapped",
            "label": label,
            "normalized_key": label.lower(),
            "properties": {"email_domain": domain},
            "property_provenance": {},
            "cluster_id": nid,
            "allowed_principals": ["public"],
            "updated_at": now,
        }
        db_pool.identity_clusters[nid] = nid

    ruleset = LinkageRulesetSpec(
        id="rs-1",
        name="customer_cross_source",
        version=1,
        kind="pair",
        entity_types=["Customer"],
        blocking=[BlockingRuleSpec(type="prefix", field="label", length=4)],
        comparisons=[
            ComparisonRuleSpec(field="label", comparator="jaro_winkler", weight=0.55),
            ComparisonRuleSpec(field="email_domain", comparator="normalized_exact", weight=0.45),
        ],
        thresholds=ThresholdsSpec(match=0.85, possible=0.45),
    )

    labeled = [
        {"record_a": {"label": "Acme Corporation", "email_domain": "acme.com"}, "record_b": {"label": "Acme Corp", "email_domain": "acme.com"}, "is_match": True},
        {"record_a": {"label": "Globex Inc", "email_domain": "globex.io"}, "record_b": {"label": "Globex Incorporated", "email_domain": "globex.io"}, "is_match": True},
        {"record_a": {"label": "Acme Corp", "email_domain": "acme.com"}, "record_b": {"label": "Initech LLC", "email_domain": "initech.com"}, "is_match": False},
        {"record_a": {"label": "Stark Industries", "email_domain": "stark.com"}, "record_b": {"label": "Wayne Enterprises", "email_domain": "wayne.com"}, "is_match": False},
    ]

    ledger = LinkageLedger(db_pool)
    return {
        "ruleset": ruleset,
        "labeled_pairs": labeled,
        "node_ids": [n_a, n_b, n_c],
        "node_a": n_a,
        "node_b": n_b,
        "node_c": n_c,
        "get_active_decision": lambda a, b: ledger.get_active_decision("pair", a, b)["decision_id"],  # type: ignore[index]
    }


@pytest.fixture
def rsa_keypair() -> tuple[Any, Any]:
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return priv, priv.public_key()


@pytest.fixture
def acl_fixture(
    db_pool: InMemoryStore, lancedb_target: LanceDBTarget, recorded_gateway: RecordedGatewayClient
) -> dict[str, Any]:
    reg = RegistryStore(db_pool)
    reg.create_entity_type(
        EntityTypeSpec(name="Customer", key_fields=["id"], attributes=[{"name": "id", "type": "string", "required": True}]),
        activate=True,
    )
    reg.create_entity_type(
        EntityTypeSpec(name="Project", key_fields=["id"], attributes=[{"name": "id", "type": "string", "required": True}]),
        activate=True,
    )
    now = datetime.now(UTC).isoformat()

    cust_id = derive_node_id("Customer", "iceberg", ["acme"])
    db_pool.vertices[cust_id] = {
        "node_id": cust_id,
        "entity_type": "Customer",
        "source_system": "iceberg",
        "source_id": "s1",
        "source_item_id": "acme",
        "origin": "mapped",
        "label": "Acme Corp",
        "normalized_key": "acme",
        "properties": {"name": "Acme Corp", "secret_deal_notes": "CONFIDENTIAL"},
        "property_provenance": {
            "name": [{"source_item_id": "acme", "origin": "mapped", "updated_at": now, "allowed_principals": ["public"]}],
            "secret_deal_notes": [{"source_item_id": "doc-secret", "origin": "extracted", "updated_at": now, "allowed_principals": ["user:alice@example.com"]}],
        },
        "cluster_id": cust_id,
        "allowed_principals": ["public"],
        "updated_at": now,
    }
    db_pool.identity_clusters[cust_id] = cust_id

    secret_proj_id = derive_node_id("Project", "extracted", ["Secret Phoenix"])
    db_pool.vertices[secret_proj_id] = {
        "node_id": secret_proj_id,
        "entity_type": "Project",
        "source_system": "extracted",
        "source_id": "s2",
        "source_item_id": "doc-secret",
        "origin": "extracted",
        "label": "Project Secret Phoenix",
        "normalized_key": "secret phoenix",
        "properties": {},
        "property_provenance": {},
        "cluster_id": secret_proj_id,
        "allowed_principals": ["user:alice@example.com"],
        "updated_at": now,
    }
    db_pool.identity_clusters[secret_proj_id] = secret_proj_id

    restricted_chunk_id = "s2:doc-secret:0"
    lancedb_target.upsert_chunks(
        [
            ChunkRecord(
                chunk_id=restricted_chunk_id,
                source_id="s2",
                source_type="gdrive_doc",
                source_item_id="doc-secret",
                source_uri="https://docs.google.com/document/d/doc-secret",
                title="Secret Phoenix Plan",
                owner="alice@example.com",
                structure_path="Overview",
                chunk_index=0,
                text="Project Secret Phoenix is a confidential Acme Corp initiative.",
                vector=deterministic_test_embedding("Project Secret Phoenix"),
                embedding_model="recorded-emb-v1:v1",
                linked_entity_ids=[cust_id, secret_proj_id],
                linked_cluster_ids=[cust_id, secret_proj_id],
                linked_entity_types=["Customer", "Project"],
                allowed_principals=["user:alice@example.com"],
                source_modified_at=now,
            )
        ]
    )
    db_pool.edges[derive_edge_id("MENTIONS", restricted_chunk_id, cust_id)] = {
        "edge_id": derive_edge_id("MENTIONS", restricted_chunk_id, cust_id),
        "edge_type": "MENTIONS",
        "from_node_id": restricted_chunk_id,
        "to_node_id": cust_id,
        "origin": "extracted",
        "properties": {"span_start": 0, "span_end": 9, "link_score": 0.95},
        "confidence": 0.95,
        "allowed_principals": ["user:alice@example.com"],
        "updated_at": now,
    }
    db_pool.vertices[restricted_chunk_id] = {
        "node_id": restricted_chunk_id,
        "entity_type": "Chunk",
        "source_system": "gdrive",
        "source_id": "s2",
        "source_item_id": "doc-secret",
        "origin": "mapped",
        "label": "Secret Phoenix Plan",
        "normalized_key": restricted_chunk_id,
        "properties": {},
        "property_provenance": {},
        "cluster_id": restricted_chunk_id,
        "allowed_principals": ["user:alice@example.com"],
        "updated_at": now,
    }

    return {
        "authorized_principal": VerifiedPrincipal(
            user_id="alice@example.com",
            email="alice@example.com",
            principals=("domain:example.com", "public", "user:alice@example.com"),
        ),
        "unauthorized_principal": VerifiedPrincipal(
            user_id="bob@example.com",
            email="bob@example.com",
            principals=("domain:example.com", "public", "user:bob@example.com"),
        ),
        "shared_customer_id": cust_id,
        "restricted_chunk_id": restricted_chunk_id,
        "disable_gateway": lambda: setattr(recorded_gateway, "disabled", True),
    }


@pytest.fixture
def query_service(
    db_pool: InMemoryStore, lancedb_target: LanceDBTarget, recorded_gateway: RecordedGatewayClient
) -> QueryService:
    return QueryService(db_pool, lancedb_target, gateway=recorded_gateway)


@pytest.fixture
def http_client(query_service: QueryService, rsa_keypair: tuple[Any, Any]) -> TestClient:
    _, pub = rsa_keypair
    verifier = OIDCVerifier(public_key=pub, algorithms=["RS256"])
    app = create_http_app(query_service, verifier)
    return TestClient(app)


@pytest.fixture
def agent_fixture(db_pool: InMemoryStore, lancedb_target: LanceDBTarget) -> dict[str, Any]:
    reg = RegistryStore(db_pool)
    for name in ("Person", "Customer", "Project", "Incident"):
        reg.create_entity_type(
            EntityTypeSpec(name=name, key_fields=["id"], attributes=[{"name": "id", "type": "string", "required": True}]),
            activate=True,
        )
    now = datetime.now(UTC).isoformat()
    jane = derive_node_id("Person", "iceberg", ["jane"])
    acme = derive_node_id("Customer", "iceberg", ["acme"])
    proj = derive_node_id("Project", "iceberg", ["apollo"])
    inc = derive_node_id("Incident", "iceberg", ["inc-42"])
    for nid, et, label in (
        (jane, "Person", "Jane Doe"),
        (acme, "Customer", "Acme Corp"),
        (proj, "Project", "Project Apollo"),
        (inc, "Incident", "INC-42 Outage"),
    ):
        db_pool.vertices[nid] = {
            "node_id": nid,
            "entity_type": et,
            "source_system": "iceberg",
            "source_id": "s1",
            "source_item_id": nid,
            "origin": "mapped",
            "label": label,
            "normalized_key": label.lower(),
            "properties": {"status": "open"},
            "property_provenance": {},
            "cluster_id": nid,
            "allowed_principals": ["public"],
            "updated_at": now,
        }
        db_pool.identity_clusters[nid] = nid

    for u, v, etype in ((jane, acme, "WORKS_FOR"), (acme, proj, "OWNS"), (proj, inc, "HAS_INCIDENT")):
        eid = derive_edge_id(etype, u, v)
        db_pool.edges[eid] = {
            "edge_id": eid,
            "edge_type": etype,
            "from_node_id": u,
            "to_node_id": v,
            "origin": "mapped",
            "properties": {},
            "confidence": 1.0,
            "allowed_principals": ["public"],
            "updated_at": now,
        }

    doc_uri = "https://docs.google.com/document/d/apollo-incidents"
    lancedb_target.upsert_chunks(
        [
            ChunkRecord(
                chunk_id="s2:apollo:0",
                source_id="s2",
                source_type="gdrive_doc",
                source_item_id="apollo",
                source_uri=doc_uri,
                title="Apollo Incident Report",
                owner="alice@example.com",
                structure_path="Summary",
                chunk_index=0,
                text="Jane Doe works for Acme Corp. Project Apollo has open incident INC-42.",
                vector=deterministic_test_embedding("Jane Doe Acme Corp Project Apollo open incidents"),
                embedding_model="recorded-emb-v1:v1",
                linked_entity_ids=[jane, acme, proj, inc],
                linked_cluster_ids=[jane, acme, proj, inc],
                linked_entity_types=["Person", "Customer", "Project", "Incident"],
                allowed_principals=["public"],
                source_modified_at=now,
            )
        ]
    )
    principal = VerifiedPrincipal(user_id="alice@example.com", email="alice@example.com", principals=("public", "user:alice@example.com"))
    return {"principal": principal, "jane": jane, "acme": acme, "proj": proj, "inc": inc, "doc_uri": doc_uri}


@pytest.fixture
def mcp_client(query_service: QueryService, agent_fixture: dict[str, Any]) -> ContextEngineMCPServer:
    return ContextEngineMCPServer(query_service, default_principal=agent_fixture["principal"])


@pytest.fixture
def eval_harness(db_pool: InMemoryStore, query_service: QueryService) -> EvalHarness:
    return EvalHarness(db_pool, query_service)


@pytest.fixture
def eval_fixture(agent_fixture: dict[str, Any]) -> dict[str, Any]:
    return {
        "principal": agent_fixture["principal"],
        "question_set": {
            "name": "core_customer_qa",
            "questions": [
                {
                    "id": "q1",
                    "question": "Which projects does the customer that Jane Doe works for have open incidents on?",
                    "view": "resolved",
                    "expected_entity_ids": [agent_fixture["acme"], agent_fixture["proj"]],
                    "expected_source_uris": [agent_fixture["doc_uri"]],
                    "expected_path_types": ["WORKS_FOR", "OWNS"],
                }
            ],
        },
    }
