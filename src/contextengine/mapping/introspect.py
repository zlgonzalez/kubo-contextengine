"""Schema introspection for `mapping suggest` and dry-run `mapping preview` (FR-006, FR-007)."""

from __future__ import annotations

from typing import Any

from contextengine.mapping.engine import MappingEngine, ProjectionResult
from contextengine.registry.models import EdgeMappingSpec, MappingSpec, NodeMappingSpec
from contextengine.registry.store import RegistryStore


def _to_pascal_case(name: str) -> str:
    cleaned = name.rstrip("s") if len(name) > 3 and name.endswith("s") else name
    return "".join(part.capitalize() for part in cleaned.split("_") if part)


class MappingIntrospector:
    """Introspects tabular schemas to suggest draft mappings and previews projections without writes."""

    def __init__(self, store: RegistryStore, engine: MappingEngine | None = None) -> None:
        self.store = store
        self.engine = engine or MappingEngine()

    def suggest(
        self,
        source_name: str,
        table_name: str,
        columns: list[dict[str, Any]],
        *,
        primary_keys: list[str] | None = None,
        foreign_keys: list[dict[str, str]] | None = None,
    ) -> MappingSpec:
        """Generate a draft MappingSpec from table columns, PKs, and FK hints (`*_id`)."""
        short_table = table_name.split(".")[-1]
        entity_type = _to_pascal_case(short_table)
        col_names = [c["name"] for c in columns]

        pk = list(primary_keys) if primary_keys else []
        if not pk:
            for candidate in (f"{short_table.rstrip('s')}_id", "id"):
                if candidate in col_names:
                    pk = [candidate]
                    break
            if not pk and col_names:
                pk = [col_names[0]]

        label_col = next(
            (c for c in ("name", "title", "label", "email") if c in col_names),
            pk[0] if pk else col_names[0],
        )
        props = {c: c for c in col_names if c not in pk}

        edges: list[EdgeMappingSpec] = []
        fk_list = list(foreign_keys or [])
        if not fk_list:
            for c in col_names:
                if c.endswith("_id") and c not in pk:
                    ref_type = _to_pascal_case(c[:-3])
                    fk_list.append({"column": c, "to_entity_type": ref_type})

        for fk in fk_list:
            col = fk["column"]
            ref_type = fk["to_entity_type"]
            edges.append(
                EdgeMappingSpec(
                    edge_type=f"RELATED_TO_{ref_type.upper()}",
                    direction="out",
                    to_entity_type=ref_type,
                    to_key_columns=[col],
                    on_missing_target="create_stub_node",
                )
            )

        return MappingSpec(
            name=f"{source_name}_{short_table}",
            source=source_name,
            table=table_name,
            node_mapping=NodeMappingSpec(
                entity_type=entity_type,
                key=pk,
                label=label_col,
                properties=props,
            ),
            edge_mappings=edges,
        )

    def preview(
        self,
        spec: MappingSpec,
        sample_rows: list[dict[str, Any]],
        *,
        source_system: str = "iceberg",
    ) -> ProjectionResult:
        """Validate and dry-run a MappingSpec on sample rows without writing to any store."""
        schema_errors = self.store.validate_mapping_spec(spec)
        projection = self.engine.project_rows(spec, sample_rows, source_system=source_system)
        projection.violations = schema_errors + projection.violations
        return projection
