"""Source ACL snapshot & principal_group sync with denormalized allowed_principals propagation."""

from __future__ import annotations

from typing import Any

from contextengine.db.backend import InMemoryStore


class AclSyncManager:
    """Persists source item ACLs, maps users to principals, and propagates ACL updates atomically."""

    def __init__(self, store: InMemoryStore, on_acl_change: Any = None) -> None:
        self.store = store
        self._on_acl_change = on_acl_change

    def set_item_acl(self, source_id: str, source_item_id: str, allowed_principals: list[str]) -> bool:
        """Update acl.item_acl and propagate to vertices, property_provenance, edges, aliases, and SAME_AS."""
        normalized = sorted({p.strip().lower() for p in allowed_principals if p.strip()})
        key = (source_id, source_item_id)
        with self.store.lock:
            changed = self.store.item_acls.get(key) != normalized
            self.store.item_acls[key] = normalized

            if changed:
                affected_nodes: set[str] = set()
                for v in self.store.vertices.values():
                    if v.get("source_id") == source_id and v.get("source_item_id") == source_item_id:
                        v["allowed_principals"] = list(normalized)
                        affected_nodes.add(v["node_id"])
                    # Always update matching property_provenance entries across shared vertices
                    for prov_list in (v.get("property_provenance") or {}).values():
                        for entry in prov_list:
                            if entry.get("source_item_id") == source_item_id:
                                entry["allowed_principals"] = list(normalized)

                for e in self.store.edges.values():
                    if e.get("source_id") == source_id and e.get("source_item_id") == source_item_id:
                        e["allowed_principals"] = list(normalized)

                for alias_rec in self.store.aliases.values():
                    if alias_rec.get("source_item_id") == source_item_id:
                        alias_rec["allowed_principals"] = list(normalized)

                # Recompute incident SAME_AS edges as strict intersection of endpoint principals
                if affected_nodes:
                    for e in self.store.edges.values():
                        if e["edge_type"] == "SAME_AS" and (
                            e["from_node_id"] in affected_nodes or e["to_node_id"] in affected_nodes
                        ):
                            va = self.store.vertices.get(e["from_node_id"])
                            vb = self.store.vertices.get(e["to_node_id"])
                            e["allowed_principals"] = sorted(
                                set((va or {}).get("allowed_principals", []))
                                & set((vb or {}).get("allowed_principals", []))
                            )

                if self._on_acl_change is not None:
                    self._on_acl_change(source_id, source_item_id, normalized)
        return changed

    def set_user_principals(self, user_id: str, principals: list[str]) -> None:
        with self.store.lock:
            self.store.principal_groups[user_id.lower()] = {
                p.strip().lower() for p in principals if p.strip()
            }

    def resolve_user_principals(self, user_id: str, email: str | None = None) -> set[str]:
        with self.store.lock:
            res = {"public", f"user:{user_id.lower()}"}
            if email:
                res.add(f"user:{email.lower()}")
                if "@" in email:
                    res.add(f"domain:{email.split('@', 1)[1].lower()}")
            res.update(self.store.principal_groups.get(user_id.lower(), set()))
            if email:
                res.update(self.store.principal_groups.get(email.lower(), set()))
            return res
