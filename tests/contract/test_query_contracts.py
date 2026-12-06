"""Contract tests for MCP tools, FastAPI HTTP endpoints, error codes, and limits (T039)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import jwt
from typer.testing import CliRunner

from contextengine.cli.main import app


def test_mcp_all_9_tools_and_error_contracts(mcp_client, agent_fixture):
    # 1. describe_ontology
    r1 = mcp_client.call_tool("describe_ontology", {})
    assert "entity_types" in r1["data"]

    # 2. search_context
    r2 = mcp_client.call_tool("search_context", {"query": "Apollo incident"})
    assert len(r2["data"]["passages"]) >= 1

    # 3. find_entities
    r3 = mcp_client.call_tool("find_entities", {"query": "Acme", "entity_type": "Customer"})
    assert len(r3["data"]["entities"]) == 1

    # 4. get_entity
    r4 = mcp_client.call_tool("get_entity", {"entity_id": agent_fixture["acme"]})
    assert r4["data"]["entity"]["label"] == "Acme Corp"

    # 5. neighbors
    r5 = mcp_client.call_tool("neighbors", {"entity_id": agent_fixture["jane"], "max_hops": 2})
    assert len(r5["data"]["edges"]) >= 2

    # 6. find_paths
    r6 = mcp_client.call_tool("find_paths", {"from_entity_id": agent_fixture["jane"], "to_entity_id": agent_fixture["inc"], "max_hops": 3})
    assert len(r6["data"]["paths"]) >= 1

    # 7. get_context
    r7 = mcp_client.call_tool("get_context", {"question": "Jane Doe Acme Corp"})
    assert len(r7["citations"]) >= 1

    # 8. run_graph_query
    r8 = mcp_client.call_tool("run_graph_query", {"template": "count_by", "params": {"group_by": "entity_type"}})
    assert r8["data"]["row_count"] >= 1

    # 9. explain_provenance
    r9 = mcp_client.call_tool("explain_provenance", {"target_id": agent_fixture["acme"], "target_kind": "entity"})
    assert r9["data"]["origin"] == "mapped"

    # Limit exceeded error contract
    err = mcp_client.call_tool("neighbors", {"entity_id": agent_fixture["jane"], "max_hops": 99})
    assert err["error"]["code"] == "LIMIT_EXCEEDED"

    # Unknown entity_type error contract
    err2 = mcp_client.call_tool("find_entities", {"entity_type": "NonExistentType"})
    assert err2["error"]["code"] == "UNKNOWN_ENTITY_TYPE"


def test_http_api_with_verified_jwt(http_client, rsa_keypair, agent_fixture):
    priv, _ = rsa_keypair
    token = jwt.encode(
        {
            "sub": "alice",
            "email": "alice@example.com",
            "email_verified": True,
            "aud": "kubo-contextengine",
            "exp": datetime.now(UTC) + timedelta(minutes=10),
        },
        priv,
        algorithm="RS256",
    )
    assert http_client.get("/healthz").status_code == 200
    assert http_client.get("/metrics").status_code == 200
    resp = http_client.get("/v1/ontology", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    assert "entity_types" in resp.json()["data"]


def test_cli_validate_commands():
    runner = CliRunner()
    res = runner.invoke(app, ["entity-type", "validate", "--file", "examples/entity_types/customer.yaml", "--json"])
    assert res.exit_code == 0
    res2 = runner.invoke(app, ["linkage", "validate-ruleset", "--file", "examples/rulesets/customer_cross_source.yaml", "--json"])
    assert res2.exit_code == 0
