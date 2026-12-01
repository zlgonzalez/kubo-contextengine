"""Unit tests for comparators, linkage ledger, cluster union/split, and survivorship (T050)."""

from __future__ import annotations

from contextengine.db.backend import InMemoryStore
from contextengine.linkage.clusters import ClusterManager
from contextengine.linkage.interface import ComparisonRuleSpec
from contextengine.linkage.sql_engine import compare_field
from contextengine.linkage.survivorship import resolve_cluster_attributes
from contextengine.registry.models import SurvivorshipSpec


def test_comparators():
    assert compare_field("Acme", "Acme", ComparisonRuleSpec(field="x", comparator="exact", weight=1.0)) == 1.0
    assert compare_field("  ACME ", "acme", ComparisonRuleSpec(field="x", comparator="normalized_exact", weight=1.0)) == 1.0
    assert compare_field("Acme Corp", "Acme Corporation", ComparisonRuleSpec(field="x", comparator="jaro_winkler", weight=1.0)) > 0.85
    assert compare_field("Acme", "Acne", ComparisonRuleSpec(field="x", comparator="levenshtein", weight=1.0)) == 0.75
    assert compare_field(100.0, 102.0, ComparisonRuleSpec(field="x", comparator="numeric_tolerance", weight=1.0, tolerance=5.0)) == 1.0
    assert compare_field("2026-11-01T00:00:00Z", "2026-11-03T00:00:00Z", ComparisonRuleSpec(field="x", comparator="date_proximity", weight=1.0, tolerance=5.0)) == 1.0


def test_cluster_union_and_split_bfs():
    store = InMemoryStore()
    for nid in ("n1", "n2", "n3"):
        store.vertices[nid] = {"node_id": nid, "entity_type": "Customer", "cluster_id": nid, "allowed_principals": ["public"]}
        store.identity_clusters[nid] = nid

    cm = ClusterManager(store)
    cm.upsert_same_as_edge("n1", "n2", decision_id="d1", score=0.95, outcome="match", ruleset_id="r1", ruleset_version=1)
    cm.upsert_same_as_edge("n2", "n3", decision_id="d2", score=0.92, outcome="match", ruleset_id="r1", ruleset_version=1)
    assert cm.get_cluster_members("n1") == ["n1", "n2", "n3"]
    assert cm.explain_connection("n1", "n3")["connected"] is True

    # Removing n2-n3 splits into {n1, n2} and {n3}
    cm.remove_same_as_edge("n2", "n3")
    assert cm.get_cluster_members("n1") == ["n1", "n2"]
    assert cm.get_cluster_members("n3") == ["n3"]


def test_survivorship_mapped_first_and_acl_strip():
    members = [
        {
            "node_id": "n1",
            "origin": "mapped",
            "source_system": "iceberg",
            "properties": {"tier": "Enterprise"},
            "property_provenance": {"tier": [{"origin": "mapped", "updated_at": "2026-11-01", "allowed_principals": ["public"]}]},
        },
        {
            "node_id": "n2",
            "origin": "extracted",
            "source_system": "extracted",
            "properties": {"tier": "Starter", "secret": "hidden"},
            "property_provenance": {
                "tier": [{"origin": "extracted", "updated_at": "2026-11-29", "allowed_principals": ["public"]}],
                "secret": [{"origin": "extracted", "updated_at": "2026-11-29", "allowed_principals": ["user:vip@example.com"]}],
            },
        },
    ]
    resolved = resolve_cluster_attributes(members, {"public"}, SurvivorshipSpec(default_strategy="mapped_first"))
    assert resolved["tier"]["value"] == "Enterprise"
    assert "secret" not in resolved
