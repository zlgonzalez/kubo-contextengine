"""Mention-to-entity linker creating MENTIONS edges, review items, and extracted relationships."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from contextengine.db.backend import InMemoryStore
from contextengine.extraction.dictionary import AliasDictionaryMatcher
from contextengine.extraction.extractor import ExtractedMention, ExtractionPayload
from contextengine.linkage.ledger import LinkageLedger
from contextengine.linkage.sql_engine import jaro_winkler_similarity, trigram_similarity
from contextengine.mapping.engine import derive_edge_id, derive_node_id
from contextengine.targets.lancedb_target import ChunkRecord


@dataclass
class MentionLinkOutcome:
    linked_entity_ids: list[str] = field(default_factory=list)
    linked_cluster_ids: list[str] = field(default_factory=list)
    linked_entity_types: list[str] = field(default_factory=list)
    mentions_linked: int = 0
    mentions_queued: int = 0
    entities_created: int = 0
    extracted_edges_created: int = 0


class MentionLinker:
    """Resolves unstructured mentions against existing relational/unstructured graph vertices."""

    def __init__(
        self,
        store: InMemoryStore,
        *,
        link_threshold: float = 0.85,
        review_threshold: float = 0.55,
        ambiguity_margin: float = 0.08,
        min_extraction_confidence: float = 0.65,
    ) -> None:
        self.store = store
        self.ledger = LinkageLedger(store)
        self.dictionary = AliasDictionaryMatcher(store)
        self.link_threshold = link_threshold
        self.review_threshold = review_threshold
        self.ambiguity_margin = ambiguity_margin
        self.min_extraction_confidence = min_extraction_confidence

    def _find_candidates(self, mention: ExtractedMention) -> list[tuple[str, float]]:
        surface = mention.surface_text.strip().lower()
        scored: dict[str, float] = {}

        # 1. Exact/alias match on graph_mirror.alias
        for (nid, norm_alias), alias_rec in self.store.aliases.items():
            if alias_rec["entity_type"] != mention.entity_type:
                continue
            if norm_alias == surface:
                scored[nid] = 1.0
            else:
                sim = max(
                    jaro_winkler_similarity(surface, norm_alias),
                    trigram_similarity(surface, norm_alias),
                )
                if sim >= self.review_threshold:
                    scored[nid] = max(scored.get(nid, 0.0), sim)

        # 2. Label match on graph_mirror.vertex
        for nid, v in self.store.vertices.items():
            if v["entity_type"] != mention.entity_type:
                continue
            label_norm = v["label"].strip().lower()
            if label_norm == surface:
                scored[nid] = 1.0
            else:
                sim = max(
                    jaro_winkler_similarity(surface, label_norm),
                    trigram_similarity(surface, label_norm),
                )
                if sim >= self.review_threshold:
                    scored[nid] = max(scored.get(nid, 0.0), sim)

        return sorted(scored.items(), key=lambda x: x[1], reverse=True)

    @staticmethod
    def _normalize_chunk_source_system(source_type: str) -> str:
        st = (source_type or "").strip().lower()
        if st.startswith("gdrive"):
            return "gdrive"
        if st.startswith("gchat"):
            return "gchat"
        if st.startswith("iceberg"):
            return "iceberg"
        return "extracted"

    def _ensure_chunk_vertex(self, chunk: ChunkRecord) -> str:
        now = datetime.now(UTC).isoformat()
        self.store.vertices[chunk.chunk_id] = {
            "node_id": chunk.chunk_id,
            "entity_type": "Chunk",
            "source_system": self._normalize_chunk_source_system(chunk.source_type),
            "source_id": chunk.source_id,
            "source_item_id": chunk.source_item_id,
            "origin": "mapped",
            "label": chunk.title,
            "normalized_key": chunk.chunk_id,
            "properties": {
                "source_type": chunk.source_type,
                "source_uri": chunk.source_uri,
                "title": chunk.title,
                "chunk_index": chunk.chunk_index,
                "structure_path": chunk.structure_path,
            },
            "property_provenance": {},
            "cluster_id": chunk.chunk_id,
            "mapping_id": None,
            "mapping_version": None,
            "extraction_version": None,
            "allowed_principals": list(chunk.allowed_principals),
            "source_modified_at": chunk.source_modified_at,
            "updated_at": now,
        }
        self.store.identity_clusters[chunk.chunk_id] = chunk.chunk_id
        return chunk.chunk_id

    def _upsert_mentions_edge(
        self,
        chunk: ChunkRecord,
        target_node_id: str,
        *,
        mention_id: str,
        span_start: int,
        span_end: int,
        confidence: float,
        link_score: float,
        decision_id: str | None,
        extraction_version: str,
    ) -> dict[str, Any]:
        now = datetime.now(UTC).isoformat()
        edge_id = derive_edge_id("MENTIONS", chunk.chunk_id, target_node_id, discriminator=f"{span_start}:{span_end}")
        target_v = self.store.vertices.get(target_node_id, {})
        edge_rec = {
            "edge_id": edge_id,
            "edge_type": "MENTIONS",
            "from_node_id": chunk.chunk_id,
            "to_node_id": target_node_id,
            "origin": "extracted",
            "properties": {
                "mention_id": mention_id,
                "span_start": span_start,
                "span_end": span_end,
                "confidence": confidence,
                "link_score": link_score,
                "target_origin": target_v.get("origin", "mapped"),
                "source_type": chunk.source_type,
                "source_uri": chunk.source_uri,
            },
            "confidence": confidence,
            "source_id": chunk.source_id,
            "source_item_id": chunk.source_item_id,
            "mapping_id": None,
            "mapping_version": None,
            "extraction_version": extraction_version,
            "decision_id": decision_id,
            "allowed_principals": list(chunk.allowed_principals),
            "updated_at": now,
        }
        self.store.edges[edge_id] = edge_rec
        return edge_rec

    def link_chunk_extraction(
        self,
        chunk: ChunkRecord,
        payload: ExtractionPayload,
        extraction_version: str,
    ) -> MentionLinkOutcome:
        """Link extracted mentions + dictionary hits to graph vertices and persist MENTIONS & extracted edges."""
        outcome = MentionLinkOutcome()
        self._ensure_chunk_vertex(chunk)
        written_vertices: dict[str, dict[str, Any]] = {
            chunk.chunk_id: self.store.vertices[chunk.chunk_id]
        }
        written_aliases: list[dict[str, Any]] = []
        written_edges: dict[str, dict[str, Any]] = {}
        written_mentions: list[dict[str, Any]] = []
        now = datetime.now(UTC).isoformat()

        # Merge dictionary hits with LLM mentions (dedup by surface_text + entity_type)
        all_mentions = list(payload.mentions)
        seen_surfaces = {(m.entity_type, m.surface_text.strip().lower()) for m in all_mentions}
        for hit in self.dictionary.match_text(chunk.text):
            key = (hit.entity_type, hit.surface_text.strip().lower())
            if key not in seen_surfaces:
                seen_surfaces.add(key)
                all_mentions.append(
                    ExtractedMention(
                        entity_type=hit.entity_type,
                        surface_text=hit.surface_text,
                        span_start=hit.span_start,
                        span_end=hit.span_end,
                        confidence=0.95,
                    )
                )

        surface_to_node: dict[str, str] = {}

        for mention in all_mentions:
            # Check if a human decision already exists for this chunk + surface_text
            existing_human = next(
                (
                    m
                    for m in self.store.mentions.values()
                    if m["chunk_id"] == chunk.chunk_id
                    and m["surface_text"].strip().lower() == mention.surface_text.strip().lower()
                    and m.get("decision_id")
                    and str(self.store.decisions.get(m["decision_id"], {}).get("decided_by", "")).startswith("human:")
                ),
                None,
            )
            if existing_human is not None:
                if existing_human["link_status"] == "linked" and existing_human.get("linked_node_id"):
                    nid = existing_human["linked_node_id"]
                    surface_to_node[mention.surface_text.strip().lower()] = nid
                    outcome.linked_entity_ids.append(nid)
                    v = self.store.vertices.get(nid)
                    if v:
                        outcome.linked_cluster_ids.append(v["cluster_id"])
                        outcome.linked_entity_types.append(v["entity_type"])
                continue

            mention_id = str(uuid.uuid4())
            candidates = self._find_candidates(mention)

            low_conf = mention.confidence < self.min_extraction_confidence
            ambiguous = (
                len(candidates) >= 2
                and candidates[0][1] >= self.review_threshold
                and (candidates[0][1] - candidates[1][1]) < self.ambiguity_margin
            )
            in_review_band = (
                len(candidates) >= 1
                and self.review_threshold <= candidates[0][1] < self.link_threshold
            )

            if low_conf or ambiguous or in_review_band:
                # Route to review queue (FR-023, SC-004); excluded from default traversals
                review_mention = {
                    "mention_id": mention_id,
                    "chunk_id": chunk.chunk_id,
                    "source_id": chunk.source_id,
                    "source_item_id": chunk.source_item_id,
                    "allowed_principals": list(chunk.allowed_principals),
                    "entity_type": mention.entity_type,
                    "surface_text": mention.surface_text,
                    "span_start": mention.span_start,
                    "span_end": mention.span_end,
                    "extracted_attributes": dict(mention.attributes),
                    "extraction_confidence": mention.confidence,
                    "linked_node_id": None,
                    "link_score": candidates[0][1] if candidates else 0.0,
                    "link_status": "review",
                    "decision_id": None,
                    "extraction_version": extraction_version,
                    "created_at": now,
                }
                self.store.mentions[mention_id] = review_mention
                written_mentions.append(review_mention)
                self.ledger.enqueue_review(
                    kind="mention",
                    mention_id=mention_id,
                    candidates=[{"node_id": nid, "score": round(sc, 4)} for nid, sc in candidates[:5]],
                )
                outcome.mentions_queued += 1
                continue

            if candidates and candidates[0][1] >= self.link_threshold:
                target_id, score = candidates[0]
                linked_mention = {
                    "mention_id": mention_id,
                    "chunk_id": chunk.chunk_id,
                    "source_id": chunk.source_id,
                    "source_item_id": chunk.source_item_id,
                    "allowed_principals": list(chunk.allowed_principals),
                    "entity_type": mention.entity_type,
                    "surface_text": mention.surface_text,
                    "span_start": mention.span_start,
                    "span_end": mention.span_end,
                    "extracted_attributes": dict(mention.attributes),
                    "extraction_confidence": mention.confidence,
                    "linked_node_id": target_id,
                    "link_score": round(score, 4),
                    "link_status": "linked",
                    "decision_id": None,
                    "extraction_version": extraction_version,
                    "created_at": now,
                }
                self.store.mentions[mention_id] = linked_mention
                written_mentions.append(linked_mention)
                mentions_edge = self._upsert_mentions_edge(
                    chunk,
                    target_id,
                    mention_id=mention_id,
                    span_start=mention.span_start,
                    span_end=mention.span_end,
                    confidence=mention.confidence,
                    link_score=score,
                    decision_id=None,
                    extraction_version=extraction_version,
                )
                written_edges[mentions_edge["edge_id"]] = mentions_edge
                # Merge extracted attributes onto target vertex with chunk-scoped ACL provenance (FR-046, SEC-03)
                target_v = self.store.vertices.get(target_id)
                if target_v is None:
                    continue
                target_acls = set(target_v.get("allowed_principals", []))
                chunk_acls = set(chunk.allowed_principals)
                for attr_k, attr_v in mention.attributes.items():
                    # Only promote into top-level properties when chunk ACL is >= target vertex ACL (prevents SEC-03 leak)
                    if attr_k not in target_v["properties"] and target_acls.issubset(chunk_acls):
                        target_v["properties"][attr_k] = attr_v
                    target_v.setdefault("property_provenance", {}).setdefault(attr_k, []).append(
                        {
                            "value": attr_v,
                            "source_id": chunk.source_id,
                            "source_item_id": chunk.source_item_id,
                            "origin": "extracted",
                            "updated_at": now,
                            "allowed_principals": list(chunk.allowed_principals),
                        }
                    )
                if mention.attributes:
                    written_vertices[target_id] = target_v
                # Alias learning on confident auto-link (FR-025)
                surf_norm = mention.surface_text.strip().lower()
                if surf_norm and (target_id, surf_norm) not in self.store.aliases:
                    learned_alias = {
                        "node_id": target_id,
                        "entity_type": target_v["entity_type"],
                        "alias": mention.surface_text.strip(),
                        "normalized_alias": surf_norm,
                        "source": "confirmed_mention",
                        "source_id": chunk.source_id,
                        "source_item_id": chunk.source_item_id,
                        "confidence": round(score, 4),
                        "allowed_principals": list(chunk.allowed_principals),
                    }
                    self.store.aliases[(target_id, surf_norm)] = learned_alias
                    written_aliases.append(learned_alias)
                surface_to_node[surf_norm] = target_id
                outcome.linked_entity_ids.append(target_id)
                outcome.linked_cluster_ids.append(target_v["cluster_id"])
                outcome.linked_entity_types.append(target_v["entity_type"])
                outcome.mentions_linked += 1
            else:
                # Unmatched confident mention -> new unstructured-origin entity (FR-021)
                new_nid = derive_node_id(mention.entity_type, "extracted", [mention.surface_text])
                if new_nid not in self.store.vertices:
                    new_vertex = {
                        "node_id": new_nid,
                        "entity_type": mention.entity_type,
                        "source_system": "extracted",
                        "source_id": chunk.source_id,
                        "source_item_id": chunk.source_item_id,
                        "origin": "extracted",
                        "label": mention.surface_text.strip(),
                        "normalized_key": mention.surface_text.strip().lower(),
                        "properties": dict(mention.attributes),
                        "property_provenance": {
                            k: [
                                {
                                    "value": v,
                                    "source_id": chunk.source_id,
                                    "source_item_id": chunk.source_item_id,
                                    "origin": "extracted",
                                    "updated_at": now,
                                    "allowed_principals": list(chunk.allowed_principals),
                                }
                            ]
                            for k, v in mention.attributes.items()
                        },
                        "cluster_id": new_nid,
                        "mapping_id": None,
                        "mapping_version": None,
                        "extraction_version": extraction_version,
                        "allowed_principals": list(chunk.allowed_principals),
                        "source_modified_at": chunk.source_modified_at,
                        "updated_at": now,
                    }
                    self.store.vertices[new_nid] = new_vertex
                    self.store.identity_clusters[new_nid] = new_nid
                    alias_rec = {
                        "node_id": new_nid,
                        "entity_type": mention.entity_type,
                        "alias": mention.surface_text.strip(),
                        "normalized_alias": mention.surface_text.strip().lower(),
                        "source": "confirmed_mention",
                        "source_id": chunk.source_id,
                        "source_item_id": chunk.source_item_id,
                        "allowed_principals": list(chunk.allowed_principals),
                    }
                    self.store.aliases[(new_nid, mention.surface_text.strip().lower())] = alias_rec
                    written_vertices[new_nid] = new_vertex
                    written_aliases.append(alias_rec)
                    outcome.entities_created += 1
                new_entity_mention = {
                    "mention_id": mention_id,
                    "chunk_id": chunk.chunk_id,
                    "source_id": chunk.source_id,
                    "source_item_id": chunk.source_item_id,
                    "allowed_principals": list(chunk.allowed_principals),
                    "entity_type": mention.entity_type,
                    "surface_text": mention.surface_text,
                    "span_start": mention.span_start,
                    "span_end": mention.span_end,
                    "extracted_attributes": dict(mention.attributes),
                    "extraction_confidence": mention.confidence,
                    "linked_node_id": new_nid,
                    "link_score": 0.0,
                    "link_status": "new_entity",
                    "decision_id": None,
                    "extraction_version": extraction_version,
                    "created_at": now,
                }
                self.store.mentions[mention_id] = new_entity_mention
                written_mentions.append(new_entity_mention)
                mentions_edge = self._upsert_mentions_edge(
                    chunk,
                    new_nid,
                    mention_id=mention_id,
                    span_start=mention.span_start,
                    span_end=mention.span_end,
                    confidence=mention.confidence,
                    link_score=0.0,
                    decision_id=None,
                    extraction_version=extraction_version,
                )
                written_edges[mentions_edge["edge_id"]] = mentions_edge
                surface_to_node[mention.surface_text.strip().lower()] = new_nid
                outcome.linked_entity_ids.append(new_nid)
                outcome.linked_cluster_ids.append(new_nid)
                outcome.linked_entity_types.append(mention.entity_type)

        # Persist extracted relationships (origin='extracted', FR-024)
        reserved_predicates = {"SAME_AS", "POSSIBLE_SAME_AS", "MENTIONS"}
        active_rel_types = {
            r["name"] for r in self.store.relationship_types if r.get("status") == "active"
        }
        for rel in payload.relationships:
            if rel.confidence < self.min_extraction_confidence:
                continue
            if rel.predicate in reserved_predicates:
                continue
            if active_rel_types and rel.predicate not in active_rel_types:
                continue
            from_nid = surface_to_node.get(rel.subject.strip().lower())
            to_nid = surface_to_node.get(rel.object.strip().lower())
            if not from_nid or not to_nid or from_nid == to_nid:
                continue
            eid = derive_edge_id(rel.predicate, from_nid, to_nid, discriminator=chunk.chunk_id)
            rel_edge = {
                "edge_id": eid,
                "edge_type": rel.predicate,
                "from_node_id": from_nid,
                "to_node_id": to_nid,
                "origin": "extracted",
                "properties": {
                    "chunk_id": chunk.chunk_id,
                    "source_uri": chunk.source_uri,
                    "span_start": rel.span_start,
                    "span_end": rel.span_end,
                },
                "confidence": rel.confidence,
                "source_id": chunk.source_id,
                "source_item_id": chunk.source_item_id,
                "mapping_id": None,
                "mapping_version": None,
                "extraction_version": extraction_version,
                "decision_id": None,
                "allowed_principals": list(chunk.allowed_principals),
                "updated_at": now,
            }
            self.store.edges[eid] = rel_edge
            written_edges[eid] = rel_edge
            outcome.extracted_edges_created += 1

        self.store.persist_graph_batch(
            vertices=list(written_vertices.values()),
            aliases=written_aliases,
            edges=list(written_edges.values()),
            mentions=written_mentions,
        )

        outcome.linked_entity_ids = sorted(set(outcome.linked_entity_ids))
        outcome.linked_cluster_ids = sorted(set(outcome.linked_cluster_ids))
        outcome.linked_entity_types = sorted(set(outcome.linked_entity_types))
        return outcome

    def cleanup_chunks(self, chunk_ids: list[str], *, preserve_human: bool = True) -> None:
        """Remove specific Chunk vertices, their MENTIONS/extracted edges, and non-human mention records (SYS-03/BLAST-04)."""
        cid_set = set(chunk_ids)
        if not cid_set:
            return
        with self.store.lock:
            deleted_cids = [cid for cid in cid_set if cid in self.store.vertices]
            for cid in deleted_cids:
                self.store.vertices.pop(cid, None)
                self.store.identity_clusters.pop(cid, None)
            deleted_eids = [
                eid
                for eid, e in self.store.edges.items()
                if e["from_node_id"] in cid_set
                or e.get("properties", {}).get("chunk_id") in cid_set
            ]
            for eid in deleted_eids:
                self.store.edges.pop(eid, None)
            deleted_mids: list[str] = []
            for mid, m in list(self.store.mentions.items()):
                if m.get("chunk_id") not in cid_set:
                    continue
                dec = self.store.decisions.get(m.get("decision_id") or "")
                if (
                    preserve_human
                    and dec is not None
                    and dec.get("status") == "active"
                    and str(dec.get("decided_by", "")).startswith("human:")
                ):
                    continue
                self.store.mentions.pop(mid, None)
                deleted_mids.append(mid)
            for r in self.store.review_queue.values():
                if r.get("mention_id") in deleted_mids and r["status"] == "pending":
                    r["status"] = "invalidated"
            self.store.persist_graph_batch(
                deleted_mentions=deleted_mids,
                deleted_edges=deleted_eids,
                deleted_nodes=deleted_cids,
            )

    def cleanup_source_item(self, source_item_id: str, *, source_id: str | None = None) -> None:
        """Remove Chunk vertices, MENTIONS, extracted edges, orphan aliases, and unstructured-only vertices."""
        from contextengine.linkage.clusters import ClusterManager

        def _matches_item(rec: dict[str, Any]) -> bool:
            if rec.get("source_item_id") != source_item_id:
                return False
            return source_id is None or rec.get("source_id") in {None, source_id}

        with self.store.lock:
            chunk_ids = [
                nid
                for nid, v in self.store.vertices.items()
                if v["entity_type"] == "Chunk" and _matches_item(v)
            ]
            for cid in chunk_ids:
                self.store.vertices.pop(cid, None)
                self.store.identity_clusters.pop(cid, None)
            deleted_eids = [
                eid
                for eid, e in self.store.edges.items()
                if _matches_item(e) and e.get("origin") == "extracted"
            ]
            for eid in deleted_eids:
                self.store.edges.pop(eid, None)
            deleted_mention_ids = [
                mid
                for mid, m in self.store.mentions.items()
                if m.get("source_item_id") == source_item_id
                and (source_id is None or m.get("chunk_id") in set(chunk_ids) or m.get("source_id") == source_id)
            ]
            for mid in deleted_mention_ids:
                self.store.mentions.pop(mid, None)
            for r in self.store.review_queue.values():
                if r.get("mention_id") in deleted_mention_ids and r["status"] == "pending":
                    r["status"] = "invalidated"

            deleted_nodes = [
                nid
                for nid, v in self.store.vertices.items()
                if v.get("origin") == "extracted" and _matches_item(v)
            ]
            cm = ClusterManager(self.store)
            updated_neighbor_ids: set[str] = set()
            for nid in deleted_nodes:
                neighbors = [
                    e["to_node_id"] if e["from_node_id"] == nid else e["from_node_id"]
                    for e in self.store.edges.values()
                    if e["edge_type"] == "SAME_AS" and (e["from_node_id"] == nid or e["to_node_id"] == nid)
                ]
                self.store.vertices.pop(nid, None)
                self.store.identity_clusters.pop(nid, None)
                for eid in [
                    eid
                    for eid, e in self.store.edges.items()
                    if e["from_node_id"] == nid or e["to_node_id"] == nid
                ]:
                    self.store.edges.pop(eid, None)
                    deleted_eids.append(eid)
                for nb in neighbors:
                    if nb in self.store.vertices:
                        cm.recompute_after_edge_removal(nb, nb)
                        updated_neighbor_ids.update(cm.get_cluster_members(nb))

            deleted_node_set = set(deleted_nodes)
            deleted_alias_keys = [
                k
                for k, a in self.store.aliases.items()
                if k[0] in deleted_node_set
                or (
                    a.get("source_item_id") == source_item_id
                    and (source_id is None or a.get("source_id") in {None, source_id})
                )
            ]
            for key in deleted_alias_keys:
                self.store.aliases.pop(key, None)

            # Strip deleted-source provenance and unbacked promoted properties from surviving vertices (SEC-03)
            for v in self.store.vertices.values():
                prov_map = v.get("property_provenance")
                if not prov_map:
                    continue
                modified = False
                for attr_k in list(prov_map.keys()):
                    entries = prov_map[attr_k]
                    kept = [e for e in entries if not _matches_item(e)]
                    if len(kept) != len(entries):
                        modified = True
                        if kept:
                            prov_map[attr_k] = kept
                        else:
                            prov_map.pop(attr_k, None)
                            v.get("properties", {}).pop(attr_k, None)
                if modified:
                    updated_neighbor_ids.add(v["node_id"])

            all_deleted_nodes = list(dict.fromkeys([*chunk_ids, *deleted_nodes]))
            updated_vertices = [
                self.store.vertices[nb] for nb in updated_neighbor_ids if nb in self.store.vertices
            ]
            self.store.persist_graph_batch(
                vertices=updated_vertices,
                deleted_mentions=deleted_mention_ids,
                deleted_aliases=deleted_alias_keys,
                deleted_edges=list(dict.fromkeys(deleted_eids)),
                deleted_nodes=all_deleted_nodes,
            )
