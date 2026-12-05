"""Standalone read-only Lakehouse SQL MCP server over Apache Iceberg (Lakekeeper).

Provides a separate MCP server (`kubo-lakehouse-sql`) so knowledge agents can pair
the Context Engine (graph + LanceDB unstructured passages) with live SQL queries
against unmapped relational columns in Lakekeeper Iceberg tables.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable
from typing import Any

import anyio
import pyarrow as pa
from pyiceberg.catalog import load_catalog

from contextengine.config import Settings

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_FORBIDDEN_SQL_RE = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|REPLACE|TRUNCATE|ATTACH|DETACH|PRAGMA|VACUUM|REINDEX|BEGIN|COMMIT|ROLLBACK)\b",
    re.IGNORECASE,
)


class SQLQueryError(ValueError):
    """Raised when a Lakehouse SQL query violates read-only or identifier guardrails."""


def validate_readonly_sql(sql: str) -> str:
    """Ensure SQL is a single read-only SELECT/WITH query with no DDL/DML/PRAGMA."""
    cleaned = sql.strip()
    if cleaned.endswith(";"):
        cleaned = cleaned[:-1].strip()
    if not cleaned:
        raise SQLQueryError("SQL query must not be empty")
    if ";" in cleaned:
        raise SQLQueryError("Multiple SQL statements are not allowed")
    upper = cleaned.upper()
    if not (upper.startswith("SELECT ") or upper.startswith("WITH ")):
        raise SQLQueryError("Only read-only SELECT / WITH queries are permitted")
    if _FORBIDDEN_SQL_RE.search(cleaned):
        raise SQLQueryError("Forbidden non-read-only SQL keyword detected")
    return cleaned


def _validate_table_identifier(table: str) -> tuple[str, str]:
    parts = table.strip().split(".")
    if len(parts) != 2 or not all(_IDENT_RE.match(p) for p in parts):
        raise SQLQueryError(f"Table name must be '<namespace>.<table>' with valid identifiers (got {table!r})")
    return parts[0], parts[1]


def _arrow_value_to_sqlite(val: Any) -> Any:
    if isinstance(val, bool):
        return int(val)
    if val is None or isinstance(val, (int, float, str, bytes)):
        return val
    return json.dumps(val, default=str)


class LakehouseSQLService:
    """Read-only SQL query service backed by Lakekeeper Apache Iceberg tables."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        catalog: Any | None = None,
        table_loader: Callable[[], dict[str, pa.Table]] | None = None,
        max_rows: int = 200,
    ) -> None:
        self.settings = settings or Settings()
        self._catalog = catalog
        self._table_loader = table_loader
        self.max_rows = max(1, min(max_rows, 500))

    def _get_catalog(self) -> Any:
        if self._catalog is None:
            s3_key = (
                self.settings.aws_access_key_id.get_secret_value()
                if self.settings.aws_access_key_id is not None
                else "minioadmin"
            )
            s3_secret = (
                self.settings.aws_secret_access_key.get_secret_value()
                if self.settings.aws_secret_access_key is not None
                else "minioadmin"
            )
            self._catalog = load_catalog(
                "lakehouse_sql_mcp",
                type="rest",
                uri=self.settings.lakekeeper_uri,
                warehouse=self.settings.lakekeeper_warehouse,
                **{
                    "s3.endpoint": self.settings.s3_endpoint,
                    "s3.region": self.settings.aws_region,
                    "s3.access-key-id": s3_key,
                    "s3.secret-access-key": s3_secret,
                    "s3.path-style-access": "true",
                },
            )
        return self._catalog

    def _load_all_tables(self) -> dict[str, pa.Table]:
        if self._table_loader is not None:
            return self._table_loader()
        catalog = self._get_catalog()
        tables: dict[str, pa.Table] = {}
        for ns_tuple in catalog.list_namespaces():
            ns = ".".join(ns_tuple) if isinstance(ns_tuple, tuple) else str(ns_tuple)
            if not _IDENT_RE.match(ns):
                continue
            for tbl_ident in catalog.list_tables(ns):
                tbl_name = tbl_ident[-1] if isinstance(tbl_ident, tuple) else str(tbl_ident)
                if not _IDENT_RE.match(tbl_name):
                    continue
                full_name = f"{ns}.{tbl_name}"
                tables[full_name] = catalog.load_table(full_name).scan().to_arrow()
        return tables

    def list_tables(self, namespace: str | None = None) -> dict[str, Any]:
        """List available Iceberg tables in Lakekeeper."""
        if self._table_loader is not None:
            names = sorted(self._table_loader().keys())
            if namespace:
                names = [n for n in names if n.startswith(f"{namespace}.")]
            return {"tables": names}

        catalog = self._get_catalog()
        namespaces = [(namespace,)] if namespace else list(catalog.list_namespaces())
        names = []
        for ns_tuple in namespaces:
            ns = ".".join(ns_tuple) if isinstance(ns_tuple, tuple) else str(ns_tuple)
            for tbl_ident in catalog.list_tables(ns):
                tbl_name = tbl_ident[-1] if isinstance(tbl_ident, tuple) else str(tbl_ident)
                names.append(f"{ns}.{tbl_name}")
        return {"tables": sorted(names)}

    def describe_table(self, table: str) -> dict[str, Any]:
        """Return schema (columns + types) for an Iceberg table."""
        ns, tbl_name = _validate_table_identifier(table)
        full_name = f"{ns}.{tbl_name}"
        if self._table_loader is not None:
            loaded = self._table_loader()
            if full_name not in loaded:
                raise SQLQueryError(f"Unknown table: {full_name!r}")
            arrow_tbl = loaded[full_name]
            cols = [{"name": field.name, "type": str(field.type)} for field in arrow_tbl.schema]
            return {"table": full_name, "columns": cols, "row_count": arrow_tbl.num_rows}

        catalog = self._get_catalog()
        iceberg_tbl = catalog.load_table(full_name)
        cols = [
            {"name": f.name, "type": str(f.field_type), "required": bool(f.required)}
            for f in iceberg_tbl.schema().fields
        ]
        return {"table": full_name, "columns": cols}

    def run_sql_query(self, sql: str, *, limit: int = 50) -> dict[str, Any]:
        """Execute a read-only SQL query across Lakekeeper Iceberg tables."""
        cleaned = validate_readonly_sql(sql)
        capped_limit = max(1, min(int(limit), self.max_rows))
        tables = self._load_all_tables()

        conn = sqlite3.connect(":memory:")
        try:
            attached: set[str] = set()
            for full_name, arrow_tbl in tables.items():
                ns, tbl_name = _validate_table_identifier(full_name)
                if ns not in attached:
                    conn.execute(f'ATTACH DATABASE ":memory:" AS "{ns}"')
                    attached.add(ns)
                col_names = [f.name for f in arrow_tbl.schema]
                cols_ddl = ", ".join(f'"{c}"' for c in col_names)
                conn.execute(f'CREATE TABLE "{ns}"."{tbl_name}" ({cols_ddl})')
                py_rows = arrow_tbl.to_pylist()
                if py_rows:
                    placeholders = ", ".join("?" for _ in col_names)
                    conn.executemany(
                        f'INSERT INTO "{ns}"."{tbl_name}" ({cols_ddl}) VALUES ({placeholders})',
                        [
                            tuple(_arrow_value_to_sqlite(row.get(c)) for c in col_names)
                            for row in py_rows
                        ],
                    )
            conn.commit()
            conn.execute("PRAGMA query_only = ON")

            cur = conn.execute(cleaned)
            columns = [desc[0] for desc in (cur.description or [])]
            fetched = cur.fetchmany(capped_limit + 1)
            truncated = len(fetched) > capped_limit
            rows = [dict(zip(columns, r, strict=False)) for r in fetched[:capped_limit]]
            return {
                "columns": columns,
                "rows": rows,
                "row_count": len(rows),
                "truncated": truncated,
                "tables_available": sorted(tables.keys()),
            }
        except sqlite3.Error as exc:
            raise SQLQueryError(f"SQL execution error: {exc}") from exc
        finally:
            conn.close()


