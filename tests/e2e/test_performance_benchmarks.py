"""Performance benchmark tests verifying SC-012 latency & blocking scale targets (T066)."""

from __future__ import annotations

import time

from contextengine.acl.auth import VerifiedPrincipal
from contextengine.db.backend import InMemoryStore
from contextengine.linkage.interface import BlockingRuleSpec, ComparisonRuleSpec, LinkageRulesetSpec
from contextengine.linkage.sql_engine import PostgresSqlLinkageEngine
from contextengine.query.service import QueryService
from contextengine.targets.lancedb_target import ChunkRecord, LanceDBTarget


def test_sc012_query_p95_under_3s_and_subquadratic_blocking():
    store = InMemoryStore()
    lancedb = LanceDBTarget()
    # Populate 500 entities across 50 distinct blocks to verify sub-quadratic blocking
    for i in range(500):
        nid = f"Customer:{i}"
        bucket = f"dom{i % 50}.com"
        store.vertices[nid] = {
            "node_id": nid,
            "entity_type": "Customer",
            "source_system": "iceberg",
            "source_id": "s1",
            "source_item_id": nid,
            "origin": "mapped",
            "label": f"Company {i}",
            "normalized_key": f"company-{i}",
            "properties": {"email_domain": bucket},
            "property_provenance": {},
            "cluster_id": nid,
            "allowed_principals": ["public"],
            "updated_at": "2026-11-30T00:00:00Z",
        }
        store.identity_clusters[nid] = nid

    engine = PostgresSqlLinkageEngine(store)
    ruleset = LinkageRulesetSpec(
        name="bench",
        entity_types=["Customer"],
        max_block_size=20,
        blocking=[BlockingRuleSpec(type="normalized_exact", field="email_domain")],
        comparisons=[ComparisonRuleSpec(field="label", comparator="jaro_winkler", weight=1.0)],
    )
    # Single changed node evaluates <= 10 candidates, NOT 499 (sub-quadratic)
    candidates = engine.generate_candidates(ruleset, ["Customer:0"])
    assert len(candidates) <= 10

    # Measure 20 context queries -> p95 must be well under 3.0s
    lancedb.upsert_chunks(
        [
            ChunkRecord(
                chunk_id=f"c:{i}",
                source_id="s2",
                source_type="gdrive_doc",
                source_item_id=f"d:{i}",
                source_uri=f"https://docs/{i}",
                title=f"Doc {i}",
                owner="alice@example.com",
                structure_path="Body",
                chunk_index=0,
                text=f"Company {i} renewal discussion and project status.",
                vector=[0.1] * 16,
                embedding_model="test:v1",
                allowed_principals=["public"],
            )
            for i in range(100)
        ]
    )
    qs = QueryService(store, lancedb)
    principal = VerifiedPrincipal(user_id="alice@example.com", email="alice@example.com", principals=("public",))
    latencies = []
    for i in range(20):
        t0 = time.monotonic()
        qs.get_context(principal=principal, question=f"Company {i} renewal")
        latencies.append(time.monotonic() - t0)
    latencies.sort()
    p95 = latencies[int(len(latencies) * 0.95) - 1]
    assert p95 < 3.0
