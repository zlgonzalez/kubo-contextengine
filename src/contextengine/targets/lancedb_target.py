"""LanceDB unstructured chunk target with thread-safe hybrid vector + FTS search and ACL pushdown."""

from __future__ import annotations

import math
import re
import threading
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

TOKEN_RE = re.compile(r"[a-z0-9]+")


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if (na > 0 and nb > 0) else 0.0


def _bm25_lite(query: str, text: str) -> float:
    q_tokens = set(TOKEN_RE.findall(query.lower()))
    if not q_tokens:
        return 0.0
    t_tokens = TOKEN_RE.findall(text.lower())
    if not t_tokens:
        return 0.0
    t_set = set(t_tokens)
    overlap = len(q_tokens & t_set)
    return overlap / len(q_tokens)


@dataclass(frozen=True)
class ChunkRecord:
    chunk_id: str
    source_id: str
    source_type: str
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
    source_modified_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    ingested_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())


class LanceDBTarget:
    """Thread-safe idempotent chunk store with hybrid vector + FTS search and mandatory ACL filtering."""

    def __init__(self, uri: str | None = None, table_name: str = "context_chunks") -> None:
        self.uri = uri
        self.table_name = table_name
        self._lock = threading.RLock()
        self._chunks: dict[str, ChunkRecord] = {}
        self._lancedb_conn: Any = None

    def close(self) -> None:
        with self._lock:
            conn = self._lancedb_conn
            self._lancedb_conn = None
        if conn is not None:
            close_fn = getattr(conn, "close", None)
            if callable(close_fn):
                close_fn()

    def __enter__(self) -> LanceDBTarget:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def upsert_chunks(self, chunks: list[ChunkRecord]) -> int:
        with self._lock:
            for c in chunks:
                norm_acl = sorted({p.strip().lower() for p in c.allowed_principals if p.strip()})
                self._chunks[c.chunk_id] = replace(c, allowed_principals=norm_acl)
            return len(chunks)

    def delete_chunks(self, chunk_ids: Iterable[str]) -> int:
        """Delete specific chunk IDs without touching unchanged chunks (fixes document shrink wipe)."""
        with self._lock:
            removed = 0
            for cid in chunk_ids:
                if self._chunks.pop(cid, None) is not None:
                    removed += 1
            return removed

    def delete_by_source_item(self, source_item_id: str, *, source_id: str | None = None) -> int:
        with self._lock:
            to_del = [
                cid
                for cid, c in self._chunks.items()
                if c.source_item_id == source_item_id
                and (source_id is None or c.source_id == source_id)
            ]
            for cid in to_del:
                self._chunks.pop(cid, None)
            return len(to_del)

    def get_chunk(self, chunk_id: str) -> ChunkRecord | None:
        with self._lock:
            return self._chunks.get(chunk_id)

    def list_chunks(self, source_item_id: str | None = None, *, source_id: str | None = None) -> list[ChunkRecord]:
        with self._lock:
            if source_item_id is None and source_id is None:
                return list(self._chunks.values())
            return [
                c
                for c in self._chunks.values()
                if (source_item_id is None or c.source_item_id == source_item_id)
                and (source_id is None or c.source_id == source_id)
            ]

    def find_by_source_item(self, source_item_id: str, *, source_id: str | None = None) -> list[ChunkRecord]:
        return self.list_chunks(source_item_id, source_id=source_id)

    def update_item_acl(
        self, source_item_id: str, allowed_principals: list[str], *, source_id: str | None = None
    ) -> int:
        """Atomically replace ChunkRecords with updated ACL principals scoped by (source_id, source_item_id)."""
        norm = sorted({p.strip().lower() for p in allowed_principals if p.strip()})
        with self._lock:
            updated = 0
            for cid, c in list(self._chunks.items()):
                if c.source_item_id == source_item_id and (source_id is None or c.source_id == source_id):
                    self._chunks[cid] = replace(c, allowed_principals=list(norm))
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
        """ACL-enforced hybrid vector + FTS search using Reciprocal Rank Fusion (RRF)."""
        with self._lock:
            snapshot = list(self._chunks.values())

        eligible: list[ChunkRecord] = []
        for c in snapshot:
            if not (set(c.allowed_principals) & principals):
                continue
            if source_types and c.source_type not in source_types:
                continue
            if owner and c.owner.lower() != owner.lower():
                continue
            if time_from and c.source_modified_at < time_from:
                continue
            if time_to and c.source_modified_at > time_to:
                continue
            if entity_ids:
                ids_to_check = set(c.linked_cluster_ids if view == "resolved" else c.linked_entity_ids)
                if not (ids_to_check & set(entity_ids)):
                    continue
            if entity_type and entity_type not in c.linked_entity_types:
                continue
            eligible.append(c)

        if not eligible:
            return []

        by_id = {c.chunk_id: c for c in eligible}
        fts_ranked = sorted(
            ((c.chunk_id, _bm25_lite(query_text, c.text + " " + c.title)) for c in eligible),
            key=lambda x: x[1],
            reverse=True,
        )
        vec_ranked = (
            sorted(
                ((c.chunk_id, _cosine(query_vector, c.vector)) for c in eligible),
                key=lambda x: x[1],
                reverse=True,
            )
            if query_vector is not None
            else []
        )

        rrf: dict[str, float] = {}
        k = 60.0
        for rank, (cid, fts_score) in enumerate(fts_ranked, start=1):
            if fts_score > 0 or not vec_ranked:
                rrf[cid] = rrf.get(cid, 0.0) + (1.0 / (k + rank)) + (0.25 * fts_score)
        for rank, (cid, v_score) in enumerate(vec_ranked, start=1):
            if v_score > 0:
                rrf[cid] = rrf.get(cid, 0.0) + (1.0 / (k + rank)) + (0.25 * v_score)

        ranked_ids = sorted(rrf.items(), key=lambda x: x[1], reverse=True)[:limit]
        return [(by_id[cid], score) for cid, score in ranked_ids if cid in by_id]
