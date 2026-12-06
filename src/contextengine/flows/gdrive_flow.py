"""CocoIndex incremental flow for Google Drive (Docs, Sheets, Slides) -> Dual Targets (LanceDB + PG/AGE)."""

from __future__ import annotations

import hashlib
import json
import threading
from datetime import UTC, datetime
from typing import Any

import cocoindex

from contextengine.connectors.gdrive import UnstructuredItem
from contextengine.flows.runner import SyncRunner, SyncStats


def _item_fingerprint(item: UnstructuredItem, schema_ver: str = "") -> str:
    payload = {
        "source_item_id": item.source_item_id,
        "modified_at": item.modified_at,
        "deleted": item.deleted,
        "sections": item.sections,
        "allowed_principals": sorted({p.strip().lower() for p in item.allowed_principals if p.strip()}),
        "sheet_tabs": sorted(item.sheet_tabs.keys()),
        "schema_ver": schema_ver,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def run_gdrive_coco_flow(
    *,
    env: cocoindex.Environment,
    runner: SyncRunner,
    source_rec: dict[str, Any],
    connector: Any,
    app_cache: dict[str, tuple[Any, dict[str, Any]]] | None = None,
) -> SyncStats:
    """Execute an incremental CocoIndex App flow for a Google Drive source connector (reusing App per source)."""
    stats = SyncStats()
    watermark = dict(source_rec.get("watermark") or {})
    items, next_token = connector.fetch_items(watermark.get("page_token"))
    items_by_id = {it.source_item_id: it for it in items}
    schema_ver = runner.registry.active_schema_version_hash()
    fingerprints = {iid: _item_fingerprint(it, schema_ver) for iid, it in items_by_id.items()}

    app_name = f"gdrive_{source_rec['name']}"
    cached = app_cache.get(app_name) if app_cache is not None else None
    if cached is not None:
        app, state = cached
    else:
        state = {"lock": threading.Lock()}

        @cocoindex.fn(memo=True)
        def process_drive_item(item_id: str, fingerprint: str) -> str:
            runner._sync_unstructured_item(
                state["source_rec"], state["items_by_id"][item_id], state["stats"]
            )
            return fingerprint

        @cocoindex.fn
        async def gdrive_flow_main() -> None:
            for item_id, fp in sorted(state["fingerprints"].items()):
                await cocoindex.mount(
                    cocoindex.component_subpath(item_id),
                    process_drive_item,
                    item_id,
                    fp,
                )

        app = cocoindex.App(
            cocoindex.AppConfig(name=app_name, environment=env),
            gdrive_flow_main,
        )
        if app_cache is not None:
            app_cache[app_name] = (app, state)

    with state["lock"]:
        state["source_rec"] = source_rec
        state["items_by_id"] = items_by_id
        state["fingerprints"] = fingerprints
        state["stats"] = stats

        try:
            app.update_blocking()
            with runner.store.lock:
                source_rec["watermark"] = {**watermark, "page_token": next_token}
                source_rec["last_sync_at"] = datetime.now(UTC).isoformat()
                source_rec["last_sync_status"] = "ok"
        except Exception:
            with runner.store.lock:
                source_rec["last_sync_at"] = datetime.now(UTC).isoformat()
                source_rec["last_sync_status"] = "error"
            raise
    return stats
