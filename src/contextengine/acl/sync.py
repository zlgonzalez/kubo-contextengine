"""Source ACL snapshot & principal_group sync with denormalized allowed_principals propagation."""

from __future__ import annotations

from typing import Any

from contextengine.db.backend import InMemoryStore


class AclSyncManager:
    """Persists source item ACLs, maps users to principals, and propagates ACL updates."""

    def __init__(self, store: InMemoryStore, on_acl_change: Any = None) -> None:
        self.store = store
        self._on_acl_change = on_acl_change

    def set_item_acl(self, source_id: str, source_item_id: str, allowed_principals: list[str]) -> bool:
        """Update acl.item_acl and propagate to graph_mirror vertices/edges for that source item."""
        normalized = sorted({p.strip().lower() for p in allowed_principals if p.strip()})
        key = (source_id, source_item_id)
        changed = self.store.item_acls.get(key) != normalized
        self.store.item_acls[key] = normalized

        if changed:
            for v in self.store.vertices.values():
                if v.get("source_id") == source_id and v.get("source_item_id") == source_item_id:
                    v["allowed_principals"] = list(normalized)
            for e in self.store.edges.values():
                if e.get("source_id") == source_id and e.get("source_item_id") == source_item_id:
                    e["allowed_principals"] = list(normalized)
            if self._on_acl_change is not None:
                self._on_acl_change(source_id, source_item_id)
        return changed

    def set_user_principals(self, user_id: str, principals: list[str]) -> None:
        self.store.principal_groups[user_id.lower()] = {p.strip().lower() for p in principals if p.strip()}

    def resolve_user_principals(self, user_id: str, email: str | None = None) -> set[str]:
        res = {"public", f"user:{user_id.lower()}"}
        if email:
            res.add(f"user:{email.lower()}")
            if "@" in email:
                res.add(f"domain:{email.split('@', 1)[1].lower()}")
        res.update(self.store.principal_groups.get(user_id.lower(), set()))
        if email:
            res.update(self.store.principal_groups.get(email.lower(), set()))
        return res
