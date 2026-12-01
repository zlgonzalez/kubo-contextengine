"""In-memory transactional storage backend mirroring data-model.md schemas.

Used for fast deterministic unit/contract/integration/security tests and local
dev mode, while PostgresDatabase + AgeGraphClient provide the live PostgreSQL 16 +
Apache AGE runtime.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class InMemoryStore:
    """In-memory mirror of the PostgreSQL schemas defined in data-model.md."""

    entity_types: list[dict[str, Any]] = field(default_factory=list)
    relationship_types: list[dict[str, Any]] = field(default_factory=list)
    sources: dict[str, dict[str, Any]] = field(default_factory=dict)
    mappings: list[dict[str, Any]] = field(default_factory=list)
    linkage_rulesets: list[dict[str, Any]] = field(default_factory=list)

    vertices: dict[str, dict[str, Any]] = field(default_factory=dict)
    edges: dict[str, dict[str, Any]] = field(default_factory=dict)
    aliases: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    identity_clusters: dict[str, str] = field(default_factory=dict)

    decisions: dict[str, dict[str, Any]] = field(default_factory=dict)
    review_queue: dict[str, dict[str, Any]] = field(default_factory=dict)

    chunk_cache: dict[tuple[str, str, str, str], dict[str, Any]] = field(default_factory=dict)
    mentions: dict[str, dict[str, Any]] = field(default_factory=dict)

    item_acls: dict[tuple[str, str], list[str]] = field(default_factory=dict)
    principal_groups: dict[str, set[str]] = field(default_factory=dict)

    audit_logs: list[dict[str, Any]] = field(default_factory=list)
    eval_question_sets: dict[str, dict[str, Any]] = field(default_factory=dict)
    eval_runs: dict[str, dict[str, Any]] = field(default_factory=dict)

    age_vlabels: set[str] = field(default_factory=lambda: {"Chunk"})
    age_elabels: set[str] = field(default_factory=lambda: {"MENTIONS", "SAME_AS", "POSSIBLE_SAME_AS"})

    def count_vertices(self, entity_type: str | None = None) -> int:
        if entity_type is None:
            return len(self.vertices)
        return sum(1 for v in self.vertices.values() if v["entity_type"] == entity_type)

    def find_vertex_by_key(self, entity_type: str, normalized_key: str) -> dict[str, Any] | None:
        key_lower = normalized_key.strip().lower()
        for v in self.vertices.values():
            if v["entity_type"] == entity_type and (v.get("normalized_key") or "").lower() == key_lower:
                return v
        return None
