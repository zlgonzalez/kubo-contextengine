"""CocoIndex incremental flow for Google Chat spaces/threads -> Dual Targets (LanceDB + PG/AGE)."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

import cocoindex

from contextengine.connectors.gdrive import UnstructuredItem
from contextengine.flows.runner import SyncRunner, SyncStats


def _thread_fingerprint(item: UnstructuredItem) -> str:
    payload = {
        "source_item_id": item.source_item_id,
        "modified_at": item.modified_at,
        "deleted": item.deleted,
        "sections": item.sections,
        "allowed_principals": sorted({p.strip().lower() for p in item.allowed_principals if p.strip()}),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def run_gchat_coco_flow(
    *,
    env: cocoindex.Environment,
    runner: SyncRunner,
    source_rec: dict[str, Any],
    connector: Any,
) -> SyncStats:
    """Execute an incremental CocoIndex App flow for a Google Chat source connector."""
    stats = SyncStats()
    watermark = dict(source_rec.get("watermark") or {})
    items, next_ts = connector.fetch_items(watermark.get("last_create_time"))
    items_by_id = {it.source_item_id: it for it in items}
    fingerprints = {iid: _thread_fingerprint(it) for iid, it in items_by_id.items()}

    @cocoindex.fn(memo=True)
    def process_chat_thread(thread_item_id: str, fingerprint: str) -> str:
        runner._sync_unstructured_item(source_rec, items_by_id[thread_item_id], stats)
        return fingerprint

    @cocoindex.fn
    async def gchat_flow_main(thread_fps: dict[str, str]) -> None:
        for thread_item_id, fp in sorted(thread_fps.items()):
            await cocoindex.mount(
                cocoindex.component_subpath(thread_item_id),
                process_chat_thread,
                thread_item_id,
                fp,
            )

    app_name = f"gchat_{source_rec['name']}"
    app = cocoindex.App(
        cocoindex.AppConfig(name=app_name, environment=env),
        gchat_flow_main,
        fingerprints,
    )
    try:
        app.update_blocking()
        with runner.store.lock:
            source_rec["watermark"] = {**watermark, "last_create_time": next_ts}
            source_rec["last_sync_at"] = datetime.now(UTC).isoformat()
            source_rec["last_sync_status"] = "ok"
    except Exception:
        with runner.store.lock:
            source_rec["last_sync_at"] = datetime.now(UTC).isoformat()
            source_rec["last_sync_status"] = "error"
        raise
    return stats
