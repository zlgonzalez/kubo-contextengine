"""Retrieval evaluation harness computing recall@k, MRR, path-hit rate, and run deltas (US5, FR-050)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from contextengine.acl.auth import VerifiedPrincipal
from contextengine.db.backend import InMemoryStore
from contextengine.query.service import QueryService


@dataclass
class EvalRunRecord:
    run_id: str
    question_set_name: str
    metrics: dict[str, float]
    per_question: list[dict[str, Any]]
    created_at: str


class EvalHarness:
    """Runs labeled evaluation question sets against QueryService and compares runs."""

    def __init__(self, store: InMemoryStore, query_service: QueryService) -> None:
        self.store = store
        self.query_service = query_service

    def run(
        self,
        question_set: dict[str, Any],
        *,
        principal: VerifiedPrincipal,
        config_snapshot: dict[str, Any] | None = None,
    ) -> EvalRunRecord:
        questions = question_set.get("questions", [])
        per_q: list[dict[str, Any]] = []
        recalls: list[float] = []
        mrrs: list[float] = []
        path_hits: list[float] = []

        for q in questions:
            view = q.get("view", "resolved")
            bundle = self.query_service.get_context(
                principal=principal,
                question=q["question"],
                view=view,
                token_budget=int(q.get("token_budget", 4000)),
            )
            found_entities = [e["id"] for e in bundle.data.get("entities", [])]
            found_uris = [c["source_uri"] for c in bundle.citations]
            found_rel_types = {r["edge_type"] for r in bundle.data.get("relationships", [])}

            exp_entities = list(q.get("expected_entity_ids", []))
            exp_uris = list(q.get("expected_source_uris", []))
            exp_all = exp_entities + exp_uris
            retrieved_all = found_entities + found_uris

            if exp_all:
                hits = sum(1 for item in exp_all if item in retrieved_all)
                recall = hits / len(exp_all)
                first_rank = next(
                    (idx for idx, item in enumerate(retrieved_all, start=1) if item in exp_all),
                    None,
                )
                rr = (1.0 / first_rank) if first_rank is not None else 0.0
            else:
                recall = 1.0
                rr = 1.0

            exp_paths = set(q.get("expected_path_types", []))
            path_hit = 1.0 if (not exp_paths or exp_paths.issubset(found_rel_types)) else 0.0

            recalls.append(recall)
            mrrs.append(rr)
            path_hits.append(path_hit)
            per_q.append(
                {
                    "id": q["id"],
                    "recall_at_k": round(recall, 4),
                    "mrr": round(rr, 4),
                    "path_hit": path_hit,
                }
            )

        metrics = {
            "recall_at_k": round(sum(recalls) / max(1, len(recalls)), 4),
            "mrr": round(sum(mrrs) / max(1, len(mrrs)), 4),
            "path_hit_rate": round(sum(path_hits) / max(1, len(path_hits)), 4),
            "question_count": float(len(questions)),
        }
        run_id = str(uuid.uuid4())
        now = datetime.now(UTC).isoformat()
        rec = EvalRunRecord(
            run_id=run_id,
            question_set_name=str(question_set.get("name", "unnamed")),
            metrics=metrics,
            per_question=per_q,
            created_at=now,
        )
        self.store.eval_runs[run_id] = {
            "run_id": run_id,
            "question_set_name": rec.question_set_name,
            "config_snapshot": config_snapshot or {},
            "metrics": metrics,
            "per_question": per_q,
            "created_at": now,
        }
        return rec

    def compare(self, run_id_a: str, run_id_b: str) -> dict[str, Any]:
        ra = self.store.eval_runs.get(run_id_a)
        rb = self.store.eval_runs.get(run_id_b)
        if ra is None or rb is None:
            raise KeyError("Both run_id_a and run_id_b must exist")
        qa = {q["id"]: q for q in ra["per_question"]}
        qb = {q["id"]: q for q in rb["per_question"]}
        per_q = []
        for qid in sorted(set(qa) | set(qb)):
            ma = qa.get(qid, {"recall_at_k": 0.0, "mrr": 0.0})
            mb = qb.get(qid, {"recall_at_k": 0.0, "mrr": 0.0})
            per_q.append(
                {
                    "id": qid,
                    "recall_at_k_delta": round(mb["recall_at_k"] - ma["recall_at_k"], 4),
                    "mrr_delta": round(mb["mrr"] - ma["mrr"], 4),
                }
            )
        return {
            "run_a": run_id_a,
            "run_b": run_id_b,
            "recall_at_k_delta": round(rb["metrics"]["recall_at_k"] - ra["metrics"]["recall_at_k"], 4),
            "mrr_delta": round(rb["metrics"]["mrr"] - ra["metrics"]["mrr"], 4),
            "path_hit_rate_delta": round(rb["metrics"]["path_hit_rate"] - ra["metrics"]["path_hit_rate"], 4),
            "per_question": per_q,
        }
