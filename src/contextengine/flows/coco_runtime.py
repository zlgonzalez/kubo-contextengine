"""CocoIndex v1.3 incremental runtime & flow orchestrator for Iceberg, Google Drive, and Google Chat."""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cocoindex

from contextengine.config import Settings
from contextengine.db.backend import InMemoryStore
from contextengine.flows.gchat_flow import run_gchat_coco_flow
from contextengine.flows.gdrive_flow import run_gdrive_coco_flow
from contextengine.flows.iceberg_flow import run_iceberg_coco_flow
from contextengine.flows.runner import SyncRunner, SyncStats
from contextengine.registry.store import RegistryStore
from contextengine.targets.lancedb_target import LanceDBTarget

logger = logging.getLogger("contextengine.flows.coco_runtime")


@dataclass
class CocoFlowSummary:
    flow_name: str
    source_name: str
    stats: SyncStats


class CocoIndexFlowOrchestrator:
    """Builds and runs real CocoIndex v1.3 incremental `App` flows backed by persistent LMDB state."""

    def __init__(
        self,
        *,
        store: InMemoryStore,
        lancedb_target: LanceDBTarget,
        gateway: Any = None,
        sources: dict[str, Any] | None = None,
        settings: Settings | None = None,
        registry: RegistryStore | None = None,
    ) -> None:
        self.settings = settings or Settings()
        self.store = store
        self.lancedb = lancedb_target
        self.gateway = gateway
        self.sources = sources or {}
        self.registry = registry or RegistryStore(store)
        self.runner = SyncRunner(
            db_pool=store,
            registry=self.registry,
            lancedb_target=lancedb_target,
            gateway=gateway,
            sources=self.sources,
        )
        db_path = Path(self.settings.cocoindex_db_path)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.env = cocoindex.Environment(cocoindex.Settings(db_path=db_path))
        self._apps: dict[str, tuple[Any, dict[str, Any]]] = {}

    def close(self) -> None:
        """Close the CocoIndex LMDB environment and background event loop thread (SYS-H2)."""
        close_fn = getattr(self.env, "close", None)
        if callable(close_fn):
            close_fn()

    def __enter__(self) -> CocoIndexFlowOrchestrator:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def run_source(self, source_name: str) -> CocoFlowSummary:
        """Execute the source-family-specific CocoIndex incremental flow for a single source."""
        connector = self.sources.get(source_name)
        with self.store.lock:
            source_rec = self.store.sources.get(source_name)
        if connector is None or source_rec is None:
            raise KeyError(f"Unknown or unconfigured source: {source_name!r}")

        stype = source_rec["source_type"]
        if stype == "iceberg":
            stats = run_iceberg_coco_flow(
                env=self.env,
                runner=self.runner,
                source_rec=source_rec,
                connector=connector,
                app_cache=self._apps,
            )
            return CocoFlowSummary(flow_name="iceberg_flow", source_name=source_name, stats=stats)
        if stype == "gdrive":
            stats = run_gdrive_coco_flow(
                env=self.env,
                runner=self.runner,
                source_rec=source_rec,
                connector=connector,
                app_cache=self._apps,
            )
            return CocoFlowSummary(flow_name="gdrive_flow", source_name=source_name, stats=stats)
        if stype == "gchat":
            stats = run_gchat_coco_flow(
                env=self.env,
                runner=self.runner,
                source_rec=source_rec,
                connector=connector,
                app_cache=self._apps,
            )
            return CocoFlowSummary(flow_name="gchat_flow", source_name=source_name, stats=stats)
        raise ValueError(f"Unsupported source_type for CocoIndex flow: {stype!r}")

    def run_all(self, source_name: str | None = None) -> list[CocoFlowSummary]:
        """Run CocoIndex incremental flows for one or all configured sources."""
        targets = [source_name] if source_name else list(self.sources.keys())
        summaries: list[CocoFlowSummary] = []
        for name in targets:
            with self.store.lock:
                srec = self.store.sources.get(name)
            if srec is None or not srec.get("enabled", True):
                continue
            summaries.append(self.run_source(name))
        return summaries

    def watch(
        self,
        *,
        source_name: str | None = None,
        interval_seconds: float = 30.0,
        max_cycles: int | None = None,
        stop_event: threading.Event | None = None,
    ) -> None:
        """Continuously run CocoIndex incremental updates on a polling interval."""
        cycles = 0
        while (max_cycles is None or cycles < max_cycles) and not (
            stop_event is not None and stop_event.is_set()
        ):
            summaries = self.run_all(source_name=source_name)
            for s in summaries:
                logger.info(
                    "CocoIndex flow %s (%s) completed: vertices=%d chunks=%d mentions=%d",
                    s.flow_name,
                    s.source_name,
                    s.stats.vertices_written,
                    s.stats.chunks_written,
                    s.stats.mentions_linked,
                )
            cycles += 1
            if max_cycles is None or cycles < max_cycles:
                if stop_event is not None:
                    if stop_event.wait(interval_seconds):
                        break
                else:
                    time.sleep(interval_seconds)
