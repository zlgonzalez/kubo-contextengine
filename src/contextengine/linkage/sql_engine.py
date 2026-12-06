"""Default SQL-equivalent record linkage engine (trigram, Jaro-Winkler, Levenshtein, blocking, incremental)."""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import datetime
from typing import Any, Literal

from contextengine.db.backend import InMemoryStore
from contextengine.linkage.clusters import ClusterManager
from contextengine.linkage.interface import (
    BlockingRuleSpec,
    ComparisonRuleSpec,
    EvalMetricsReport,
    LinkageRulesetSpec,
    LinkageRunResult,
    ScoreBreakdown,
)
from contextengine.linkage.ledger import LinkageLedger, canonical_pair


def _normalize(value: Any) -> str:
    if value is None:
        return ""
    return " ".join(str(value).strip().lower().split())


def _trigrams(text: str) -> set[str]:
    padded = f"  {text} "
    return {padded[i : i + 3] for i in range(max(0, len(padded) - 2))}


def trigram_similarity(a: str, b: str) -> float:
    na, nb = _normalize(a), _normalize(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    ta, tb = _trigrams(na), _trigrams(nb)
    return len(ta & tb) / max(1, len(ta | tb))


def levenshtein_similarity(a: str, b: str) -> float:
    na, nb = _normalize(a), _normalize(b)
    if not na and not nb:
        return 1.0
    if not na or not nb:
        return 0.0
    m, n = len(na), len(nb)
    prev = list(range(n + 1))
    for i in range(1, m + 1):
        curr = [i] + [0] * n
        for j in range(1, n + 1):
            cost = 0 if na[i - 1] == nb[j - 1] else 1
            curr[j] = min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + cost)
        prev = curr
    return 1.0 - (prev[n] / max(m, n))


def jaro_winkler_similarity(a: str, b: str) -> float:
    s1, s2 = _normalize(a), _normalize(b)
    if not s1 or not s2:
        return 0.0
    if s1 == s2:
        return 1.0
    len1, len2 = len(s1), len(s2)
    match_dist = max(len1, len2) // 2 - 1
    s1_matches = [False] * len1
    s2_matches = [False] * len2
    matches = 0
    for i in range(len1):
        start = max(0, i - match_dist)
        end = min(i + match_dist + 1, len2)
        for j in range(start, end):
            if s2_matches[j] or s1[i] != s2[j]:
                continue
            s1_matches[i] = True
            s2_matches[j] = True
            matches += 1
            break
    if matches == 0:
        return 0.0
    k = 0
    transpositions = 0
    for i in range(len1):
        if not s1_matches[i]:
            continue
        while not s2_matches[k]:
            k += 1
        if s1[i] != s2[k]:
            transpositions += 1
        k += 1
    jaro = (matches / len1 + matches / len2 + (matches - transpositions / 2) / matches) / 3.0
    prefix = 0
    for c1, c2 in zip(s1[:4], s2[:4], strict=False):
        if c1 == c2:
            prefix += 1
        else:
            break
    return jaro + prefix * 0.1 * (1.0 - jaro)


def compare_field(val_a: Any, val_b: Any, comp: ComparisonRuleSpec) -> float:
    if val_a is None or val_b is None:
        return 0.0
    if comp.comparator == "exact":
        return 1.0 if str(val_a) == str(val_b) else 0.0
    if comp.comparator == "normalized_exact":
        na, nb = _normalize(val_a), _normalize(val_b)
        return 1.0 if (na and na == nb) else 0.0
    if comp.comparator == "jaro_winkler":
        return jaro_winkler_similarity(str(val_a), str(val_b))
    if comp.comparator == "trigram":
        return trigram_similarity(str(val_a), str(val_b))
    if comp.comparator == "levenshtein":
        return levenshtein_similarity(str(val_a), str(val_b))
    if comp.comparator == "numeric_tolerance":
        try:
            diff = abs(float(val_a) - float(val_b))
            return 1.0 if diff <= comp.tolerance else max(0.0, 1.0 - diff / max(1.0, abs(float(val_a))))
        except (TypeError, ValueError):
            return 0.0
    if comp.comparator == "date_proximity":
        try:
            da = datetime.fromisoformat(str(val_a).replace("Z", "+00:00"))
            db = datetime.fromisoformat(str(val_b).replace("Z", "+00:00"))
            days = abs((da - db).total_seconds()) / 86400.0
            tol = comp.tolerance or 7.0
            return 1.0 if days <= tol else max(0.0, 1.0 - days / (tol * 4.0))
        except ValueError:
            return 0.0
    if comp.comparator == "embedding_cosine":
        if isinstance(val_a, list) and isinstance(val_b, list) and len(val_a) == len(val_b):
            dot = sum(float(x) * float(y) for x, y in zip(val_a, val_b, strict=False))
            norm_a = math.sqrt(sum(float(x) ** 2 for x in val_a))
            norm_b = math.sqrt(sum(float(y) ** 2 for y in val_b))
            return max(0.0, dot / (norm_a * norm_b)) if (norm_a > 0 and norm_b > 0) else 0.0
        return trigram_similarity(str(val_a), str(val_b))
    return 0.0


