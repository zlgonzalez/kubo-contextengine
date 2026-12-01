"""Declarative relational-to-graph mapping engine (FR-004..FR-009, FR-059..FR-061)."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any

from contextengine.mapping.transforms import apply_transform, evaluate_column_expr
from contextengine.registry.models import MappingSpec, RowFilterSpec


def derive_node_id(entity_type: str, source_system: str, key_values: list[Any]) -> str:
    """Derive a deterministic, idempotent node_id from (entity_type, source_system, normalized keys)."""
    normalized = "\x1f".join(str(v).strip().lower() for v in key_values)
    raw = f"{entity_type}\x1f{source_system}\x1f{normalized}".encode()
    digest = hashlib.sha256(raw).hexdigest()[:24]
    return f"{entity_type}:{digest}"


def derive_edge_id(edge_type: str, from_node_id: str, to_node_id: str, discriminator: str = "") -> str:
    raw = f"{edge_type}\x1f{from_node_id}\x1f{to_node_id}\x1f{discriminator}".encode()
    digest = hashlib.sha256(raw).hexdigest()[:24]
    return f"{edge_type}:{digest}"


def matches_row_filter(row: dict[str, Any], flt: RowFilterSpec | None) -> bool:
    if flt is None:
        return True
    val = row.get(flt.column)
    if flt.op == "==":
        return val == flt.value
    if flt.op == "!=":
        return val != flt.value
    if flt.op == "in":
        return val in (flt.value or [])
    if flt.op == "not_in":
        return val not in (flt.value or [])
    if flt.op == "is_not_null":
        return val is not None and val != ""
    return True


@dataclass
class ProjectedVertex:
    node_id: str
    entity_type: str
    source_system: str
    source_item_id: str
    origin: str  # mapped | stub
    label: str
    normalized_key: str
    properties: dict[str, Any]
    aliases: list[str] = field(default_factory=list)
    allowed_principals: list[str] = field(default_factory=list)


@dataclass
class ProjectedEdge:
    edge_id: str
    edge_type: str
    from_node_id: str
    to_node_id: str
    origin: str = "mapped"
    properties: dict[str, Any] = field(default_factory=dict)
    source_item_id: str = ""
    allowed_principals: list[str] = field(default_factory=list)


@dataclass
class ProjectionResult:
    nodes: list[ProjectedVertex] = field(default_factory=list)
    edges: list[ProjectedEdge] = field(default_factory=list)
    violations: list[str] = field(default_factory=list)


class MappingEngine:
    """Projects tabular rows into vertices and edges according to a validated MappingSpec."""

    def project_rows(
        self,
        spec: MappingSpec,
        rows: list[dict[str, Any]],
        *,
        source_system: str = "iceberg",
        existing_node_ids: set[str] | None = None,
        allowed_principals: list[str] | None = None,
    ) -> ProjectionResult:
        result = ProjectionResult()
        principals = list(allowed_principals) if allowed_principals is not None else []
        seen_nodes: dict[str, ProjectedVertex] = {}
        known_ids = set(existing_node_ids or set())

        for idx, row in enumerate(rows):
            if not matches_row_filter(row, spec.filter):
                continue

            # 1. Table-to-node projection (FR-005)
            row_node: ProjectedVertex | None = None
            if spec.node_mapping is not None:
                nm = spec.node_mapping
                key_vals = [row.get(k) for k in nm.key]
                if any(v is None or str(v).strip() == "" for v in key_vals):
                    result.violations.append(f"Row {idx}: missing key column(s) {nm.key}")
                    continue

                norm_key = "|".join(str(v).strip().lower() for v in key_vals)
                node_id = derive_node_id(nm.entity_type, source_system, key_vals)
                label_val = evaluate_column_expr(nm.label, row)
                label = str(label_val).strip() if label_val is not None else norm_key
                props = {
                    prop_name: evaluate_column_expr(expr, row)
                    for prop_name, expr in nm.properties.items()
                }
                aliases: list[str] = []
                for alias_expr in nm.aliases:
                    val = evaluate_column_expr(alias_expr, row)
                    if isinstance(val, list):
                        aliases.extend(str(a).strip() for a in val if str(a).strip())
                    elif val is not None and str(val).strip():
                        aliases.append(str(val).strip())

                row_node = ProjectedVertex(
                    node_id=node_id,
                    entity_type=nm.entity_type,
                    source_system=source_system,
                    source_item_id=norm_key,
                    origin="mapped",
                    label=label,
                    normalized_key=norm_key,
                    properties=props,
                    aliases=aliases,
                    allowed_principals=principals,
                )
                seen_nodes[node_id] = row_node
                known_ids.add(node_id)

            # 2. Foreign-key-to-edge projection (FR-059, FR-009)
            if row_node is not None:
                for em in spec.edge_mappings:
                    to_vals = [row.get(k) for k in em.to_key_columns]
                    if any(v is None or str(v).strip() == "" for v in to_vals):
                        continue
                    target_id = derive_node_id(em.to_entity_type, source_system, to_vals)
                    if target_id not in known_ids:
                        if em.on_missing_target == "error":
                            result.violations.append(
                                f"Row {idx}: dangling FK target {em.to_entity_type}({to_vals})"
                            )
                            continue
                        if em.on_missing_target == "skip":
                            continue
                        if em.on_missing_target == "create_stub_node":
                            stub_key = "|".join(str(v).strip().lower() for v in to_vals)
                            stub = ProjectedVertex(
                                node_id=target_id,
                                entity_type=em.to_entity_type,
                                source_system=source_system,
                                source_item_id=stub_key,
                                origin="stub",
                                label=stub_key,
                                normalized_key=stub_key,
                                properties={},
                                allowed_principals=principals,
                            )
                            seen_nodes.setdefault(target_id, stub)
                            known_ids.add(target_id)

                    from_id, to_id = (
                        (row_node.node_id, target_id)
                        if em.direction == "out"
                        else (target_id, row_node.node_id)
                    )
                    e_props = {
                        p_name: evaluate_column_expr(expr, row)
                        for p_name, expr in em.properties.items()
                    }
                    result.edges.append(
                        ProjectedEdge(
                            edge_id=derive_edge_id(em.edge_type, from_id, to_id),
                            edge_type=em.edge_type,
                            from_node_id=from_id,
                            to_node_id=to_id,
                            origin="mapped",
                            properties=e_props,
                            source_item_id=row_node.source_item_id,
                            allowed_principals=principals,
                        )
                    )

            # 3. Column-to-node promotion (FR-061)
            if row_node is not None:
                for c2n in spec.column_to_node:
                    val = row.get(c2n.column)
                    for step in c2n.transforms:
                        val = apply_transform(val, step, row)
                    if val is None or str(val).strip() == "":
                        continue
                    norm_val = str(val).strip()
                    promoted_id = derive_node_id(c2n.entity_type, source_system, [norm_val])
                    if promoted_id not in seen_nodes:
                        seen_nodes[promoted_id] = ProjectedVertex(
                            node_id=promoted_id,
                            entity_type=c2n.entity_type,
                            source_system=source_system,
                            source_item_id=norm_val.lower(),
                            origin="mapped",
                            label=norm_val,
                            normalized_key=norm_val.lower(),
                            properties={"value": norm_val},
                            allowed_principals=principals,
                        )
                        known_ids.add(promoted_id)
                    result.edges.append(
                        ProjectedEdge(
                            edge_id=derive_edge_id(c2n.edge_type, row_node.node_id, promoted_id),
                            edge_type=c2n.edge_type,
                            from_node_id=row_node.node_id,
                            to_node_id=promoted_id,
                            origin="mapped",
                            properties={},
                            source_item_id=row_node.source_item_id,
                            allowed_principals=principals,
                        )
                    )

            # 4. Join-table-to-edge projection (FR-060)
            if spec.join_table_mapping is not None:
                jm = spec.join_table_mapping
                from_vals = [row.get(k) for k in jm.from_key_columns]
                to_vals = [row.get(k) for k in jm.to_key_columns]
                if any(v is None or str(v).strip() == "" for v in from_vals + to_vals):
                    result.violations.append(f"Row {idx}: missing join key column(s)")
                    continue
                from_id = derive_node_id(jm.from_entity_type, source_system, from_vals)
                to_id = derive_node_id(jm.to_entity_type, source_system, to_vals)
                if existing_node_ids is not None:
                    missing_endpoints = [
                        (et, nid, vals)
                        for et, nid, vals in (
                            (jm.from_entity_type, from_id, from_vals),
                            (jm.to_entity_type, to_id, to_vals),
                        )
                        if nid not in known_ids
                    ]
                    if missing_endpoints:
                        if jm.on_missing_target == "error":
                            result.violations.append(
                                f"Row {idx}: unresolved join endpoint(s) {missing_endpoints}"
                            )
                            continue
                        if jm.on_missing_target == "skip":
                            continue
                        for et, nid, vals in missing_endpoints:
                            sk = "|".join(str(v).strip().lower() for v in vals)
                            seen_nodes.setdefault(
                                nid,
                                ProjectedVertex(
                                    node_id=nid,
                                    entity_type=et,
                                    source_system=source_system,
                                    source_item_id=sk,
                                    origin="stub",
                                    label=sk,
                                    normalized_key=sk,
                                    properties={},
                                    allowed_principals=principals,
                                ),
                            )
                            known_ids.add(nid)
                j_props = {
                    p_name: evaluate_column_expr(expr, row)
                    for p_name, expr in jm.properties.items()
                }
                row_key = "|".join(str(v).strip().lower() for v in from_vals + to_vals)
                result.edges.append(
                    ProjectedEdge(
                        edge_id=derive_edge_id(jm.edge_type, from_id, to_id),
                        edge_type=jm.edge_type,
                        from_node_id=from_id,
                        to_node_id=to_id,
                        origin="mapped",
                        properties=j_props,
                        source_item_id=row_key,
                        allowed_principals=principals,
                    )
                )

        result.nodes = list(seen_nodes.values())
        return result
