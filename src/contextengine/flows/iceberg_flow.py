"""CocoIndex incremental flow for Apache Iceberg tables -> MappingEngine -> PG+AGE."""

from __future__ import annotations

import hashlib
import json
import threading
from datetime import UTC, datetime
from typing import Any

import cocoindex

from contextengine.flows.runner import SyncRunner, SyncStats


def run_iceberg_coco_flow(
    *,
    env: cocoindex.Environment,
    runner: SyncRunner,
    source_rec: dict[str, Any],
    connector: Any,
    app_cache: dict[str, tuple[Any, dict[str, Any]]] | None = None,
) -> SyncStats:
    """Execute an incremental CocoIndex App flow for an Iceberg source connector (reusing App per source)."""
    stats = SyncStats()
    watermark = dict(source_rec.get("watermark") or {})
    batch = connector.read_incremental(watermark.get("snapshot_id"))
    if batch is None:
        with runner.store.lock:
            source_rec["last_sync_at"] = datetime.now(UTC).isoformat()
            source_rec["last_sync_status"] = "ok"
        return stats

    batch_fingerprint = hashlib.sha256(
        json.dumps(
            {"table": batch.table, "snapshot_id": batch.snapshot_id, "count": len(batch.rows)},
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()

    app_name = f"iceberg_{source_rec['name']}"
    cached = app_cache.get(app_name) if app_cache is not None else None
    if cached is not None:
        app, state = cached
    else:
        state = {"lock": threading.Lock()}

        @cocoindex.fn(memo=True)
        def project_iceberg_snapshot(table_name: str, snapshot_id: str, fingerprint: str) -> str:
            _ = (table_name, snapshot_id)
            runner._sync_tabular_batch(state["source_rec"], state["batch"], state["stats"])
            return fingerprint

        @cocoindex.fn
        async def iceberg_flow_main() -> None:
            await cocoindex.mount(
                cocoindex.component_subpath(state["table"]),
                project_iceberg_snapshot,
                state["table"],
                state["snapshot_id"],
                state["fingerprint"],
            )

        app = cocoindex.App(
            cocoindex.AppConfig(name=app_name, environment=env),
            iceberg_flow_main,
        )
        if app_cache is not None:
            app_cache[app_name] = (app, state)

    with state["lock"]:
        state["source_rec"] = source_rec
        state["batch"] = batch
        state["stats"] = stats
        state["table"] = batch.table
        state["snapshot_id"] = batch.snapshot_id
        state["fingerprint"] = batch_fingerprint

        try:
            app.update_blocking()
            with runner.store.lock:
                source_rec["watermark"] = {**watermark, "snapshot_id": batch.snapshot_id}
                source_rec["last_sync_at"] = datetime.now(UTC).isoformat()
                source_rec["last_sync_status"] = "ok"
        except Exception:
            with runner.store.lock:
                source_rec["last_sync_at"] = datetime.now(UTC).isoformat()
                source_rec["last_sync_status"] = "error"
            raise
    return stats
