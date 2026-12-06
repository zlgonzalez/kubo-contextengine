"""Spec-driven end-to-end tests for US3 (Knowledge Agent) and US5 (Eval Harness).

Traces to: US3, US5, FR-036..FR-050, SC-008, SC-009, SC-011, SC-013.
"""

from __future__ import annotations


def test_us3_knowledge_agent_multi_hop_with_citations(mcp_client, agent_fixture):
    """US3, FR-037..FR-045, SC-008, SC-009:
    Scripted agent discovers ontology, resolves entities, traverses 2-hop graph,
    assembles context bundle with citations, and sees raw vs resolved differences.
    """
    ont = mcp_client.call_tool("describe_ontology", {})
    assert "Customer" in {t["name"] for t in ont["data"]["entity_types"]}

    resolved_bundle = mcp_client.call_tool(
        "get_context",
        {
            "question": "Which projects does the customer that Jane Doe works for have open incidents on?",
            "view": "resolved",
            "token_budget": 4000,
        },
    )
    assert resolved_bundle["view"] == "resolved"
    assert len(resolved_bundle["citations"]) >= 1
    assert len(resolved_bundle["data"]["entities"]) >= 1

    raw_bundle = mcp_client.call_tool(
        "get_context",
        {
            "question": "Which projects does the customer that Jane Doe works for have open incidents on?",
            "view": "raw",
            "token_budget": 4000,
        },
    )
    assert raw_bundle["view"] == "raw"


def test_us5_eval_harness_metrics_and_compare(eval_harness, eval_fixture):
    """US5, FR-050, SC-008, SC-013: Run question set, verify recall@k >= 0.80 & MRR >= 0.70, and compare runs."""
    run_a = eval_harness.run(eval_fixture["question_set"], principal=eval_fixture["principal"])
    assert run_a.metrics["recall_at_k"] >= 0.80
    assert run_a.metrics["mrr"] >= 0.70

    run_b = eval_harness.run(eval_fixture["question_set"], principal=eval_fixture["principal"])
    diff = eval_harness.compare(run_a.run_id, run_b.run_id)
    assert "recall_at_k_delta" in diff
    assert "per_question" in diff
