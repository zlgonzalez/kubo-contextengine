"""Source ACL snapshot & principal_group sync with serialized, source-scoped propagation."""

from __future__ import annotations

import threading
import weakref
from typing import Any

from contextengine.db.backend import InMemoryStore


class _WeakLock:
    """Weakly-referencable lock wrapper so idle per-key locks are GC'd safely without eviction races (SYS-H4)."""

    __slots__ = ("lock", "__weakref__")

    def __init__(self) -> None:
        self.lock = threading.Lock()


class AclSyncManager:
    """Persists source item ACLs, maps users to principals, and propagates ACL updates atomically."""

    def __init__(self, store: InMemoryStore, on_acl_change: Any = None) -> None:
        self.store = store
        self._on_acl_change = on_acl_change
        self._key_locks_guard = threading.Lock()
        self._key_locks: weakref.WeakValueDictionary[tuple[str, str], _WeakLock] = (
            weakref.WeakValueDictionary()
        )

    def _get_key_lock(self, key: tuple[str, str]) -> _WeakLock:
        with self._key_locks_guard:
            holder = self._key_locks.get(key)
            if holder is None:
                holder = _WeakLock()
                self._key_locks[key] = holder
            return holder

    def set_item_acl(self, source_id: str, source_item_id: str, allowed_principals: list[str]) -> bool:
        """Update acl.item_acl and propagate scoped by (source_id, source_item_id) with strict lock order."""
        normalized = sorted({p.strip().lower() for p in allowed_principals if p.strip()})
        key = (source_id, source_item_id)
        # Strict lock order: key_lock -> store.lock (prevents AB-BA deadlock and out-of-order re-grants)
        key_holder = self._get_key_lock(key)
        with key_holder.lock:
            with self.store.lock:
                changed = self.store.item_acls.get(key) != normalized
            if not changed:
                return False

            # 1. Persist to PostgreSQL & propagate to LanceDB BEFORE committing in-memory state (SYS-C2/SEC-02)
            self.store.persist_item_acl(source_id, source_item_id, list(normalized))
            if self._on_acl_change is not None:
                self._on_acl_change(source_id, source_item_id, list(normalized))

            # 2. Commit in-memory mirror updates atomically once external writes succeeded
            with self.store.lock:
                self.store.item_acls[key] = normalized
                affected_nodes: set[str] = set()
                for v in self.store.vertices.values():
                    if v.get("source_id") == source_id and v.get("source_item_id") == source_item_id:
                        v["allowed_principals"] = list(normalized)
                        affected_nodes.add(v["node_id"])
                    for prov_list in (v.get("property_provenance") or {}).values():
                        for entry in prov_list:
                            if (
                                entry.get("source_id") == source_id
                                and entry.get("source_item_id") == source_item_id
                            ):
                                entry["allowed_principals"] = list(normalized)

                for e in self.store.edges.values():
                    if e.get("source_id") == source_id and e.get("source_item_id") == source_item_id:
                        e["allowed_principals"] = list(normalized)

                for alias_rec in self.store.aliases.values():
                    if (
                        alias_rec.get("source_id") == source_id
                        and alias_rec.get("source_item_id") == source_item_id
                    ):
                        alias_rec["allowed_principals"] = list(normalized)

                for m in self.store.mentions.values():
                    if (
                        m.get("source_id") == source_id
                        and m.get("source_item_id") == source_item_id
                    ):
                        m["allowed_principals"] = list(normalized)

                # Recompute incident SAME_AS & POSSIBLE_SAME_AS edges as strict endpoint intersection
                if affected_nodes:
                    for e in self.store.edges.values():
                        if e["edge_type"] in {"SAME_AS", "POSSIBLE_SAME_AS"} and (
                            e["from_node_id"] in affected_nodes or e["to_node_id"] in affected_nodes
                        ):
                            va = self.store.vertices.get(e["from_node_id"])
                            vb = self.store.vertices.get(e["to_node_id"])
                            e["allowed_principals"] = sorted(
                                set((va or {}).get("allowed_principals", []))
                                & set((vb or {}).get("allowed_principals", []))
                            )
        return True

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
