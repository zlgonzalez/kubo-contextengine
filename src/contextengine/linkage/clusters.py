"""SAME_AS identity edges and incremental connected-component cluster management (FR-016..FR-018)."""

from __future__ import annotations

from collections import deque
from datetime import UTC, datetime
from typing import Any

from contextengine.db.backend import InMemoryStore
from contextengine.linkage.ledger import canonical_pair
from contextengine.mapping.engine import derive_edge_id


class ClusterManager:
    """Maintains SAME_AS edges and transitive identity clusters (union on add, BFS split on remove)."""

    def __init__(self, store: InMemoryStore) -> None:
        self.store = store

    def upsert_same_as_edge(
        self,
        node_a_id: str,
        node_b_id: str,
        *,
        decision_id: str,
        score: float,
        outcome: str,
        ruleset_id: str,
        ruleset_version: int,
        decided_at: str | None = None,
    ) -> dict[str, Any]:
        """Create/update a canonical SAME_AS edge and union the two identity clusters."""
        with self.store.lock:
            a, b = canonical_pair(node_a_id, node_b_id)
            edge_id = derive_edge_id("SAME_AS", a, b)
            now = decided_at or datetime.now(UTC).isoformat()

            va = self.store.vertices.get(a)
            vb = self.store.vertices.get(b)
            principals = sorted(
                set((va or {}).get("allowed_principals", [])) & set((vb or {}).get("allowed_principals", []))
            )

            edge = {
                "edge_id": edge_id,
                "edge_type": "SAME_AS",
                "from_node_id": a,
                "to_node_id": b,
                "origin": "linkage",
                "properties": {
                    "decision_id": decision_id,
                    "score": float(score),
                    "outcome": outcome,
                    "ruleset_id": ruleset_id,
                    "ruleset_version": ruleset_version,
                    "decided_at": now,
                },
                "confidence": float(score),
                "source_id": None,
                "source_item_id": None,
                "mapping_id": None,
                "mapping_version": None,
                "extraction_version": None,
                "decision_id": decision_id,
                "allowed_principals": principals,
                "updated_at": now,
            }
            self.store.edges[edge_id] = edge
            self._union_clusters(a, b)
            return edge

    def remove_same_as_edge(self, node_a_id: str, node_b_id: str) -> bool:
        with self.store.lock:
            a, b = canonical_pair(node_a_id, node_b_id)
            edge_id = derive_edge_id("SAME_AS", a, b)
            removed = self.store.edges.pop(edge_id, None) is not None
            if removed:
                self.recompute_after_edge_removal(a, b)
            return removed

    def _same_as_adjacency(self) -> dict[str, set[str]]:
        adj: dict[str, set[str]] = {}
        for e in self.store.edges.values():
            if e["edge_type"] == "SAME_AS":
                u, v = e["from_node_id"], e["to_node_id"]
                adj.setdefault(u, set()).add(v)
                adj.setdefault(v, set()).add(u)
        return adj

    def _bfs_component(self, start: str, adj: dict[str, set[str]]) -> set[str]:
        visited = {start}
        queue: deque[str] = deque([start])
        while queue:
            curr = queue.popleft()
            for nxt in adj.get(curr, ()):
                if nxt not in visited:
                    visited.add(nxt)
                    queue.append(nxt)
        return visited

    def _assign_cluster(self, members: set[str]) -> str:
        cluster_id = min(members)
        for nid in members:
            self.store.identity_clusters[nid] = cluster_id
            if nid in self.store.vertices:
                self.store.vertices[nid]["cluster_id"] = cluster_id
        return cluster_id

    def _union_clusters(self, a: str, b: str) -> str:
        ca = self.get_cluster_id(a)
        cb = self.get_cluster_id(b)
        if ca == cb:
            return ca
        members = set(self.get_cluster_members(a)) | set(self.get_cluster_members(b)) | {a, b}
        return self._assign_cluster(members)

    def recompute_after_edge_removal(self, a: str, b: str) -> tuple[str, str]:
        """Remove SAME_AS edge if still present and recompute components via bounded BFS (splits if disconnected)."""
        edge_id = derive_edge_id("SAME_AS", *canonical_pair(a, b))
        self.store.edges.pop(edge_id, None)
        adj = self._same_as_adjacency()
        comp_a = self._bfs_component(a, adj)
        cid_a = self._assign_cluster(comp_a)
        if b in comp_a:
            return cid_a, cid_a
        comp_b = self._bfs_component(b, adj)
        cid_b = self._assign_cluster(comp_b)
        return cid_a, cid_b

    def get_cluster_id(self, node_id: str) -> str:
        return self.store.identity_clusters.get(node_id, node_id)

    def get_cluster_members(self, node_or_cluster_id: str) -> list[str]:
        cid = self.get_cluster_id(node_or_cluster_id)
        members = [nid for nid, c in self.store.identity_clusters.items() if c == cid]
        if not members and node_or_cluster_id in self.store.vertices:
            return [node_or_cluster_id]
        return sorted(members)

    def list_clusters(self, *, entity_type: str | None = None, min_size: int = 1) -> list[dict[str, Any]]:
        grouped: dict[str, list[str]] = {}
        for nid, cid in self.store.identity_clusters.items():
            v = self.store.vertices.get(nid)
            if v is None:
                continue
            if entity_type and v["entity_type"] != entity_type:
                continue
            grouped.setdefault(cid, []).append(nid)
        return [
            {"cluster_id": cid, "size": len(m), "members": sorted(m)}
            for cid, m in sorted(grouped.items())
            if len(m) >= min_size
        ]

    def explain_cluster(self, cluster_id: str) -> dict[str, Any]:
        """Return members and internal SAME_AS edges/decisions explaining why a cluster formed."""
        members = self.get_cluster_members(cluster_id)
        member_set = set(members)
        same_as_edges = [
            {
                "edge_id": e["edge_id"],
                "from": e["from_node_id"],
                "to": e["to_node_id"],
                "decision_id": e.get("decision_id"),
                "confidence": e.get("confidence"),
            }
            for e in self.store.edges.values()
            if e["edge_type"] == "SAME_AS"
            and e["from_node_id"] in member_set
            and e["to_node_id"] in member_set
        ]
        return {"cluster_id": cluster_id, "members": members, "same_as_edges": same_as_edges}

    def explain_connection(self, node_a_id: str, node_b_id: str) -> dict[str, Any]:
        """Return shortest SAME_AS edge path and decision score breakdowns between two nodes."""
        adj = self._same_as_adjacency()
        if node_a_id == node_b_id:
            return {"connected": True, "path": [node_a_id], "edges": []}
        queue: deque[list[str]] = deque([[node_a_id]])
        visited = {node_a_id}
        while queue:
            path = queue.popleft()
            curr = path[-1]
            for nxt in adj.get(curr, ()):
                if nxt == node_b_id:
                    full_path = path + [nxt]
                    edges = []
                    for u, v in zip(full_path, full_path[1:], strict=False):
                        eid = derive_edge_id("SAME_AS", *canonical_pair(u, v))
                        e = self.store.edges.get(eid)
                        if e:
                            edges.append(e["properties"])
                    return {"connected": True, "path": full_path, "edges": edges}
                if nxt not in visited:
                    visited.add(nxt)
                    queue.append(path + [nxt])
        return {"connected": False, "path": [], "edges": []}
