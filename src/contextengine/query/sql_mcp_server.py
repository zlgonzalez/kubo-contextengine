"""Standalone read-only Lakehouse SQL MCP server over Apache Iceberg (Lakekeeper).

Provides a separate MCP server (`kubo-lakehouse-sql`) so knowledge agents can pair
the Context Engine (graph + LanceDB unstructured passages) with live SQL queries
against unmapped relational columns in Lakekeeper Iceberg tables.

Security controls:
- Fail-closed S3/Lakekeeper credentials (no hardcoded defaults) with STS session token support.
- Strict read-only SQL validation + SQLite `set_authorizer` (SELECT/READ/FUNCTION only) +
  statement timeout via `set_progress_handler`.
- Strict identifier validation on namespaces, table names, and every Arrow/Iceberg column name
  before SQLite schema construction.
- Referenced-table-only loading (never scans unrelated tables in the catalog).
- Optional OIDC Bearer token verification, allowed-table / principal ACL checks, and audit logging.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import anyio
import pyarrow as pa
from pyiceberg.catalog import load_catalog

from contextengine.acl.auth import AuthError, OIDCVerifier, VerifiedPrincipal
from contextengine.config import Settings

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TABLE_REF_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\.([A-Za-z_][A-Za-z0-9_]*)\b")
_FORBIDDEN_SQL_RE = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|REPLACE|TRUNCATE|ATTACH|DETACH|PRAGMA|"
    r"VACUUM|REINDEX|BEGIN|COMMIT|ROLLBACK|RESET|SHOW|EXPLAIN|RECURSIVE)\b",
    re.IGNORECASE,
)
_ALLOWED_SQLITE_ACTIONS = frozenset(
    {
        sqlite3.SQLITE_SELECT,
        sqlite3.SQLITE_READ,
        sqlite3.SQLITE_FUNCTION,
    }
)


class SQLQueryError(ValueError):
    """Raised when a Lakehouse SQL query violates read-only, ACL, or identifier guardrails."""


def validate_readonly_sql(sql: str) -> str:
    """Ensure SQL is a single read-only SELECT/WITH query with no DDL/DML/PRAGMA/comments."""
    cleaned = sql.strip()
    if cleaned.endswith(";"):
        cleaned = cleaned[:-1].strip()
    if not cleaned:
        raise SQLQueryError("SQL query must not be empty")
    if ";" in cleaned or "--" in cleaned or "/*" in cleaned or "*/" in cleaned:
        raise SQLQueryError("Multiple SQL statements and SQL comments are not allowed")
    upper = cleaned.upper()
    if not (upper.startswith("SELECT ") or upper.startswith("WITH ")):
        raise SQLQueryError("Only read-only SELECT / WITH queries are permitted")
    if _FORBIDDEN_SQL_RE.search(cleaned):
        raise SQLQueryError("Forbidden non-read-only SQL keyword detected")
    return cleaned


def _validate_identifier(value: str, *, kind: str) -> str:
    cleaned = value.strip()
    if not _IDENT_RE.match(cleaned):
        raise SQLQueryError(f"Unsafe SQL {kind} identifier: {value!r}")
    return cleaned


def _validate_table_identifier(table: str) -> tuple[str, str]:
    parts = table.strip().split(".")
    if len(parts) != 2 or not all(_IDENT_RE.match(p) for p in parts):
        raise SQLQueryError(
            f"Table name must be '<namespace>.<table>' with valid identifiers (got {table!r})"
        )
    return parts[0], parts[1]


def _arrow_value_to_sqlite(val: Any) -> Any:
    if isinstance(val, bool):
        return int(val)
    if val is None or isinstance(val, (int, float, str, bytes)):
        return val
    return json.dumps(val, default=str)


_BLOCKED_SQLITE_FUNCS = frozenset(
    {"zeroblob", "randomblob", "load_extension", "sqlite_version", "sqlite_source_id"}
)


def _readonly_sqlite_authorizer(
    action: int,
    arg1: str | None,
    arg2: str | None,
    dbname: str | None,
    source: str | None,
) -> int:
    _ = (arg1, dbname, source)
    if action == sqlite3.SQLITE_FUNCTION and arg2 and arg2.lower() in _BLOCKED_SQLITE_FUNCS:
        return sqlite3.SQLITE_DENY
    if action in _ALLOWED_SQLITE_ACTIONS:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


class LakehouseSQLService:
    """Read-only SQL query service backed by Lakekeeper Apache Iceberg tables."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        catalog: Any | None = None,
        table_loader: Callable[[], dict[str, pa.Table]] | None = None,
        max_rows: int = 200,
        allowed_tables: set[str] | None = None,
        table_acls: dict[str, set[str]] | None = None,
        audit_callback: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.settings = settings or Settings()
        self._catalog = catalog
        self._catalog_lock = threading.Lock()
        self._table_loader = table_loader
        self.max_rows = max(1, min(max_rows, 500))
        self.allowed_tables = {t.strip() for t in allowed_tables} if allowed_tables is not None else None
        self.table_acls = (
            {t.strip(): {p.strip().lower() for p in ps} for t, ps in table_acls.items()}
            if table_acls is not None
            else None
        )
        self._audit_callback = audit_callback

    def _check_table_access(
        self, full_name: str, principal: VerifiedPrincipal | None
    ) -> None:
        if self.allowed_tables is not None and full_name not in self.allowed_tables:
            raise SQLQueryError(f"Access denied to table {full_name!r}")
        if self.table_acls is None:
            if self.settings.env.lower() != "dev":
                raise SQLQueryError(
                    "Lakehouse SQL table ACLs must be explicitly configured outside dev mode"
                )
            return
        if principal is None:
            raise SQLQueryError(f"Authentication required to access table {full_name!r}")
        allowed = self.table_acls.get(full_name, set())
        if not (allowed & set(principal.principals)):
            raise SQLQueryError(f"Access denied to table {full_name!r}")

    def _table_visible(self, full_name: str, principal: VerifiedPrincipal | None) -> bool:
        if self.allowed_tables is not None and full_name not in self.allowed_tables:
            return False
        if self.table_acls is None:
            return self.settings.env.lower() == "dev"
        if principal is None:
            return False
        allowed = self.table_acls.get(full_name, set())
        return bool(allowed & set(principal.principals))

    def _audit(
        self,
        principal: VerifiedPrincipal | None,
        tool_name: str,
        params: dict[str, Any],
        result_count: int,
        latency_ms: int,
        error_code: str | None = None,
    ) -> None:
        if self._audit_callback is None:
            return
        params_hash = hashlib.sha256(
            json.dumps(params, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()[:16]
        self._audit_callback(
            {
                "request_id": str(uuid.uuid4()),
                "principal": principal.user_id if principal is not None else "anonymous",
                "tool_name": tool_name,
                "params_hash": params_hash,
                "view_mode": "sql",
                "result_count": result_count,
                "latency_ms": latency_ms,
                "truncated": False,
                "error_code": error_code,
                "created_at": datetime.now(UTC).isoformat(),
            }
        )

    def _get_catalog(self) -> Any:
        with self._catalog_lock:
            if self._catalog is None:
                s3_key = (
                    self.settings.aws_access_key_id.get_secret_value()
                    if self.settings.aws_access_key_id is not None
                    else ""
                )
                s3_secret = (
                    self.settings.aws_secret_access_key.get_secret_value()
                    if self.settings.aws_secret_access_key is not None
                    else ""
                )
                if not s3_key or not s3_secret:
                    raise SQLQueryError(
                        "AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY must be configured for Lakehouse SQL"
                    )
                props: dict[str, str] = {
                    "s3.endpoint": self.settings.s3_endpoint,
                    "s3.region": self.settings.aws_region,
                    "s3.access-key-id": s3_key,
                    "s3.secret-access-key": s3_secret,
                    "s3.path-style-access": "true",
                }
                if self.settings.aws_session_token is not None:
                    tok = self.settings.aws_session_token.get_secret_value()
                    if tok:
                        props["s3.session-token"] = tok
                self._catalog = load_catalog(
                    "lakehouse_sql_mcp",
                    type="rest",
                    uri=self.settings.lakekeeper_uri,
                    warehouse=self.settings.lakekeeper_warehouse,
                    **props,
                )
            return self._catalog

    def _load_tables(
        self,
        referenced: set[str],
        principal: VerifiedPrincipal | None,
    ) -> dict[str, pa.Table]:
        if self._table_loader is not None:
            all_tables = self._table_loader()
            targets = [t for t in sorted(referenced) if t in all_tables] if referenced else []
            out: dict[str, pa.Table] = {}
            for full_name in targets:
                self._check_table_access(full_name, principal)
                out[full_name] = all_tables[full_name]
            return out

        catalog = self._get_catalog()
        tables: dict[str, pa.Table] = {}
        for full_name in sorted(referenced):
            self._check_table_access(full_name, principal)
            try:
                tables[full_name] = catalog.load_table(full_name).scan().to_arrow()
            except Exception as exc:
                raise SQLQueryError(f"Failed to load Iceberg table {full_name!r}: {exc}") from exc
        return tables

    def list_tables(
        self,
        namespace: str | None = None,
        *,
        principal: VerifiedPrincipal | None = None,
    ) -> dict[str, Any]:
        """List available Iceberg tables in Lakekeeper visible to the caller."""
        t0 = time.monotonic()
        clean_ns = _validate_identifier(namespace, kind="namespace") if namespace else None
        if self._table_loader is not None:
            names = sorted(self._table_loader().keys())
            if clean_ns:
                names = [n for n in names if n.startswith(f"{clean_ns}.")]
            visible = [n for n in names if self._table_visible(n, principal)]
            self._audit(principal, "list_lakehouse_tables", {"namespace": clean_ns}, len(visible), int((time.monotonic() - t0) * 1000))
            return {"tables": visible}

        catalog = self._get_catalog()
        namespaces = [(clean_ns,)] if clean_ns else list(catalog.list_namespaces())
        names = []
        for ns_tuple in namespaces:
            ns = ".".join(ns_tuple) if isinstance(ns_tuple, tuple) else str(ns_tuple)
            if not _IDENT_RE.match(ns):
                continue
            for tbl_ident in catalog.list_tables(ns):
                tbl_name = tbl_ident[-1] if isinstance(tbl_ident, tuple) else str(tbl_ident)
                if not _IDENT_RE.match(tbl_name):
                    continue
                full_name = f"{ns}.{tbl_name}"
                if self._table_visible(full_name, principal):
                    names.append(full_name)
        visible = sorted(names)
        self._audit(principal, "list_lakehouse_tables", {"namespace": clean_ns}, len(visible), int((time.monotonic() - t0) * 1000))
        return {"tables": visible}

    def describe_table(
        self,
        table: str,
        *,
        principal: VerifiedPrincipal | None = None,
    ) -> dict[str, Any]:
        """Return schema (columns + types) for an Iceberg table."""
        t0 = time.monotonic()
        ns, tbl_name = _validate_table_identifier(table)
        full_name = f"{ns}.{tbl_name}"
        self._check_table_access(full_name, principal)

        if self._table_loader is not None:
            loaded = self._table_loader()
            if full_name not in loaded:
                raise SQLQueryError(f"Unknown table: {full_name!r}")
            arrow_tbl = loaded[full_name]
            cols = [{"name": field.name, "type": str(field.type)} for field in arrow_tbl.schema]
            self._audit(principal, "describe_lakehouse_table", {"table": full_name}, len(cols), int((time.monotonic() - t0) * 1000))
            return {"table": full_name, "columns": cols, "row_count": arrow_tbl.num_rows}

        catalog = self._get_catalog()
        iceberg_tbl = catalog.load_table(full_name)
        cols = [
            {"name": f.name, "type": str(f.field_type), "required": bool(f.required)}
            for f in iceberg_tbl.schema().fields
        ]
        self._audit(principal, "describe_lakehouse_table", {"table": full_name}, len(cols), int((time.monotonic() - t0) * 1000))
        return {"table": full_name, "columns": cols}

    def run_sql_query(
        self,
        sql: str,
        *,
        limit: int = 50,
        principal: VerifiedPrincipal | None = None,
    ) -> dict[str, Any]:
        """Execute a bounded, read-only SQL query across referenced Lakekeeper Iceberg tables."""
        t0 = time.monotonic()
        cleaned = validate_readonly_sql(sql)
        capped_limit = max(1, min(int(limit), self.max_rows))
        referenced = {f"{ns}.{tbl}" for ns, tbl in _TABLE_REF_RE.findall(cleaned)}
        tables = self._load_tables(referenced, principal)

        conn = sqlite3.connect(":memory:")
        try:
            attached: set[str] = set()
            for full_name, arrow_tbl in tables.items():
                ns, tbl_name = _validate_table_identifier(full_name)
                if ns not in attached:
                    conn.execute(f'ATTACH DATABASE ":memory:" AS "{ns}"')
                    attached.add(ns)
                col_names = [_validate_identifier(f.name, kind="column") for f in arrow_tbl.schema]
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
            conn.set_authorizer(_readonly_sqlite_authorizer)
            deadline = time.monotonic() + (self.settings.query_statement_timeout_ms / 1000.0)
            conn.set_progress_handler(
                lambda: 1 if time.monotonic() > deadline else 0,
                10_000,
            )

            cur = conn.execute(cleaned)
            columns = [desc[0] for desc in (cur.description or [])]
            fetched = cur.fetchmany(capped_limit + 1)
            truncated = len(fetched) > capped_limit
            rows = [dict(zip(columns, r, strict=False)) for r in fetched[:capped_limit]]
            self._audit(
                principal,
                "run_lakehouse_sql",
                {"tables": sorted(tables.keys()), "limit": capped_limit},
                len(rows),
                int((time.monotonic() - t0) * 1000),
            )
            return {
                "columns": columns,
                "rows": rows,
                "row_count": len(rows),
                "truncated": truncated,
                "tables_queried": sorted(tables.keys()),
            }
        except sqlite3.OperationalError as exc:
            self._audit(
                principal,
                "run_lakehouse_sql",
                {"tables": sorted(tables.keys())},
                0,
                int((time.monotonic() - t0) * 1000),
                error_code="TIMEOUT" if "interrupted" in str(exc).lower() else "SQL_ERROR",
            )
            if "interrupted" in str(exc).lower():
                raise SQLQueryError("Lakehouse SQL query timed out") from exc
            raise SQLQueryError(f"SQL execution error: {exc}") from exc
        except sqlite3.Error as exc:
            self._audit(
                principal,
                "run_lakehouse_sql",
                {"tables": sorted(tables.keys())},
                0,
                int((time.monotonic() - t0) * 1000),
                error_code="SQL_ERROR",
            )
            raise SQLQueryError(f"SQL execution error: {exc}") from exc
        finally:
            conn.close()


class LakehouseSQLMCPServer:
    """Separate FastMCP server exposing read-only Lakehouse SQL tools with OIDC auth."""

    def __init__(
        self,
        service: LakehouseSQLService,
        *,
        verifier: OIDCVerifier | None = None,
        default_principal: VerifiedPrincipal | None = None,
        require_auth: bool = True,
    ) -> None:
        self.service = service
        self.verifier = verifier
        self.default_principal = default_principal
        self.require_auth = require_auth

    def _resolve_principal(
        self,
        *,
        principal: VerifiedPrincipal | None = None,
        bearer_token: str | None = None,
    ) -> VerifiedPrincipal | None:
        if principal is not None:
            return principal
        if bearer_token is not None:
            if self.verifier is None:
                raise AuthError("OIDC verifier is not configured")
            header = bearer_token if bearer_token.lower().startswith("bearer ") else f"Bearer {bearer_token}"
            return self.verifier.verify_bearer_header(header)
        env_token = os.environ.get("CONTEXTENGINE_AUTH_TOKEN")
        if env_token:
            if self.verifier is None:
                raise AuthError("OIDC verifier is not configured")
            header = env_token if env_token.lower().startswith("bearer ") else f"Bearer {env_token}"
            return self.verifier.verify_bearer_header(header)
        if self.default_principal is not None:
            return self.default_principal
        if self.require_auth:
            raise AuthError("Verified end-user principal is required for Lakehouse SQL MCP")
        return None

    def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        principal: VerifiedPrincipal | None = None,
        bearer_token: str | None = None,
    ) -> dict[str, Any]:
        args = {k: v for k, v in (arguments or {}).items() if not str(k).startswith("_") and k != "principal"}
        try:
            resolved = self._resolve_principal(principal=principal, bearer_token=bearer_token)
            if tool_name == "list_lakehouse_tables":
                return self.service.list_tables(
                    namespace=args.get("namespace"),
                    principal=resolved,
                )
            if tool_name == "describe_lakehouse_table":
                return self.service.describe_table(
                    table=str(args["table"]),
                    principal=resolved,
                )
            if tool_name == "run_lakehouse_sql":
                return self.service.run_sql_query(
                    sql=str(args["sql"]),
                    limit=int(args.get("limit", 50)),
                    principal=resolved,
                )
            return {"error": f"Unknown SQL MCP tool: {tool_name!r}"}
        except AuthError as exc:
            return {"error": {"code": "FORBIDDEN", "message": str(exc)}}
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
    verifier = OIDCVerifier(settings)
    service = LakehouseSQLService(settings)
    server = LakehouseSQLMCPServer(
        service,
        verifier=verifier,
        require_auth=settings.env.lower() != "dev",
    ).build_fastmcp()
    server.run()


if __name__ == "__main__":
    main()
