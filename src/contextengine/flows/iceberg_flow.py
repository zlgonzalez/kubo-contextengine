"""CocoIndex incremental flow for Apache Iceberg tables -> MappingEngine -> PG+AGE."""

from __future__ import annotations

import hashlib
import json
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
) -> SyncStats:
    """Execute an incremental CocoIndex App flow for an Iceberg source connector."""
    stats = SyncStats()
    watermark = dict(source_rec.get("watermark") or {})
    batch = connector.read_incremental(watermark.get("snapshot_id"))
    if batch is None:
        with runner.store.lock:
            source_rec["last_sync_at"] = datetime.now(UTC).isoformat()
            source_rec["last_sync_status"] = "ok"
        return stats

    # Deterministic fingerprint of snapshot + rows so CocoIndex memo skips identical re-runs
    batch_fingerprint = hashlib.sha256(
        json.dumps(
            {"table": batch.table, "snapshot_id": batch.snapshot_id, "count": len(batch.rows)},
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()

    @cocoindex.fn(memo=True)
    def project_iceberg_snapshot(table_name: str, snapshot_id: str, fingerprint: str) -> str:
        _ = (table_name, snapshot_id)
        runner._sync_tabular_batch(source_rec, batch, stats)
        return fingerprint

    @cocoindex.fn
    async def iceberg_flow_main(table_name: str, snapshot_id: str, fingerprint: str) -> None:
        await cocoindex.mount(
            cocoindex.component_subpath(table_name),
            project_iceberg_snapshot,
            table_name,
            snapshot_id,
            fingerprint,
        )

    app_name = f"iceberg_{source_rec['name']}"
    app = cocoindex.App(
        cocoindex.AppConfig(name=app_name, environment=env),
        iceberg_flow_main,
        batch.table,
        batch.snapshot_id,
        batch_fingerprint,
    )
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
