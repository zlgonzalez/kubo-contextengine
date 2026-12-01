"""Custom CocoIndex-compatible Apache Iceberg source connector (Lakekeeper REST catalog)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class TabularBatch:
    source_name: str
    table: str
    snapshot_id: str
    rows: list[dict[str, Any]]
    deleted_keys: list[str] = field(default_factory=list)
    allowed_principals: list[str] = field(default_factory=list)


class IcebergSourceConnector:
    """Reads Apache Iceberg tables via PyIceberg against Lakekeeper REST catalog with snapshot tracking."""

    def __init__(
        self,
        *,
        source_name: str,
        lakekeeper_uri: str,
        warehouse: str,
        table: str,
        s3_endpoint: str | None = None,
        s3_region: str = "us-east-1",
        aws_access_key_id: str | None = None,
        aws_secret_access_key: str | None = None,
        aws_session_token: str | None = None,
        allowed_principals: list[str] | None = None,
    ) -> None:
        self.source_name = source_name
        self.lakekeeper_uri = lakekeeper_uri
        self.warehouse = warehouse
        self.table = table
        self.s3_endpoint = s3_endpoint
        self.s3_region = s3_region
        self.aws_access_key_id = aws_access_key_id
        self.aws_secret_access_key = aws_secret_access_key
        self.aws_session_token = aws_session_token
        self.allowed_principals = list(allowed_principals) if allowed_principals is not None else []
        self._catalog: Any = None
        import threading

        self._catalog_lock = threading.Lock()

    def _load_catalog(self) -> Any:
        with self._catalog_lock:
            if self._catalog is not None:
                return self._catalog
            from pyiceberg.catalog import load_catalog

            props: dict[str, Any] = {
                "type": "rest",
                "uri": self.lakekeeper_uri,
                "warehouse": self.warehouse,
            }
            if self.s3_endpoint:
                props["s3.endpoint"] = self.s3_endpoint
                props["s3.path-style-access"] = "true"
            if self.s3_region:
                props["s3.region"] = self.s3_region
            if self.aws_access_key_id:
                props["s3.access-key-id"] = self.aws_access_key_id
            if self.aws_secret_access_key:
                props["s3.secret-access-key"] = self.aws_secret_access_key
            if self.aws_session_token:
                props["s3.session-token"] = self.aws_session_token
            self._catalog = load_catalog(self.source_name, **props)
            return self._catalog

    def test_connection(self) -> bool:
        catalog = self._load_catalog()
        tbl = catalog.load_table(self.table)
        return tbl is not None

    def read_incremental(self, last_snapshot_id: str | None = None) -> TabularBatch | None:
        """Stream rows via Arrow batch reader if the Iceberg snapshot_id has advanced."""
        catalog = self._load_catalog()
        tbl = catalog.load_table(self.table)
        current_snap = tbl.current_snapshot()
        snap_id = str(current_snap.snapshot_id) if current_snap is not None else "empty"
        if last_snapshot_id is not None and snap_id == last_snapshot_id:
            return None
        rows: list[dict[str, Any]] = []
        reader = tbl.scan().to_arrow_batch_reader()
        try:
            for batch in reader:
                rows.extend(batch.to_pylist())
        finally:
            close_fn = getattr(reader, "close", None)
            if callable(close_fn):
                close_fn()
        return TabularBatch(
            source_name=self.source_name,
            table=self.table,
            snapshot_id=snap_id,
            rows=rows,
            allowed_principals=list(self.allowed_principals),
        )
