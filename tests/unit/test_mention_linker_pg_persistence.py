"""Unit tests for generic PostgreSQL + Apache AGE persistence in MentionLinker and PostgresBackedStore."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any
from unittest.mock import MagicMock

import pytest

from contextengine.db.age import AgeGraphClient
from contextengine.db.backend import PostgresBackedStore
from contextengine.extraction.extractor import (
    ExtractedMention,
    ExtractedRelationship,
    ExtractionPayload,
)
from contextengine.extraction.mention_linker import MentionLinker
from contextengine.registry.models import EntityTypeSpec, RelationshipTypeSpec
from contextengine.registry.store import RegistryStore
from contextengine.targets.lancedb_target import ChunkRecord


class _FakeCursor:
    def __init__(self, conn: _FakeConn, executed: list[tuple[str, Any]]) -> None:
        self.connection = conn
        self.executed = executed
        self._fetch_queue: list[list[tuple[Any, ...]]] = []

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, *args: Any) -> None:
        pass

    def execute(self, sql: str, params: Any = None) -> None:
        self.executed.append((sql, params))

    def fetchone(self) -> tuple[Any, ...] | None:
        return None

    def fetchall(self) -> list[tuple[Any, ...]]:
        if self._fetch_queue:
            return self._fetch_queue.pop(0)
        return []


class _FakeConn:
    def __init__(self, executed: list[tuple[str, Any]]) -> None:
        self.executed = executed
        self.tx_count = 0

    @contextmanager
    def transaction(self) -> Any:
        self.tx_count += 1
        yield

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self, self.executed)


class _FakePgDb:
    def __init__(self, graph_name: str = "context_graph") -> None:
        self.settings = MagicMock(age_graph_name=graph_name)
        self.executed: list[tuple[str, Any]] = []
        self.conn = _FakeConn(self.executed)

    @contextmanager
    def rw_connection(self) -> Any:
        yield self.conn


def _make_chunk(
    *,
    chunk_id: str = "src-1:doc-1:0",
    source_id: str = "5f065d89-8916-48d6-9e77-e48f99a56a44",
    source_type: str = "gdrive_doc",
    source_item_id: str = "doc-1",
    text: str = "Jane Doe manages Acme Corp. Runbook RB-42 mitigates Incident INC-99.",
) -> ChunkRecord:
    return ChunkRecord(
        chunk_id=chunk_id,
        source_id=source_id,
        source_type=source_type,
        source_item_id=source_item_id,
        source_uri=f"https://docs.google.com/document/d/{source_item_id}",
        title="Ops & Renewal Notes",
        owner="alice@example.com",
        structure_path="Notes",
        chunk_index=0,
        text=text,
        vector=[0.1, 0.2, 0.3],
        embedding_model="test:v1",
        allowed_principals=["user:alice@example.com"],
        source_modified_at="2026-12-05T12:00:00Z",
    )


def test_mention_linker_persists_generic_entities_edges_and_mentions_to_pg_and_age():
    fake_db = _FakePgDb(graph_name="custom_graph")
    store = PostgresBackedStore(fake_db)  # type: ignore[arg-type]
    assert store.age_client.graph_name == "custom_graph"

    reg = RegistryStore(store)
    for et in ("Customer", "Person", "Incident", "Runbook"):
        reg.create_entity_type(EntityTypeSpec(name=et, key_fields=["name"]), activate=True)
    reg.create_relationship_type(
        RelationshipTypeSpec(name="MANAGES", from_types=["Person"], to_types=["Customer"]),
        activate=True,
    )
    reg.create_relationship_type(
        RelationshipTypeSpec(name="MITIGATES", from_types=["Runbook"], to_types=["Incident"]),
        activate=True,
    )

    # Seed an existing mapped Customer vertex so we exercise BOTH linked and new_entity paths
    store.vertices["Customer:acme"] = {
        "node_id": "Customer:acme",
        "entity_type": "Customer",
        "source_system": "iceberg",
        "source_id": "d96cff2c-4b92-496d-887d-3d11e66789c0",
        "source_item_id": "c-100",
        "origin": "mapped",
        "label": "Acme Corp",
        "normalized_key": "c-100",
        "properties": {"tier": "Enterprise"},
        "property_provenance": {},
        "cluster_id": "Customer:acme",
        "allowed_principals": ["user:alice@example.com"],
    }

    linker = MentionLinker(store)
    chunk = _make_chunk()
    payload = ExtractionPayload(
        mentions=[
            ExtractedMention(
                entity_type="Customer",
                surface_text="Acme Corp",
                span_start=17,
                span_end=26,
                attributes={"expansion_seats": 350},
                confidence=0.95,
            ),
            ExtractedMention(
                entity_type="Person",
                surface_text="Jane Doe",
                span_start=0,
                span_end=8,
                attributes={"role": "Account Manager"},
                confidence=0.95,
            ),
            ExtractedMention(
                entity_type="Runbook",
                surface_text="RB-42",
                span_start=36,
                span_end=41,
                confidence=0.92,
            ),
            ExtractedMention(
                entity_type="Incident",
                surface_text="INC-99",
                span_start=61,
                span_end=67,
                confidence=0.92,
            ),
            # Low-confidence mention -> review status
            ExtractedMention(
                entity_type="Person",
                surface_text="Uncertain Contact",
                span_start=0,
                span_end=5,
                confidence=0.40,
            ),
        ],
        relationships=[
            ExtractedRelationship(
                subject="Jane Doe", predicate="MANAGES", object="Acme Corp", confidence=0.93
            ),
            ExtractedRelationship(
                subject="RB-42", predicate="MITIGATES", object="INC-99", confidence=0.90
            ),
        ],
    )

    outcome = linker.link_chunk_extraction(chunk, payload, "v1:test:1")
    assert outcome.mentions_linked == 1
    assert outcome.entities_created == 3  # Person, Runbook, Incident
    assert outcome.mentions_queued == 1
    assert outcome.extracted_edges_created == 2  # MANAGES, MITIGATES

    sql_statements = [sql for sql, _ in fake_db.executed]

    # Verify PostgreSQL mirror & extraction tables were written
    vertex_inserts = [
        params for sql, params in fake_db.executed if "INSERT INTO graph_mirror.vertex" in sql
    ]
    inserted_entity_types = {p[1] for p in vertex_inserts}
    assert inserted_entity_types == {"Chunk", "Customer", "Person", "Runbook", "Incident"}

    alias_inserts = [
        params for sql, params in fake_db.executed if "INSERT INTO graph_mirror.alias" in sql
    ]
    assert {p[1] for p in alias_inserts} == {"Customer", "Person", "Runbook", "Incident"}

    edge_inserts = [
        params for sql, params in fake_db.executed if "INSERT INTO graph_mirror.edge" in sql
    ]
    assert {p[1] for p in edge_inserts} == {"MENTIONS", "MANAGES", "MITIGATES"}

    mention_inserts = [
        params for sql, params in fake_db.executed if "INSERT INTO extraction.mention" in sql
    ]
    assert len(mention_inserts) == 5
    assert {p[12] for p in mention_inserts} == {"linked", "new_entity", "review"}
    # Every mention (including review & linked) must carry source_id and allowed_principals for RLS
    for p in mention_inserts:
        assert p[2] == chunk.source_id
        assert p[15] == ["user:alice@example.com"]

    # Verify Apache AGE dynamic label creation + MERGE for all custom entity & edge types
    vlabel_creates = [
        params[1] for sql, params in fake_db.executed if "ag_catalog.create_vlabel" in sql
    ]
    assert set(vlabel_creates) == {"Chunk", "Customer", "Person", "Runbook", "Incident"}

    elabel_creates = [
        params[1] for sql, params in fake_db.executed if "ag_catalog.create_elabel" in sql
    ]
    assert set(elabel_creates) == {"MENTIONS", "MANAGES", "MITIGATES"}

    cypher_sqls = [sql for sql in sql_statements if "ag_catalog.cypher('custom_graph'" in sql]
    assert any("MERGE (n:Person {node_id: $node_id})" in s for s in cypher_sqls)
    assert any("MERGE (n:Chunk {node_id: $node_id})" in s for s in cypher_sqls)
    assert any("MERGE (n:Runbook {node_id: $node_id})" in s for s in cypher_sqls)
    assert any("MERGE (n:Incident {node_id: $node_id})" in s for s in cypher_sqls)
    assert any("MERGE (a)-[r:MANAGES {edge_id: $edge_id}]->(b)" in s for s in cypher_sqls)
    assert any("MERGE (a)-[r:MITIGATES {edge_id: $edge_id}]->(b)" in s for s in cypher_sqls)
    assert any("MERGE (a)-[r:MENTIONS {edge_id: $edge_id}]->(b)" in s for s in cypher_sqls)

    # Verify FK-safe ordering: last vertex insert occurs before first edge/mention insert
    last_vertex_idx = max(
        i for i, sql in enumerate(sql_statements) if "INSERT INTO graph_mirror.vertex" in sql
    )
    first_edge_idx = min(
        i for i, sql in enumerate(sql_statements) if "INSERT INTO graph_mirror.edge" in sql
    )
    first_mention_idx = min(
        i for i, sql in enumerate(sql_statements) if "INSERT INTO extraction.mention" in sql
    )
    assert last_vertex_idx < first_edge_idx < first_mention_idx


def test_cleanup_chunks_and_source_item_persist_deletes_to_pg_and_age():
    fake_db = _FakePgDb()
    store = PostgresBackedStore(fake_db)  # type: ignore[arg-type]
    linker = MentionLinker(store)
    chunk = _make_chunk()
    payload = ExtractionPayload(
        mentions=[
            ExtractedMention(entity_type="Person", surface_text="Jane Doe", confidence=0.95),
        ],
    )
    linker.link_chunk_extraction(chunk, payload, "v1:test:1")
    fake_db.executed.clear()

    linker.cleanup_chunks([chunk.chunk_id], preserve_human=False)
    cleanup_sqls = [sql for sql, _ in fake_db.executed]
    assert any("DELETE FROM extraction.mention" in s for s in cleanup_sqls)
    assert any("DELETE FROM graph_mirror.edge" in s for s in cleanup_sqls)
    assert any("DELETE FROM graph_mirror.vertex" in s for s in cleanup_sqls)
    assert any("DELETE r" in s for s in cleanup_sqls)
    assert any("DETACH DELETE n" in s for s in cleanup_sqls)

    # Re-link and test full cleanup_source_item (also deletes extracted Person + alias)
    linker.link_chunk_extraction(chunk, payload, "v1:test:1")
    fake_db.executed.clear()

    linker.cleanup_source_item(chunk.source_item_id, source_id=chunk.source_id)
    item_sqls = [sql for sql, _ in fake_db.executed]
    assert any("DELETE FROM extraction.mention" in s for s in item_sqls)
    assert any("DELETE FROM graph_mirror.alias" in s for s in item_sqls)
    assert any("DELETE FROM graph_mirror.edge" in s for s in item_sqls)
    deleted_node_ids = [
        params[0] for sql, params in fake_db.executed if "DELETE FROM graph_mirror.vertex" in sql
    ]
    assert chunk.chunk_id in deleted_node_ids
    assert any(nid.startswith("Person:") for nid in deleted_node_ids)


def test_postgres_backed_store_readonly_rejects_persist_graph_batch():
    fake_db = _FakePgDb()
    ro_store = PostgresBackedStore(fake_db, readonly=True)  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="read-only"):
        ro_store.persist_graph_batch(vertices=[{"node_id": "x"}])


def test_normalize_chunk_source_system():
    assert MentionLinker._normalize_chunk_source_system("gdrive_doc") == "gdrive"
    assert MentionLinker._normalize_chunk_source_system("gchat_thread") == "gchat"
    assert MentionLinker._normalize_chunk_source_system("iceberg") == "iceberg"
    assert MentionLinker._normalize_chunk_source_system("custom_wiki") == "extracted"


def test_age_client_graph_name_respected_by_postgres_backed_store():
    fake_db = _FakePgDb(graph_name="alt_graph")
    store = PostgresBackedStore(fake_db, age_client=AgeGraphClient("explicit_graph"))  # type: ignore[arg-type]
    assert store.age_client.graph_name == "explicit_graph"
