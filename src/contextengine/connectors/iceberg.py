"""Apache Iceberg source connector backed by PyIceberg + kubo-datastack Lakekeeper REST catalog."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from pydantic import SecretStr


@dataclass
class TabularBatch:
    """Normalized batch of rows from an Iceberg table snapshot or Google Sheet tab."""

    source_name: str
    table: str
    snapshot_id: str
    rows: list[dict[str, Any]]
    allowed_principals: list[str] = field(default_factory=list)


class IcebergSourceConnector:
    """Reads Iceberg tables from Lakekeeper incrementally by snapshot ID using PyIceberg."""

    def __init__(
        self,
        *,
        source_name: str,
        lakekeeper_uri: str,
        warehouse: str,
        table: str,
        s3_endpoint: str | None = None,
        s3_region: str | None = None,
        aws_access_key_id: str | SecretStr | None = None,
        aws_secret_access_key: str | SecretStr | None = None,
        aws_session_token: str | SecretStr | None = None,
        allowed_principals: list[str] | None = None,
    ) -> None:
        self.source_name = source_name
        self.lakekeeper_uri = lakekeeper_uri
        self.warehouse = warehouse
        self.table = table
        self.s3_endpoint = s3_endpoint
        self.s3_region = s3_region
        self._aws_access_key_id = (
            aws_access_key_id
            if isinstance(aws_access_key_id, SecretStr) or aws_access_key_id is None
            else SecretStr(aws_access_key_id)
        )
        self._aws_secret_access_key = (
            aws_secret_access_key
            if isinstance(aws_secret_access_key, SecretStr) or aws_secret_access_key is None
            else SecretStr(aws_secret_access_key)
        )
        self._aws_session_token = (
            aws_session_token
            if isinstance(aws_session_token, SecretStr) or aws_session_token is None
            else SecretStr(aws_session_token)
        )
        self.allowed_principals = sorted(
            {p.strip().lower() for p in (allowed_principals or []) if p.strip()}
        )
        self._catalog: Any = None
        self._catalog_lock = threading.Lock()

    def refresh_credentials(
        self,
        *,
        aws_access_key_id: str | SecretStr | None = None,
        aws_secret_access_key: str | SecretStr | None = None,
        aws_session_token: str | SecretStr | None = None,
    ) -> None:
        """Rotate STS/S3 credentials and clear the cached PyIceberg catalog safely."""
        with self._catalog_lock:
            if aws_access_key_id is not None:
                self._aws_access_key_id = (
                    aws_access_key_id
                    if isinstance(aws_access_key_id, SecretStr)
                    else SecretStr(aws_access_key_id)
                )
            if aws_secret_access_key is not None:
                self._aws_secret_access_key = (
                    aws_secret_access_key
                    if isinstance(aws_secret_access_key, SecretStr)
                    else SecretStr(aws_secret_access_key)
                )
            if aws_session_token is not None:
                self._aws_session_token = (
                    aws_session_token
                    if isinstance(aws_session_token, SecretStr)
                    else SecretStr(aws_session_token)
                )
            self._catalog = None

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
            if self._aws_access_key_id is not None:
                props["s3.access-key-id"] = self._aws_access_key_id.get_secret_value()
            if self._aws_secret_access_key is not None:
                props["s3.secret-access-key"] = self._aws_secret_access_key.get_secret_value()
            if self._aws_session_token is not None:
                props["s3.session-token"] = self._aws_session_token.get_secret_value()
            self._catalog = load_catalog(self.source_name, **props)
            return self._catalog

    def test_connection(self) -> bool:
        catalog = self._load_catalog()
        tbl = catalog.load_table(self.table)
        return tbl is not None

    def iter_batches(self, last_snapshot_id: str | None = None) -> Iterator[TabularBatch]:
        """Yield Arrow batches incrementally as TabularBatch chunks if snapshot_id advanced."""
        catalog = self._load_catalog()
        tbl = catalog.load_table(self.table)
        current_snap = tbl.current_snapshot()
        snap_id = str(current_snap.snapshot_id) if current_snap is not None else "empty"
        if last_snapshot_id is not None and snap_id == last_snapshot_id:
            return
        reader = tbl.scan().to_arrow_batch_reader()
        try:
            for batch in reader:
                yield TabularBatch(
                    source_name=self.source_name,
                    table=self.table,
                    snapshot_id=snap_id,
                    rows=batch.to_pylist(),
                    allowed_principals=list(self.allowed_principals),
                )
        finally:
            close_fn = getattr(reader, "close", None)
            if callable(close_fn):
                close_fn()

    def read_incremental(self, last_snapshot_id: str | None = None) -> TabularBatch | None:
        """Stream rows via Arrow batch reader if the Iceberg snapshot_id has advanced."""
        all_rows: list[dict[str, Any]] = []
        snap_id: str | None = None
        for batch in self.iter_batches(last_snapshot_id=last_snapshot_id):
            snap_id = batch.snapshot_id
            all_rows.extend(batch.rows)
        if snap_id is None:
            return None
        return TabularBatch(
            source_name=self.source_name,
            table=self.table,
            snapshot_id=snap_id,
            rows=all_rows,
            allowed_principals=list(self.allowed_principals),
        )
