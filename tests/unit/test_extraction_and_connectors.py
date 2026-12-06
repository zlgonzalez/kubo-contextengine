"""Unit tests for Drive/Chat parsers, dictionary matcher, and gateway retry/validation (T028)."""

from __future__ import annotations

import httpx
import pytest

from contextengine.config import Settings
from contextengine.connectors.gchat import group_chat_messages_into_threads
from contextengine.connectors.gdrive import parse_drive_doc, parse_drive_sheets, parse_drive_slides
from contextengine.db.backend import InMemoryStore
from contextengine.extraction.dictionary import AliasDictionaryMatcher
from contextengine.extraction.extractor import ExtractionPayload
from contextengine.gateway.client import AIGatewayClient, GatewayError


def test_drive_and_chat_parsers():
    doc = parse_drive_doc(
        source_name="drive",
        file_meta={"id": "d1", "name": "Spec", "modifiedTime": "2026-11-01T00:00:00Z"},
        markdown_text="# Intro\nHello\n## Details\nWorld",
        permissions=[{"type": "domain", "domain": "example.com"}],
    )
    assert len(doc.sections) == 2
    assert doc.allowed_principals == ["domain:example.com"]

    slides = parse_drive_slides(
        source_name="drive",
        file_meta={"id": "s1", "name": "Deck"},
        slides=[{"body": "Slide 1 text", "speaker_notes": "Say hi"}],
        permissions=[{"type": "anyone"}],
    )
    assert "Notes: Say hi" in slides.sections[0][1]

    sheet = parse_drive_sheets(
        source_name="drive",
        file_meta={"id": "sh1", "name": "Accounts"},
        tabs={"Sheet1": [{"id": "1", "name": "Acme"}]},
        permissions=[{"type": "user", "emailAddress": "alice@example.com"}],
    )
    assert "Sheet1" in sheet.sheet_tabs

    threads = group_chat_messages_into_threads(
        source_name="chat",
        space_id="sp1",
        space_name="Eng",
        messages=[{"name": "m1", "thread": {"name": "t1"}, "createTime": "2026-11-01", "sender": {"email": "a@x.com"}, "text": "Hi"}],
        member_emails=["a@x.com"],
    )
    assert len(threads) == 1
    assert threads[0].allowed_principals == ["user:a@x.com"]


def test_dictionary_alias_prepass():
    store = InMemoryStore()
    store.aliases[("Customer:1", "acme")] = {"node_id": "Customer:1", "entity_type": "Customer", "alias": "Acme", "normalized_alias": "acme", "source": "mapping"}
    hits = AliasDictionaryMatcher(store).match_text("We met with Acme yesterday.")
    assert len(hits) == 1
    assert hits[0].node_id == "Customer:1"


def test_gateway_retry_and_malformed_output_rejection():
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] < 2:
            return httpx.Response(429, text="rate limited")
        return httpx.Response(200, json={"choices": [{"message": {"content": "NOT_VALID_JSON"}}]})

    client = AIGatewayClient(
        Settings(AI_GATEWAY_MAX_RETRIES=2),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep_fn=lambda _: None,
    )
    with pytest.raises(GatewayError):
        client.extract_structured("hello", "sys", ExtractionPayload)
    assert attempts["n"] == 2
