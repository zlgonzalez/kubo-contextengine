"""Factory instantiating live source connectors (Iceberg, Google Drive, Google Chat) from SourceRecord config."""

from __future__ import annotations

import os
from typing import Any

from contextengine.config import Settings
from contextengine.connectors.gchat import GoogleChatSourceConnector
from contextengine.connectors.gdrive import GoogleDriveSourceConnector
from contextengine.connectors.iceberg import IcebergSourceConnector
from contextengine.registry.models import SourceRecord


def _resolve_secret_ref(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    if s.startswith("env://"):
        return os.environ.get(s.split("://", 1)[1])
    if s.startswith(("vault://", "secret://")):
        raise RuntimeError(
            f"Secret backend for {s.split('://', 1)[0]}:// references is not configured; "
            "use env:// or inject credentials via external secret manager."
        )
    return s


def build_source_connector(source: SourceRecord, settings: Settings) -> Any:
    """Instantiate the appropriate live source connector for a registered SourceRecord."""
    cfg = source.config
    if source.source_type == "iceberg":
        return IcebergSourceConnector(
            source_name=source.name,
            lakekeeper_uri=str(cfg.get("lakekeeper_uri") or settings.lakekeeper_uri),
            warehouse=str(cfg.get("warehouse") or settings.lakekeeper_warehouse),
            table=str(cfg["table"]),
            s3_endpoint=str(cfg.get("s3_endpoint") or settings.s3_endpoint),
            s3_region=str(cfg.get("s3_region") or settings.aws_region),
            aws_access_key_id=_resolve_secret_ref(cfg.get("aws_access_key_id")) or settings.aws_access_key_id,
            aws_secret_access_key=_resolve_secret_ref(cfg.get("aws_secret_access_key"))
            or settings.aws_secret_access_key,
            aws_session_token=_resolve_secret_ref(cfg.get("aws_session_token"))
            or settings.aws_session_token,
            allowed_principals=list(cfg.get("allowed_principals") or []),
        )
    if source.source_type == "gdrive":
        return GoogleDriveSourceConnector(
            source_name=source.name,
            folder_ids=list(cfg.get("folder_ids") or []),
            credentials_path=_resolve_secret_ref(cfg.get("credentials_path")),
            delegated_user=cfg.get("delegated_user"),
            drive_id=cfg.get("drive_id"),
        )
    if source.source_type == "gchat":
        return GoogleChatSourceConnector(
            source_name=source.name,
            space_allowlist=list(cfg.get("space_allowlist") or []),
            credentials_path=_resolve_secret_ref(cfg.get("credentials_path")),
            delegated_user=cfg.get("delegated_user"),
        )
    raise ValueError(f"Unsupported source_type: {source.source_type!r}")
