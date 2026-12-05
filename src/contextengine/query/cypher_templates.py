"""Read-only parameterized Cypher/SQL query templates and strict raw-query validator (FR-043)."""

from __future__ import annotations

import re

ALLOWED_TEMPLATES = frozenset(
    {"count_by", "filter_entities", "top_connected", "relationship_breakdown"}
)

FORBIDDEN_KEYWORDS_RE = re.compile(
    r"\b("
    r"CREATE|MERGE|SET|RESET|SHOW|EXPLAIN|VALUES|TABLE|DELETE|DETACH|REMOVE|DROP|ALTER|INSERT|UPDATE|TRUNCATE|"
    r"GRANT|REVOKE|COPY|CALL|LOAD|DO|EXECUTE|PREPARE|DEALLOCATE|"
    r"set_config|current_setting|set_request_principals|resolve_user_principals|current_principals|acl|"
    r"pg_sleep|pg_read_file|pg_read_binary_file|pg_ls_dir|pg_stat_file|pg_stat_activity|"
    r"pg_terminate_backend|pg_cancel_backend|pg_advisory_lock|pg_advisory_xact_lock|"
    r"lo_import|lo_export|dblink|dblink_exec|generate_series|ag_catalog|information_schema|pg_catalog"
    r")\b",
    re.IGNORECASE,
)

FORBIDDEN_SYNTAX_RE = re.compile(r"(;|--|\*/|/\*|//|\$[a-zA-Z0-9_]*\$|\bLIMIT\s+ALL\b|\bFETCH\s+FIRST\b)", re.IGNORECASE)
LIMIT_RE = re.compile(r"\bLIMIT\s+(\d+)\b", re.IGNORECASE)


class RawQueryValidationError(ValueError):
    """Raised when an operator-enabled raw query violates read-only or bounding rules."""


def validate_readonly_raw_query(query: str, *, max_limit: int = 200) -> str:
    """Validate an optional raw read-only query: single statement, no write/GUC/catalog ops, single bounded LIMIT."""
    stripped = query.strip()
    if not stripped:
        raise RawQueryValidationError("Query must not be empty")
    if FORBIDDEN_SYNTAX_RE.search(stripped):
        raise RawQueryValidationError(
            "Forbidden syntax in raw query (comments, semicolons, dollar-quotes, LIMIT ALL, or FETCH FIRST)"
        )
    if FORBIDDEN_KEYWORDS_RE.search(stripped):
        raise RawQueryValidationError(
            "Forbidden write, GUC-mutation, catalog, or administrative operation in read-only query"
        )
    limits = LIMIT_RE.findall(stripped)
    if len(limits) != 1:
        raise RawQueryValidationError("Raw read-only queries must include exactly one explicit numeric LIMIT clause")
    limit_val = int(limits[0])
    if limit_val <= 0 or limit_val > max_limit:
        raise RawQueryValidationError(f"LIMIT {limit_val} exceeds hard cap {max_limit}")
    return stripped
