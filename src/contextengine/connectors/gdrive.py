"""Google Drive API v3 connector (Docs, Sheets, Slides + changes.list + ACL permissions)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

MIME_DOC = "application/vnd.google-apps.document"
MIME_SHEET = "application/vnd.google-apps.spreadsheet"
MIME_SLIDE = "application/vnd.google-apps.presentation"


@dataclass
class UnstructuredItem:
    source_name: str
    source_type: str  # gdrive_doc | gdrive_sheet | gdrive_slide | gchat
    source_item_id: str
    source_uri: str
    title: str
    owner: str
    modified_at: str
    sections: list[tuple[str, str]]  # (structure_path, text)
    allowed_principals: list[str] = field(default_factory=list)
    sheet_tabs: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    deleted: bool = False


def permissions_to_principals(permissions: list[dict[str, Any]]) -> list[str]:
    """Convert Google Drive permissions objects into normalized ACL principal strings."""
    principals: set[str] = set()
    for perm in permissions:
        ptype = perm.get("type", "")
        if ptype == "anyone":
            principals.add("public")
        elif ptype == "domain" and perm.get("domain"):
            principals.add(f"domain:{str(perm['domain']).lower()}")
        elif ptype == "group" and perm.get("emailAddress"):
            principals.add(f"group:{str(perm['emailAddress']).lower()}")
        elif ptype == "user" and perm.get("emailAddress"):
            principals.add(f"user:{str(perm['emailAddress']).lower()}")
    return sorted(principals)


def parse_drive_doc(
    *,
    source_name: str,
    file_meta: dict[str, Any],
    markdown_text: str,
    permissions: list[dict[str, Any]],
) -> UnstructuredItem:
    """Split a Google Doc Markdown export into heading-aware sections."""
    sections: list[tuple[str, str]] = []
    current_heading = "Document"
    buf: list[str] = []
    for line in markdown_text.splitlines():
        if line.startswith("#"):
            if buf:
                sections.append((current_heading, "\n".join(buf).strip()))
                buf = []
            current_heading = line.lstrip("#").strip() or "Section"
        else:
            buf.append(line)
    if buf:
        text = "\n".join(buf).strip()
        if text:
            sections.append((current_heading, text))
    if not sections and markdown_text.strip():
        sections = [("Document", markdown_text.strip())]

    owners = file_meta.get("owners") or []
    owner = owners[0].get("emailAddress", "unknown") if owners else "unknown"
    return UnstructuredItem(
        source_name=source_name,
        source_type="gdrive_doc",
        source_item_id=str(file_meta["id"]),
        source_uri=str(file_meta.get("webViewLink", f"https://docs.google.com/document/d/{file_meta['id']}")),
        title=str(file_meta.get("name", file_meta["id"])),
        owner=owner,
        modified_at=str(file_meta.get("modifiedTime", "")),
        sections=sections,
        allowed_principals=permissions_to_principals(permissions),
    )


def parse_drive_slides(
    *,
    source_name: str,
    file_meta: dict[str, Any],
    slides: list[dict[str, Any]],
    permissions: list[dict[str, Any]],
) -> UnstructuredItem:
    """Extract per-slide body text and speaker notes."""
    sections: list[tuple[str, str]] = []
    for idx, slide in enumerate(slides, start=1):
        body = str(slide.get("body", "")).strip()
        notes = str(slide.get("speaker_notes", "")).strip()
        combined = f"{body}\nNotes: {notes}".strip() if notes else body
        if combined:
            sections.append((f"Slide {idx}", combined))
    owners = file_meta.get("owners") or []
    owner = owners[0].get("emailAddress", "unknown") if owners else "unknown"
    return UnstructuredItem(
        source_name=source_name,
        source_type="gdrive_slide",
        source_item_id=str(file_meta["id"]),
        source_uri=str(file_meta.get("webViewLink", f"https://docs.google.com/presentation/d/{file_meta['id']}")),
        title=str(file_meta.get("name", file_meta["id"])),
        owner=owner,
        modified_at=str(file_meta.get("modifiedTime", "")),
        sections=sections,
        allowed_principals=permissions_to_principals(permissions),
    )


def parse_drive_sheets(
    *,
    source_name: str,
    file_meta: dict[str, Any],
    tabs: dict[str, list[dict[str, Any]]],
    permissions: list[dict[str, Any]],
) -> UnstructuredItem:
    """Extract per-tab structured rows (for MappingEngine) plus row text summaries."""
    sections: list[tuple[str, str]] = []
    for tab_name, rows in tabs.items():
        lines = [", ".join(f"{k}: {v}" for k, v in row.items() if v is not None) for row in rows]
        if lines:
            sections.append((f"Sheet:{tab_name}", "\n".join(lines)))
    owners = file_meta.get("owners") or []
    owner = owners[0].get("emailAddress", "unknown") if owners else "unknown"
    return UnstructuredItem(
        source_name=source_name,
        source_type="gdrive_sheet",
        source_item_id=str(file_meta["id"]),
        source_uri=str(file_meta.get("webViewLink", f"https://docs.google.com/spreadsheets/d/{file_meta['id']}")),
        title=str(file_meta.get("name", file_meta["id"])),
        owner=owner,
        modified_at=str(file_meta.get("modifiedTime", "")),
        sections=sections,
        allowed_principals=permissions_to_principals(permissions),
        sheet_tabs=tabs,
    )


def _resolve_google_credentials(
    credentials_path: str | None,
    scopes: list[str],
    delegated_user: str | None = None,
) -> Any:
    """Load Google Service Account or OAuth2 Authorized User credentials (supports env:// path)."""
    import json
    import os
    from pathlib import Path

    if credentials_path and credentials_path.startswith("env://"):
        env_var = credentials_path.split("://", 1)[1]
        credentials_path = os.environ.get(env_var)
    if not credentials_path:
        credentials_path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
    if not credentials_path:
        raise ValueError(
            "Google credentials path is required (set credentials_path or GOOGLE_APPLICATION_CREDENTIALS)"
        )
    raw = json.loads(Path(credentials_path).read_text(encoding="utf-8"))
    if raw.get("type") == "service_account":
        from google.oauth2 import service_account

        creds = service_account.Credentials.from_service_account_info(raw, scopes=scopes)
        if delegated_user:
            creds = creds.with_subject(delegated_user)
        return creds
    from google.oauth2.credentials import Credentials

    return Credentials.from_authorized_user_info(raw, scopes=scopes)


class GoogleDriveSourceConnector:
    """Live Google Drive API v3 connector with changes.list incremental sync and ACL capture (FR-027..FR-031)."""

    SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]

    def __init__(
        self,
        *,
        source_name: str,
        folder_ids: list[str] | None = None,
        credentials_path: str | None = None,
        delegated_user: str | None = None,
        drive_id: str | None = None,
        service: Any = None,
    ) -> None:
        self.source_name = source_name
        self.folder_ids = list(folder_ids or [])
        self.credentials_path = credentials_path
        self.delegated_user = delegated_user
        self.drive_id = drive_id
        self._service = service

    def _get_service(self) -> Any:
        if self._service is not None:
            return self._service
        from googleapiclient.discovery import build

        creds = _resolve_google_credentials(
            self.credentials_path, self.SCOPES, delegated_user=self.delegated_user
        )
        self._service = build("drive", "v3", credentials=creds, cache_discovery=False)
        return self._service

    def _list_permissions(self, svc: Any, file_id: str) -> list[dict[str, Any]]:
        try:
            resp = (
                svc.permissions()
                .list(
                    fileId=file_id,
                    fields="permissions(type,emailAddress,domain,role)",
                    supportsAllDrives=True,
                )
                .execute()
            )
            return list(resp.get("permissions") or [])
        except Exception:
            # Fail-closed: if permissions cannot be read, return empty list (invisible to non-owners)
            return []

    def _export_file_as_item(self, svc: Any, file_meta: dict[str, Any]) -> UnstructuredItem | None:
        file_id = str(file_meta["id"])
        mime = str(file_meta.get("mimeType", ""))
        perms = self._list_permissions(svc, file_id)

        if mime == MIME_DOC:
            raw = svc.files().export(fileId=file_id, mimeType="text/markdown").execute()
            text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
            return parse_drive_doc(
                source_name=self.source_name,
                file_meta=file_meta,
                markdown_text=text,
                permissions=perms,
            )
        if mime == MIME_SHEET:
            import csv
            import io

            raw = svc.files().export(fileId=file_id, mimeType="text/csv").execute()
            text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
            rows = [dict(r) for r in csv.DictReader(io.StringIO(text))]
            return parse_drive_sheets(
                source_name=self.source_name,
                file_meta=file_meta,
                tabs={"Sheet1": rows},
                permissions=perms,
            )
        if mime == MIME_SLIDE:
            raw = svc.files().export(fileId=file_id, mimeType="text/plain").execute()
            text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
            slides = [{"body": chunk.strip()} for chunk in text.split("\n\n") if chunk.strip()]
            return parse_drive_slides(
                source_name=self.source_name,
                file_meta=file_meta,
                slides=slides,
                permissions=perms,
            )
        return None

    def fetch_items(self, watermark: str | None = None) -> tuple[list[UnstructuredItem], str]:
        """Fetch new/updated/deleted Drive files incrementally using changes.list page tokens."""
        svc = self._get_service()
        items: list[UnstructuredItem] = []

        if watermark is None:
            # Initial sync: capture startPageToken before listing so concurrent changes are never missed
            token_resp = svc.changes().getStartPageToken(supportsAllDrives=True).execute()
            next_token = str(token_resp.get("startPageToken", "1"))
            supported_mimes = (MIME_DOC, MIME_SHEET, MIME_SLIDE)
            mime_filter = " or ".join(f"mimeType='{m}'" for m in supported_mimes)
            q_parts = [f"({mime_filter})", "trashed=false"]
            if self.folder_ids:
                for fid in self.folder_ids:
                    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", fid):
                        raise ValueError(f"Invalid Google Drive folder_id: {fid!r}")
                folder_q = " or ".join(f"'{fid}' in parents" for fid in self.folder_ids)
                q_parts.append(f"({folder_q})")
            query = " and ".join(q_parts)

            page_token: str | None = None
            while True:
                kwargs: dict[str, Any] = {
                    "q": query,
                    "fields": "nextPageToken,files(id,name,mimeType,webViewLink,owners,modifiedTime,trashed)",
                    "supportsAllDrives": True,
                    "includeItemsFromAllDrives": True,
                    "pageSize": 100,
                }
                if self.drive_id:
                    kwargs["driveId"] = self.drive_id
                    kwargs["corpora"] = "drive"
                if page_token:
                    kwargs["pageToken"] = page_token
                resp = svc.files().list(**kwargs).execute()
                for fmeta in resp.get("files") or []:
                    item = self._export_file_as_item(svc, fmeta)
                    if item is not None:
                        items.append(item)
                page_token = resp.get("nextPageToken")
                if not page_token:
                    break
            return items, next_token

        # Incremental sync via changes.list
        curr_token: str | None = watermark
        next_token = watermark
        while curr_token:
            resp = (
                svc.changes()
                .list(
                    pageToken=curr_token,
                    fields="nextPageToken,newStartPageToken,changes(fileId,removed,file(id,name,mimeType,webViewLink,owners,modifiedTime,trashed))",
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                    pageSize=100,
                )
                .execute()
            )
            for ch in resp.get("changes") or []:
                fid = str(ch.get("fileId") or (ch.get("file") or {}).get("id", ""))
                fmeta = ch.get("file") or {}
                if ch.get("removed") or fmeta.get("trashed"):
                    if fid:
                        items.append(
                            UnstructuredItem(
                                source_name=self.source_name,
                                source_type="gdrive_doc",
                                source_item_id=fid,
                                source_uri=f"https://drive.google.com/file/d/{fid}",
                                title=str(fmeta.get("name", fid)),
                                owner="unknown",
                                modified_at="",
                                sections=[],
                                deleted=True,
                            )
                        )
                elif fmeta:
                    item = self._export_file_as_item(svc, fmeta)
                    if item is not None:
                        items.append(item)
            if resp.get("newStartPageToken"):
                next_token = str(resp["newStartPageToken"])
            curr_token = resp.get("nextPageToken")
        return items, next_token
