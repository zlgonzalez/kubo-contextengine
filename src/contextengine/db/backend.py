"""Storage backend mirroring data-model.md schemas with PostgreSQL 16 + Apache AGE persistence support.

`InMemoryStore` provides a thread-safe in-memory mirror for fast deterministic
unit/contract/integration/security tests and local dev mode. `PostgresBackedStore`
extends it with PostgreSQL persistence via `PostgresDatabase` (read-write for
ingestion/CLI and strictly read-only `context_engine_ro` for the query service).
"""

from __future__ import annotations

import json
import logging
import threading
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from contextengine.config import Settings
    from contextengine.db.postgres import PostgresDatabase

logger = logging.getLogger("contextengine.db.backend")


@dataclass
class InMemoryStore:
    """Thread-safe in-memory mirror of the PostgreSQL schemas defined in data-model.md."""

    lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    entity_types: list[dict[str, Any]] = field(default_factory=list)
    relationship_types: list[dict[str, Any]] = field(default_factory=list)
    sources: dict[str, dict[str, Any]] = field(default_factory=dict)
    mappings: list[dict[str, Any]] = field(default_factory=list)
    linkage_rulesets: list[dict[str, Any]] = field(default_factory=list)

    vertices: dict[str, dict[str, Any]] = field(default_factory=dict)
    edges: dict[str, dict[str, Any]] = field(default_factory=dict)
    aliases: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    identity_clusters: dict[str, str] = field(default_factory=dict)

    decisions: dict[str, dict[str, Any]] = field(default_factory=dict)
    review_queue: dict[str, dict[str, Any]] = field(default_factory=dict)

    chunk_cache: dict[tuple[str, str, str, str], dict[str, Any]] = field(default_factory=dict)
    mentions: dict[str, dict[str, Any]] = field(default_factory=dict)

    item_acls: dict[tuple[str, str], list[str]] = field(default_factory=dict)
    principal_groups: dict[str, set[str]] = field(default_factory=dict)

    audit_logs: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=10000))
    eval_question_sets: dict[str, dict[str, Any]] = field(default_factory=dict)
    eval_runs: dict[str, dict[str, Any]] = field(default_factory=dict)

    age_vlabels: set[str] = field(default_factory=lambda: {"Chunk"})
    age_elabels: set[str] = field(default_factory=lambda: {"MENTIONS", "SAME_AS", "POSSIBLE_SAME_AS"})

    def count_vertices(self, entity_type: str | None = None) -> int:
        with self.lock:
            if entity_type is None:
                return len(self.vertices)
            return sum(1 for v in self.vertices.values() if v["entity_type"] == entity_type)

    def find_vertex_by_key(self, entity_type: str, normalized_key: str) -> dict[str, Any] | None:
        key_lower = normalized_key.strip().lower()
        with self.lock:
            for v in self.vertices.values():
                if v["entity_type"] == entity_type and (v.get("normalized_key") or "").lower() == key_lower:
                    return v
        return None

    def close(self) -> None:
        """No-op close hook for interface parity with PostgresBackedStore."""


