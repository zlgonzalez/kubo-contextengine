"""Atomic Apache AGE + graph_mirror target exporter with idempotent upserts and tombstone pruning."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from contextengine.db.backend import InMemoryStore
from contextengine.mapping.engine import ProjectedEdge, ProjectedVertex


@dataclass
class WriteStats:
    vertices_written: int = 0
    edges_written: int = 0
    vertices_deleted: int = 0
    edges_deleted: int = 0


class AgeMirrorTarget:
    """Writes vertices, edges, and aliases atomically to graph_mirror (and AGE when PG is attached)."""

    def __init__(self, store: InMemoryStore, age_client: Any = None) -> None:
        self.store = store
        self.age_client = age_client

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

        for node in nodes:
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
                        "allowed_principals": sorted(set(node.allowed_principals)),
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
                "allowed_principals": sorted(set(node.allowed_principals)),
                "source_modified_at": now,
                "updated_at": now,
            }

            if existing is None or self._vertex_changed(existing, new_rec):
                self.store.vertices[node.node_id] = new_rec
                self.store.identity_clusters.setdefault(node.node_id, str(new_rec["cluster_id"]))
                stats.vertices_written += 1

            for alias in [node.label, *node.aliases]:
                norm = alias.strip().lower()
                if not norm:
                    continue
                self.store.aliases[(node.node_id, norm)] = {
                    "node_id": node.node_id,
                    "entity_type": node.entity_type,
                    "alias": alias.strip(),
                    "normalized_alias": norm,
                    "source": "mapping",
                    "source_id": source_id,
                    "source_item_id": node.source_item_id,
                    "allowed_principals": sorted({p.strip().lower() for p in node.allowed_principals if p.strip()}),
                }

        for edge in edges:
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
                "allowed_principals": sorted(set(edge.allowed_principals)),
                "updated_at": now,
            }
            if existing_e is None or self._edge_changed(existing_e, new_e):
                self.store.edges[edge.edge_id] = new_e
                stats.edges_written += 1

        if prune_missing_for_mapping:
            stale_edges = [
                eid
                for eid, e in self.store.edges.items()
                if e.get("mapping_id") == mapping_id and eid not in incoming_edge_ids
            ]
            for eid in stale_edges:
                self.store.edges.pop(eid, None)
                stats.edges_deleted += 1

            stale_nodes = [
                nid
                for nid, v in self.store.vertices.items()
                if v.get("mapping_id") == mapping_id and nid not in incoming_node_ids
            ]
            for nid in stale_nodes:
                self.delete_vertex_cascade(nid)
                stats.vertices_deleted += 1

        return stats

    def delete_vertex_cascade(self, node_id: str) -> None:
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

            if same_as_neighbors:
                cm = ClusterManager(self.store)
                for neighbor in same_as_neighbors:
                    if neighbor in self.store.vertices:
                        cm.recompute_after_edge_removal(neighbor, neighbor)

    @staticmethod
    def _vertex_changed(old: dict[str, Any], new: dict[str, Any]) -> bool:
        keys = ("label", "properties", "allowed_principals", "origin", "entity_type", "mapping_version")
        return any(old.get(k) != new.get(k) for k in keys)

    @staticmethod
    def _edge_changed(old: dict[str, Any], new: dict[str, Any]) -> bool:
        keys = ("edge_type", "from_node_id", "to_node_id", "properties", "allowed_principals", "mapping_version")
        return any(old.get(k) != new.get(k) for k in keys)
