"""Atomic Apache AGE + graph_mirror target exporter with idempotent upserts and tombstone pruning."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from contextengine.db.age import VALID_LABEL_RE, AgeGraphClient, validate_identifier
from contextengine.db.backend import InMemoryStore, PostgresBackedStore
from contextengine.mapping.engine import ProjectedEdge, ProjectedVertex


@dataclass
class WriteStats:
    vertices_written: int = 0
    edges_written: int = 0
    vertices_deleted: int = 0
    edges_deleted: int = 0


class AgeMirrorTarget:
    """Writes vertices, edges, and aliases atomically to graph_mirror and Apache AGE when PG is attached."""

    def __init__(
        self,
        store: InMemoryStore,
        age_client: AgeGraphClient | None = None,
        pg_db: Any = None,
    ) -> None:
        self.store = store
        self._pg_db = pg_db or (store.db if isinstance(store, PostgresBackedStore) else None)
        graph_name = getattr(getattr(self._pg_db, "settings", None), "age_graph_name", "context_graph")
        self.age_client = age_client or (
            store.age_client if isinstance(store, PostgresBackedStore) else AgeGraphClient(graph_name)
        )

    def _persist_to_pg_and_age(
        self,
        *,
        written_vertices: list[dict[str, Any]],
        written_aliases: list[dict[str, Any]],
        written_edges: list[dict[str, Any]],
        deleted_edges: list[str],
        deleted_nodes: list[str],
    ) -> None:
        """Persist vertices, edges, aliases, and deletes atomically to PostgreSQL graph_mirror + Apache AGE."""
        if isinstance(self.store, PostgresBackedStore) and self._pg_db is self.store.db:
            self.store.persist_graph_batch(
                vertices=written_vertices,
                aliases=written_aliases,
                edges=written_edges,
                deleted_edges=deleted_edges,
                deleted_nodes=deleted_nodes,
            )
            return
        if self._pg_db is None:
            return
        with self._pg_db.rw_connection() as conn, conn.transaction(), conn.cursor() as cur:
            for v in written_vertices:
                cur.execute(
                    """
                    INSERT INTO graph_mirror.vertex (
                        node_id, entity_type, label, normalized_key, source_system, source_id,
                        source_item_id, origin, mapping_id, extraction_version, properties,
                        property_provenance, allowed_principals, cluster_id
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s::uuid, %s, %s, %s::uuid, %s,
                        %s::jsonb, %s::jsonb, %s, %s
                    )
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
                        v.get("source_id"),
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
                safe_label = validate_identifier(v["entity_type"], VALID_LABEL_RE, kind="vertex label")
                self.age_client.ensure_vlabel(cur, safe_label)
                self.age_client.execute_cypher(
                    cur,
                    f"MERGE (n:{safe_label} {{node_id: $node_id}}) "
                    "SET n.label = $label, n.origin = $origin, n.cluster_id = $cluster_id "
                    "RETURN n",
                    params={
                        "node_id": v["node_id"],
                        "label": v["label"],
                        "origin": v["origin"],
                        "cluster_id": v.get("cluster_id", v["node_id"]),
                    },
                    return_columns=["n"],
                )

            for a in written_aliases:
                cur.execute(
                    """
                    INSERT INTO graph_mirror.alias (
                        node_id, entity_type, alias, normalized_alias, source,
                        source_id, source_item_id, allowed_principals
                    ) VALUES (%s, %s, %s, %s, %s, %s::uuid, %s, %s)
                    ON CONFLICT (node_id, normalized_alias) DO UPDATE SET
                        alias = EXCLUDED.alias,
                        allowed_principals = EXCLUDED.allowed_principals
                    """,
                    (
                        a["node_id"],
                        a["entity_type"],
                        a["alias"],
                        a["normalized_alias"],
                        a["source"],
                        a.get("source_id"),
                        a.get("source_item_id"),
                        list(a.get("allowed_principals", [])),
                    ),
                )

            for e in written_edges:
                cur.execute(
                    """
                    INSERT INTO graph_mirror.edge (
                        edge_id, edge_type, from_node_id, to_node_id, origin,
                        source_id, source_item_id, mapping_id, extraction_version,
                        decision_id, confidence, properties, allowed_principals
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s::uuid, %s, %s::uuid, %s, %s::uuid,
                        %s, %s::jsonb, %s
                    )
                    ON CONFLICT (edge_id) DO UPDATE SET
                        properties = EXCLUDED.properties,
                        allowed_principals = EXCLUDED.allowed_principals,
                        updated_at = NOW()
                    """,
                    (
                        e["edge_id"],
                        e["edge_type"],
                        e["from_node_id"],
                        e["to_node_id"],
                        e["origin"],
                        e.get("source_id"),
                        e.get("source_item_id"),
                        e.get("mapping_id"),
                        e.get("extraction_version"),
                        e.get("decision_id"),
                        e.get("confidence", 1.0),
                        json.dumps(e.get("properties", {})),
                        list(e.get("allowed_principals", [])),
                    ),
                )
                safe_elabel = validate_identifier(e["edge_type"], VALID_LABEL_RE, kind="edge label")
                self.age_client.ensure_elabel(cur, safe_elabel)
                self.age_client.execute_cypher(
                    cur,
                    f"MATCH (a {{node_id: $from_id}}), (b {{node_id: $to_id}}) "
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

    def upsert_projection(
        self,
        *,
        source_id: str,
        mapping_id: str,
        mapping_version: int,
        nodes: list[ProjectedVertex],
        edges: list[ProjectedEdge],
        prune_missing_for_mapping: bool = True,
    ) -> WriteStats:
        """Idempotently upsert projected vertices/edges and prune removed rows for the same mapping."""
        with self.store.lock:
            return self._upsert_projection_locked(
                source_id=source_id,
                mapping_id=mapping_id,
                mapping_version=mapping_version,
                nodes=nodes,
                edges=edges,
                prune_missing_for_mapping=prune_missing_for_mapping,
            )

    def _upsert_projection_locked(
        self,
        *,
        source_id: str,
        mapping_id: str,
        mapping_version: int,
        nodes: list[ProjectedVertex],
        edges: list[ProjectedEdge],
        prune_missing_for_mapping: bool = True,
    ) -> WriteStats:
        stats = WriteStats()
        now = datetime.now(UTC).isoformat()
        incoming_node_ids = {n.node_id for n in nodes}
        incoming_edge_ids = {e.edge_id for e in edges}

        written_vertices: list[dict[str, Any]] = []
        written_aliases: list[dict[str, Any]] = []
        written_edges: list[dict[str, Any]] = []
        deleted_edges: list[str] = []
        deleted_nodes: list[str] = []

        for node in nodes:
            norm_acls = sorted({p.strip().lower() for p in node.allowed_principals if p.strip()})
            existing = self.store.vertices.get(node.node_id)
            prov = dict(existing.get("property_provenance", {})) if existing else {}
            for k, val in node.properties.items():
                prov[k] = [
                    {
                        "value": val,
                        "source_id": source_id,
                        "source_item_id": node.source_item_id,
                        "origin": node.origin,
                        "updated_at": now,
                        "allowed_principals": list(norm_acls),
                    }
                ]

            new_rec = {
                "node_id": node.node_id,
                "entity_type": node.entity_type,
                "source_system": node.source_system,
                "source_id": source_id,
                "source_item_id": node.source_item_id,
                "origin": node.origin,
                "label": node.label,
                "normalized_key": node.normalized_key,
                "properties": dict(node.properties),
                "property_provenance": prov,
                "cluster_id": existing["cluster_id"] if existing else node.node_id,
                "mapping_id": mapping_id,
                "mapping_version": mapping_version,
                "extraction_version": existing.get("extraction_version") if existing else None,
                "allowed_principals": list(norm_acls),
                "source_modified_at": now,
                "updated_at": now,
            }

            if existing is None or self._vertex_changed(existing, new_rec):
                self.store.vertices[node.node_id] = new_rec
                self.store.identity_clusters.setdefault(node.node_id, str(new_rec["cluster_id"]))
                written_vertices.append(new_rec)
                stats.vertices_written += 1

            for alias in [node.label, *node.aliases]:
                norm = alias.strip().lower()
                if not norm:
                    continue
                alias_rec = {
                    "node_id": node.node_id,
                    "entity_type": node.entity_type,
                    "alias": alias.strip(),
                    "normalized_alias": norm,
                    "source": "mapping",
                    "source_id": source_id,
                    "source_item_id": node.source_item_id,
                    "allowed_principals": list(norm_acls),
                }
                self.store.aliases[(node.node_id, norm)] = alias_rec
                written_aliases.append(alias_rec)

        for edge in edges:
            norm_e_acls = sorted({p.strip().lower() for p in edge.allowed_principals if p.strip()})
            existing_e = self.store.edges.get(edge.edge_id)
            new_e = {
                "edge_id": edge.edge_id,
                "edge_type": edge.edge_type,
                "from_node_id": edge.from_node_id,
                "to_node_id": edge.to_node_id,
                "origin": edge.origin,
                "properties": dict(edge.properties),
                "confidence": 1.0,
                "source_id": source_id,
                "source_item_id": edge.source_item_id,
                "mapping_id": mapping_id,
                "mapping_version": mapping_version,
                "extraction_version": None,
                "decision_id": None,
                "allowed_principals": list(norm_e_acls),
                "updated_at": now,
            }
            if existing_e is None or self._edge_changed(existing_e, new_e):
                self.store.edges[edge.edge_id] = new_e
                written_edges.append(new_e)
                stats.edges_written += 1

        if prune_missing_for_mapping:
            stale_edges = [
                eid
                for eid, e in self.store.edges.items()
                if e.get("mapping_id") == mapping_id and eid not in incoming_edge_ids
            ]
            for eid in stale_edges:
                self.store.edges.pop(eid, None)
                deleted_edges.append(eid)
                stats.edges_deleted += 1

            stale_nodes = [
                nid
                for nid, v in self.store.vertices.items()
                if v.get("mapping_id") == mapping_id and nid not in incoming_node_ids
            ]
            for nid in stale_nodes:
                self.delete_vertex_cascade(nid, _persist=False)
                deleted_nodes.append(nid)
                stats.vertices_deleted += 1

        self._persist_to_pg_and_age(
            written_vertices=written_vertices,
            written_aliases=written_aliases,
            written_edges=written_edges,
            deleted_edges=deleted_edges,
            deleted_nodes=deleted_nodes,
        )
        return stats

    def delete_vertex_cascade(self, node_id: str, *, _persist: bool = True) -> None:
        """Delete a vertex and cleanly recompute/split any affected SAME_AS clusters."""
        from contextengine.linkage.clusters import ClusterManager

        with self.store.lock:
            same_as_neighbors = [
                e["to_node_id"] if e["from_node_id"] == node_id else e["from_node_id"]
                for e in self.store.edges.values()
                if e["edge_type"] == "SAME_AS"
                and (e["from_node_id"] == node_id or e["to_node_id"] == node_id)
            ]
            self.store.vertices.pop(node_id, None)
            self.store.identity_clusters.pop(node_id, None)
            for key in [k for k in self.store.aliases if k[0] == node_id]:
                self.store.aliases.pop(key, None)
            for eid in [
                eid
                for eid, e in self.store.edges.items()
                if e["from_node_id"] == node_id or e["to_node_id"] == node_id
            ]:
                self.store.edges.pop(eid, None)
            for d in self.store.decisions.values():
                if d["node_a_id"] == node_id or d.get("node_b_id") == node_id:
                    d["status"] = "invalidated"

            updated_cluster_nodes: list[dict[str, Any]] = []
            if same_as_neighbors:
                cm = ClusterManager(self.store)
                updated_ids: set[str] = set()
                for neighbor in same_as_neighbors:
                    if neighbor in self.store.vertices:
                        cm.recompute_after_edge_removal(neighbor, neighbor)
                        updated_ids.update(cm.get_cluster_members(neighbor))
                updated_cluster_nodes = [
                    self.store.vertices[nid] for nid in updated_ids if nid in self.store.vertices
                ]

            if _persist:
                self._persist_to_pg_and_age(
                    written_vertices=updated_cluster_nodes,
                    written_aliases=[],
                    written_edges=[],
                    deleted_edges=[],
                    deleted_nodes=[node_id],
                )

    @staticmethod
    def _vertex_changed(old: dict[str, Any], new: dict[str, Any]) -> bool:
        keys = ("label", "properties", "allowed_principals", "origin", "entity_type", "mapping_version")
        return any(old.get(k) != new.get(k) for k in keys)

    @staticmethod
    def _edge_changed(old: dict[str, Any], new: dict[str, Any]) -> bool:
        keys = ("edge_type", "from_node_id", "to_node_id", "properties", "allowed_principals", "mapping_version")
        return any(old.get(k) != new.get(k) for k in keys)
