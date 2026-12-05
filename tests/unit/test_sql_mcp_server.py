"""Unit tests for the separate read-only Lakehouse SQL MCP server and hybrid tool-calling Q&A."""

from __future__ import annotations

import pyarrow as pa
import pytest

from contextengine.query.sql_mcp_server import (
    LakehouseSQLMCPServer,
    LakehouseSQLService,
    SQLQueryError,
    validate_readonly_sql,
)


def _sample_tables() -> dict[str, pa.Table]:
    return {
        "crm.customers": pa.table(
            {
                "customer_id": ["c-100", "c-200"],
                "name": ["Acme Corp", "Globex Inc"],
                "tier": ["Enterprise", "Growth"],
                "billing_address": [
                    "500 Market St, San Francisco, CA 94105",
                    "200 Congress Ave, Austin, TX 78701",
                ],
                "payment_terms": ["Net 30", "Net 45"],
            }
        ),
        "crm.contracts": pa.table(
            {
                "contract_id": ["ctr-100", "ctr-200"],
                "customer_id": ["c-100", "c-200"],
                "title": ["Acme Enterprise MSA", "Globex Growth Order"],
                "auto_renew": [True, False],
                "discount_cap_pct": [15.0, 10.0],
            }
        ),
    }


def test_validate_readonly_sql_allows_select_and_with_and_blocks_mutations():
    assert validate_readonly_sql("SELECT * FROM crm.customers;") == "SELECT * FROM crm.customers"
    assert validate_readonly_sql("WITH x AS (SELECT 1) SELECT * FROM x").startswith("WITH ")

    for bad in (
        "",
        "DELETE FROM crm.customers",
        "DROP TABLE crm.customers",
        "INSERT INTO crm.customers VALUES ('x')",
        "UPDATE crm.customers SET tier = 'Free'",
        "PRAGMA table_info('crm.customers')",
        "ATTACH DATABASE ':memory:' AS evil",
        "SELECT 1; SELECT 2",
    ):
        with pytest.raises(SQLQueryError):
            validate_readonly_sql(bad)


def test_lakehouse_sql_mcp_server_list_describe_and_join_unmapped_columns():
    svc = LakehouseSQLService(table_loader=_sample_tables)
    mcp_srv = LakehouseSQLMCPServer(svc)

    listed = mcp_srv.call_tool("list_lakehouse_tables", {"namespace": "crm"})
    assert listed["tables"] == ["crm.contracts", "crm.customers"]

    desc = mcp_srv.call_tool("describe_lakehouse_table", {"table": "crm.customers"})
    col_names = {c["name"] for c in desc["columns"]}
    assert {"customer_id", "billing_address", "payment_terms"}.issubset(col_names)

    res = mcp_srv.call_tool(
        "run_lakehouse_sql",
        {
            "sql": (
                "SELECT c.name, c.billing_address, c.payment_terms, k.discount_cap_pct, k.auto_renew "
                "FROM crm.customers c "
                "JOIN crm.contracts k ON k.customer_id = c.customer_id "
                "WHERE c.customer_id = 'c-100'"
            ),
            "limit": 10,
        },
    )
    assert res["row_count"] == 1
    assert res["truncated"] is False
    row = res["rows"][0]
    assert row["name"] == "Acme Corp"
    assert row["billing_address"] == "500 Market St, San Francisco, CA 94105"
    assert row["payment_terms"] == "Net 30"
    assert row["discount_cap_pct"] == 15.0
    assert row["auto_renew"] == 1

    # Mutation attempt returns structured error
    err = mcp_srv.call_tool("run_lakehouse_sql", {"sql": "DELETE FROM crm.customers"})
    assert "error" in err

    # FastMCP server builds cleanly with the 3 SQL tools
    fastmcp = mcp_srv.build_fastmcp()
    assert fastmcp.name == "kubo-lakehouse-sql"
    assert len(mcp_srv.openai_tool_schemas()) == 3
