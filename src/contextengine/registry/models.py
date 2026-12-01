"""Pydantic registry models matching contracts/specs-schema.md and data-model.md."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

ENTITY_NAME_RE = re.compile(r"^[A-Z][A-Za-z0-9_]{1,63}$")
REL_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
RESERVED_REL_NAMES = frozenset({"SAME_AS", "POSSIBLE_SAME_AS", "MENTIONS"})

RegistryStatus = Literal["draft", "active", "deprecated"]
SourceType = Literal["iceberg", "gdrive", "gchat"]
MissingTargetPolicy = Literal["skip", "create_stub_node", "error"]
SurvivorshipStrategy = Literal[
    "mapped_first", "most_recent", "source_priority", "most_complete", "longest"
]


class AttributeSpec(BaseModel):
    name: str
    type: Literal["string", "int", "float", "bool", "datetime", "json"] = "string"
    required: bool = False
    description: str | None = None


class SurvivorshipSpec(BaseModel):
    default_strategy: SurvivorshipStrategy = "mapped_first"
    source_order: list[str] = Field(default_factory=list)
    overrides: dict[str, SurvivorshipStrategy] = Field(default_factory=dict)


class EntityTypeSpec(BaseModel):
    """Conforms to data-model.md#registry.entity_type."""

    name: str
    key_fields: list[str] = Field(min_length=1)
    aliases: list[str] = Field(default_factory=list)
    extraction_guidance: str | None = None
    examples: list[str] = Field(default_factory=list)
    attributes: list[AttributeSpec] = Field(default_factory=list)
    survivorship: SurvivorshipSpec = Field(default_factory=SurvivorshipSpec)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        if not ENTITY_NAME_RE.match(value):
            raise ValueError(f"EntityType name must match {ENTITY_NAME_RE.pattern}: got {value!r}")
        if value == "Chunk" or value.startswith("Resolved"):
            raise ValueError(f"EntityType name {value!r} is reserved")
        return value

    @model_validator(mode="after")
    def validate_key_fields(self) -> EntityTypeSpec:
        if self.attributes:
            attr_names = {a.name for a in self.attributes}
            missing = [k for k in self.key_fields if k not in attr_names]
            if missing:
                raise ValueError(f"key_fields not declared in attributes: {missing}")
        return self


class RelationshipTypeSpec(BaseModel):
    """Conforms to data-model.md#registry.relationship_type."""

    name: str
    from_types: list[str] = Field(min_length=1)
    to_types: list[str] = Field(min_length=1)
    attributes: list[AttributeSpec] = Field(default_factory=list)
    extraction_guidance: str | None = None

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        if not REL_NAME_RE.match(value):
            raise ValueError(f"RelationshipType name must be UPPER_SNAKE_CASE: got {value!r}")
        if value in RESERVED_REL_NAMES:
            raise ValueError(f"RelationshipType name {value!r} is reserved")
        return value


class SourceSpec(BaseModel):
    """Conforms to data-model.md#registry.source."""

    name: str
    source_type: SourceType
    config: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True


class RowFilterSpec(BaseModel):
    column: str
    op: Literal["==", "!=", "in", "not_in", "is_not_null"] = "=="
    value: Any = None


class ColumnTransformSpec(BaseModel):
    column: str | None = None
    columns: list[str] | None = None
    transforms: list[str | dict[str, Any]] = Field(default_factory=list)
    constant: Any = None


class NodeMappingSpec(BaseModel):
    entity_type: str
    key: list[str] = Field(min_length=1)
    label: str | ColumnTransformSpec
    aliases: list[str | ColumnTransformSpec] = Field(default_factory=list)
    properties: dict[str, str | ColumnTransformSpec] = Field(default_factory=dict)


class EdgeMappingSpec(BaseModel):
    edge_type: str
    direction: Literal["out", "in"] = "out"
    to_entity_type: str
    to_key_columns: list[str] = Field(min_length=1)
    on_missing_target: MissingTargetPolicy = "skip"
    properties: dict[str, str | ColumnTransformSpec] = Field(default_factory=dict)


class JoinTableMappingSpec(BaseModel):
    from_entity_type: str
    from_key_columns: list[str] = Field(min_length=1)
    to_entity_type: str
    to_key_columns: list[str] = Field(min_length=1)
    edge_type: str
    on_missing_target: MissingTargetPolicy = "skip"
    properties: dict[str, str | ColumnTransformSpec] = Field(default_factory=dict)


class ColumnToNodeSpec(BaseModel):
    column: str
    entity_type: str
    edge_type: str
    transforms: list[str | dict[str, Any]] = Field(default_factory=list)


class MappingSpec(BaseModel):
    """Declarative relational-to-graph mapping (FR-004, FR-005, FR-059..FR-061)."""

    name: str
    source: str
    table: str
    filter: RowFilterSpec | None = None
    node_mapping: NodeMappingSpec | None = None
    edge_mappings: list[EdgeMappingSpec] = Field(default_factory=list)
    join_table_mapping: JoinTableMappingSpec | None = None
    column_to_node: list[ColumnToNodeSpec] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_has_projection(self) -> MappingSpec:
        if self.node_mapping is None and self.join_table_mapping is None:
            raise ValueError("MappingSpec must define either node_mapping or join_table_mapping")
        return self


class SourceRecord(BaseModel):
    id: str
    name: str
    source_type: SourceType
    config: dict[str, Any]
    enabled: bool = True
    last_sync_at: datetime | None = None
    last_sync_status: str | None = None
    watermark: dict[str, Any] = Field(default_factory=dict)
