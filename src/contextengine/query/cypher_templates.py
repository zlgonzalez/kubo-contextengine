"""Ontology-generated parameterized graph query templates and hardened read-only raw query validator."""

from __future__ import annotations

import re

FORBIDDEN_KEYWORDS_RE = re.compile(
    r"\b("
    r"CREATE|MERGE|SET|DELETE|DETACH|REMOVE|DROP|ALTER|INSERT|UPDATE|TRUNCATE|"
    r"GRANT|REVOKE|COPY|CALL|DO|EXECUTE|PREPARE|DEALLOCATE|VACUUM|ANALYZE|"
    r"LOCK|LISTEN|NOTIFY|LOAD|PG_SLEEP|PG_READ_FILE|PG_LS_DIR|PG_TERMINATE_BACKEND|"
    r"AG_CATALOG"
    r")\b",
    re.IGNORECASE,
)
COMMENT_OR_DOLLAR_RE = re.compile(r"(--|/\*|\*/|//|\$)")
LIMIT_RE = re.compile(r"\bLIMIT\s+(\d+)\b", re.IGNORECASE)

ALLOWED_TEMPLATES = frozenset(
    {"count_by", "filter_entities", "top_connected", "relationship_breakdown"}
)


class RawQueryValidationError(ValueError):
    """Raised when a raw Cypher/SQL query violates read-only or single-statement rules."""


def validate_readonly_raw_query(query: str, max_limit: int = 200) -> str:
    """Validate that a raw query is a single read-only SELECT/MATCH statement and enforce LIMIT."""
    stripped = query.strip()
    if not stripped:
        raise RawQueryValidationError("Query must not be empty")
    if COMMENT_OR_DOLLAR_RE.search(stripped):
        raise RawQueryValidationError("Comments and dollar-quote tokens are forbidden in raw queries")
    if ";" in stripped.rstrip(";"):
        raise RawQueryValidationError("Multiple SQL/Cypher statements are forbidden")
    stripped = stripped.rstrip(";").strip()

    if FORBIDDEN_KEYWORDS_RE.search(stripped):
        raise RawQueryValidationError("Write, DDL, or restricted function keywords are forbidden")

    upper_start = stripped.upper()
    if not (upper_start.startswith("MATCH ") or upper_start.startswith("SELECT ")):
        raise RawQueryValidationError("Raw read-only queries must start with MATCH or SELECT")

    matches = list(LIMIT_RE.finditer(stripped))
    if not matches:
        return f"{stripped} LIMIT {max_limit}"
    if len(matches) > 1:
        raise RawQueryValidationError("Multiple LIMIT clauses are not allowed")
    requested = int(matches[0].group(1))
    if requested > max_limit:
        return LIMIT_RE.sub(f"LIMIT {max_limit}", stripped, count=1)
    return stripped
