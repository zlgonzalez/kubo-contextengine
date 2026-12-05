"""Regression tests for indirect/discovery questions in QueryService.get_context()."""

from __future__ import annotations

from contextengine.acl.auth import VerifiedPrincipal
from contextengine.db.backend import InMemoryStore
from contextengine.mapping.engine import ProjectedEdge, ProjectedVertex
from contextengine.query.service import QueryService
from contextengine.targets.age_mirror_target import AgeMirrorTarget
from contextengine.targets.lancedb_target import ChunkRecord, LanceDBTarget


def _put_vertex(
    mirror: AgeMirrorTarget,
    *,
    node_id: str,
    entity_type: str,
    label: str,
    source_system: str,
    source_item_id: str,
    allowed_principals: list[str],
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
                properties={},
                allowed_principals=allowed_principals,
            )
        ],
        edges=[],
        prune_missing_for_mapping=False,
    )


def _put_edge(
    mirror: AgeMirrorTarget,
    *,
    edge_id: str,
    edge_type: str,
    from_node_id: str,
    to_node_id: str,
    origin: str,
    allowed_principals: list[str],
) -> None:
    mirror.upsert_projection(
        source_id="crm",
        mapping_id="m1",
        mapping_version=1,
        nodes=[],
        edges=[
            ProjectedEdge(
                edge_id=edge_id,
                edge_type=edge_type,
                from_node_id=from_node_id,
                to_node_id=to_node_id,
                origin=origin,
                properties={},
                allowed_principals=allowed_principals,
            )
        ],
        prune_missing_for_mapping=False,
    )


def test_get_context_indirect_question_seeds_from_passages_and_traverses_multi_hop() -> None:
    """Indirect question with no entity name still seeds from retrieved passages and traverses multi-hop domain edges."""
    store = InMemoryStore()
    lancedb = LanceDBTarget()
    mirror = AgeMirrorTarget(store)
    acl = ["user:alice@example.com"]

    _put_vertex(
        mirror,
        node_id="cust-globex",
        entity_type="Customer",
        label="Globex Inc",
        source_system="crm_customers",
        source_item_id="c-200",
        allowed_principals=acl,
    )
    _put_vertex(
        mirror,
        node_id="ctr-globex",
        entity_type="Contract",
        label="Globex Growth Order",
        source_system="crm_contracts",
        source_item_id="ctr-200",
        allowed_principals=acl,
    )
    _put_vertex(
        mirror,
        node_id="inv-globex",
        entity_type="Invoice",
        label="Globex Q4 Invoice",
        source_system="erp_invoices",
        source_item_id="inv-200",
        allowed_principals=acl,
    )
    _put_edge(
        mirror,
        edge_id="e-has-contract",
        edge_type="HAS_CONTRACT",
        from_node_id="cust-globex",
        to_node_id="ctr-globex",
        origin="mapped",
        allowed_principals=acl,
    )
    _put_edge(
        mirror,
        edge_id="e-has-invoice",
        edge_type="HAS_INVOICE",
        from_node_id="ctr-globex",
        to_node_id="inv-globex",
        origin="mapped",
        allowed_principals=acl,
    )

    # Add 45 noisy MENTIONS edges to verify they do not crowd out domain hops (limit=40)
    for i in range(45):
        cid = f"chunk-noise-{i}"
        _put_vertex(
            mirror,
            node_id=cid,
            entity_type="Chunk",
            label=f"Noise chunk {i}",
            source_system="gdrive_notes",
            source_item_id=cid,
            allowed_principals=acl,
        )
        _put_edge(
        mirror,
            edge_id=f"e-mention-{i}",
            edge_type="MENTIONS",
            from_node_id=cid,
            to_node_id="cust-globex",
            origin="extracted",
            allowed_principals=acl,
        )

    lancedb.upsert_chunks(
        [
            ChunkRecord(
                chunk_id="ch-globex-qbr",
                source_id="gdrive_notes",
                source_type="gdrive",
                source_item_id="doc-globex",
                source_uri="https://docs.google.com/document/d/doc-globex",
                title="Globex Inc Q4 QBR & Upgrade Notes",
                owner="alice@example.com",
                structure_path="Expansion Opportunity",
                chunk_index=0,
                embedding_model="test-embed",
                text="Globex Inc has the biggest growth opportunity: upgrading from 60 seats to 120 seats doubles ARR.",
                vector=[0.1, 0.2, 0.3],
                allowed_principals=acl,
                linked_entity_ids=["cust-globex"],
                linked_cluster_ids=["cust-globex"],
            )
        ]
    )

    svc = QueryService(store, lancedb)
    alice = VerifiedPrincipal(
        user_id="alice@example.com",
        email="alice@example.com",
        principals=("user:alice@example.com",),
    )

    question = (
        "Which customer has the biggest growth opportunity and what are its payment terms. "
        "I'd like to know if this customer 's contract is setup for automatic renewal"
    )
    env = svc.get_context(principal=alice, question=question, view="resolved", max_hops=2)

    entity_ids = {e["id"] for e in env.data["entities"]}
    edge_types = {r["edge_type"] for r in env.data["relationships"]}

    assert "cust-globex" in entity_ids
    assert "ctr-globex" in entity_ids
    assert "inv-globex" in entity_ids
    assert {"HAS_CONTRACT", "HAS_INVOICE"} <= edge_types
    assert "MENTIONS" not in edge_types


