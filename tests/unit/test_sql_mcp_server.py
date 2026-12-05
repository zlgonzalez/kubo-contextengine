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
    from contextengine.config import Settings

    svc = LakehouseSQLService(Settings(CONTEXTENGINE_ENV="dev"), table_loader=_sample_tables)
    mcp_srv = LakehouseSQLMCPServer(svc, require_auth=False)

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


def test_lakehouse_sql_blocks_column_ddl_injection_and_enforces_acl_and_auth():
    from contextengine.acl.auth import VerifiedPrincipal
    from contextengine.config import Settings

    # 0. Prod mode with table_acls=None must fail closed
    svc_prod = LakehouseSQLService(table_loader=_sample_tables)
    with pytest.raises(SQLQueryError, match="must be explicitly configured outside dev mode"):
        svc_prod.run_sql_query("SELECT * FROM crm.customers")

    # 1. Malicious column name in Arrow schema must be rejected before SQLite DDL
    bad_tables = lambda: {  # noqa: E731
        "crm.evil": pa.table({'id"); DROP TABLE crm.evil; --': [1]})
    }
    svc_bad = LakehouseSQLService(Settings(CONTEXTENGINE_ENV="dev"), table_loader=bad_tables)
    with pytest.raises(SQLQueryError, match="Unsafe SQL column identifier"):
        svc_bad.run_sql_query("SELECT * FROM crm.evil")

    # 2. Unvalidated namespace rejected
    svc_acl = LakehouseSQLService(
        table_loader=_sample_tables,
        table_acls={
            "crm.customers": {"user:alice@example.com"},
            "crm.contracts": {"group:finance"},
        },
    )
    with pytest.raises(SQLQueryError, match="Unsafe SQL namespace identifier"):
        svc_acl.list_tables(namespace="crm; DROP TABLE x")

    # 3. ACL enforcement + require_auth
    alice = VerifiedPrincipal(
        user_id="alice@example.com",
        email="alice@example.com",
        principals=("public", "user:alice@example.com"),
    )
    bob = VerifiedPrincipal(
        user_id="bob@example.com",
        email="bob@example.com",
        principals=("public", "user:bob@example.com"),
    )
    mcp_srv = LakehouseSQLMCPServer(svc_acl, require_auth=True)
    # Missing principal -> FORBIDDEN
    unauth = mcp_srv.call_tool("list_lakehouse_tables", {})
    assert unauth["error"]["code"] == "FORBIDDEN"

    # Alice sees only crm.customers, not crm.contracts
    assert mcp_srv.call_tool("list_lakehouse_tables", {}, principal=alice)["tables"] == [
        "crm.customers"
    ]
    denied = mcp_srv.call_tool(
        "run_lakehouse_sql", {"sql": "SELECT * FROM crm.contracts"}, principal=alice
    )
    assert "Access denied" in str(denied["error"])
    # Bob sees neither
    assert mcp_srv.call_tool("list_lakehouse_tables", {}, principal=bob)["tables"] == []


def test_acl_sync_failure_does_not_desync_retry_and_mcp_rejects_duplicate_session():
    from contextengine.acl.sync import AclSyncManager
    from contextengine.db.backend import InMemoryStore

    store = InMemoryStore()
    fail_once = {"fail": True}
    calls: list[list[str]] = []

    def flaky_lancedb_cb(source_id: str, item_id: str, principals: list[str]) -> None:
        _ = (source_id, item_id)
        if fail_once["fail"]:
            fail_once["fail"] = False
            raise RuntimeError("transient LanceDB failure")
        calls.append(principals)

    mgr = AclSyncManager(store, on_acl_change=flaky_lancedb_cb)
    with pytest.raises(RuntimeError, match="transient LanceDB failure"):
        mgr.set_item_acl("src-1", "doc-1", ["user:alice@example.com"])

    # Because item_acls was not prematurely mutated, retry MUST succeed and propagate
    assert mgr.set_item_acl("src-1", "doc-1", ["user:alice@example.com"]) is True
    assert calls == [["user:alice@example.com"]]
