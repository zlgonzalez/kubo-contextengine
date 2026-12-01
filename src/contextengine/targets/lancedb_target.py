"""LanceDB unstructured chunk target with real LanceDB persistence, hybrid vector+FTS search, and ACL pushdown."""

from __future__ import annotations

import logging
import math
import re
import threading
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger("contextengine.targets.lancedb")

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


def _sql_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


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
    """Thread-safe idempotent chunk store backed by real LanceDB when `uri` is provided (or in-memory for tests)."""

    def __init__(
        self,
        uri: str | None = None,
        table_name: str = "context_chunks",
        *,
        storage_options: dict[str, str] | None = None,
    ) -> None:
        self.uri = uri
        self.table_name = table_name
        self.storage_options = dict(storage_options or {})
        self._lock = threading.RLock()
        self._chunks: dict[str, ChunkRecord] = {}
        self._lancedb_conn: Any = None
        self._lancedb_table: Any = None
        if self.uri:
            self._hydrate_from_lancedb()

    def _ensure_lancedb_conn(self) -> Any:
        if not self.uri:
            return None
        if self._lancedb_conn is None:
            import lancedb

            kwargs: dict[str, Any] = {}
            if self.storage_options:
                kwargs["storage_options"] = self.storage_options
            self._lancedb_conn = lancedb.connect(self.uri, **kwargs)
        return self._lancedb_conn

    def _open_existing_table(self) -> Any:
        conn = self._ensure_lancedb_conn()
        if conn is None:
            return None
        if self._lancedb_table is not None:
            return self._lancedb_table
        try:
            list_fn = getattr(conn, "list_tables", None)
            if callable(list_fn):
                res = list_fn()
                tables = list(getattr(res, "tables", res))
            else:
                tables = list(conn.table_names())
            if self.table_name in tables:
                self._lancedb_table = conn.open_table(self.table_name)
                return self._lancedb_table
        except Exception as exc:
            logger.debug("LanceDB table lookup skipped: %s", exc)
        return None

    def _hydrate_from_lancedb(self) -> None:
        """Load persisted ChunkRecords from LanceDB table on startup if the table exists."""
        with self._lock:
            tbl = self._open_existing_table()
            if tbl is None:
                return
            rows = tbl.to_arrow().to_pylist()
            for row in rows:
                rec = ChunkRecord(
                    chunk_id=str(row["chunk_id"]),
                    source_id=str(row["source_id"]),
                    source_type=str(row["source_type"]),
                    source_item_id=str(row["source_item_id"]),
                    source_uri=str(row["source_uri"]),
                    title=str(row["title"]),
                    owner=str(row["owner"]),
                    structure_path=str(row["structure_path"]),
                    chunk_index=int(row["chunk_index"]),
                    text=str(row["text"]),
                    vector=[float(x) for x in (row.get("vector") or [])],
                    embedding_model=str(row["embedding_model"]),
                    linked_entity_ids=list(row.get("linked_entity_ids") or []),
                    linked_cluster_ids=list(row.get("linked_cluster_ids") or []),
                    linked_entity_types=list(row.get("linked_entity_types") or []),
                    allowed_principals=list(row.get("allowed_principals") or []),
                    source_modified_at=str(row.get("source_modified_at", "")),
                    ingested_at=str(row.get("ingested_at", "")),
                )
                self._chunks[rec.chunk_id] = rec

    def _persist_upsert(self, chunks: list[ChunkRecord]) -> None:
        if not self.uri or not chunks:
            return
        conn = self._ensure_lancedb_conn()
        rows = [asdict(c) for c in chunks]
        tbl = self._open_existing_table()
        if tbl is None:
            self._lancedb_table = conn.create_table(self.table_name, data=rows)
            return
        # Idempotent upsert: delete matching chunk_ids then add updated rows
        ids_csv = ", ".join(_sql_quote(c.chunk_id) for c in chunks)
        tbl.delete(f"chunk_id IN ({ids_csv})")
        tbl.add(rows)

    def _persist_delete_ids(self, chunk_ids: list[str]) -> None:
        if not self.uri or not chunk_ids:
            return
        tbl = self._open_existing_table()
        if tbl is None:
            return
        ids_csv = ", ".join(_sql_quote(cid) for cid in chunk_ids)
        tbl.delete(f"chunk_id IN ({ids_csv})")

    def close(self) -> None:
        with self._lock:
            conn = self._lancedb_conn
            self._lancedb_conn = None
            self._lancedb_table = None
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
            normalized: list[ChunkRecord] = []
            for c in chunks:
                norm_acl = sorted({p.strip().lower() for p in c.allowed_principals if p.strip()})
                rec = replace(c, allowed_principals=norm_acl)
                normalized.append(rec)
            self._persist_upsert(normalized)
            for rec in normalized:
                self._chunks[rec.chunk_id] = rec
            return len(normalized)

    def delete_chunks(self, chunk_ids: Iterable[str]) -> int:
        """Delete specific chunk IDs without touching unchanged chunks (fixes document shrink wipe)."""
        id_list = list(chunk_ids)
        if not id_list:
            return 0
        with self._lock:
            self._persist_delete_ids(id_list)
            removed = 0
            for cid in id_list:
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
            if to_del:
                self._persist_delete_ids(to_del)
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
            updated_recs: list[ChunkRecord] = []
            for c in list(self._chunks.values()):
                if c.source_item_id == source_item_id and (source_id is None or c.source_id == source_id):
                    updated_recs.append(replace(c, allowed_principals=list(norm)))
            if updated_recs:
                self._persist_upsert(updated_recs)
                for rec in updated_recs:
                    self._chunks[rec.chunk_id] = rec
            return len(updated_recs)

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
