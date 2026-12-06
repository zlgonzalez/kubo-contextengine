"""Parameterized Apache AGE Cypher helper and dynamic label provisioning."""

from __future__ import annotations

import hashlib
import json
import re
import threading
from typing import Any

VALID_LABEL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
VALID_GRAPH_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


def validate_identifier(value: str, pattern: re.Pattern[str] = VALID_LABEL_RE, kind: str = "label") -> str:
    """Strictly validate Cypher/AGE identifiers before interpolating into DDL or MATCH clauses."""
    if not pattern.match(value):
        raise ValueError(f"Invalid AGE {kind} identifier: {value!r}")
    return value


def build_cypher_sql(
    graph_name: str,
    cypher_query: str,
    return_columns: list[str],
    has_params: bool = True,
) -> str:
    """Build a parameterized PostgreSQL SQL wrapper around ag_catalog.cypher(...).

    Rejects dollar-quote delimiters to prevent breaking out of the AGE literal.
    Values are ALWAYS passed via `%s::agtype`.
    """
    validate_identifier(graph_name, VALID_GRAPH_RE, kind="graph")
    if "$$" in cypher_query or "$cypher$" in cypher_query:
        raise ValueError("Dollar-quote delimiters are forbidden in Cypher templates")
    if not return_columns:
        raise ValueError("return_columns must not be empty")
    cols_sql = ", ".join(
        f"{validate_identifier(c, VALID_LABEL_RE, 'column')} agtype" for c in return_columns
    )
    if has_params:
        return (
            f"SELECT * FROM ag_catalog.cypher('{graph_name}', $cypher$ {cypher_query} $cypher$, %s::agtype) "
            f"AS ({cols_sql})"
        )
    return (
        f"SELECT * FROM ag_catalog.cypher('{graph_name}', $cypher$ {cypher_query} $cypher$) "
        f"AS ({cols_sql})"
    )


class AgeGraphClient:
    """Safe, parameterized Apache AGE execution helper.

    Relies on `shared_preload_libraries = 'age'` so non-superuser roles (such as
    `context_engine_ro`) never execute superuser-only `LOAD 'age'`.
    """

    def __init__(self, graph_name: str = "context_graph") -> None:
        self.graph_name = validate_identifier(graph_name, VALID_GRAPH_RE, kind="graph")
        self._label_lock = threading.Lock()
        self._ensured_vlabels: set[str] = set()
        self._ensured_elabels: set[str] = set()

    def cached_vlabels(self) -> set[str]:
        with self._label_lock:
            return set(self._ensured_vlabels)

    def cached_elabels(self) -> set[str]:
        with self._label_lock:
            return set(self._ensured_elabels)

    @staticmethod
    def _safe_index_name(graph_name: str, label: str, suffix: str) -> str:
        raw = f"idx_{graph_name}_{label.lower()}_{suffix}"
        if len(raw) <= 63:
            return raw
        digest = hashlib.sha256(f"{graph_name}:{label}:{suffix}".encode()).hexdigest()[:8]
        return f"{raw[:54]}_{digest}"

    def prepare_session(self, cursor: Any) -> None:
        """Set transaction-local search_path (no pooled-session pollution, no superuser LOAD)."""
        cursor.execute('SET LOCAL search_path = ag_catalog, "$user", public')

    def mark_ensured(
        self, *, vlabels: set[str] | None = None, elabels: set[str] | None = None
    ) -> None:
        """Record labels in cache ONLY after the enclosing DDL transaction commits (SYS-02)."""
        with self._label_lock:
            if vlabels:
                self._ensured_vlabels.update(vlabels)
            if elabels:
                self._ensured_elabels.update(elabels)

    def ensure_vlabel(self, cursor: Any, label: str, *, update_cache: bool = True) -> None:
        safe_label = validate_identifier(label, VALID_LABEL_RE, kind="vertex label")
        with self._label_lock:
            if safe_label in self._ensured_vlabels:
                return
        self.prepare_session(cursor)
        cursor.execute(
            """
            SELECT 1
            FROM ag_catalog.ag_label l
            JOIN ag_catalog.ag_graph g ON l.graph = g.graphid
            WHERE g.name = %s AND l.name = %s AND l.kind = 'v'
            """,
            (self.graph_name, safe_label),
        )
        if cursor.fetchone() is None:
            try:
                with cursor.connection.transaction():
                    cursor.execute("SELECT ag_catalog.create_vlabel(%s, %s)", (self.graph_name, safe_label))
            except Exception as exc:
                sqlstate = getattr(exc, "sqlstate", None)
                if sqlstate not in {"42P07", "23505", "42710"} and "already exists" not in str(exc).lower():
                    raise
        idx_name = self._safe_index_name(self.graph_name, safe_label, "node_id")
        try:
            with cursor.connection.transaction():
                cursor.execute(
                    f'CREATE INDEX IF NOT EXISTS "{idx_name}" '
                    f'ON "{self.graph_name}"."{safe_label}" '
                    "USING BTREE (ag_catalog.agtype_access_operator(VARIADIC ARRAY[properties, '\"node_id\"'::agtype]))"
                )
        except Exception as exc:
            sqlstate = getattr(exc, "sqlstate", None)
            if sqlstate not in {"42P07", "23505", "42710", "42P01", "42883"}:
                raise
        if update_cache:
            with self._label_lock:
                self._ensured_vlabels.add(safe_label)

    def ensure_elabel(self, cursor: Any, label: str, *, update_cache: bool = True) -> None:
        safe_label = validate_identifier(label, VALID_LABEL_RE, kind="edge label")
        with self._label_lock:
            if safe_label in self._ensured_elabels:
                return
        self.prepare_session(cursor)
        cursor.execute(
            """
            SELECT 1
            FROM ag_catalog.ag_label l
            JOIN ag_catalog.ag_graph g ON l.graph = g.graphid
            WHERE g.name = %s AND l.name = %s AND l.kind = 'e'
            """,
            (self.graph_name, safe_label),
        )
        if cursor.fetchone() is None:
            try:
                with cursor.connection.transaction():
                    cursor.execute("SELECT ag_catalog.create_elabel(%s, %s)", (self.graph_name, safe_label))
            except Exception as exc:
                sqlstate = getattr(exc, "sqlstate", None)
                if sqlstate not in {"42P07", "23505", "42710"} and "already exists" not in str(exc).lower():
                    raise
        idx_name = self._safe_index_name(self.graph_name, safe_label, "edge_id")
        try:
            with cursor.connection.transaction():
                cursor.execute(
                    f'CREATE INDEX IF NOT EXISTS "{idx_name}" '
                    f'ON "{self.graph_name}"."{safe_label}" '
                    "USING BTREE (ag_catalog.agtype_access_operator(VARIADIC ARRAY[properties, '\"edge_id\"'::agtype]))"
                )
        except Exception as exc:
            sqlstate = getattr(exc, "sqlstate", None)
            if sqlstate not in {"42P07", "23505", "42710", "42P01", "42883"}:
                raise
        if update_cache:
            with self._label_lock:
                self._ensured_elabels.add(safe_label)

    def execute_cypher(
        self,
        cursor: Any,
        cypher_query: str,
        params: dict[str, Any] | None = None,
        return_columns: list[str] | None = None,
    ) -> list[tuple[Any, ...]]:
        self.prepare_session(cursor)
        cols = return_columns or ["result"]
        sql = build_cypher_sql(self.graph_name, cypher_query, cols, has_params=params is not None)
        if params is not None:
            cursor.execute(sql, (json.dumps(params),))
        else:
            cursor.execute(sql)
        return list(cursor.fetchall())
