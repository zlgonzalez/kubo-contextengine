"""Google Chat connector (spaces.messages.list, thread grouping, space membership ACLs)."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from contextengine.connectors.gdrive import UnstructuredItem


def group_chat_messages_into_threads(
    *,
    source_name: str,
    space_id: str,
    space_name: str,
    messages: list[dict[str, Any]],
    member_emails: list[str],
) -> list[UnstructuredItem]:
    """Group Google Chat messages by thread while preserving sender identity, timestamps, and links."""
    by_thread: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for msg in messages:
        thread_key = str(msg.get("thread", {}).get("name") or msg.get("name") or "default")
        by_thread[thread_key].append(msg)

    principals = sorted({f"user:{e.strip().lower()}" for e in member_emails if e.strip()})
    items: list[UnstructuredItem] = []

    for thread_id, thread_msgs in by_thread.items():
        ordered = sorted(thread_msgs, key=lambda m: str(m.get("createTime", "")))
        lines: list[str] = []
        last_ts = ""
        first_sender = "unknown"
        for idx, msg in enumerate(ordered):
            sender = str(
                msg.get("sender", {}).get("email")
                or msg.get("sender", {}).get("displayName")
                or "unknown"
            )
            if idx == 0:
                first_sender = sender
            ts = str(msg.get("createTime", ""))
            if ts > last_ts:
                last_ts = ts
            text = str(msg.get("text", "")).strip()
            attachments = msg.get("attachment") or []
            att_str = (
                " [attachments: "
                + ", ".join(str(a.get("contentName") or a.get("downloadUri", "")) for a in attachments)
                + "]"
                if attachments
                else ""
            )
            lines.append(f"[{ts}] {sender}: {text}{att_str}")

        items.append(
            UnstructuredItem(
                source_name=source_name,
                source_type="gchat",
                source_item_id=f"{space_id}:{thread_id}",
                source_uri=f"https://chat.google.com/room/{space_id}/{thread_id}",
                title=f"{space_name} ({thread_id})",
                owner=first_sender,
                modified_at=last_ts,
                sections=[(f"Thread:{thread_id}", "\n".join(lines))],
                allowed_principals=principals,
            )
        )
    return items


class GoogleChatSourceConnector:
    """Live Google Chat API v1 connector with space allowlist, thread grouping, and member ACLs (FR-032..FR-033)."""

    SCOPES = [
        "https://www.googleapis.com/auth/chat.messages.readonly",
        "https://www.googleapis.com/auth/chat.memberships.readonly",
        "https://www.googleapis.com/auth/chat.spaces.readonly",
    ]

    def __init__(
        self,
        *,
        source_name: str,
        space_allowlist: list[str],
        credentials_path: str | None = None,
        delegated_user: str | None = None,
        service: Any = None,
    ) -> None:
        self.source_name = source_name
        self.space_allowlist = [
            s if s.startswith("spaces/") else f"spaces/{s}" for s in space_allowlist if s.strip()
        ]
        self.credentials_path = credentials_path
        self.delegated_user = delegated_user
        self._service = service

    def _get_service(self) -> Any:
        if self._service is not None:
            return self._service
        from googleapiclient.discovery import build

        from contextengine.connectors.gdrive import _resolve_google_credentials

        creds = _resolve_google_credentials(
            self.credentials_path, self.SCOPES, delegated_user=self.delegated_user
        )
        self._service = build("chat", "v1", credentials=creds, cache_discovery=False)
        return self._service

    def _list_space_members(self, svc: Any, space_resource: str) -> list[str]:
        emails: list[str] = []
        page_token: str | None = None
        while True:
            kwargs: dict[str, Any] = {"parent": space_resource, "pageSize": 100}
            if page_token:
                kwargs["pageToken"] = page_token
            resp = svc.spaces().members().list(**kwargs).execute()
            for mem in resp.get("memberships") or []:
                member = mem.get("member") or {}
                email = member.get("email") or member.get("name")
                if email:
                    emails.append(str(email))
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return emails

    def fetch_items(self, watermark: str | None = None) -> tuple[list[UnstructuredItem], str]:
        """Poll messages incrementally per allowlisted space using createTime watermarks."""
        svc = self._get_service()
        all_items: list[UnstructuredItem] = []
        latest_ts = watermark or ""

        for space_resource in self.space_allowlist:
            space_id = space_resource.split("/", 1)[1]
            try:
                space_meta = svc.spaces().get(name=space_resource).execute()
                space_name = str(space_meta.get("displayName") or space_id)
            except Exception:
                space_name = space_id

            member_emails = self._list_space_members(svc, space_resource)
            messages: list[dict[str, Any]] = []
            page_token: str | None = None
            while True:
                kwargs: dict[str, Any] = {
                    "parent": space_resource,
                    "pageSize": 100,
                    "orderBy": "createTime asc",
                }
                if watermark:
                    from datetime import UTC, datetime

                    try:
                        parsed_ts = datetime.fromisoformat(watermark.replace("Z", "+00:00"))
                    except ValueError as exc:
                        raise ValueError(f"Invalid RFC3339 Google Chat watermark: {watermark!r}") from exc
                    safe_ts = parsed_ts.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
                    kwargs["filter"] = f'createTime > "{safe_ts}"'
                if page_token:
                    kwargs["pageToken"] = page_token
                resp = svc.spaces().messages().list(**kwargs).execute()
                batch = list(resp.get("messages") or [])
                messages.extend(batch)
                for m in batch:
                    ts = str(m.get("createTime", ""))
                    if ts > latest_ts:
                        latest_ts = ts
                page_token = resp.get("nextPageToken")
                if not page_token:
                    break

            if messages:
                all_items.extend(
                    group_chat_messages_into_threads(
                        source_name=self.source_name,
                        space_id=space_id,
                        space_name=space_name,
                        messages=messages,
                        member_emails=member_emails,
                    )
                )

        return all_items, latest_ts or (watermark or "")