class LakehouseSQLMCPServer:
    """Separate FastMCP server exposing read-only Lakehouse SQL tools."""

    def __init__(self, service: LakehouseSQLService) -> None:
        self.service = service

    def call_tool(self, tool_name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        args = arguments or {}
        try:
            if tool_name == "list_lakehouse_tables":
                return self.service.list_tables(namespace=args.get("namespace"))
            if tool_name == "describe_lakehouse_table":
                return self.service.describe_table(table=str(args["table"]))
            if tool_name == "run_lakehouse_sql":
                return self.service.run_sql_query(
                    sql=str(args["sql"]),
                    limit=int(args.get("limit", 50)),
                )
            return {"error": f"Unknown SQL MCP tool: {tool_name!r}"}
        except (SQLQueryError, KeyError, ValueError) as exc:
            return {"error": str(exc)}

    @staticmethod
    def openai_tool_schemas() -> list[dict[str, Any]]:
        """OpenAI-compatible tool definitions mirroring the FastMCP server tools."""
        return [
            {
                "type": "function",
                "function": {
                    "name": "list_lakehouse_tables",
                    "description": (
                        "List available Apache Iceberg relational tables in Lakekeeper "
                        "(use when you need unmapped relational columns not present in the graph)."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "namespace": {
                                "type": "string",
                                "description": "Optional Iceberg namespace filter, e.g. 'crm'.",
                            }
                        },
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "describe_lakehouse_table",
                    "description": (
                        "Inspect all columns and types of an Iceberg table (including columns "
                        "not mapped into the Context Engine graph)."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "table": {
                                "type": "string",
                                "description": "Fully qualified table name '<namespace>.<table>', e.g. 'crm.customers'.",
                            }
                        },
                        "required": ["table"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "run_lakehouse_sql",
                    "description": (
                        "Run a read-only SQL SELECT query against Lakekeeper Iceberg tables "
                        "(e.g. SELECT billing_address, payment_terms FROM crm.customers WHERE customer_id = 'c-100')."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "sql": {
                                "type": "string",
                                "description": "Single read-only SELECT or WITH SQL query.",
                            },
                            "limit": {
                                "type": "integer",
                                "description": "Max rows to return (default 50, max 200).",
                                "default": 50,
                            },
                        },
                        "required": ["sql"],
                    },
                },
            },
        ]

    def build_fastmcp(self) -> Any:
        from mcp.server.fastmcp import FastMCP

        mcp = FastMCP("kubo-lakehouse-sql")

        @mcp.tool()
        async def list_lakehouse_tables(namespace: str | None = None) -> dict[str, Any]:
            """List available Apache Iceberg relational tables in Lakekeeper."""
            return await anyio.to_thread.run_sync(
                lambda: self.call_tool("list_lakehouse_tables", {"namespace": namespace})
            )

        @mcp.tool()
        async def describe_lakehouse_table(table: str) -> dict[str, Any]:
            """Inspect all columns and types of an Iceberg table (including unmapped columns)."""
            return await anyio.to_thread.run_sync(
                lambda: self.call_tool("describe_lakehouse_table", {"table": table})
            )

        @mcp.tool()
        async def run_lakehouse_sql(sql: str, limit: int = 50) -> dict[str, Any]:
            """Execute a read-only SQL SELECT query against Lakekeeper Iceberg tables."""
            return await anyio.to_thread.run_sync(
                lambda: self.call_tool("run_lakehouse_sql", {"sql": sql, "limit": limit})
            )

        return mcp


def main() -> None:
    settings = Settings()
    service = LakehouseSQLService(settings)
    server = LakehouseSQLMCPServer(service).build_fastmcp()
    server.run()


if __name__ == "__main__":
    main()
