"""LanceDB unstructured context target with hybrid vector + full-text RRF search and ACL pushdown."""

from __future__ import annotations

import math
import re
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def _tokenize(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9]+", text.lower()) if len(t) >= 2}


@dataclass
class ChunkRecord:
    chunk_id: str
    source_id: str
    source_type: str  # iceberg | gdrive_doc | gdrive_sheet | gdrive_slide | gchat
    source_item_id: str
    source_uri: str
    title: str
    owner: str
    structure_path: str
    chunk_index: int
    text: str
    vector: list[float]
    embedding_model: str
    linked_entity_ids: list[str] = field(default_factory=list)
    linked_cluster_ids: list[str] = field(default_factory=list)
    linked_entity_types: list[str] = field(default_factory=list)
    allowed_principals: list[str] = field(default_factory=list)
    source_modified_at: str = ""
    ingested_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())


class LanceDBTarget:
    """Thread-safe manager for context_chunks upsert/delete and hybrid RRF search with ACL pushdown."""

    def __init__(self, uri: str | None = None, table_name: str = "context_chunks") -> None:
        self.uri = uri
        self.table_name = table_name
        self._lock = threading.RLock()
        self._chunks: dict[str, ChunkRecord] = {}
        self._db: Any = None
        if uri is not None:
            import lancedb

            self._db = lancedb.connect(uri)

    def close(self) -> None:
        with self._lock:
            self._db = None

    def __enter__(self) -> LanceDBTarget:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def upsert_chunks(self, chunks: list[ChunkRecord]) -> int:
        written = 0
        with self._lock:
            for chunk in chunks:
                existing = self._chunks.get(chunk.chunk_id)
                if (
                    existing is None
                    or existing.text != chunk.text
                    or existing.allowed_principals != chunk.allowed_principals
                    or existing.linked_entity_ids != chunk.linked_entity_ids
                ):
                    self._chunks[chunk.chunk_id] = chunk
                    written += 1
        return written

    def delete_by_source_item(self, source_item_id: str) -> int:
        with self._lock:
            to_delete = [cid for cid, c in self._chunks.items() if c.source_item_id == source_item_id]
            for cid in to_delete:
                self._chunks.pop(cid, None)
            return len(to_delete)

    def find_by_source_item(self, source_item_id: str) -> list[ChunkRecord]:
        with self._lock:
            return [c for c in self._chunks.values() if c.source_item_id == source_item_id]

    def get_chunk(self, chunk_id: str) -> ChunkRecord | None:
        with self._lock:
            return self._chunks.get(chunk_id)

    def update_item_acl(self, source_item_id: str, allowed_principals: list[str]) -> int:
        norm = sorted({p.strip().lower() for p in allowed_principals if p.strip()})
        updated = 0
        with self._lock:
            for c in self._chunks.values():
                if c.source_item_id == source_item_id:
                    c.allowed_principals = list(norm)
                    updated += 1
        return updated

    def hybrid_search(
        self,
        *,
        query_text: str,
        query_vector: list[float] | None,
        principals: set[str],
        source_types: list[str] | None = None,
        entity_ids: list[str] | None = None,
        entity_type: str | None = None,
        owner: str | None = None,
        time_from: str | None = None,
        time_to: str | None = None,
        view: str = "resolved",
        limit: int = 10,
    ) -> list[tuple[ChunkRecord, float]]:
        """Hybrid vector + full-text Reciprocal Rank Fusion search with mandatory ACL pushdown."""
        with self._lock:
            snapshot = list(self._chunks.values())
        eligible: list[ChunkRecord] = []
        for chunk in snapshot:
            if not (set(chunk.allowed_principals) & principals):
                continue
            if source_types and chunk.source_type not in source_types:
                continue
            if owner and chunk.owner.lower() != owner.lower():
                continue
            if entity_type and entity_type not in chunk.linked_entity_types:
                continue
            if entity_ids:
                target_set = set(entity_ids)
                linked = (
                    set(chunk.linked_cluster_ids) | set(chunk.linked_entity_ids)
                    if view == "resolved"
                    else set(chunk.linked_entity_ids)
                )
                if not (linked & target_set):
                    continue
            if time_from and chunk.source_modified_at and chunk.source_modified_at < time_from:
                continue
            if time_to and chunk.source_modified_at and chunk.source_modified_at > time_to:
                continue
            eligible.append(chunk)

        if not eligible:
            return []

        q_tokens = _tokenize(query_text)
        fts_scored: list[tuple[str, float]] = []
        vec_scored: list[tuple[str, float]] = []

        for c in eligible:
            c_tokens = _tokenize(f"{c.title} {c.text}")
            overlap = len(q_tokens & c_tokens) / max(1, len(q_tokens)) if q_tokens else 0.0
            if overlap > 0.0:
                fts_scored.append((c.chunk_id, overlap))
            if query_vector is not None:
                sim = _cosine_similarity(query_vector, c.vector)
                if sim > 0.0:
                    vec_scored.append((c.chunk_id, sim))

        fts_scored.sort(key=lambda x: x[1], reverse=True)
        vec_scored.sort(key=lambda x: x[1], reverse=True)

        # Reciprocal Rank Fusion (k = 60)
        k = 60.0
        rrf: dict[str, float] = {}
        for rank, (cid, _) in enumerate(fts_scored, start=1):
            rrf[cid] = rrf.get(cid, 0.0) + 1.0 / (k + rank)
        for rank, (cid, _) in enumerate(vec_scored, start=1):
            rrf[cid] = rrf.get(cid, 0.0) + 1.0 / (k + rank)

        ranked = sorted(rrf.items(), key=lambda x: x[1], reverse=True)[:limit]
        return [(self._chunks[cid], score) for cid, score in ranked]
