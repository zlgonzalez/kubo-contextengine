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
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from contextengine.db.age import VALID_LABEL_RE, AgeGraphClient, validate_identifier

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

    def persist_graph_batch(
        self,
        *,
        vertices: Sequence[dict[str, Any]] = (),
        aliases: Sequence[dict[str, Any]] = (),
        edges: Sequence[dict[str, Any]] = (),
        mentions: Sequence[dict[str, Any]] = (),
        deleted_mentions: Sequence[str] = (),
        deleted_aliases: Sequence[tuple[str, str]] = (),
        deleted_edges: Sequence[str] = (),
        deleted_nodes: Sequence[str] = (),
    ) -> None:
        """No-op persistence hook for interface parity with PostgresBackedStore."""

    def persist_vertex(self, v: dict[str, Any]) -> None:
        """No-op persistence hook for interface parity with PostgresBackedStore."""

    def persist_edge(self, e: dict[str, Any]) -> None:
        """No-op persistence hook for interface parity with PostgresBackedStore."""

    def persist_alias(self, a: dict[str, Any]) -> None:
        """No-op persistence hook for interface parity with PostgresBackedStore."""

    def persist_mention(self, m: dict[str, Any]) -> None:
        """No-op persistence hook for interface parity with PostgresBackedStore."""

    def persist_item_acl(
        self, source_id: str, source_item_id: str, allowed_principals: Sequence[str]
    ) -> None:
        """No-op ACL persistence hook for interface parity with PostgresBackedStore."""

    def close(self) -> None:
        """No-op close hook for interface parity with PostgresBackedStore."""


