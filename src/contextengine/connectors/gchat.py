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
