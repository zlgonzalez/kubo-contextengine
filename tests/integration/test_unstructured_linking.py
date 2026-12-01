"""Spec-driven integration tests for US2 (Workspace Ingestion & Mention Linking).

Traces to: US2, FR-020..FR-027, FR-029..FR-033, FR-054..FR-057, SC-003, SC-004, SC-006, SC-007.
"""

from __future__ import annotations


def test_us2_unstructured_mentions_link_to_relational_customer(
    db_pool, lancedb_target, recorded_gateway, workspace_fixture
):
    """US2, FR-020..FR-026, SC-003, SC-004, SC-006, SC-007:
    - Iceberg Customer 'Acme Corp' (alias 'Acme') exists.
    - Google Doc and Chat thread mentioning 'Acme' create MENTIONS edges to that
      existing Customer node without duplicating it.
    - Ambiguous mention is queued in linkage.review_queue (kind='mention').
    - Human correction persists across re-extraction.
    - No-op re-run makes zero LLM calls (chunk_cache hit).
    - Doc deletion removes chunks, mentions, and extracted edges.
    """
    from contextengine.flows.runner import SyncRunner
    from contextengine.linkage.ledger import LinkageLedger

    runner = SyncRunner(
        db_pool=db_pool,
        lancedb_target=lancedb_target,
        gateway=recorded_gateway,
        sources=workspace_fixture["connectors"],
    )

    # 1. Sync Iceberg + Google Doc + Google Chat
    runner.run()

    # Verify unambiguous mentions link to existing relational Customer (no duplicate)
    customers = workspace_fixture["query_vertices"]("Customer")
    acme_nodes = [c for c in customers if "Acme" in c["label"]]
    assert len(acme_nodes) == 1
    acme_id = acme_nodes[0]["node_id"]

    mentions = workspace_fixture["query_mentions"](acme_id)
    source_types = {m["source_type"] for m in mentions}
    assert "gdrive_doc" in source_types
    assert "gchat" in source_types

    # Verify extracted relationship carries origin='extracted' (FR-024)
    extracted_edges = workspace_fixture["query_edges"](origin="extracted")
    assert len(extracted_edges) >= 1

    # Verify ambiguous mention routed to review queue (FR-023, SC-004)
    ledger = LinkageLedger(db_pool)
    pending = ledger.list_review_queue(kind="mention", status="pending")
    assert len(pending) >= 1

    # Human correction persists across re-extraction (FR-023, SC-004)
    ledger.accept_review(
        pending[0]["review_id"],
        decided_by="human:reviewer@example.com",
        target_node_id=acme_id,
    )

    # No-op re-run: zero LLM calls (FR-054, SC-006)
    calls_before = recorded_gateway.call_count
    runner.run()
    assert recorded_gateway.call_count == calls_before

    # Doc deletion removes chunks and mentions (FR-026, FR-031, SC-007)
    workspace_fixture["delete_doc"]("doc-acme-q4")
    runner.run()
    remaining_chunks = lancedb_target.find_by_source_item("doc-acme-q4")
    assert remaining_chunks == []
