"""Pure-Python read-only QueryService shared by MCP, FastAPI HTTP, and CLI (FR-036..FR-049, FR-058)."""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
import uuid
from collections import Counter, OrderedDict, defaultdict, deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from prometheus_client import Counter as PromCounter
from prometheus_client import Histogram as PromHistogram

from contextengine.acl.auth import VerifiedPrincipal
from contextengine.config import Settings
from contextengine.db.backend import InMemoryStore, PostgresBackedStore
from contextengine.gateway.client import AIGatewayClient, GatewayError
from contextengine.linkage.clusters import ClusterManager
from contextengine.linkage.sql_engine import jaro_winkler_similarity, trigram_similarity
from contextengine.linkage.survivorship import resolve_cluster_attributes
from contextengine.query.cypher_templates import (
    ALLOWED_TEMPLATES,
    RawQueryValidationError,
    validate_readonly_raw_query,
)
from contextengine.registry.models import SurvivorshipSpec
from contextengine.registry.store import RegistryStore
from contextengine.targets.lancedb_target import LanceDBTarget

logger = logging.getLogger("contextengine.query")

QUERY_REQUESTS = PromCounter(
    "contextengine_query_requests_total", "Total agent query requests", ["tool", "status"]
)
QUERY_LATENCY = PromHistogram(
    "contextengine_query_latency_seconds", "Agent query latency in seconds", ["tool"]
)
QUERY_EMPTY = PromCounter(
    "contextengine_query_empty_results_total", "Queries returning empty results", ["tool"]
)
QUERY_TRUNCATED = PromCounter(
    "contextengine_query_truncated_total", "Queries returning truncated results", ["tool"]
)


