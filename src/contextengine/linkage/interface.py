"""Pluggable LinkageEngine protocol and LinkageRulesetSpec models (FR-010..FR-015)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field, model_validator

ComparatorType = Literal[
    "exact",
    "normalized_exact",
    "jaro_winkler",
    "trigram",
    "levenshtein",
    "numeric_tolerance",
    "date_proximity",
    "embedding_cosine",
]


class BlockingRuleSpec(BaseModel):
    type: Literal["normalized_exact", "prefix", "trigram", "alias"] = "normalized_exact"
    field: str = "label"
    length: int = 3
    min_similarity: float = 0.4


class ComparisonRuleSpec(BaseModel):
    field: str
    comparator: ComparatorType = "jaro_winkler"
    weight: float = Field(gt=0.0, le=1.0)
    tolerance: float = 0.0


class ThresholdsSpec(BaseModel):
    match: float = Field(ge=0.0, le=1.0, default=0.85)
    possible: float = Field(ge=0.0, le=1.0, default=0.65)

    @model_validator(mode="after")
    def validate_order(self) -> ThresholdsSpec:
        if self.possible > self.match:
            raise ValueError("thresholds.possible must be <= thresholds.match")
        return self


class LinkageRulesetSpec(BaseModel):
    """Conforms to data-model.md#registry.linkage_ruleset and contracts/specs-schema.md."""

    id: str = ""
    name: str
    version: int = 1
    kind: Literal["pair", "mention"] = "pair"
    engine: Literal["sql", "splink"] = "sql"
    entity_types: list[str] = Field(min_length=1)
    max_block_size: int = Field(ge=2, default=500)
    blocking: list[BlockingRuleSpec] = Field(min_length=1)
    comparisons: list[ComparisonRuleSpec] = Field(min_length=1)
    thresholds: ThresholdsSpec = Field(default_factory=ThresholdsSpec)


@dataclass
class ScoreBreakdown:
    node_a_id: str
    node_b_id: str
    field_scores: dict[str, float]
    total_score: float
    outcome: Literal["match", "possible", "non_match"]


@dataclass
class LinkageRunResult:
    candidates_evaluated: int = 0
    matches_created: int = 0
    possible_queued: int = 0
    non_matches: int = 0
    skipped_human_override: int = 0


@dataclass
class EvalMetricsReport:
    precision: float
    recall: float
    f1: float
    tp: int
    fp: int
    fn: int
    tn: int
    possible_count: int = 0
    threshold_sweep: list[dict[str, Any]] = field(default_factory=list)


class LinkageEngine(Protocol):
    def score_pair(
        self, ruleset: LinkageRulesetSpec, rec_a: dict[str, Any], rec_b: dict[str, Any]
    ) -> ScoreBreakdown: ...

    def run_incremental(
        self, ruleset: LinkageRulesetSpec, changed_node_ids: list[str]
    ) -> LinkageRunResult: ...

    def test_ruleset(
        self, ruleset: LinkageRulesetSpec, labeled_pairs: list[dict[str, Any]]
    ) -> EvalMetricsReport: ...