class PostgresBackedStore(InMemoryStore):
    """InMemoryStore hydrated from and persisted to PostgreSQL 16 + Apache AGE."""

    def __init__(self, db: PostgresDatabase, *, readonly: bool = False) -> None:
        super().__init__()
        self.db = db
        self.readonly = readonly

    def load_from_postgres(self, *, principals: list[str] | None = None) -> None:
        """Hydrate registry and graph_mirror state under REPEATABLE READ outside self.lock, then swap atomically."""
        if self.readonly:
            ctx = self.db.ro_connection(principals=principals, repeatable_read=True)
        else:
            ctx = self.db.rw_connection()
        with ctx as conn, conn.cursor() as cur:
            if not self.readonly:
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")

            cur.execute(
                "SELECT id::text, name, version, status, attributes, key_fields, aliases, "
                "extraction_guidance, examples, survivorship, created_at::text, created_by "
                "FROM registry.entity_type"
            )
            entity_types = [
                {
                    "id": r[0],
                    "name": r[1],
                    "version": r[2],
                    "status": r[3],
                    "attributes": r[4] or [],
                    "key_fields": r[5] or [],
                    "aliases": r[6] or [],
                    "extraction_guidance": r[7] or "",
                    "examples": r[8] or [],
                    "survivorship": r[9] or {},
                    "created_at": r[10],
                    "created_by": r[11],
                }
                for r in cur.fetchall()
            ]

            cur.execute(
                "SELECT id::text, name, version, status, from_types, to_types, attributes, "
                "extraction_guidance, created_at::text, created_by FROM registry.relationship_type"
            )
            relationship_types = [
                {
                    "id": r[0],
                    "name": r[1],
                    "version": r[2],
                    "status": r[3],
                    "from_types": r[4] or [],
                    "to_types": r[5] or [],
                    "attributes": r[6] or [],
                    "extraction_guidance": r[7] or "",
                    "created_at": r[8],
                    "created_by": r[9],
                }
                for r in cur.fetchall()
            ]

            if self.readonly:
                cur.execute(
                    "SELECT id::text, name, source_type, enabled, last_sync_at::text, last_sync_status "
                    "FROM registry.source"
                )
                sources = {
                    r[1]: {
                        "id": r[0],
                        "name": r[1],
                        "source_type": r[2],
                        "config": {},
                        "enabled": bool(r[3]),
                        "last_sync_at": r[4],
                        "last_sync_status": r[5],
                        "watermark": {},
                    }
                    for r in cur.fetchall()
                }
                mappings: list[dict[str, Any]] = []
            else:
                cur.execute(
                    "SELECT id::text, name, source_type, config, enabled, last_sync_at::text, "
                    "last_sync_status, watermark FROM registry.source"
                )
                sources = {
                    r[1]: {
                        "id": r[0],
                        "name": r[1],
                        "source_type": r[2],
                        "config": r[3] or {},
                        "enabled": bool(r[4]),
                        "last_sync_at": r[5],
                        "last_sync_status": r[6],
                        "watermark": r[7] or {},
                    }
                    for r in cur.fetchall()
                }
                cur.execute(
                    "SELECT id::text, name, version, status, source_id::text, spec, "
                    "created_at::text, created_by FROM registry.mapping"
                )
                mappings = [
                    {
                        "id": r[0],
                        "name": r[1],
                        "version": r[2],
                        "status": r[3],
                        "source_id": r[4],
                        "spec": r[5] or {},
                        "created_at": r[6],
                        "created_by": r[7],
                    }
                    for r in cur.fetchall()
                ]

            cur.execute(
                "SELECT node_id, entity_type, label, normalized_key, source_system, source_id::text, source_item_id, "
                "origin, mapping_id::text, extraction_version, properties, property_provenance, "
                "allowed_principals, cluster_id, updated_at::text FROM graph_mirror.vertex"
            )
            vertices: dict[str, dict[str, Any]] = {}
            identity_clusters: dict[str, str] = {}
            for r in cur.fetchall():
                vertices[r[0]] = {
                    "node_id": r[0],
                    "entity_type": r[1],
                    "label": r[2],
                    "normalized_key": r[3],
                    "source_system": r[4],
                    "source_id": r[5],
                    "source_item_id": r[6],
                    "origin": r[7],
                    "mapping_id": r[8],
                    "extraction_version": r[9],
                    "properties": r[10] or {},
                    "property_provenance": r[11] or {},
                    "allowed_principals": list(r[12] or []),
                    "cluster_id": r[13] or r[0],
                    "updated_at": r[14],
                }
                identity_clusters[r[0]] = r[13] or r[0]

            cur.execute(
                "SELECT edge_id, edge_type, from_node_id, to_node_id, origin, source_id::text, source_item_id, "
                "mapping_id::text, extraction_version, decision_id::text, confidence, properties, "
                "allowed_principals, updated_at::text FROM graph_mirror.edge"
            )
            edges = {
                r[0]: {
                    "edge_id": r[0],
                    "edge_type": r[1],
                    "from_node_id": r[2],
                    "to_node_id": r[3],
                    "origin": r[4],
                    "source_id": r[5],
                    "source_item_id": r[6],
                    "mapping_id": r[7],
                    "extraction_version": r[8],
                    "decision_id": r[9],
                    "confidence": r[10],
                    "properties": r[11] or {},
                    "allowed_principals": list(r[12] or []),
                    "updated_at": r[13],
                }
                for r in cur.fetchall()
            }

            cur.execute(
                "SELECT node_id, entity_type, alias, normalized_alias, source, "
                "source_id::text, source_item_id, confidence, COALESCE(allowed_principals, '{}'::text[]) "
                "FROM graph_mirror.alias"
            )
            aliases = {
                (r[0], r[3]): {
                    "node_id": r[0],
                    "entity_type": r[1],
                    "alias": r[2],
                    "normalized_alias": r[3],
                    "source": r[4],
                    "source_id": r[5],
                    "source_item_id": r[6],
                    "confidence": r[7],
                    "allowed_principals": list(r[8] or []),
                }
                for r in cur.fetchall()
            }

        with self.lock:
            self.entity_types = entity_types
            self.relationship_types = relationship_types
            self.sources = sources
            if not self.readonly:
                self.mappings = mappings
            self.vertices = vertices
            self.identity_clusters = identity_clusters
            self.edges = edges
            self.aliases = aliases

    def persist_vertex(self, v: dict[str, Any]) -> None:
        if self.readonly:
            raise RuntimeError("Cannot persist vertex on read-only PostgresBackedStore")
        with self.db.rw_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO graph_mirror.vertex (
                    node_id, entity_type, label, normalized_key, source_system, source_item_id,
                    origin, mapping_id, extraction_version, properties, property_provenance,
                    allowed_principals, cluster_id
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s::uuid, %s, %s::jsonb, %s::jsonb, %s, %s)
                ON CONFLICT (node_id) DO UPDATE SET
                    label = EXCLUDED.label,
                    properties = EXCLUDED.properties,
                    property_provenance = EXCLUDED.property_provenance,
                    allowed_principals = EXCLUDED.allowed_principals,
                    cluster_id = EXCLUDED.cluster_id,
                    updated_at = NOW()
                """,
                (
                    v["node_id"],
                    v["entity_type"],
                    v["label"],
                    v.get("normalized_key"),
                    v["source_system"],
                    v["source_item_id"],
                    v["origin"],
                    v.get("mapping_id"),
                    v.get("extraction_version"),
                    json.dumps(v.get("properties", {})),
                    json.dumps(v.get("property_provenance", {})),
                    list(v.get("allowed_principals", [])),
                    v.get("cluster_id", v["node_id"]),
                ),
            )
            conn.commit()

    def close(self) -> None:
        self.db.close()


def create_store(settings: Settings, *, readonly: bool = False) -> InMemoryStore:
    """Create a PostgreSQL-backed store when DSNs are configured; fail fast outside dev mode."""
    dsn = settings.pg_ro_dsn if readonly else settings.pg_rw_dsn
    if dsn is not None and dsn.get_secret_value():
        from contextengine.db.postgres import PostgresDatabase

        db = PostgresDatabase(settings)
        pg_store = PostgresBackedStore(db, readonly=readonly)
        try:
            pg_store.load_from_postgres()
            return pg_store
        except Exception as exc:
            db.close()
            if settings.env.lower() != "dev":
                raise RuntimeError(
                    f"Failed to initialize PostgreSQL-backed store in {settings.env!r} mode: {exc}"
                ) from exc
            logger.warning("PostgreSQL unavailable in dev mode (%s); falling back to InMemoryStore", exc)
        except BaseException:
            db.close()
            raise
    return InMemoryStore()