def _extract_field(rec: dict[str, Any], field_name: str) -> Any:
    if field_name in rec:
        return rec[field_name]
    return rec.get("properties", {}).get(field_name)


class PostgresSqlLinkageEngine:
    """Default SQL/in-memory incremental linkage engine with blocking, scoring, and evaluation."""

    def __init__(self, store: InMemoryStore) -> None:
        self.store = store
        self.ledger = LinkageLedger(store)
        self.clusters = ClusterManager(store)

    def score_pair(
        self, ruleset: LinkageRulesetSpec, rec_a: dict[str, Any], rec_b: dict[str, Any]
    ) -> ScoreBreakdown:
        field_scores: dict[str, float] = {}
        weighted_sum = 0.0
        total_weight = sum(c.weight for c in ruleset.comparisons) or 1.0

        for comp in ruleset.comparisons:
            va = _extract_field(rec_a, comp.field)
            vb = _extract_field(rec_b, comp.field)
            score = compare_field(va, vb, comp)
            field_scores[comp.field] = round(score, 4)
            weighted_sum += score * comp.weight

        total = round(weighted_sum / total_weight, 4)
        outcome: Literal["match", "possible", "non_match"]
        if total >= ruleset.thresholds.match:
            outcome = "match"
        elif total >= ruleset.thresholds.possible:
            outcome = "possible"
        else:
            outcome = "non_match"

        return ScoreBreakdown(
            node_a_id=str(rec_a.get("node_id", "")),
            node_b_id=str(rec_b.get("node_id", "")),
            field_scores=field_scores,
            total_score=total,
            outcome=outcome,
        )

    def _blocking_keys(self, rec: dict[str, Any], rule: BlockingRuleSpec) -> list[str]:
        val = _normalize(_extract_field(rec, rule.field))
        if not val:
            return []
        if rule.type == "normalized_exact":
            return [f"eq:{rule.field}:{val}"]
        if rule.type == "prefix":
            return [f"pre:{rule.field}:{val[: rule.length]}"]
        if rule.type == "trigram":
            return [f"tri:{rule.field}:{t}" for t in list(_trigrams(val))[:8]]
        if rule.type == "alias":
            nid = rec.get("node_id")
            keys = [f"al:{val}"]
            if nid:
                for (anid, norm_al) in self.store.aliases:
                    if anid == nid:
                        keys.append(f"al:{norm_al}")
            return keys
        return []

    def generate_candidates(
        self, ruleset: LinkageRulesetSpec, changed_node_ids: list[str]
    ) -> list[tuple[str, str]]:
        """Generate deduplicated candidate pairs for changed nodes using blocking with max_block_size cap."""
        allowed_types = set(ruleset.entity_types)
        eligible = [
            v for v in self.store.vertices.values() if v["entity_type"] in allowed_types
        ]
        blocks: dict[str, list[str]] = defaultdict(list)
        for v in eligible:
            for rule in ruleset.blocking:
                for key in self._blocking_keys(v, rule):
                    blocks[key].append(v["node_id"])

        changed_set = set(changed_node_ids)
        pairs: set[tuple[str, str]] = set()
        for members in blocks.values():
            if len(members) < 2:
                continue
            capped = members[: ruleset.max_block_size]
            if not (set(capped) & changed_set):
                continue
            for nid in capped:
                if nid not in changed_set:
                    continue
                for other in capped:
                    if other == nid:
                        continue
                    pairs.add(canonical_pair(nid, other))
        return sorted(pairs)

    def run_incremental(
        self, ruleset: LinkageRulesetSpec, changed_node_ids: list[str]
    ) -> LinkageRunResult:
        """Incrementally evaluate candidate pairs for changed_node_ids and materialize SAME_AS edges."""
        res = LinkageRunResult()
        candidates = self.generate_candidates(ruleset, changed_node_ids)
        res.candidates_evaluated = len(candidates)

        for a_id, b_id in candidates:
            with self.store.lock:
                if self.ledger.has_human_decision("pair", a_id, b_id):
                    res.skipped_human_override += 1
                    continue
                va = self.store.vertices.get(a_id)
                vb = self.store.vertices.get(b_id)
                if va is None or vb is None:
                    continue
                breakdown = self.score_pair(ruleset, va, vb)
                dec, review = self.ledger.record_rule_decision(
                    kind="pair",
                    node_a_id=a_id,
                    node_b_id=b_id,
                    ruleset_id=ruleset.id or None,
                    ruleset_version=ruleset.version,
                    field_scores=breakdown.field_scores,
                    total_score=breakdown.total_score,
                    outcome=breakdown.outcome,
                )
                if dec is None:
                    res.skipped_human_override += 1
                    continue
                if breakdown.outcome == "match":
                    self.clusters.upsert_same_as_edge(
                        a_id,
                        b_id,
                        decision_id=dec["decision_id"],
                        score=breakdown.total_score,
                        outcome=breakdown.outcome,
                        ruleset_id=ruleset.id or ruleset.name,
                        ruleset_version=ruleset.version,
                        decided_at=dec["decided_at"],
                    )
                    res.matches_created += 1
                elif breakdown.outcome == "possible":
                    self.clusters.remove_same_as_edge(a_id, b_id)
                    if review is not None:
                        res.possible_queued += 1
                else:
                    self.clusters.remove_same_as_edge(a_id, b_id)
                    res.non_matches += 1
        return res

    def test_ruleset(
        self, ruleset: LinkageRulesetSpec, labeled_pairs: list[dict[str, Any]]
    ) -> EvalMetricsReport:
        """Evaluate a ruleset in dry-run mode against labeled match/non-match pairs (FR-015)."""
        tp = fp = fn = tn = possible = 0
        scored: list[tuple[float, bool]] = []
        for item in labeled_pairs:
            bd = self.score_pair(ruleset, item["record_a"], item["record_b"])
            is_match = bool(item["is_match"])
            scored.append((bd.total_score, is_match))
            if bd.outcome == "match":
                if is_match:
                    tp += 1
                else:
                    fp += 1
            elif bd.outcome == "possible":
                possible += 1
                if is_match:
                    fn += 1
                else:
                    tn += 1
            else:
                if is_match:
                    fn += 1
                else:
                    tn += 1

        precision = tp / (tp + fp) if (tp + fp) > 0 else 1.0
        recall = tp / (tp + fn) if (tp + fn) > 0 else 1.0
        f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0

        sweep = []
        for t in (0.60, 0.70, 0.75, 0.80, 0.85, 0.90):
            s_tp = sum(1 for sc, m in scored if sc >= t and m)
            s_fp = sum(1 for sc, m in scored if sc >= t and not m)
            s_fn = sum(1 for sc, m in scored if sc < t and m)
            s_p = s_tp / (s_tp + s_fp) if (s_tp + s_fp) else 1.0
            s_r = s_tp / (s_tp + s_fn) if (s_tp + s_fn) else 1.0
            s_f1 = (2 * s_p * s_r / (s_p + s_r)) if (s_p + s_r) else 0.0
            sweep.append({"threshold": t, "precision": round(s_p, 4), "recall": round(s_r, 4), "f1": round(s_f1, 4)})

        return EvalMetricsReport(
            precision=round(precision, 4),
            recall=round(recall, 4),
            f1=round(f1, 4),
            tp=tp,
            fp=fp,
            fn=fn,
            tn=tn,
            possible_count=possible,
            threshold_sweep=sweep,
        )
