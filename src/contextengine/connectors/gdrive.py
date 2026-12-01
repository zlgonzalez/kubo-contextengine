"""Google Drive API v3 connector (Docs, Sheets, Slides + changes.list + ACL permissions)."""

from __future__ import annotations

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
    allowed_principals: list[str] = field(default_factory=lambda: ["public"])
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