class QueryError(Exception):
    """Structured query error with machine-readable code and corrective hint (FR-047)."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        hint: str | None = None,
        candidates: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint
        self.candidates = candidates or []

    def to_dict(self) -> dict[str, Any]:
        return {
            "error": {
                "code": self.code,
                "message": self.message,
                "hint": self.hint,
                "candidates": self.candidates,
            }
        }


@dataclass
class QueryEnvelope:
    data: dict[str, Any]
    view: str
    citations: list[dict[str, Any]] = field(default_factory=list)
    freshness: dict[str, str] = field(default_factory=dict)
    truncated: bool = False
    warnings: list[str] = field(default_factory=list)
    next_hint: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "data": self.data,
            "view": self.view,
            "citations": self.citations,
            "freshness": self.freshness,
            "truncated": self.truncated,
            "warnings": self.warnings,
            "next_hint": self.next_hint,
        }


class QueryService:
    """Strictly read-only query engine enforcing ACL pushdown, limits, citations, and audit logging."""

    def __init__(
        self,
        store: InMemoryStore,
        lancedb_target: LanceDBTarget,
        *,
        settings: Settings | None = None,
        gateway: AIGatewayClient | None = None,
    ) -> None:
        self.store = store
        self.lancedb = lancedb_target
        self.settings = settings or Settings()
        self.gateway = gateway
        self.registry = RegistryStore(store)
        self.clusters = ClusterManager(store)
        self._rate_lock = threading.Lock()
        self._rate_windows: OrderedDict[str, deque[float]] = OrderedDict()
        self._audit_lock = threading.Lock()

    def invalidate_cache(self) -> None:
        with self._rate_lock:
            self._rate_windows.clear()

    def _scoped(self, principal: VerifiedPrincipal) -> QueryService:
        """Return a per-request RLS-hydrated QueryService when backed by read-only PostgreSQL (BLAST-01)."""
        if isinstance(self.store, PostgresBackedStore) and self.store.readonly:
            snap = self.store.snapshot_for_principals(principal.principals)
            scoped = QueryService(
                snap, self.lancedb, settings=self.settings, gateway=self.gateway
            )
            scoped._rate_lock = self._rate_lock
            scoped._rate_windows = self._rate_windows
            scoped._audit_lock = self._audit_lock
            scoped.store.audit_logs = self.store.audit_logs
            return scoped
        return self

    def _principals_set(self, principal: VerifiedPrincipal) -> set[str]:
        return set(principal.principals)

    def _check_rate_limit(self, principal: VerifiedPrincipal) -> None:
        now = time.monotonic()
        with self._rate_lock:
            win = self._rate_windows.get(principal.user_id)
            if win is None:
                while len(self._rate_windows) >= 1024:
                    self._rate_windows.popitem(last=False)
                win = deque()
                self._rate_windows[principal.user_id] = win
            else:
                self._rate_windows.move_to_end(principal.user_id)
            while win and (now - win[0]) > 60.0:
                win.popleft()
            if len(win) >= self.settings.query_rate_limit_per_min:
                raise QueryError(
                    "LIMIT_EXCEEDED",
                    "Per-principal query rate limit exceeded",
                    hint="Wait briefly and retry with fewer requests per minute.",
                )
            win.append(now)

    def _freshness(self) -> dict[str, str]:
        with self.store.lock:
            return {
                name: str(s["last_sync_at"])
                for name, s in self.store.sources.items()
                if s.get("last_sync_at")
            }

    def _visible_cluster_members(self, entity_id: str, principals: set[str]) -> list[str]:
        """Compute ACL-visible cluster members strictly over visible SAME_AS edges (no hidden-bridge merging)."""
        with self.store.lock:
            start_v = self.store.vertices.get(entity_id)
            if start_v is not None and not self._visible_vertex(start_v, principals):
                return []
            if start_v is None:
                # Could be a cluster_id whose anchor node is hidden; find visible members only
                seeds = [
                    nid
                    for nid, cid in self.store.identity_clusters.items()
                    if cid == entity_id
                    and nid in self.store.vertices
                    and self._visible_vertex(self.store.vertices[nid], principals)
                ]
                if not seeds:
                    return []
                start = min(seeds)
            else:
                start = entity_id

            adj: dict[str, set[str]] = defaultdict(set)
            for e in self.store.edges.values():
                if e["edge_type"] == "SAME_AS" and self._visible_edge(e, principals):
                    adj[e["from_node_id"]].add(e["to_node_id"])
                    adj[e["to_node_id"]].add(e["from_node_id"])

            visited = {start}
            q: deque[str] = deque([start])
            while q:
                curr = q.popleft()
                for nxt in adj.get(curr, ()):
                    if nxt not in visited:
                        visited.add(nxt)
                        q.append(nxt)
            return sorted(visited)

    def _visible_alias(self, alias_rec: dict[str, Any], principals: set[str]) -> bool:
        if "allowed_principals" in alias_rec:
            return bool(set(alias_rec["allowed_principals"]) & principals)
        v = self.store.vertices.get(alias_rec["node_id"])
        return v is not None and self._visible_vertex(v, principals)

    def _visible_vertex(self, v: dict[str, Any], principals: set[str]) -> bool:
        return bool(set(v.get("allowed_principals", [])) & principals)

    def _visible_edge(self, e: dict[str, Any], principals: set[str]) -> bool:
        if e["edge_type"] == "POSSIBLE_SAME_AS":
            return False
        if not (set(e.get("allowed_principals", [])) & principals):
            return False
        vf = self.store.vertices.get(e["from_node_id"])
        vt = self.store.vertices.get(e["to_node_id"])
        return (
            vf is not None
            and vt is not None
            and self._visible_vertex(vf, principals)
            and self._visible_vertex(vt, principals)
        )

    def _audit(
        self,
        principal: VerifiedPrincipal,
        tool_name: str,
        params: dict[str, Any],
        view: str,
        result_count: int,
        latency_ms: int,
        truncated: bool,
        error_code: str | None = None,
    ) -> None:
        params_hash = hashlib.sha256(
            json.dumps(params, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()[:16]
        audit_entry = {
            "request_id": str(uuid.uuid4()),
            "principal": principal.user_id,
            "tool_name": tool_name,
            "params_hash": params_hash,
            "view_mode": view,
            "result_count": result_count,
            "latency_ms": latency_ms,
            "truncated": truncated,
            "error_code": error_code,
            "created_at": datetime.now(UTC).isoformat(),
        }
        with self._audit_lock:
            self.store.audit_logs.append(audit_entry)
        logger.info(json.dumps({"event": "query_audit", **audit_entry}, sort_keys=True))
        QUERY_REQUESTS.labels(tool=tool_name, status="error" if error_code else "ok").inc()
        QUERY_LATENCY.labels(tool=tool_name).observe(latency_ms / 1000.0)
        if result_count == 0 and error_code is None:
            QUERY_EMPTY.labels(tool=tool_name).inc()
        if truncated:
            QUERY_TRUNCATED.labels(tool=tool_name).inc()

    def _validate_view(self, view: str) -> str:
        if view not in {"raw", "resolved"}:
            raise QueryError(
                "INVALID_QUERY",
                f"Invalid view {view!r}",
                hint="Use 'resolved' (default) or 'raw'.",
            )
        return view

    def _validate_entity_type(self, entity_type: str | None) -> None:
        if entity_type is None:
            return
        active = {e["name"] for e in self.registry.list_entity_types(status="active")}
        if active and entity_type not in active:
            raise QueryError(
                "UNKNOWN_ENTITY_TYPE",
                f"Unknown entity_type {entity_type!r}",
                hint=f"Valid entity types: {sorted(active)}",
            )

    def _chunk_citation(self, chunk: Any, cit_id: str) -> dict[str, Any]:
        return {
            "citation_id": cit_id,
            "source_system": chunk.source_type,
            "source_uri": chunk.source_uri,
            "title": chunk.title,
            "source_modified_at": chunk.source_modified_at,
            "chunk_index": chunk.chunk_index,
            "origin": "extracted",
            "mapping_id": None,
            "extraction_version": None,
            "linkage_decision_id": None,
            "confidence": None,
        }

    def _vertex_citation(self, v: dict[str, Any], cit_id: str) -> dict[str, Any]:
        return {
            "citation_id": cit_id,
            "source_system": v.get("source_system", ""),
            "source_uri": v.get("properties", {}).get("source_uri")
            or f"{v.get('source_system', 'source')}://{v.get('source_item_id', '')}",
            "title": v.get("label", v["node_id"]),
            "source_modified_at": v.get("source_modified_at") or v.get("updated_at", ""),
            "chunk_index": None,
            "origin": v.get("origin", "mapped"),
            "mapping_id": v.get("mapping_id"),
            "extraction_version": v.get("extraction_version"),
            "linkage_decision_id": None,
            "confidence": 1.0 if v.get("origin") == "mapped" else None,
        }

    # --- Tool 1: describe_ontology ---
    def describe_ontology(
        self, *, principal: VerifiedPrincipal, _scoped_done: bool = False
    ) -> QueryEnvelope:
        if not _scoped_done:
            self._check_rate_limit(principal)
            scoped = self._scoped(principal)
            if scoped is not self:
                return scoped.describe_ontology(principal=principal, _scoped_done=True)
        t0 = time.monotonic()
        active_et = self.registry.list_entity_types(status="active")
        active_rt = self.registry.list_relationship_types(status="active")
        sources = [
            {
                "name": s["name"],
                "source_type": s["source_type"],
                "last_sync_at": s["last_sync_at"],
                "last_sync_status": s["last_sync_status"],
            }
            for s in self.store.sources.values()
        ]
        env = QueryEnvelope(
            data={
                "entity_types": active_et,
                "relationship_types": active_rt,
                "identity_semantics": {
                    "same_as_edge": "SAME_AS joins duplicate per-source entities without deleting originals.",
                    "mentions_edge": "MENTIONS connects Chunk vertices to resolved entities.",
                    "views": ["resolved", "raw"],
                },
                "sources": sources,
            },
            view="resolved",
            freshness=self._freshness(),
        )
        self._audit(
            principal, "describe_ontology", {}, "resolved", len(active_et), int((time.monotonic() - t0) * 1000), False
        )
        return env

    # --- Tool 2: search_context ---
    def search_context(
        self,
        *,
        principal: VerifiedPrincipal,
        query: str,
        source_types: list[str] | None = None,
        entity_ids: list[str] | None = None,
        entity_type: str | None = None,
        owner: str | None = None,
        time_from: str | None = None,
        time_to: str | None = None,
        view: str = "resolved",
        limit: int = 10,
        cursor: str | None = None,
        _internal: bool = False,
        _scoped_done: bool = False,
    ) -> QueryEnvelope:
        if not _internal and not _scoped_done:
            self._check_rate_limit(principal)
            scoped = self._scoped(principal)
            if scoped is not self:
                return scoped.search_context(
                    principal=principal,
                    query=query,
                    source_types=source_types,
                    entity_type=entity_type,
                    entity_ids=entity_ids,
                    owner=owner,
                    time_from=time_from,
                    time_to=time_to,
                    view=view,
                    limit=limit,
                    cursor=cursor,
                    _internal=_internal,
                    _scoped_done=True,
                )
        t0 = time.monotonic()
        self._validate_view(view)
        self._validate_entity_type(entity_type)
        capped_limit = min(max(1, limit), 50)
        principals = self._principals_set(principal)

        q_vec: list[float] | None = None
        warnings: list[str] = []
        if self.gateway is not None:
            try:
                q_vec = self.gateway.embed(query, purpose="search", max_retries_override=0).vector
            except TypeError:
                try:
                    q_vec = self.gateway.embed(query, purpose="search").vector
                except GatewayError:
                    warnings.append("AI gateway unavailable; fell back to full-text search only.")
            except GatewayError:
                warnings.append("AI gateway unavailable; fell back to full-text search only.")

        # Pre-filter & expand caller-supplied entity_ids via caller-visible cluster members (SEC-08/SEC-09)
        filtered_entity_ids: list[str] | None = None
        if entity_ids is not None:
            expanded: set[str] = set()
            for eid in entity_ids:
                if view == "raw":
                    with self.store.lock:
                        raw_v = self.store.vertices.get(eid)
                    if raw_v is not None and self._visible_vertex(raw_v, principals):
                        expanded.add(eid)
                else:
                    vis_members = self._visible_cluster_members(eid, principals)
                    if vis_members:
                        expanded.update(vis_members)
            filtered_entity_ids = sorted(expanded)
            if not filtered_entity_ids:
                env = QueryEnvelope(
                    data={"passages": [], "next_cursor": None},
                    view=view,
                    citations=[],
                    freshness=self._freshness(),
                    truncated=False,
                    warnings=warnings,
                )
                if not _internal:
                    self._audit(
                        principal,
                        "search_context",
                        {"query": query, "view": view, "limit": capped_limit},
                        view,
                        0,
                        int((time.monotonic() - t0) * 1000),
                        False,
                    )
                return env

        offset = 0
        if cursor is not None and cursor != "":
            if not cursor.isdigit() or int(cursor) > 500:
                raise QueryError("INVALID_QUERY", "cursor must be a non-negative integer <= 500")
            offset = int(cursor)
        hits = self.lancedb.hybrid_search(
            query_text=query,
            query_vector=q_vec,
            principals=principals,
            source_types=source_types,
            entity_ids=filtered_entity_ids,
            entity_type=entity_type,
            owner=owner,
            time_from=time_from,
            time_to=time_to,
            view="raw" if filtered_entity_ids is not None else view,
            limit=offset + capped_limit + 1,
        )
        page = hits[offset : offset + capped_limit]
        truncated = len(hits) > offset + capped_limit
        next_cursor = str(offset + capped_limit) if truncated else None

        passages = []
        citations = []
        for chunk, score in page:
            # Compute linked entities strictly from chunk.linked_entity_ids + caller-visible cluster members (SEC-05)
            visible_linked: list[str] = []
            visible_types: set[str] = set()
            with self.store.lock:
                chunk_eids = list(chunk.linked_entity_ids)
                v_map = {nid: self.store.vertices.get(nid) for nid in chunk_eids}
            for nid in chunk_eids:
                v = v_map.get(nid)
                if v is None or not self._visible_vertex(v, principals):
                    continue
                visible_types.add(v["entity_type"])
                if view == "resolved":
                    vis_cluster = self._visible_cluster_members(nid, principals)
                    visible_linked.append(min(vis_cluster) if vis_cluster else nid)
                else:
                    visible_linked.append(nid)
            visible_linked = sorted(set(visible_linked))
            if entity_type and entity_type not in visible_types:
                continue

            cit_id = f"cit_p_{chunk.chunk_id}"
            citations.append(self._chunk_citation(chunk, cit_id))
            passages.append(
                {
                    "chunk_id": chunk.chunk_id,
                    "text": chunk.text,
                    "score": round(score, 4),
                    "citation_id": cit_id,
                    "linked_entity_ids": visible_linked,
                    "structure_path": chunk.structure_path,
                }
            )

        env = QueryEnvelope(
            data={"passages": passages, "next_cursor": next_cursor},
            view=view,
            citations=citations,
            freshness=self._freshness(),
            truncated=truncated,
            warnings=warnings,
            next_hint="Pass next_cursor or narrow filters (source_types, entity_type, time_from)."
            if truncated
            else None,
        )
        if not _internal:
            self._audit(
                principal,
                "search_context",
                {"query": query, "view": view, "limit": capped_limit},
                view,
                len(passages),
                int((time.monotonic() - t0) * 1000),
                truncated,
            )
        return env

    # --- Tool 3: find_entities ---
    def find_entities(
        self,
        *,
        principal: VerifiedPrincipal,
        query: str | None = None,
        entity_type: str | None = None,
        key: str | None = None,
        filters: dict[str, Any] | None = None,
        view: str = "resolved",
        limit: int = 10,
        _internal: bool = False,
        _scoped_done: bool = False,
    ) -> QueryEnvelope:
        if not _internal and not _scoped_done:
            self._check_rate_limit(principal)
            scoped = self._scoped(principal)
            if scoped is not self:
                return scoped.find_entities(
                    principal=principal,
                    query=query,
                    entity_type=entity_type,
                    key=key,
                    filters=filters,
                    view=view,
                    limit=limit,
                    _internal=_internal,
                    _scoped_done=True,
                )
        t0 = time.monotonic()
        self._validate_view(view)
        self._validate_entity_type(entity_type)
        capped_limit = min(max(1, limit), 50)
        principals = self._principals_set(principal)

        scored: list[tuple[dict[str, Any], float]] = []
        q_norm = query.strip().lower() if query else None
        k_norm = key.strip().lower() if key else None

        with self.store.lock:
            vertex_snapshot = list(self.store.vertices.values())
            alias_snapshot = list(self.store.aliases.items())

        for v in vertex_snapshot:
            if v["entity_type"] == "Chunk" or not self._visible_vertex(v, principals):
                continue
            if entity_type and v["entity_type"] != entity_type:
                continue
            if k_norm and (v.get("normalized_key") or "").lower() != k_norm:
                continue
            if filters:
                # Filter ONLY against ACL-visible resolved attributes (prevents probe oracle)
                vis_attrs = resolve_cluster_attributes([v], principals)
                if any(vis_attrs.get(fk, {}).get("value") != fv for fk, fv in filters.items()):
                    continue

            if q_norm:
                label_norm = v["label"].strip().lower()
                node_aliases = [
                    a["normalized_alias"]
                    for (anid, _), a in alias_snapshot
                    if anid == v["node_id"] and self._visible_alias(a, principals)
                ]
                candidates_str = [label_norm, *node_aliases]
                best = 0.0
                for s in candidates_str:
                    if q_norm == s or q_norm in s:
                        best = max(best, 1.0 if q_norm == s else 0.92)
                    else:
                        jw = jaro_winkler_similarity(q_norm, s)
                        tri = trigram_similarity(q_norm, s)
                        if tri >= 0.35 or jw >= 0.78:
                            best = max(best, jw, tri)
                if best == 0.0:
                    continue
                scored.append((v, best))
            else:
                scored.append((v, 1.0))

        scored.sort(key=lambda x: x[1], reverse=True)

        # Collapse by cluster_id in resolved view
        entities_out: list[dict[str, Any]] = []
        citations: list[dict[str, Any]] = []
        seen_ids: set[str] = set()

        for v, score in scored:
            visible_member_ids = (
                self._visible_cluster_members(v["node_id"], principals)
                if view == "resolved"
                else [v["node_id"]]
            )
            eid = min(visible_member_ids) if (view == "resolved" and visible_member_ids) else v["node_id"]
            if eid in seen_ids:
                continue
            seen_ids.add(eid)
            with self.store.lock:
                visible_members = [
                    self.store.vertices[nid]
                    for nid in visible_member_ids
                    if nid in self.store.vertices
                ]
            member_id_set = {m["node_id"] for m in visible_members}
            aliases = sorted(
                {
                    a["alias"]
                    for (anid, _), a in alias_snapshot
                    if anid in member_id_set and self._visible_alias(a, principals)
                }
            )
            cit_id = f"cit_e_{eid}"
            citations.append(self._vertex_citation(v, cit_id))
            entities_out.append(
                {
                    "id": eid,
                    "entity_type": v["entity_type"],
                    "label": v["label"],
                    "match_score": round(score, 4),
                    "aliases": aliases,
                    "origin": v["origin"],
                    "cluster_size": len(visible_members) if view == "resolved" else 1,
                    "citation_id": cit_id,
                }
            )
            if len(entities_out) >= capped_limit + 1:
                break

        truncated = len(entities_out) > capped_limit
        entities_out = entities_out[:capped_limit]
        ambiguous = (
            len(entities_out) >= 2
            and q_norm is not None
            and abs(entities_out[0]["match_score"] - entities_out[1]["match_score"]) < 0.08
        )

        env = QueryEnvelope(
            data={"entities": entities_out, "ambiguous": ambiguous},
            view=view,
            citations=citations[:capped_limit],
            freshness=self._freshness(),
            truncated=truncated,
        )
        if not _internal:
            self._audit(
                principal,
                "find_entities",
                {"query": query, "entity_type": entity_type, "view": view},
                view,
                len(entities_out),
                int((time.monotonic() - t0) * 1000),
                truncated,
            )
        return env

    # --- Tool 4: get_entity ---
    def get_entity(
        self,
        *,
        principal: VerifiedPrincipal,
        entity_id: str,
        view: str = "resolved",
        mentions_limit: int = 10,
        _scoped_done: bool = False,
    ) -> QueryEnvelope:
        if not _scoped_done:
            self._check_rate_limit(principal)
            scoped = self._scoped(principal)
            if scoped is not self:
                return scoped.get_entity(
                    principal=principal,
                    entity_id=entity_id,
                    view=view,
                    mentions_limit=mentions_limit,
                    _scoped_done=True,
                )
        t0 = time.monotonic()
        self._validate_view(view)
        principals = self._principals_set(principal)
        capped_m = min(max(1, mentions_limit), 50)

        member_ids = (
            self._visible_cluster_members(entity_id, principals)
            if view == "resolved"
            else ([entity_id] if entity_id in self.store.vertices else [])
        )
        with self.store.lock:
            visible_members = [
                self.store.vertices[nid]
                for nid in member_ids
                if nid in self.store.vertices and self._visible_vertex(self.store.vertices[nid], principals)
            ]
            edges_snapshot = list(self.store.edges.values())

        if not visible_members:
            env = QueryEnvelope(
                data={"entity": None},
                view=view,
                freshness=self._freshness(),
                warnings=["No visible entity found for the provided ID."],
            )
            self._audit(principal, "get_entity", {"entity_id": entity_id}, view, 0, int((time.monotonic() - t0) * 1000), False)
            return env

        primary = visible_members[0]
        et_rec = self.registry.get_active_entity_type(primary["entity_type"])
        surv = SurvivorshipSpec.model_validate(et_rec["survivorship"]) if et_rec else SurvivorshipSpec()
        attributes = resolve_cluster_attributes(visible_members, principals, surv)

        visible_id_set = {m["node_id"] for m in visible_members}
        rel_counts: Counter[str] = Counter()
        same_as_links: list[dict[str, Any]] = []
        mentions: list[dict[str, Any]] = []
        citations: list[dict[str, Any]] = []

        for m in visible_members:
            citations.append(self._vertex_citation(m, f"cit_v_{m['node_id']}"))

        for e in edges_snapshot:
            if not self._visible_edge(e, principals):
                continue
            if e["edge_type"] == "SAME_AS":
                if e["from_node_id"] in visible_id_set and e["to_node_id"] in visible_id_set:
                    same_as_links.append(
                        {"from": e["from_node_id"], "to": e["to_node_id"], **e["properties"]}
                    )
            elif e["edge_type"] == "MENTIONS" and e["to_node_id"] in visible_id_set:
                chunk = self.lancedb.get_chunk(e["from_node_id"])
                if chunk is not None and (set(chunk.allowed_principals) & principals):
                    cit_id = f"cit_m_{len(mentions) + 1}"
                    citations.append(self._chunk_citation(chunk, cit_id))
                    mentions.append(
                        {
                            "chunk_id": chunk.chunk_id,
                            "excerpt": chunk.text[:300],
                            "span": [e["properties"].get("span_start", 0), e["properties"].get("span_end", 0)],
                            "confidence": e.get("confidence"),
                            "link_score": e["properties"].get("link_score"),
                            "citation_id": cit_id,
                        }
                    )
            elif e["from_node_id"] in visible_id_set or e["to_node_id"] in visible_id_set:
                rel_counts[e["edge_type"]] += 1

        truncated = len(mentions) > capped_m
        mentions = mentions[:capped_m]

        resolved_id = min(m["node_id"] for m in visible_members)
        entity_out = {
            "id": resolved_id if view == "resolved" else primary["node_id"],
            "entity_type": primary["entity_type"],
            "label": primary["label"],
            "attributes": attributes,
            "cluster_members": [m["node_id"] for m in visible_members],
            "same_as_links": same_as_links,
            "relationship_counts": dict(rel_counts),
            "mentions": mentions,
        }
        env = QueryEnvelope(
            data={"entity": entity_out},
            view=view,
            citations=citations,
            freshness=self._freshness(),
            truncated=truncated,
        )
        self._audit(
            principal, "get_entity", {"entity_id": entity_id, "view": view}, view, 1, int((time.monotonic() - t0) * 1000), truncated
        )
        return env

    # --- Tool 5: neighbors ---
    def neighbors(
        self,
        *,
        principal: VerifiedPrincipal,
        entity_id: str,
        relationship_types: list[str] | None = None,
        direction: str = "both",
        include_mentions: bool = False,
        max_hops: int = 1,
        view: str = "resolved",
        limit: int = 25,
        _internal: bool = False,
        _scoped_done: bool = False,
    ) -> QueryEnvelope:
        if not _internal and not _scoped_done:
            self._check_rate_limit(principal)
            scoped = self._scoped(principal)
            if scoped is not self:
                return scoped.neighbors(
                    principal=principal,
                    entity_id=entity_id,
                    relationship_types=relationship_types,
                    direction=direction,
                    include_mentions=include_mentions,
                    max_hops=max_hops,
                    view=view,
                    limit=limit,
                    _internal=_internal,
                    _scoped_done=True,
                )
        t0 = time.monotonic()
        self._validate_view(view)
        if max_hops > self.settings.query_max_hops:
            raise QueryError(
                "LIMIT_EXCEEDED",
                f"max_hops={max_hops} exceeds hard cap {self.settings.query_max_hops}",
                hint=f"Set max_hops <= {self.settings.query_max_hops}.",
            )
        capped_limit = min(max(1, limit), self.settings.query_max_results)
        principals = self._principals_set(principal)

        start_ids = (
            set(self._visible_cluster_members(entity_id, principals))
            if view == "resolved"
            else {entity_id}
        )
        with self.store.lock:
            start_ids = {
                nid for nid in start_ids if nid in self.store.vertices and self._visible_vertex(self.store.vertices[nid], principals)
            }
            edges_snapshot = list(self.store.edges.values())
        if not start_ids:
            env = QueryEnvelope(data={"nodes": [], "edges": []}, view=view, freshness=self._freshness())
            if not _internal:
                self._audit(principal, "neighbors", {"entity_id": entity_id}, view, 0, int((time.monotonic() - t0) * 1000), False)
            return env

        visited_nodes: set[str] = set(start_ids)
        frontier: set[str] = set(start_ids)
        collected_edges: list[dict[str, Any]] = []
        seen_edges: set[str] = set()

        for _ in range(max(1, max_hops)):
            next_frontier: set[str] = set()
            for e in edges_snapshot:
                if e["edge_id"] in seen_edges or not self._visible_edge(e, principals):
                    continue
                if e["edge_type"] == "SAME_AS":
                    continue
                if e["edge_type"] == "MENTIONS" and not include_mentions:
                    continue
                if relationship_types and e["edge_type"] not in relationship_types:
                    continue

                u, v = e["from_node_id"], e["to_node_id"]
                matched = False
                if direction in {"out", "both"} and u in frontier:
                    matched = True
                    next_frontier.add(v)
                if direction in {"in", "both"} and v in frontier:
                    matched = True
                    next_frontier.add(u)
                if matched:
                    seen_edges.add(e["edge_id"])
                    collected_edges.append(e)
            if view == "resolved":
                expanded = set()
                for nid in next_frontier:
                    expanded.update(self._visible_cluster_members(nid, principals))
                next_frontier |= expanded
            frontier = next_frontier - visited_nodes
            visited_nodes |= next_frontier
            if not frontier:
                break

        truncated = len(collected_edges) > capped_limit
        collected_edges = collected_edges[:capped_limit]

        # Restrict emitted nodes to seed nodes plus endpoints of the truncated edge set
        kept_nodes: set[str] = set(start_ids)
        for e in collected_edges:
            kept_nodes.add(e["from_node_id"])
            kept_nodes.add(e["to_node_id"])

        nodes_out: list[dict[str, Any]] = []
        seen_out_nodes: set[str] = set()
        citations: list[dict[str, Any]] = []
        with self.store.lock:
            vertices_snap = {nid: self.store.vertices[nid] for nid in kept_nodes if nid in self.store.vertices}
        for nid in sorted(kept_nodes):
            v = vertices_snap.get(nid)
            if v is None:
                continue
            out_id = (
                min(self._visible_cluster_members(nid, principals) or [nid])
                if view == "resolved"
                else v["node_id"]
            )
            if out_id in seen_out_nodes:
                continue
            seen_out_nodes.add(out_id)
            cit_id = f"cit_n_{out_id}"
            citations.append(self._vertex_citation(v, cit_id))
            nodes_out.append(
                {
                    "id": out_id,
                    "entity_type": v["entity_type"],
                    "label": v["label"],
                    "origin": v["origin"],
                    "citation_id": cit_id,
                }
            )

        edges_out = [
            {
                "edge_id": e["edge_id"],
                "edge_type": e["edge_type"],
                "from_id": min(self._visible_cluster_members(e["from_node_id"], principals) or [e["from_node_id"]])
                if view == "resolved"
                else e["from_node_id"],
                "to_id": min(self._visible_cluster_members(e["to_node_id"], principals) or [e["to_node_id"]])
                if view == "resolved"
                else e["to_node_id"],
                "origin": e["origin"],
                "confidence": e.get("confidence"),
                "properties": e.get("properties", {}),
            }
            for e in collected_edges
        ]

        env = QueryEnvelope(
            data={"nodes": nodes_out, "edges": edges_out},
            view=view,
            citations=citations,
            freshness=self._freshness(),
            truncated=truncated,
        )
        if not _internal:
            self._audit(
                principal, "neighbors", {"entity_id": entity_id, "max_hops": max_hops}, view, len(edges_out), int((time.monotonic() - t0) * 1000), truncated
            )
        return env

    # --- Tool 6: find_paths ---
    def find_paths(
        self,
        *,
        principal: VerifiedPrincipal,
        from_entity_id: str,
        to_entity_id: str,
        relationship_types: list[str] | None = None,
        include_mentions: bool = False,
        max_hops: int = 3,
        view: str = "resolved",
        limit: int = 5,
        _scoped_done: bool = False,
    ) -> QueryEnvelope:
        if not _scoped_done:
            self._check_rate_limit(principal)
            scoped = self._scoped(principal)
            if scoped is not self:
                return scoped.find_paths(
                    principal=principal,
                    from_entity_id=from_entity_id,
                    to_entity_id=to_entity_id,
                    relationship_types=relationship_types,
                    include_mentions=include_mentions,
                    max_hops=max_hops,
                    view=view,
                    limit=limit,
                    _scoped_done=True,
                )
        t0 = time.monotonic()
        self._validate_view(view)
        if max_hops > self.settings.query_max_hops:
            raise QueryError("LIMIT_EXCEEDED", f"max_hops exceeds cap {self.settings.query_max_hops}")
        principals = self._principals_set(principal)

        # IDOR protection: verify both endpoints are visible to the caller before path search (FR-046)
        from_visible = self._visible_cluster_members(from_entity_id, principals)
        to_visible = self._visible_cluster_members(to_entity_id, principals)
        if not from_visible or not to_visible:
            env = QueryEnvelope(data={"paths": []}, view=view, freshness=self._freshness())
            self._audit(
                principal, "find_paths", {"from": from_entity_id, "to": to_entity_id}, view, 0, int((time.monotonic() - t0) * 1000), False
            )
            return env

        def canonical_id(nid: str) -> str:
            if view != "resolved":
                return nid
            vis = self._visible_cluster_members(nid, principals)
            return min(vis) if vis else nid

        adj: dict[str, list[tuple[str, dict[str, Any]]]] = defaultdict(list)
        with self.store.lock:
            edges_snapshot = list(self.store.edges.values())
        for e in edges_snapshot:
            if not self._visible_edge(e, principals):
                continue
            if e["edge_type"] == "SAME_AS":
                continue
            if e["edge_type"] == "MENTIONS" and not include_mentions:
                continue
            if relationship_types and e["edge_type"] not in relationship_types:
                continue
            cu = canonical_id(e["from_node_id"])
            cv = canonical_id(e["to_node_id"])
            if cu == cv:
                continue
            adj[cu].append((cv, e))
            adj[cv].append((cu, e))

        start = min(from_visible) if view == "resolved" else from_entity_id
        goal = min(to_visible) if view == "resolved" else to_entity_id

        max_paths = min(max(1, limit), 20)
        max_expansions = 2000
        expansions = 0
        paths: list[dict[str, Any]] = []
        truncated = False
        queue: deque[tuple[str, list[str], list[dict[str, Any]]]] = deque([(start, [start], [])])
        while queue and len(paths) < max_paths:
            if expansions >= max_expansions:
                truncated = True
                break
            curr, npath, epath = queue.popleft()
            expansions += 1
            if len(epath) >= max_hops:
                continue
            for nxt, edge in adj.get(curr, ()):
                if len(paths) >= max_paths:
                    truncated = True
                    break
                if nxt in npath:
                    continue
                new_n = npath + [nxt]
                new_e = epath + [{"edge_id": edge["edge_id"], "edge_type": edge["edge_type"], "origin": edge["origin"]}]
                if nxt == goal:
                    paths.append({"hops": len(new_e), "nodes": new_n, "edges": new_e})
                else:
                    queue.append((nxt, new_n, new_e))

        env = QueryEnvelope(data={"paths": paths}, view=view, freshness=self._freshness(), truncated=truncated)
        self._audit(
            principal, "find_paths", {"from": from_entity_id, "to": to_entity_id}, view, len(paths), int((time.monotonic() - t0) * 1000), truncated
        )
        return env

    # --- Tool 7: get_context (GraphRAG context assembly) ---
    def get_context(
        self,
        *,
        principal: VerifiedPrincipal,
        question: str,
        seed_entity_ids: list[str] | None = None,
        view: str = "resolved",
        max_hops: int = 2,
        token_budget: int = 4000,
        _scoped_done: bool = False,
    ) -> QueryEnvelope:
        if not _scoped_done:
            self._check_rate_limit(principal)
            scoped = self._scoped(principal)
            if scoped is not self:
                return scoped.get_context(
                    principal=principal,
                    question=question,
                    seed_entity_ids=seed_entity_ids,
                    view=view,
                    max_hops=max_hops,
                    token_budget=token_budget,
                    _scoped_done=True,
                )
        t0 = time.monotonic()
        self._validate_view(view)
        if token_budget > self.settings.query_max_token_budget:
            raise QueryError(
                "LIMIT_EXCEEDED",
                f"token_budget={token_budget} exceeds hard cap {self.settings.query_max_token_budget}",
            )
        principals = self._principals_set(principal)

        # 1. Seed entity discovery from question against entity mirror & ACL-visible aliases
        seeds: list[str] = list(seed_entity_ids or [])
        q_lower = question.lower()
        with self.store.lock:
            vertex_snapshot = list(self.store.vertices.values())
            alias_snapshot = list(self.store.aliases.items())
        for v in vertex_snapshot:
            if v["entity_type"] == "Chunk" or not self._visible_vertex(v, principals):
                continue
            if v["label"].strip().lower() in q_lower:
                vis_cluster = self._visible_cluster_members(v["node_id"], principals)
                seeds.append(min(vis_cluster) if (view == "resolved" and vis_cluster) else v["node_id"])
        for (anid, norm_al), alias_rec in alias_snapshot:
            if len(norm_al) >= 3 and norm_al in q_lower and self._visible_alias(alias_rec, principals):
                alias_v = self.store.vertices.get(anid)
                if alias_v is not None and self._visible_vertex(alias_v, principals):
                    vis_cluster = self._visible_cluster_members(alias_v["node_id"], principals)
                    seeds.append(min(vis_cluster) if (view == "resolved" and vis_cluster) else alias_v["node_id"])
        # 2. Hybrid passage search (internal call: does not double-charge rate limit or audit)
        search_env = self.search_context(
            principal=principal, query=question, view=view, limit=15, _internal=True
        )
        passages = list(search_env.data["passages"])
        citations = list(search_env.citations)

        # 2b. Harvest ACL-visible linked entities from retrieved passages (in passage-rank order)
        # so indirect/discovery questions without explicit entity names still seed graph traversal.
        for p in passages:
            for eid in p.get("linked_entity_ids") or []:
                seeds.append(eid)
        seeds = list(dict.fromkeys(seeds))[:10]

        # 3. Expand seed entities 1-3 hops over domain relationships (excluding MENTIONS so
        # document chunks do not starve the edge budget or bridge unrelated entities; internal call)
        entities_map: dict[str, dict[str, Any]] = {}
        edges_map: dict[str, dict[str, Any]] = {}
        for sid in seeds:
            nb = self.neighbors(
                principal=principal,
                entity_id=sid,
                include_mentions=False,
                max_hops=min(max_hops, 3),
                view=view,
                limit=40,
                _internal=True,
            )
            for n in nb.data["nodes"]:
                entities_map[n["id"]] = n
            for e in nb.data["edges"]:
                edges_map[e["edge_id"]] = e
            citations.extend(nb.citations)

        # 4. Pack into token_budget (~4 chars per token approximation)
        packed_passages: list[dict[str, Any]] = []
        used_tokens = 0
        truncated = False
        for p in passages:
            est = max(1, len(p["text"]) // 4)
            if used_tokens + est > token_budget:
                truncated = True
                break
            packed_passages.append(p)
            used_tokens += est

        dedup_cits = list({c["citation_id"]: c for c in citations}.values())
        env = QueryEnvelope(
            data={
                "passages": packed_passages,
                "entities": list(entities_map.values()),
                "relationships": list(edges_map.values()),
                "token_count": used_tokens,
            },
            view=view,
            citations=dedup_cits,
            freshness=self._freshness(),
            truncated=truncated,
            warnings=search_env.warnings,
            next_hint="Increase token_budget or pass seed_entity_ids to narrow context." if truncated else None,
        )
        self._audit(
            principal,
            "get_context",
            {"question": question, "view": view, "token_budget": token_budget},
            view,
            len(packed_passages) + len(entities_map),
            int((time.monotonic() - t0) * 1000),
            truncated,
        )
        return env

    # --- Tool 8: run_graph_query ---
    def run_graph_query(
        self,
        *,
        principal: VerifiedPrincipal,
        template: str | None = None,
        params: dict[str, Any] | None = None,
        view: str = "resolved",
        limit: int = 50,
        raw_query: str | None = None,
        _scoped_done: bool = False,
    ) -> QueryEnvelope:
        if not _scoped_done:
            self._check_rate_limit(principal)
            scoped = self._scoped(principal)
            if scoped is not self:
                return scoped.run_graph_query(
                    principal=principal,
                    template=template,
                    params=params,
                    view=view,
                    limit=limit,
                    raw_query=raw_query,
                    _scoped_done=True,
                )
        t0 = time.monotonic()
        self._validate_view(view)
        capped_limit = min(max(1, limit), 200)
        principals = self._principals_set(principal)
        params = params or {}

        if raw_query is not None:
            if not self.settings.query_allow_raw_cypher:
                raise QueryError(
                    "FORBIDDEN",
                    "Raw Cypher/SQL query mode is disabled by operator configuration",
                    hint=f"Use a named template instead: {sorted(ALLOWED_TEMPLATES)}",
                )
            try:
                validate_readonly_raw_query(raw_query, max_limit=capped_limit)
            except RawQueryValidationError as exc:
                raise QueryError("INVALID_QUERY", str(exc)) from exc
            return QueryEnvelope(data={"columns": [], "rows": [], "row_count": 0}, view=view, freshness=self._freshness())

        if template not in ALLOWED_TEMPLATES:
            raise QueryError(
                "INVALID_QUERY",
                f"Unknown query template {template!r}",
                hint=f"Allowed templates: {sorted(ALLOWED_TEMPLATES)}",
            )

        rows: list[dict[str, Any]] = []
        columns: list[str] = []
        with self.store.lock:
            vertex_snapshot = list(self.store.vertices.values())
            edge_snapshot = list(self.store.edges.values())

        if template == "count_by":
            et = params.get("entity_type")
            self._validate_entity_type(et)
            group_field = params.get("group_by", "entity_type")
            counts: Counter[str] = Counter()
            seen: set[str] = set()
            for v in vertex_snapshot:
                if v["entity_type"] == "Chunk" or not self._visible_vertex(v, principals):
                    continue
                if et and v["entity_type"] != et:
                    continue
                vis_cluster = self._visible_cluster_members(v["node_id"], principals)
                uid = min(vis_cluster) if (view == "resolved" and vis_cluster) else v["node_id"]
                if uid in seen:
                    continue
                seen.add(uid)
                if group_field == "entity_type":
                    val = v["entity_type"]
                else:
                    vis_attrs = resolve_cluster_attributes([v], principals)
                    val = str(vis_attrs.get(group_field, {}).get("value", "unknown"))
                counts[val] += 1
            columns = [group_field, "count"]
            rows = [{group_field: k, "count": c} for k, c in counts.most_common(capped_limit)]
        elif template == "relationship_breakdown":
            counts_r: Counter[str] = Counter()
            for e in edge_snapshot:
                if self._visible_edge(e, principals):
                    counts_r[e["edge_type"]] += 1
            columns = ["edge_type", "count"]
            rows = [{"edge_type": k, "count": c} for k, c in counts_r.most_common(capped_limit)]
        elif template == "filter_entities":
            found = self.find_entities(
                principal=principal,
                entity_type=params.get("entity_type"),
                filters=params.get("filters"),
                view=view,
                limit=capped_limit,
                _internal=True,
            )
            columns = ["id", "entity_type", "label"]
            rows = [{"id": e["id"], "entity_type": e["entity_type"], "label": e["label"]} for e in found.data["entities"]]
        elif template == "top_connected":
            deg: Counter[str] = Counter()
            for e in edge_snapshot:
                if self._visible_edge(e, principals) and e["edge_type"] != "SAME_AS":
                    deg[e["from_node_id"]] += 1
                    deg[e["to_node_id"]] += 1
            columns = ["node_id", "degree"]
            rows = [{"node_id": nid, "degree": d} for nid, d in deg.most_common(capped_limit)]

        env = QueryEnvelope(
            data={"columns": columns, "rows": rows, "row_count": len(rows)},
            view=view,
            freshness=self._freshness(),
        )
        self._audit(
            principal, "run_graph_query", {"template": template}, view, len(rows), int((time.monotonic() - t0) * 1000), False
        )
        return env

    # --- Tool 9: explain_provenance ---
    def explain_provenance(
        self,
        *,
        principal: VerifiedPrincipal,
        target_id: str,
        target_kind: str,
        _scoped_done: bool = False,
    ) -> QueryEnvelope:
        if not _scoped_done:
            self._check_rate_limit(principal)
            scoped = self._scoped(principal)
            if scoped is not self:
                return scoped.explain_provenance(
                    principal=principal,
                    target_id=target_id,
                    target_kind=target_kind,
                    _scoped_done=True,
                )
        t0 = time.monotonic()
        principals = self._principals_set(principal)

        if target_kind not in {"entity", "edge", "mention", "chunk"}:
            raise QueryError(
                "INVALID_QUERY",
                f"Invalid target_kind {target_kind!r}",
                hint="target_kind must be one of: entity, edge, mention, chunk",
            )

        data: dict[str, Any] = {}
        if target_kind == "entity":
            with self.store.lock:
                v = self.store.vertices.get(target_id)
            if v is not None and self._visible_vertex(v, principals):
                data = {
                    "origin": v["origin"],
                    "source_system": v.get("source_system"),
                    "source_item": v["source_item_id"],
                    "source_item_id": v["source_item_id"],
                    "rule_ref": v.get("mapping_id") or v.get("extraction_version"),
                    "scores": {},
                    "span": None,
                    "decided_by": "mapping" if v["origin"] == "mapped" else "extraction",
                    "decided_at": v["updated_at"],
                }
        elif target_kind == "edge":
            with self.store.lock:
                e = self.store.edges.get(target_id)
                dec_id = e.get("decision_id") if e is not None else None
                dec = self.store.decisions.get(dec_id) if isinstance(dec_id, str) else None
            if e is not None and self._visible_edge(e, principals):
                decided_by = dec["decided_by"] if dec else e["origin"]
                if isinstance(decided_by, str) and decided_by.startswith("human:"):
                    decided_by = "human"
                data = {
                    "origin": e["origin"],
                    "source_item": e.get("source_item_id"),
                    "rule_ref": e.get("mapping_id") or e.get("extraction_version") or (dec["ruleset_id"] if dec else None),
                    "scores": dec["field_scores"] if dec else {},
                    "span": [e["properties"].get("span_start"), e["properties"].get("span_end")]
                    if "span_start" in e.get("properties", {})
                    else None,
                    "decided_by": decided_by,
                    "decided_at": dec["decided_at"] if dec else e["updated_at"],
                }
        elif target_kind == "mention":
            with self.store.lock:
                m = self.store.mentions.get(target_id)
                linked_v = self.store.vertices.get(m["linked_node_id"]) if (m and m.get("linked_node_id")) else None
                dec = self.store.decisions.get(m["decision_id"]) if (m and isinstance(m.get("decision_id"), str)) else None
            if m is not None:
                c = self.lancedb.get_chunk(m["chunk_id"])
                linked_id = m.get("linked_node_id")
                target_visible = (not linked_id) or (
                    linked_v is not None and self._visible_vertex(linked_v, principals)
                )
                mention_acls = m.get("allowed_principals")
                mention_visible = (not mention_acls) or bool(set(mention_acls) & principals)
                if c is not None and (set(c.allowed_principals) & principals) and mention_visible and target_visible:
                    decided_by = dec["decided_by"] if dec else "extraction"
                    if isinstance(decided_by, str) and decided_by.startswith("human:"):
                        decided_by = "human"
                    data = {
                        "origin": "extracted",
                        "source_item": m["source_item_id"],
                        "rule_ref": m["extraction_version"],
                        "scores": {"extraction_confidence": m["extraction_confidence"], "link_score": m.get("link_score")},
                        "span": [m["span_start"], m["span_end"]],
                        "decided_by": decided_by,
                        "decided_at": dec["decided_at"] if dec else m["created_at"],
                    }
        elif target_kind == "chunk":
            c = self.lancedb.get_chunk(target_id)
            if c is not None and (set(c.allowed_principals) & principals):
                data = {
                    "origin": "extracted",
                    "source_item": c.source_item_id,
                    "rule_ref": c.embedding_model,
                    "scores": {},
                    "span": None,
                    "decided_by": "ingestion",
                    "decided_at": c.ingested_at,
                }

        env = QueryEnvelope(data=data, view="raw", freshness=self._freshness())
        self._audit(
            principal, "explain_provenance", {"target_id": target_id, "target_kind": target_kind}, "raw", 1 if data else 0, int((time.monotonic() - t0) * 1000), False
        )
        return env
