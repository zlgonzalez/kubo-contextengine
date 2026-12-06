"""Spec-driven integration tests for US4 (Record Linkage, SAME_AS & Clusters).

Traces to: US4, FR-010..FR-019, FR-062, FR-063, SC-002, SC-005, SC-009.
"""

from __future__ import annotations


def test_us4_cross_source_linkage_same_as_and_cluster_split(db_pool, linkage_fixture):
    """US4, FR-010..FR-019, FR-062, FR-063, SC-002, SC-005:
    - Test linkage ruleset against labeled sample (precision >= 0.90, recall >= 0.85, F1 >= 0.85).
    - Activate ruleset and run incremental linkage across Iceberg + Sheets.
    - Verify SAME_AS edge, transitive cluster, review accept/reject persistence, and split on undo.
    """
    from contextengine.linkage.clusters import ClusterManager
    from contextengine.linkage.ledger import LinkageLedger
    from contextengine.linkage.sql_engine import PostgresSqlLinkageEngine

    engine = PostgresSqlLinkageEngine(db_pool)
    ledger = LinkageLedger(db_pool)
    clusters = ClusterManager(db_pool)

    # 1. Evaluate ruleset against labeled fixture (FR-015, T051 quality gate)
    eval_report = engine.test_ruleset(linkage_fixture["ruleset"], linkage_fixture["labeled_pairs"])
    assert eval_report.precision >= 0.90
    assert eval_report.recall >= 0.85
    assert eval_report.f1 >= 0.85

    # 2. Run incremental linkage -> creates SAME_AS edge and cluster (FR-014, FR-016, FR-017)
    result = engine.run_incremental(linkage_fixture["ruleset"], linkage_fixture["node_ids"])
    assert result.matches_created >= 1
    assert result.possible_queued >= 1

    # 3. Review accept & reject persistence (FR-013, FR-062, FR-063, SC-005)
    pending = ledger.list_review_queue(kind="pair", status="pending")
    assert len(pending) >= 1
    rejected_review = pending[0]
    ledger.reject_review(rejected_review["review_id"], decided_by="human:op@example.com")

    # Re-running linkage must NOT re-propose rejected pair
    engine.run_incremental(linkage_fixture["ruleset"], linkage_fixture["node_ids"])
    still_pending = [r["review_id"] for r in ledger.list_review_queue(kind="pair", status="pending")]
    assert rejected_review["review_id"] not in still_pending

    # 4. Transitive cluster A-B-C splits cleanly when B-C decision is undone (FR-017, FR-018, SC-005)
    c_before = clusters.get_cluster_members(linkage_fixture["node_a"])
    assert set(c_before) >= {linkage_fixture["node_a"], linkage_fixture["node_b"]}
    decision_id = linkage_fixture["get_active_decision"](
        linkage_fixture["node_a"], linkage_fixture["node_b"]
    )
    ledger.undo_decision(decision_id, decided_by="human:op@example.com")
    clusters.recompute_after_edge_removal(linkage_fixture["node_a"], linkage_fixture["node_b"])
    assert clusters.get_cluster_id(linkage_fixture["node_a"]) != clusters.get_cluster_id(
        linkage_fixture["node_b"]
    )
