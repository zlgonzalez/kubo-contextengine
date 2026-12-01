"""Decision ledger and review queue with human-override precedence (FR-012, FR-013, FR-062, FR-063)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from contextengine.db.backend import InMemoryStore


def canonical_pair(node_a_id: str, node_b_id: str) -> tuple[str, str]:
    return (node_a_id, node_b_id) if node_a_id <= node_b_id else (node_b_id, node_a_id)


class LinkageLedger:
    """Manages linkage.decision and linkage.review_queue with strict human-override precedence."""

    def __init__(self, store: InMemoryStore) -> None:
        self.store = store

    def get_active_decision(
        self, kind: str, node_a_id: str, node_b_id: str | None
    ) -> dict[str, Any] | None:
        a, b = canonical_pair(node_a_id, node_b_id) if (kind == "pair" and node_b_id) else (node_a_id, node_b_id)
        for d in self.store.decisions.values():
            if (
                d["status"] == "active"
                and d["kind"] == kind
                and d["node_a_id"] == a
                and d.get("node_b_id") == b
            ):
                return d
        return None

    def has_human_decision(self, kind: str, node_a_id: str, node_b_id: str | None) -> bool:
        active = self.get_active_decision(kind, node_a_id, node_b_id)
        return active is not None and str(active["decided_by"]).startswith("human:")

    def record_rule_decision(
        self,
        *,
        kind: str,
        node_a_id: str,
        node_b_id: str | None,
        ruleset_id: str | None,
        ruleset_version: int,
        field_scores: dict[str, float],
        total_score: float,
        outcome: str,
        mention_id: str | None = None,
        candidates: list[dict[str, Any]] | None = None,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Record an automatic rule decision unless an active human decision takes precedence."""
        a, b = canonical_pair(node_a_id, node_b_id) if (kind == "pair" and node_b_id) else (node_a_id, node_b_id)
        existing = self.get_active_decision(kind, a, b)
        if existing is not None:
            if str(existing["decided_by"]).startswith("human:"):
                return None, None
            if (
                existing["outcome"] == outcome
                and abs(existing["total_score"] - total_score) < 1e-6
                and existing["ruleset_version"] == ruleset_version
            ):
                return existing, None
            existing["status"] = "overridden"

        decision_id = str(uuid.uuid4())
        dec = {
            "decision_id": decision_id,
            "kind": kind,
            "node_a_id": a,
            "node_b_id": b,
            "mention_id": mention_id,
            "ruleset_id": ruleset_id,
            "ruleset_version": ruleset_version,
            "field_scores": dict(field_scores),
            "total_score": float(total_score),
            "outcome": outcome,
            "decided_by": "rule",
            "decided_at": datetime.now(UTC).isoformat(),
            "status": "active",
        }
        self.store.decisions[decision_id] = dec

        review_item: dict[str, Any] | None = None
        if outcome == "possible":
            review_item = self.enqueue_review(
                kind=kind,
                decision_id=decision_id,
                mention_id=mention_id,
                candidates=candidates
                or [{"node_a_id": a, "node_b_id": b, "score": total_score, "field_scores": field_scores}],
            )
        return dec, review_item

    def enqueue_review(
        self,
        *,
        kind: str,
        decision_id: str | None = None,
        mention_id: str | None = None,
        candidates: list[dict[str, Any]],
    ) -> dict[str, Any]:
        for existing in self.store.review_queue.values():
            if (
                existing["status"] == "pending"
                and existing["kind"] == kind
                and ((mention_id and existing.get("mention_id") == mention_id) or (decision_id and existing.get("decision_id") == decision_id))
            ):
                return existing
        review_id = str(uuid.uuid4())
        item = {
            "review_id": review_id,
            "kind": kind,
            "decision_id": decision_id,
            "mention_id": mention_id,
            "candidates": list(candidates),
            "status": "pending",
            "resolved_by": None,
            "resolved_at": None,
            "resolution_note": None,
            "created_at": datetime.now(UTC).isoformat(),
        }
        self.store.review_queue[review_id] = item
        return item

    def list_review_queue(
        self, *, kind: str | None = None, status: str | None = "pending"
    ) -> list[dict[str, Any]]:
        res = list(self.store.review_queue.values())
        if kind is not None:
            res = [r for r in res if r["kind"] == kind]
        if status is not None:
            res = [r for r in res if r["status"] == status]
        return sorted(res, key=lambda r: r["created_at"])

    def accept_review(
        self,
        review_id: str,
        *,
        decided_by: str,
        target_node_id: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        if not decided_by.startswith("human:"):
            decided_by = f"human:{decided_by}"
        with self.store.lock:
            item = self.store.review_queue.get(review_id)
            if item is None:
                raise KeyError(f"Review item {review_id} not found")
            if item["status"] != "pending":
                raise ValueError(f"Review item {review_id} is already {item['status']!r}")
            now = datetime.now(UTC).isoformat()
            item["status"] = "accepted"
            item["resolved_by"] = decided_by
            item["resolved_at"] = now
            item["resolution_note"] = note

            prior = self.store.decisions.get(item["decision_id"]) if item.get("decision_id") else None
            if prior is not None:
                prior["status"] = "overridden"

            new_id = str(uuid.uuid4())
            first_cand = (item.get("candidates") or [{}])[0]
            node_a = (
                prior["node_a_id"]
                if prior
                else (first_cand.get("node_a_id") or item.get("mention_id") or review_id)
            )
            node_b = target_node_id or (
                prior.get("node_b_id")
                if prior
                else (first_cand.get("node_b_id") or first_cand.get("node_id"))
            )
            if item["kind"] == "pair" and node_b:
                node_a, node_b = canonical_pair(node_a, node_b)

            dec = {
                "decision_id": new_id,
                "kind": item["kind"],
                "node_a_id": node_a,
                "node_b_id": node_b,
                "mention_id": item.get("mention_id"),
                "ruleset_id": prior["ruleset_id"] if prior else None,
                "ruleset_version": prior["ruleset_version"] if prior else 1,
                "field_scores": prior["field_scores"] if prior else {},
                "total_score": 1.0,
                "outcome": "human_match",
                "decided_by": decided_by,
                "decided_at": now,
                "status": "active",
            }
            self.store.decisions[new_id] = dec
            item["decision_id"] = new_id

            # If mention review accepted, create MENTIONS edge, update mention record, and learn alias (FR-025)
            if item["kind"] == "mention" and item.get("mention_id") and node_b:
                mention = self.store.mentions.get(item["mention_id"])
                if mention is not None:
                    mention["linked_node_id"] = node_b
                    mention["link_status"] = "linked"
                    mention["link_score"] = 1.0
                    mention["decision_id"] = new_id
                    target_v = self.store.vertices.get(node_b)
                    chunk_v = self.store.vertices.get(mention["chunk_id"], {})
                    chunk_acls = list(chunk_v.get("allowed_principals", []))
                    if target_v is not None:
                        from contextengine.mapping.engine import derive_edge_id

                        edge_id = derive_edge_id(
                            "MENTIONS", mention["chunk_id"], node_b, discriminator=item["mention_id"]
                        )
                        self.store.edges[edge_id] = {
                            "edge_id": edge_id,
                            "edge_type": "MENTIONS",
                            "from_node_id": mention["chunk_id"],
                            "to_node_id": node_b,
                            "origin": "extracted",
                            "properties": {
                                "mention_id": item["mention_id"],
                                "span_start": mention.get("span_start", 0),
                                "span_end": mention.get("span_end", 0),
                                "link_score": 1.0,
                            },
                            "confidence": mention.get("extraction_confidence", 1.0),
                            "source_id": chunk_v.get("source_id"),
                            "source_item_id": mention.get("source_item_id", ""),
                            "mapping_id": None,
                            "mapping_version": None,
                            "extraction_version": mention.get("extraction_version"),
                            "decision_id": new_id,
                            "allowed_principals": chunk_acls,
                            "updated_at": now,
                        }
                        norm = mention["surface_text"].strip().lower()
                        existing_alias = self.store.aliases.get((node_b, norm))
                        if existing_alias is None:
                            self.store.aliases[(node_b, norm)] = {
                                "node_id": node_b,
                                "entity_type": target_v["entity_type"],
                                "alias": mention["surface_text"].strip(),
                                "normalized_alias": norm,
                                "source": "confirmed_mention",
                                "source_id": chunk_v.get("source_id"),
                                "source_item_id": mention.get("source_item_id", ""),
                                "allowed_principals": chunk_acls,
                            }
            elif item["kind"] == "pair" and node_b:
                from contextengine.linkage.clusters import ClusterManager

                ClusterManager(self.store).upsert_same_as_edge(
                    node_a,
                    node_b,
                    decision_id=new_id,
                    score=1.0,
                    outcome="human_match",
                    ruleset_id=dec["ruleset_id"] or "manual",
                    ruleset_version=dec["ruleset_version"],
                    decided_at=now,
                )
            return dec

    def reject_review(
        self,
        review_id: str,
        *,
        decided_by: str,
        note: str | None = None,
    ) -> dict[str, Any]:
        if not decided_by.startswith("human:"):
            decided_by = f"human:{decided_by}"
        with self.store.lock:
            item = self.store.review_queue.get(review_id)
            if item is None:
                raise KeyError(f"Review item {review_id} not found")
            if item["status"] != "pending":
                raise ValueError(f"Review item {review_id} is already {item['status']!r}")
            now = datetime.now(UTC).isoformat()
            item["status"] = "rejected"
            item["resolved_by"] = decided_by
            item["resolved_at"] = now
            item["resolution_note"] = note

            prior = self.store.decisions.get(item["decision_id"]) if item.get("decision_id") else None
            if prior is not None:
                prior["status"] = "overridden"

            new_id = str(uuid.uuid4())
            node_a = prior["node_a_id"] if prior else (item["mention_id"] or review_id)
            node_b = prior.get("node_b_id") if prior else None
            dec = {
                "decision_id": new_id,
                "kind": item["kind"],
                "node_a_id": node_a,
                "node_b_id": node_b,
                "mention_id": item.get("mention_id"),
                "ruleset_id": prior["ruleset_id"] if prior else None,
                "ruleset_version": prior["ruleset_version"] if prior else 1,
                "field_scores": prior["field_scores"] if prior else {},
                "total_score": 0.0,
                "outcome": "human_non_match",
                "decided_by": decided_by,
                "decided_at": now,
                "status": "active",
            }
            self.store.decisions[new_id] = dec
            item["decision_id"] = new_id
            if item["kind"] == "mention" and item.get("mention_id"):
                mention = self.store.mentions.get(item["mention_id"])
                if mention is not None:
                    mention["link_status"] = "rejected"
                    mention["linked_node_id"] = None
                    mention["decision_id"] = new_id
            elif item["kind"] == "pair" and node_b:
                from contextengine.linkage.clusters import ClusterManager

                ClusterManager(self.store).remove_same_as_edge(node_a, node_b)
            return dec

    def undo_decision(self, decision_id: str, *, decided_by: str, note: str | None = None) -> dict[str, Any]:
        if not decided_by.startswith("human:"):
            decided_by = f"human:{decided_by}"
        with self.store.lock:
            dec = self.store.decisions.get(decision_id)
            if dec is None:
                raise KeyError(f"Decision {decision_id} not found")
            dec["status"] = "overridden"
            dec["undone_by"] = decided_by
            dec["undone_at"] = datetime.now(UTC).isoformat()
            dec["undo_note"] = note

            if dec.get("kind") == "pair" and dec.get("node_a_id") and dec.get("node_b_id"):
                from contextengine.linkage.clusters import ClusterManager

                ClusterManager(self.store).remove_same_as_edge(dec["node_a_id"], dec["node_b_id"])
            elif dec.get("kind") == "mention" and dec.get("mention_id"):
                for eid in [
                    eid
                    for eid, e in self.store.edges.items()
                    if e.get("decision_id") == decision_id and e["edge_type"] == "MENTIONS"
                ]:
                    self.store.edges.pop(eid, None)
                mention = self.store.mentions.get(dec["mention_id"])
                if mention is not None:
                    old_node = mention.get("linked_node_id")
                    if old_node:
                        norm = mention.get("surface_text", "").strip().lower()
                        alias_rec = self.store.aliases.get((old_node, norm))
                        if alias_rec and alias_rec.get("source") == "confirmed_mention":
                            self.store.aliases.pop((old_node, norm), None)
                    mention["link_status"] = "review"
                    mention["linked_node_id"] = None
            return dec