def test_get_context_passage_seeding_respects_acls() -> None:
    """Passage-derived seed entities and their neighbors strictly respect caller ACLs."""
    store = InMemoryStore()
    lancedb = LanceDBTarget()
    mirror = AgeMirrorTarget(store)

    _put_vertex(
        mirror,
        node_id="cust-globex",
        entity_type="Customer",
        label="Globex Inc",
        source_system="crm_customers",
        source_item_id="c-200",
        allowed_principals=["user:alice@example.com", "user:bob@example.com"],
    )
    _put_vertex(
        mirror,
        node_id="ctr-secret",
        entity_type="Contract",
        label="Globex Restricted Contract",
        source_system="crm_contracts",
        source_item_id="ctr-200",
        allowed_principals=["user:alice@example.com"],
    )
    _put_edge(
        mirror,
        edge_id="e-has-contract",
        edge_type="HAS_CONTRACT",
        from_node_id="cust-globex",
        to_node_id="ctr-secret",
        origin="mapped",
        allowed_principals=["user:alice@example.com"],
    )
    lancedb.upsert_chunks(
        [
            ChunkRecord(
                chunk_id="ch-globex",
                source_id="gdrive_notes",
                source_type="gdrive",
                source_item_id="doc-globex",
                source_uri="https://docs.google.com/document/d/doc-globex",
                title="Globex Growth Notes",
                owner="alice@example.com",
                structure_path="Growth",
                chunk_index=0,
                embedding_model="test-embed",
                text="Biggest growth opportunity with 2x seat expansion.",
                vector=[0.1, 0.2, 0.3],
                allowed_principals=["user:alice@example.com", "user:bob@example.com"],
                linked_entity_ids=["cust-globex"],
                linked_cluster_ids=["cust-globex"],
            )
        ]
    )

    svc = QueryService(store, lancedb)
    bob = VerifiedPrincipal(
        user_id="bob@example.com",
        email="bob@example.com",
        principals=("user:bob@example.com",),
    )
    outsider = VerifiedPrincipal(
        user_id="outsider@other.com",
        email="outsider@other.com",
        principals=("user:outsider@other.com",),
    )

    bob_env = svc.get_context(principal=bob, question="Which customer has the biggest growth opportunity?")
    assert {e["id"] for e in bob_env.data["entities"]} == {"cust-globex"}
    assert bob_env.data["relationships"] == []

    out_env = svc.get_context(principal=outsider, question="Which customer has the biggest growth opportunity?")
    assert out_env.data["passages"] == []
    assert out_env.data["entities"] == []
    assert out_env.data["relationships"] == []