class PostgresBackedStore(InMemoryStore):
    """InMemoryStore hydrated from and persisted to PostgreSQL 16 + Apache AGE."""

    def __init__(
        self,
        db: PostgresDatabase,
        *,
        readonly: bool = False,
        age_client: AgeGraphClient | None = None,
    ) -> None:
        super().__init__()
        self.db = db
        self.readonly = readonly
        graph_name = getattr(getattr(db, "settings", None), "age_graph_name", "context_graph")
        self.age_client = age_client or AgeGraphClient(graph_name)

    def load_from_postgres(self, *, principals: list[str] | None = None) -> None:
        """Hydrate registry and graph_mirror state under REPEATABLE READ outside self.lock, then swap atomically."""
        if self.readonly:
            with self.db.ro_connection(principals=principals, repeatable_read=True) as conn, conn.cursor() as cur:
                entity_types, relationship_types, sources, mappings, vertices, identity_clusters, edges, aliases, mentions = (
                    self._fetch_all_from_cursor(cur)
                )
        else:
            with self.db.rw_connection() as conn, conn.transaction(), conn.cursor() as cur:
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                entity_types, relationship_types, sources, mappings, vertices, identity_clusters, edges, aliases, mentions = (
                    self._fetch_all_from_cursor(cur)
                )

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
            self.mentions = mentions
            self.age_vlabels.update(v["entity_type"] for v in vertices.values())
            self.age_elabels.update(e["edge_type"] for e in edges.values())

    def _fetch_all_from_cursor(self, cur: Any) -> tuple[Any, ...]:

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
                "origin, mapping_id::text, mapping_version, extraction_version, properties, property_provenance, "
                "allowed_principals, cluster_id, source_modified_at::text, updated_at::text FROM graph_mirror.vertex"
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
                    "mapping_version": r[9],
                    "extraction_version": r[10],
                    "properties": r[11] or {},
                    "property_provenance": r[12] or {},
                    "allowed_principals": list(r[13] or []),
                    "cluster_id": r[14] or r[0],
                    "source_modified_at": r[15],
                    "updated_at": r[16],
                }
                identity_clusters[r[0]] = r[14] or r[0]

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

            cur.execute(
                "SELECT mention_id::text, chunk_id, source_id::text, source_item_id, entity_type, surface_text, "
                "span_start, span_end, extracted_attributes, extraction_confidence, "
                "linked_node_id, link_score, link_status, decision_id::text, "
                "extraction_version, created_at::text, COALESCE(allowed_principals, '{}'::text[]) "
                "FROM extraction.mention"
            )
            mentions = {
                r[0]: {
                    "mention_id": r[0],
                    "chunk_id": r[1],
                    "source_id": r[2],
                    "source_item_id": r[3],
                    "entity_type": r[4],
                    "surface_text": r[5],
                    "span_start": r[6],
                    "span_end": r[7],
                    "extracted_attributes": r[8] or {},
                    "extraction_confidence": r[9],
                    "linked_node_id": r[10],
                    "link_score": r[11],
                    "link_status": r[12],
                    "decision_id": r[13],
                    "extraction_version": r[14],
                    "created_at": r[15],
                    "allowed_principals": list(r[16] or []),
                }
                for r in cur.fetchall()
            }
            return (
                entity_types,
                relationship_types,
                sources,
                mappings,
                vertices,
                identity_clusters,
                edges,
                aliases,
                mentions,
            )

    def snapshot_for_principals(self, principals: Sequence[str]) -> InMemoryStore:
        """Hydrate an isolated per-request InMemoryStore snapshot under PostgreSQL FORCE RLS (BLAST-01)."""
        loader = PostgresBackedStore(self.db, readonly=True, age_client=self.age_client)
        loader.load_from_postgres(principals=list(principals))
        snap = InMemoryStore(
            entity_types=loader.entity_types,
            relationship_types=loader.relationship_types,
            sources=loader.sources,
            vertices=loader.vertices,
            edges=loader.edges,
            aliases=loader.aliases,
            identity_clusters=loader.identity_clusters,
            mentions=loader.mentions,
            age_vlabels=set(loader.age_vlabels),
            age_elabels=set(loader.age_elabels),
        )
        return snap

    def persist_item_acl(
        self, source_id: str, source_item_id: str, allowed_principals: Sequence[str]
    ) -> None:
        """Atomically persist item ACL and propagate allowed_principals across PostgreSQL tables."""
        if self.readonly:
            raise RuntimeError("Cannot persist item ACL on read-only PostgresBackedStore")
        norm = sorted({p.strip().lower() for p in allowed_principals if p.strip()})
        with self.db.rw_connection() as conn, conn.transaction(), conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO acl.item_acl (source_id, source_item_id, allowed_principals, synced_at)
                VALUES (%s::uuid, %s, %s, NOW())
                ON CONFLICT (source_id, source_item_id) DO UPDATE SET
                    allowed_principals = EXCLUDED.allowed_principals,
                    synced_at = NOW()
                """,
                (source_id, source_item_id, norm),
            )
            cur.execute(
                """
                UPDATE graph_mirror.vertex
                   SET allowed_principals = %s, updated_at = NOW()
                 WHERE source_id = %s::uuid AND source_item_id = %s
                """,
                (norm, source_id, source_item_id),
            )
            cur.execute(
                """
                UPDATE graph_mirror.edge
                   SET allowed_principals = %s, updated_at = NOW()
                 WHERE source_id = %s::uuid AND source_item_id = %s
                """,
                (norm, source_id, source_item_id),
            )
            cur.execute(
                """
                UPDATE graph_mirror.alias
                   SET allowed_principals = %s
                 WHERE source_id = %s::uuid AND source_item_id = %s
                """,
                (norm, source_id, source_item_id),
            )
            cur.execute(
                """
                UPDATE extraction.mention
                   SET allowed_principals = %s
                 WHERE source_id = %s::uuid AND source_item_id = %s
                """,
                (norm, source_id, source_item_id),
            )
            # Recompute incident SAME_AS / POSSIBLE_SAME_AS edges as strict endpoint intersection (SEC-03)
            cur.execute(
                """
                UPDATE graph_mirror.edge e
                   SET allowed_principals = ARRAY(
                           SELECT unnest(vf.allowed_principals)
                           INTERSECT
                           SELECT unnest(vt.allowed_principals)
                       ),
                       updated_at = NOW()
                  FROM graph_mirror.vertex vf, graph_mirror.vertex vt
                 WHERE e.edge_type IN ('SAME_AS', 'POSSIBLE_SAME_AS')
                   AND vf.node_id = e.from_node_id
                   AND vt.node_id = e.to_node_id
                   AND (
                       (vf.source_id = %s::uuid AND vf.source_item_id = %s)
                       OR (vt.source_id = %s::uuid AND vt.source_item_id = %s)
                   )
                """,
                (source_id, source_item_id, source_id, source_item_id),
            )

    def persist_graph_batch(
        self,
        *,
        vertices: Sequence[dict[str, Any]] = (),
        aliases: Sequence[dict[str, Any]] = (),
        edges: Sequence[dict[str, Any]] = (),
        mentions: Sequence[dict[str, Any]] = (),
        deleted_mentions: Sequence[str] = (),
        deleted_aliases: Sequence[tuple[str, str]] = (),
        deleted_edges: Sequence[str] = (),
        deleted_nodes: Sequence[str] = (),
    ) -> None:
        """Persist vertices, aliases, edges, mentions, and deletes atomically to PostgreSQL + Apache AGE."""
        if self.readonly:
            raise RuntimeError("Cannot persist graph changes on read-only PostgresBackedStore")
        if not (
            vertices
            or aliases
            or edges
            or mentions
            or deleted_mentions
            or deleted_aliases
            or deleted_edges
            or deleted_nodes
        ):
            return

        # 1. Pre-provision unseen AGE labels & functional indexes OUTSIDE the DML transaction (SYS-C3/DBA-02)
        unseen_v = {
            validate_identifier(v["entity_type"], VALID_LABEL_RE, kind="vertex label")
            for v in vertices
        } - self.age_client.cached_vlabels()
        unseen_e = {
            validate_identifier(e["edge_type"], VALID_LABEL_RE, kind="edge label")
            for e in edges
        } - self.age_client.cached_elabels()
        if unseen_v or unseen_e:
            with self.db.rw_connection() as ddl_conn, ddl_conn.transaction(), ddl_conn.cursor() as ddl_cur:
                for lbl in sorted(unseen_v):
                    self.age_client.ensure_vlabel(ddl_cur, lbl, update_cache=False)
                for lbl in sorted(unseen_e):
                    self.age_client.ensure_elabel(ddl_cur, lbl, update_cache=False)
            self.age_client.mark_ensured(vlabels=unseen_v, elabels=unseen_e)

        with self.lock:
            node_labels: dict[str, str] = {
                nid: v["entity_type"] for nid, v in self.vertices.items()
            }
        for v in vertices:
            node_labels[v["node_id"]] = v["entity_type"]

        with self.db.rw_connection() as conn, conn.transaction(), conn.cursor() as cur:
            for v in vertices:
                cluster_id = v.get("cluster_id", v["node_id"])
                cur.execute(
                    """
                    INSERT INTO graph_mirror.vertex (
                        node_id, entity_type, label, normalized_key, source_system, source_id,
                        source_item_id, origin, mapping_id, mapping_version, extraction_version,
                        properties, property_provenance, allowed_principals, cluster_id,
                        source_modified_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s::uuid, %s, %s, %s::uuid, %s, %s,
                        %s::jsonb, %s::jsonb, %s, %s, %s::timestamptz
                    )
                    ON CONFLICT (node_id) DO UPDATE SET
                        label = EXCLUDED.label,
                        properties = EXCLUDED.properties,
                        property_provenance = EXCLUDED.property_provenance,
                        allowed_principals = EXCLUDED.allowed_principals,
                        cluster_id = EXCLUDED.cluster_id,
                        extraction_version = COALESCE(
                            EXCLUDED.extraction_version, graph_mirror.vertex.extraction_version
                        ),
                        source_modified_at = COALESCE(
                            EXCLUDED.source_modified_at, graph_mirror.vertex.source_modified_at
                        ),
                        updated_at = NOW()
                    """,
                    (
                        v["node_id"],
                        v["entity_type"],
                        v["label"],
                        v.get("normalized_key"),
                        v["source_system"],
                        v.get("source_id") or None,
                        v["source_item_id"],
                        v["origin"],
                        v.get("mapping_id") or None,
                        v.get("mapping_version"),
                        v.get("extraction_version"),
                        json.dumps(v.get("properties", {})),
                        json.dumps(v.get("property_provenance", {})),
                        list(v.get("allowed_principals", [])),
                        cluster_id,
                        v.get("source_modified_at") or None,
                    ),
                )
                cur.execute(
                    """
                    INSERT INTO graph_mirror.identity_cluster (node_id, cluster_id)
                    VALUES (%s, %s)
                    ON CONFLICT (node_id) DO UPDATE SET
                        cluster_id = EXCLUDED.cluster_id,
                        updated_at = NOW()
                    """,
                    (v["node_id"], cluster_id),
                )
                safe_label = validate_identifier(v["entity_type"], VALID_LABEL_RE, kind="vertex label")
                self.age_client.execute_cypher(
                    cur,
                    f"MERGE (n:{safe_label} {{node_id: $node_id}}) "
                    "SET n.label = $label, n.origin = $origin, n.cluster_id = $cluster_id "
                    "RETURN n",
                    params={
                        "node_id": v["node_id"],
                        "label": v["label"],
                        "origin": v["origin"],
                        "cluster_id": cluster_id,
                    },
                    return_columns=["n"],
                )

            for a in aliases:
                cur.execute(
                    """
                    INSERT INTO graph_mirror.alias (
                        node_id, entity_type, alias, normalized_alias, source,
                        source_id, source_item_id, confidence, allowed_principals
                    ) VALUES (%s, %s, %s, %s, %s, %s::uuid, %s, %s, %s)
                    ON CONFLICT (node_id, normalized_alias) DO UPDATE SET
                        alias = EXCLUDED.alias,
                        confidence = COALESCE(EXCLUDED.confidence, graph_mirror.alias.confidence),
                        allowed_principals = EXCLUDED.allowed_principals
                    """,
                    (
                        a["node_id"],
                        a["entity_type"],
                        a["alias"],
                        a["normalized_alias"],
                        a["source"],
                        a.get("source_id") or None,
                        a.get("source_item_id"),
                        a.get("confidence"),
                        list(a.get("allowed_principals", [])),
                    ),
                )

            for e in edges:
                cur.execute(
                    """
                    INSERT INTO graph_mirror.edge (
                        edge_id, edge_type, from_node_id, to_node_id, origin,
                        source_id, source_item_id, mapping_id, mapping_version,
                        extraction_version, decision_id, confidence, properties,
                        allowed_principals
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s::uuid, %s, %s::uuid, %s, %s, %s::uuid,
                        %s, %s::jsonb, %s
                    )
                    ON CONFLICT (edge_id) DO UPDATE SET
                        properties = EXCLUDED.properties,
                        confidence = EXCLUDED.confidence,
                        allowed_principals = EXCLUDED.allowed_principals,
                        updated_at = NOW()
                    """,
                    (
                        e["edge_id"],
                        e["edge_type"],
                        e["from_node_id"],
                        e["to_node_id"],
                        e["origin"],
                        e.get("source_id") or None,
                        e.get("source_item_id"),
                        e.get("mapping_id") or None,
                        e.get("mapping_version"),
                        e.get("extraction_version"),
                        e.get("decision_id") or None,
                        e.get("confidence", 1.0),
                        json.dumps(e.get("properties", {})),
                        list(e.get("allowed_principals", [])),
                    ),
                )
                safe_elabel = validate_identifier(e["edge_type"], VALID_LABEL_RE, kind="edge label")
                from_label = node_labels.get(e["from_node_id"])
                to_label = node_labels.get(e["to_node_id"])
                from_pat = (
                    f"(a:{validate_identifier(from_label, VALID_LABEL_RE, kind='vertex label')} {{node_id: $from_id}})"
                    if from_label
                    else "(a {node_id: $from_id})"
                )
                to_pat = (
                    f"(b:{validate_identifier(to_label, VALID_LABEL_RE, kind='vertex label')} {{node_id: $to_id}})"
                    if to_label
                    else "(b {node_id: $to_id})"
                )
                self.age_client.execute_cypher(
                    cur,
                    f"MATCH {from_pat}, {to_pat} "
                    f"MERGE (a)-[r:{safe_elabel} {{edge_id: $edge_id}}]->(b) "
                    "SET r.origin = $origin RETURN r",
                    params={
                        "from_id": e["from_node_id"],
                        "to_id": e["to_node_id"],
                        "edge_id": e["edge_id"],
                        "origin": e["origin"],
                    },
                    return_columns=["r"],
                )

            for m in mentions:
                cur.execute(
                    """
                    INSERT INTO extraction.mention (
                        mention_id, chunk_id, source_id, source_item_id, entity_type, surface_text,
                        span_start, span_end, extracted_attributes, extraction_confidence,
                        linked_node_id, link_score, link_status, decision_id,
                        extraction_version, allowed_principals
                    ) VALUES (
                        %s::uuid, %s, %s::uuid, %s, %s, %s, %s, %s, %s::jsonb, %s,
                        %s, %s, %s, %s::uuid, %s, %s
                    )
                    ON CONFLICT (mention_id) DO UPDATE SET
                        source_id = COALESCE(EXCLUDED.source_id, extraction.mention.source_id),
                        extracted_attributes = EXCLUDED.extracted_attributes,
                        linked_node_id = EXCLUDED.linked_node_id,
                        link_score = EXCLUDED.link_score,
                        link_status = EXCLUDED.link_status,
                        decision_id = EXCLUDED.decision_id,
                        allowed_principals = EXCLUDED.allowed_principals
                    """,
                    (
                        m["mention_id"],
                        m["chunk_id"],
                        m.get("source_id") or None,
                        m["source_item_id"],
                        m["entity_type"],
                        m["surface_text"],
                        m["span_start"],
                        m["span_end"],
                        json.dumps(m.get("extracted_attributes", {})),
                        m["extraction_confidence"],
                        m.get("linked_node_id"),
                        m.get("link_score"),
                        m["link_status"],
                        m.get("decision_id") or None,
                        m["extraction_version"],
                        list(m.get("allowed_principals", [])),
                    ),
                )

            for mid in deleted_mentions:
                cur.execute("DELETE FROM extraction.mention WHERE mention_id = %s::uuid", (mid,))

            for node_id, norm_alias in deleted_aliases:
                cur.execute(
                    "DELETE FROM graph_mirror.alias WHERE node_id = %s AND normalized_alias = %s",
                    (node_id, norm_alias),
                )

            for eid in deleted_edges:
                cur.execute("DELETE FROM graph_mirror.edge WHERE edge_id = %s", (eid,))
                self.age_client.execute_cypher(
                    cur,
                    "MATCH ()-[r {edge_id: $edge_id}]-() DELETE r",
                    params={"edge_id": eid},
                    return_columns=["v"],
                )

            for nid in deleted_nodes:
                cur.execute("DELETE FROM graph_mirror.vertex WHERE node_id = %s", (nid,))
                self.age_client.execute_cypher(
                    cur,
                    "MATCH (n {node_id: $node_id}) DETACH DELETE n",
                    params={"node_id": nid},
                    return_columns=["v"],
                )

        with self.lock:
            self.age_vlabels.update(unseen_v)
            self.age_elabels.update(unseen_e)

    def persist_vertex(self, v: dict[str, Any]) -> None:
        self.persist_graph_batch(vertices=[v])

    def persist_edge(self, e: dict[str, Any]) -> None:
        self.persist_graph_batch(edges=[e])

    def persist_alias(self, a: dict[str, Any]) -> None:
        self.persist_graph_batch(aliases=[a])

    def persist_mention(self, m: dict[str, Any]) -> None:
        self.persist_graph_batch(mentions=[m])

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
            if readonly:
                # Verify RO connectivity without loading 0 rows under FORCE RLS; QueryService hydrates per request
                with db.ro_connection() as conn, conn.cursor() as cur:
                    cur.execute("SELECT 1")
            else:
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
