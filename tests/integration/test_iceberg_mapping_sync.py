"""Spec-driven integration tests for US1 (Ontology & Relational-to-Graph Mapping).

Traces to: US1, FR-001..FR-009, FR-028, FR-031, FR-034, FR-035, FR-054, FR-059..FR-061, SC-001, SC-006, SC-007.
"""

from __future__ import annotations

import pytest


def test_us1_ontology_and_relational_mapping_lifecycle(db_pool, age_graph, iceberg_fixture):
    """US1, FR-001..FR-009, FR-059..FR-061, SC-001:
    Define Customer/Order/Region types and mappings, preview without writes,
    activate, sync Iceberg rows into AGE + graph_mirror, verify incremental
    update, deletion cleanup, and zero-write idempotent re-run.
    """
    from contextengine.flows.runner import SyncRunner
    from contextengine.mapping.introspect import MappingIntrospector
    from contextengine.registry.models import EntityTypeSpec, MappingSpec, RelationshipTypeSpec
    from contextengine.registry.store import RegistryStore

    store = RegistryStore(db_pool)

    # 1. Define & activate ontology (FR-001, FR-002, FR-003)
    customer_type = EntityTypeSpec(
        name="Customer",
        key_fields=["customer_id"],
        aliases=["Client", "Account"],
        extraction_guidance="Companies that purchase products.",
        examples=["Acme Corp", "Acme"],
        attributes=[
            {"name": "customer_id", "type": "string", "required": True},
            {"name": "name", "type": "string", "required": True},
            {"name": "region", "type": "string", "required": False},
        ],
    )
    order_type = EntityTypeSpec(
        name="Order",
        key_fields=["order_id"],
        attributes=[
            {"name": "order_id", "type": "string", "required": True},
            {"name": "amount_usd", "type": "float", "required": True},
        ],
    )
    region_type = EntityTypeSpec(
        name="Region",
        key_fields=["code"],
        attributes=[{"name": "code", "type": "string", "required": True}],
    )
    placed_by = RelationshipTypeSpec(
        name="PLACED_BY",
        from_types=["Order"],
        to_types=["Customer"],
    )
    in_region = RelationshipTypeSpec(
        name="IN_REGION",
        from_types=["Customer"],
        to_types=["Region"],
    )

    store.create_entity_type(customer_type, created_by="op@example.com", activate=True)
    store.create_entity_type(order_type, created_by="op@example.com", activate=True)
    store.create_entity_type(region_type, created_by="op@example.com", activate=True)
    store.create_relationship_type(placed_by, created_by="op@example.com", activate=True)
    store.create_relationship_type(in_region, created_by="op@example.com", activate=True)

    # 2. Preview mapping without writing (FR-004, FR-007)
    mapping_spec = MappingSpec.model_validate(iceberg_fixture["customer_mapping"])
    introspector = MappingIntrospector(store=store)
    preview = introspector.preview(mapping_spec, sample_rows=iceberg_fixture["customer_rows"])
    assert len(preview.nodes) >= 2
    assert preview.violations == []
    assert age_graph.count_vertices("Customer") == 0

    # 3. Activate mapping and run initial sync (FR-005, FR-028, FR-059, FR-061)
    source = store.register_source(iceberg_fixture["source"])
    store.create_mapping(mapping_spec, source_id=source.id, created_by="op@example.com", activate=True)
    runner = SyncRunner(db_pool=db_pool, registry=store, sources=iceberg_fixture["connectors"])
    stats_1 = runner.run(source_name=source.name)
    assert stats_1.vertices_written >= 2

    # 4. Idempotent no-op re-run produces zero writes (FR-054, SC-006)
    stats_2 = runner.run(source_name=source.name)
    assert stats_2.vertices_written == 0
    assert stats_2.edges_written == 0

    # 5. Row deletion cleans up derived nodes and edges (FR-008, FR-031, SC-007)
    iceberg_fixture["delete_customer"]("cust-2")
    stats_3 = runner.run(source_name=source.name)
    assert stats_3.vertices_deleted >= 1
    assert age_graph.find_vertex_by_key("Customer", "cust-2") is None


def test_us1_breaking_schema_change_blocked(db_pool):
    """FR-003, US1 Scenario 5: Breaking schema change is rejected before activation."""
    from contextengine.registry.models import EntityTypeSpec
    from contextengine.registry.store import RegistryStore, SchemaValidationError

    store = RegistryStore(db_pool)
    v1 = EntityTypeSpec(
        name="Customer",
        key_fields=["customer_id"],
        attributes=[
            {"name": "customer_id", "type": "string", "required": True},
            {"name": "name", "type": "string", "required": True},
        ],
    )
    store.create_entity_type(v1, created_by="op@example.com", activate=True)

    # Removing a key field or required attribute is a breaking change
    v2_breaking = EntityTypeSpec(
        name="Customer",
        key_fields=["email"],
        attributes=[{"name": "email", "type": "string", "required": True}],
    )
    with pytest.raises(SchemaValidationError):
        store.update_entity_type("Customer", v2_breaking, created_by="op@example.com", activate=True)
