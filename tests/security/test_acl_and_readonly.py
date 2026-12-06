"""Spec-driven security, verified-identity, ACL zero-leakage, and read-only tests.

Traces to: US3, FR-036, FR-046, FR-047, FR-057, FR-058, SC-010, SC-011.
"""

from __future__ import annotations

import pytest


def test_fr058_missing_or_invalid_jwt_rejected(http_client):
    """FR-058: Requests without a valid end-user Bearer JWT are rejected (401/FORBIDDEN)."""
    resp_missing = http_client.get("/v1/ontology")
    assert resp_missing.status_code == 401

    resp_bad = http_client.get("/v1/ontology", headers={"Authorization": "Bearer invalid.jwt.token"})
    assert resp_bad.status_code == 401


def test_fr046_acl_zero_leakage_across_queries(query_service, acl_fixture):
    """FR-046, SC-010: Unauthorized user receives zero content, entities, counts,
    neighbors, paths, or provenance from restricted Drive files or private Chat spaces.
    """
    alice = acl_fixture["authorized_principal"]
    bob = acl_fixture["unauthorized_principal"]

    # Alice can see restricted doc & entity
    alice_search = query_service.search_context(principal=alice, query="Project Secret Phoenix")
    assert len(alice_search.data["passages"]) >= 1

    # Bob cannot see restricted content, entities, or provenance
    bob_search = query_service.search_context(principal=bob, query="Project Secret Phoenix")
    assert bob_search.data["passages"] == []

    bob_entities = query_service.find_entities(principal=bob, query="Secret Phoenix")
    assert bob_entities.data["entities"] == []

    # Shared entity visible to Bob, but restricted-only attribute/mention hidden (FR-046)
    bob_cust = query_service.get_entity(principal=bob, entity_id=acl_fixture["shared_customer_id"])
    assert bob_cust.data["entity"] is not None
    assert "secret_deal_notes" not in bob_cust.data["entity"]["attributes"]
    assert all(
        m["chunk_id"] != acl_fixture["restricted_chunk_id"]
        for m in bob_cust.data["entity"]["mentions"]
    )


def test_fr036_readonly_enforcement_and_injection_safety(query_service, acl_fixture):
    """FR-036, SC-011: Write attempts via raw query or hostile parameters are rejected."""
    from contextengine.query.service import QueryError

    alice = acl_fixture["authorized_principal"]
    with pytest.raises(QueryError) as exc:
        query_service.run_graph_query(
            principal=alice,
            template=None,
            raw_query="MATCH (n) DETACH DELETE n",
        )
    assert exc.value.code in {"INVALID_QUERY", "FORBIDDEN"}


def test_fr057_degraded_readonly_query_during_gateway_outage(query_service, acl_fixture):
    """FR-057: Stored-data read-only queries continue working when AI gateway is down."""
    alice = acl_fixture["authorized_principal"]
    acl_fixture["disable_gateway"]()
    ont = query_service.describe_ontology(principal=alice)
    assert len(ont.data["entity_types"]) >= 1
    ent = query_service.find_entities(principal=alice, query="Acme")
    assert len(ent.data["entities"]) >= 1
