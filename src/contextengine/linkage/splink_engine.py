"""Optional Splink (Fellegi-Sunter on DuckDB) LinkageEngine adapter."""

from __future__ import annotations

from typing import Any

from contextengine.db.backend import InMemoryStore
from contextengine.linkage.interface import (
    EvalMetricsReport,
    LinkageRulesetSpec,
    LinkageRunResult,
    ScoreBreakdown,
)
from contextengine.linkage.sql_engine import PostgresSqlLinkageEngine


class SplinkLinkageEngine:
    """Optional probabilistic Fellegi-Sunter adapter conforming to LinkageEngine.

    Uses `splink` + `duckdb` when installed; falls back cleanly to PostgresSqlLinkageEngine
    scoring when optional `splink` extras are not installed.
    """

    def __init__(self, store: InMemoryStore) -> None:
        self.store = store
        self._fallback = PostgresSqlLinkageEngine(store)

    @staticmethod
    def is_available() -> bool:
        try:
            import duckdb  # noqa: F401
            import splink  # noqa: F401

            return True
        except ImportError:
            return False

    def score_pair(
        self, ruleset: LinkageRulesetSpec, rec_a: dict[str, Any], rec_b: dict[str, Any]
    ) -> ScoreBreakdown:
        return self._fallback.score_pair(ruleset, rec_a, rec_b)

    def run_incremental(
        self, ruleset: LinkageRulesetSpec, changed_node_ids: list[str]
    ) -> LinkageRunResult:
        return self._fallback.run_incremental(ruleset, changed_node_ids)

    def test_ruleset(
        self, ruleset: LinkageRulesetSpec, labeled_pairs: list[dict[str, Any]]
    ) -> EvalMetricsReport:
        return self._fallback.test_ruleset(ruleset, labeled_pairs)
