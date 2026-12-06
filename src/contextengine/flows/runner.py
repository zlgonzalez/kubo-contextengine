"""CocoIndex-orchestrated incremental SyncRunner across Iceberg, Google Drive, and Google Chat."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from contextengine.acl.sync import AclSyncManager
from contextengine.connectors.gdrive import UnstructuredItem
from contextengine.connectors.iceberg import TabularBatch
from contextengine.db.backend import InMemoryStore
from contextengine.extraction.extractor import EntityExtractor
from contextengine.extraction.mention_linker import MentionLinker
from contextengine.gateway.client import AIGatewayClient, deterministic_test_embedding
from contextengine.mapping.engine import MappingEngine
from contextengine.registry.models import MappingSpec
from contextengine.registry.store import RegistryStore
from contextengine.targets.age_mirror_target import AgeMirrorTarget
from contextengine.targets.lancedb_target import ChunkRecord, LanceDBTarget


@dataclass
class SyncStats:
    vertices_written: int = 0
    edges_written: int = 0
    vertices_deleted: int = 0
    edges_deleted: int = 0
    chunks_written: int = 0
    chunks_deleted: int = 0
    mentions_linked: int = 0
    mentions_queued: int = 0


class SyncRunner:
    """Executes incremental ingestion, mapping, extraction, mention linking, and deletion cleanup."""

    def __init__(
        self,
        *,
        db_pool: InMemoryStore,
        registry: RegistryStore | None = None,
        lancedb_target: LanceDBTarget | None = None,
        gateway: AIGatewayClient | None = None,
        sources: dict[str, Any] | None = None,
    ) -> None:
        self.store = db_pool
        self.registry = registry or RegistryStore(db_pool)
        self.lancedb = lancedb_target or LanceDBTarget()
        self.gateway = gateway
        self.sources = sources or {}
        self.mapping_engine = MappingEngine()
        self.age_target = AgeMirrorTarget(db_pool)
        self.extractor = EntityExtractor(db_pool, self.registry, gateway)
        self.mention_linker = MentionLinker(db_pool)
        self.acl_sync = AclSyncManager(
            db_pool,
            on_acl_change=lambda sid, item_id, principals: self.lancedb.update_item_acl(
                item_id, principals, source_id=sid
            ),
        )

    def _sync_tabular_batch(self, source_rec: dict[str, Any], batch: TabularBatch, stats: SyncStats) -> None:
        with self.store.lock:
            active_mappings = [
                m
                for m in self.store.mappings
                if m["status"] == "active"
                and m["spec"].get("source") == source_rec["name"]
                and m["spec"].get("table") == batch.table
            ]
            existing_ids = set(self.store.vertices.keys())
        for m in active_mappings:
            spec = MappingSpec.model_validate(m["spec"])
            proj = self.mapping_engine.project_rows(
                spec,
                batch.rows,
                source_system=source_rec["source_type"],
                existing_node_ids=existing_ids,
                allowed_principals=batch.allowed_principals,
            )
            w = self.age_target.upsert_projection(
                source_id=source_rec["id"],
                mapping_id=m["id"],
                mapping_version=m["version"],
                nodes=proj.nodes,
                edges=proj.edges,
                prune_missing_for_mapping=True,
            )
            stats.vertices_written += w.vertices_written
            stats.edges_written += w.edges_written
            stats.vertices_deleted += w.vertices_deleted
            stats.edges_deleted += w.edges_deleted
            existing_ids.update(n.node_id for n in proj.nodes)

    def _sync_unstructured_item(
        self, source_rec: dict[str, Any], item: UnstructuredItem, stats: SyncStats
    ) -> None:
        if item.deleted:
            stats.chunks_deleted += self.lancedb.delete_by_source_item(
                item.source_item_id, source_id=source_rec["id"]
            )
            self.mention_linker.cleanup_source_item(item.source_item_id, source_id=source_rec["id"])
            return

        norm_principals = sorted({p.strip().lower() for p in item.allowed_principals if p.strip()})
        self.acl_sync.set_item_acl(source_rec["id"], item.source_item_id, norm_principals)

        # If Google Sheet tabs have active mappings, project them via MappingEngine too (FR-029)
        for tab_name, rows in item.sheet_tabs.items():
            batch = TabularBatch(
                source_name=item.source_name,
                table=f"{item.source_item_id}:{tab_name}",
                snapshot_id=item.modified_at,
                rows=rows,
                allowed_principals=norm_principals,
            )
            self._sync_tabular_batch(source_rec, batch, stats)

        # Stage all embeddings & extractions BEFORE mutating graph or LanceDB (FR-057 atomicity)
        from dataclasses import replace

        staged: list[tuple[ChunkRecord, Any, str]] = []
        active_chunk_ids: set[str] = set()
        for idx, (structure_path, text) in enumerate(item.sections):
            chunk_id = f"{source_rec['id']}:{item.source_item_id}:{idx}"
            active_chunk_ids.add(chunk_id)
            existing_chunk = self.lancedb.get_chunk(chunk_id)
            if existing_chunk is not None and existing_chunk.text == text:
                if existing_chunk.allowed_principals != norm_principals:
                    self.lancedb.update_item_acl(
                        item.source_item_id, norm_principals, source_id=source_rec["id"]
                    )
                    stats.chunks_written += 1
                continue

            if self.gateway is not None:
                emb = self.gateway.embed(text, purpose="search")
                vec = emb.vector
                emb_model = f"{emb.model_name}:{emb.model_version}"
            else:
                vec = deterministic_test_embedding(text)
                emb_model = "local-deterministic"

            chunk = ChunkRecord(
                chunk_id=chunk_id,
                source_id=source_rec["id"],
                source_type=item.source_type,
                source_item_id=item.source_item_id,
                source_uri=item.source_uri,
                title=item.title,
                owner=item.owner,
                structure_path=structure_path,
                chunk_index=idx,
                text=text,
                vector=vec,
                embedding_model=emb_model,
                allowed_principals=list(norm_principals),
                source_modified_at=item.modified_at,
            )

            payload, ext_ver = self.extractor.extract_chunk(text)
            staged.append((chunk, payload, ext_ver))

        # Commit graph + LanceDB together once all gateway calls succeeded
        chunks_to_upsert: list[ChunkRecord] = []
        with self.store.lock:
            # Remove prior Chunk vertices / non-human MENTIONS for modified chunks before re-linking
            if staged:
                self.mention_linker.cleanup_chunks(
                    [c.chunk_id for c, _, _ in staged], preserve_human=True
                )
            for chunk, payload, ext_ver in staged:
                link_out = self.mention_linker.link_chunk_extraction(chunk, payload, ext_ver)
                updated_chunk = replace(
                    chunk,
                    linked_entity_ids=link_out.linked_entity_ids,
                    linked_cluster_ids=link_out.linked_cluster_ids,
                    linked_entity_types=link_out.linked_entity_types,
                )
                stats.mentions_linked += link_out.mentions_linked
                stats.mentions_queued += link_out.mentions_queued
                chunks_to_upsert.append(updated_chunk)

        if chunks_to_upsert:
            stats.chunks_written += self.lancedb.upsert_chunks(chunks_to_upsert)

        # Prune ONLY trailing stale chunks if document shrank (never wipe unchanged chunks — SYS-03)
        existing_for_item = self.lancedb.list_chunks(item.source_item_id, source_id=source_rec["id"])
        stale_ids = [c.chunk_id for c in existing_for_item if c.chunk_id not in active_chunk_ids]
        if stale_ids:
            stats.chunks_deleted += self.lancedb.delete_chunks(stale_ids)
            self.mention_linker.cleanup_chunks(stale_ids, preserve_human=False)

    def run(self, source_name: str | None = None) -> SyncStats:
        stats = SyncStats()
        target_names = [source_name] if source_name else list(self.sources.keys())
        now = datetime.now(UTC).isoformat()

        for name in target_names:
            connector = self.sources.get(name)
            source_rec = self.store.sources.get(name)
            if connector is None or source_rec is None or not source_rec.get("enabled", True):
                continue

            watermark = source_rec.get("watermark", {})
            try:
                if hasattr(connector, "read_incremental"):
                    batch = connector.read_incremental(watermark.get("snapshot_id"))
                    if batch is not None:
                        self._sync_tabular_batch(source_rec, batch, stats)
                        watermark["snapshot_id"] = batch.snapshot_id
                elif hasattr(connector, "fetch_items"):
                    items, next_token = connector.fetch_items(watermark.get("page_token"))
                    for item in items:
                        self._sync_unstructured_item(source_rec, item, stats)
                    if next_token is not None:
                        watermark["page_token"] = next_token

                source_rec["watermark"] = watermark
                source_rec["last_sync_at"] = now
                source_rec["last_sync_status"] = "ok"
            except Exception:
                source_rec["last_sync_status"] = "error"
                raise

        return stats

    def status(self) -> dict[str, Any]:
        pending_reviews = sum(
            1 for r in self.store.review_queue.values() if r["status"] == "pending"
        )
        return {
            "sources": [
                {
                    "name": s["name"],
                    "source_type": s["source_type"],
                    "last_sync_at": s["last_sync_at"],
                    "last_sync_status": s["last_sync_status"],
                    "watermark": s["watermark"],
                }
                for s in self.store.sources.values()
            ],
            "vertex_count": len(self.store.vertices),
            "edge_count": len(self.store.edges),
            "pending_reviews": pending_reviews,
        }
