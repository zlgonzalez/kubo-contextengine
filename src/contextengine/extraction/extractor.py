"""Schema-guided LLM entity & relationship extraction with chunk-hash + model-version cache."""

from __future__ import annotations

import hashlib
from typing import Any

from pydantic import BaseModel, Field

from contextengine.db.backend import InMemoryStore
from contextengine.gateway.client import AIGatewayClient
from contextengine.registry.store import RegistryStore


class ExtractedMention(BaseModel):
    entity_type: str
    surface_text: str
    span_start: int = 0
    span_end: int = 0
    attributes: dict[str, Any] = Field(default_factory=dict)
    confidence: float = Field(ge=0.0, le=1.0, default=0.85)


class ExtractedRelationship(BaseModel):
    subject: str
    predicate: str
    object: str
    span_start: int = 0
    span_end: int = 0
    confidence: float = Field(ge=0.0, le=1.0, default=0.80)


class ExtractionPayload(BaseModel):
    mentions: list[ExtractedMention] = Field(default_factory=list)
    relationships: list[ExtractedRelationship] = Field(default_factory=list)


def compute_chunk_hash(text: str) -> str:
    normalized = " ".join(text.strip().split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


class EntityExtractor:
    """Runs schema-guided LLM extraction via the LiteLLM gateway, cached by chunk_hash + schema + model."""

    def __init__(
        self,
        store: InMemoryStore,
        registry: RegistryStore,
        gateway: AIGatewayClient | None,
    ) -> None:
        self.store = store
        self.registry = registry
        self.gateway = gateway

    def _build_system_prompt(self) -> str:
        entity_types = self.registry.list_entity_types(status="active")
        rel_types = self.registry.list_relationship_types(status="active")
        lines = [
            "Extract entity mentions and relationships strictly conforming to the active ontology.",
            "Return JSON with top-level keys 'mentions' (list) and 'relationships' (list).",
            "Each item in 'mentions' MUST have: entity_type (str), surface_text (str), "
            "span_start (int >= 0), span_end (int >= 0), confidence (float 0..1), attributes (dict).",
            "Each item in 'relationships' MUST have: subject (str matching a mention surface_text), "
            "predicate (str matching an active relationship type), object (str matching a mention surface_text), "
            "confidence (float 0..1), span_start (int >= 0), span_end (int >= 0).",
            "Active Entity Types:",
        ]
        for et in entity_types:
            lines.append(
                f"- {et['name']} (aliases: {et['aliases']}): {et.get('extraction_guidance') or ''}"
            )
        if rel_types:
            lines.append("Active Relationship Types:")
            for rt in rel_types:
                lines.append(f"- {rt['name']} ({rt['from_types']} -> {rt['to_types']})")
        return "\n".join(lines)

    def extract_chunk(self, text: str) -> tuple[ExtractionPayload, str]:
        """Extract mentions & relationships from text, returning (payload, extraction_version)."""
        chunk_hash = compute_chunk_hash(text)
        schema_ver = self.registry.active_schema_version_hash()
        model_name = self.gateway.settings.extraction_model if self.gateway else "offline"

        # Check cache under store.lock for any entry matching (chunk_hash, schema_ver, model_name, *)
        with self.store.lock:
            for (c_hash, s_ver, m_name, m_ver), cached in self.store.chunk_cache.items():
                if c_hash == chunk_hash and s_ver == schema_ver and m_name == model_name:
                    return ExtractionPayload.model_validate(cached), f"{s_ver}:{m_name}:{m_ver}"

        if self.gateway is None:
            return ExtractionPayload(), f"{schema_ver}:offline:none"

        result = self.gateway.extract_structured(
            prompt=text,
            system_prompt=self._build_system_prompt(),
            response_model=ExtractionPayload,
        )
        payload: ExtractionPayload = result.payload
        cache_key = (chunk_hash, schema_ver, result.model_name, result.model_version)
        with self.store.lock:
            if len(self.store.chunk_cache) >= 4096:
                oldest_key = next(iter(self.store.chunk_cache))
                self.store.chunk_cache.pop(oldest_key, None)
            self.store.chunk_cache[cache_key] = payload.model_dump()
        return payload, f"{schema_ver}:{result.model_name}:{result.model_version}"
