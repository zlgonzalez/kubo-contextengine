"""Ontology-generated parameterized graph query templates and read-only raw query validator."""

from __future__ import annotations

import re

WRITE_KEYWORDS_RE = re.compile(
    r"\b(CREATE|MERGE|SET|DELETE|DETACH|REMOVE|DROP|ALTER|INSERT|UPDATE|TRUNCATE|GRANT|REVOKE|COPY|CALL)\b",
    re.IGNORECASE,
)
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
    if ";" in stripped.rstrip(";"):
        raise RawQueryValidationError("Multiple SQL/Cypher statements are forbidden")
    stripped = stripped.rstrip(";").strip()

    if WRITE_KEYWORDS_RE.search(stripped):
        raise RawQueryValidationError("Write or DDL keywords are forbidden in read-only query mode")

    upper_start = stripped.upper()
    if not (upper_start.startswith("MATCH ") or upper_start.startswith("SELECT ")):
        raise RawQueryValidationError("Raw read-only queries must start with MATCH or SELECT")

    m = LIMIT_RE.search(stripped)
    if m is None:
        return f"{stripped} LIMIT {max_limit}"
    requested = int(m.group(1))
    if requested > max_limit:
        return LIMIT_RE.sub(f"LIMIT {max_limit}", stripped, count=1)
    return stripped
