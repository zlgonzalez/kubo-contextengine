"""Fast alias/name dictionary pre-pass over graph_mirror.alias (T034)."""

from __future__ import annotations

import re
from dataclasses import dataclass

from contextengine.db.backend import InMemoryStore


@dataclass(frozen=True)
class DictionaryHit:
    node_id: str
    entity_type: str
    surface_text: str
    span_start: int
    span_end: int


class AliasDictionaryMatcher:
    """Finds exact/word-boundary matches of known entity names & aliases in text before LLM calls."""

    def __init__(self, store: InMemoryStore) -> None:
        self.store = store

    def match_text(self, text: str) -> list[DictionaryHit]:
        if not text or not self.store.aliases:
            return []
        hits: list[DictionaryHit] = []
        seen_spans: set[tuple[int, int, str]] = set()
        # Sort longest alias first so full names match before shorter substrings
        entries = sorted(
            self.store.aliases.values(),
            key=lambda a: len(a["alias"]),
            reverse=True,
        )
        for entry in entries:
            alias = entry["alias"].strip()
            if len(alias) < 2:
                continue
            pattern = re.compile(rf"(?<!\w){re.escape(alias)}(?!\w)", re.IGNORECASE)
            for m in pattern.finditer(text):
                key = (m.start(), m.end(), entry["node_id"])
                if key in seen_spans:
                    continue
                seen_spans.add(key)
                hits.append(
                    DictionaryHit(
                        node_id=entry["node_id"],
                        entity_type=entry["entity_type"],
                        surface_text=m.group(0),
                        span_start=m.start(),
                        span_end=m.end(),
                    )
                )
        return sorted(hits, key=lambda h: (h.span_start, -(h.span_end - h.span_start)))
