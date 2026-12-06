"""Unit tests for registry validation, transforms, mapping engine, and AGE Cypher safety (T015, T016)."""

from __future__ import annotations

import pytest

from contextengine.db.age import build_cypher_sql, validate_identifier
from contextengine.db.backend import InMemoryStore
from contextengine.mapping.engine import MappingEngine, derive_node_id
from contextengine.mapping.introspect import MappingIntrospector
from contextengine.mapping.transforms import evaluate_column_expr
from contextengine.registry.models import (
    ColumnTransformSpec,
    EntityTypeSpec,
    MappingSpec,
    RelationshipTypeSpec,
)
from contextengine.registry.store import RegistryStore


def test_reserved_names_rejected():
    with pytest.raises(ValueError):
        EntityTypeSpec(name="Chunk", key_fields=["id"])
    with pytest.raises(ValueError):
        EntityTypeSpec(name="ResolvedCustomer", key_fields=["id"])
    with pytest.raises(ValueError):
        RelationshipTypeSpec(name="SAME_AS", from_types=["A"], to_types=["B"])
    with pytest.raises(ValueError):
        RelationshipTypeSpec(name="MENTIONS", from_types=["A"], to_types=["B"])


def test_deterministic_transforms_and_node_id():
    row = {"first": "  Alice ", "last": "Smith", "amt": "42.5"}
    expr = ColumnTransformSpec(columns=["first", "last"], transforms=[{"op": "concat", "columns": ["first", "last"], "sep": " "}, "trim", "lower"])
    assert evaluate_column_expr(expr, row) == "alice  smith"
    assert derive_node_id("Customer", "iceberg", ["CUST-1"]) == derive_node_id("Customer", "iceberg", [" cust-1 "])


def test_mapping_fk_policies_and_join_table():
    engine = MappingEngine()
    # on_missing_target = error
    spec_err = MappingSpec.model_validate(
        {
            "name": "orders_err",
            "source": "crm",
            "table": "orders",
            "node_mapping": {"entity_type": "Order", "key": ["id"], "label": "id"},
            "edge_mappings": [
                {"edge_type": "PLACED_BY", "to_entity_type": "Customer", "to_key_columns": ["cust_id"], "on_missing_target": "error"}
            ],
        }
    )
    res_err = engine.project_rows(spec_err, [{"id": "o1", "cust_id": "missing"}])
    assert len(res_err.violations) == 1
    assert res_err.edges == []

    # on_missing_target = create_stub_node
    spec_stub = MappingSpec.model_validate(
        {
            "name": "orders_stub",
            "source": "crm",
            "table": "orders",
            "node_mapping": {"entity_type": "Order", "key": ["id"], "label": "id"},
            "edge_mappings": [
                {"edge_type": "PLACED_BY", "to_entity_type": "Customer", "to_key_columns": ["cust_id"], "on_missing_target": "create_stub_node"}
            ],
        }
    )
    res_stub = engine.project_rows(spec_stub, [{"id": "o1", "cust_id": "c1"}])
    assert len(res_stub.nodes) == 2
    assert any(n.origin == "stub" for n in res_stub.nodes)
    assert len(res_stub.edges) == 1

    # join_table_mapping
    spec_join = MappingSpec.model_validate(
        {
            "name": "assignments",
            "source": "crm",
            "table": "person_projects",
            "join_table_mapping": {
                "from_entity_type": "Person",
                "from_key_columns": ["person_id"],
                "to_entity_type": "Project",
                "to_key_columns": ["project_id"],
                "edge_type": "WORKS_ON",
                "properties": {"role": "role"},
            },
        }
    )
    res_join = engine.project_rows(spec_join, [{"person_id": "p1", "project_id": "pr1", "role": "lead"}])
    assert len(res_join.edges) == 1
    assert res_join.edges[0].properties["role"] == "lead"


def test_mapping_suggest_and_age_identifier_validation():
    store = RegistryStore(InMemoryStore())
    introspector = MappingIntrospector(store)
    suggested = introspector.suggest(
        "crm",
        "lakehouse.public.orders",
        [{"name": "order_id"}, {"name": "customer_id"}, {"name": "total"}],
    )
    assert suggested.node_mapping is not None
    assert suggested.node_mapping.entity_type == "Order"
    assert len(suggested.edge_mappings) == 1

    sql = build_cypher_sql("context_graph", "MATCH (n:Customer {id: $id}) RETURN n", ["n"])
    assert "%s::agtype" in sql
    with pytest.raises(ValueError):
        validate_identifier("Customer; DROP TABLE users;--")
