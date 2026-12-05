"""Versioned registry store for entity types, relationship types, sources, mappings, and linkage rulesets."""

from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from contextengine.db.backend import InMemoryStore, PostgresBackedStore
from contextengine.registry.models import (
    EntityTypeSpec,
    MappingSpec,
    RelationshipTypeSpec,
    SourceRecord,
    SourceSpec,
)

_SENSITIVE_KEY_TOKENS = ("password", "passwd", "secret", "token", "apikey", "privatekey", "credential", "auth")
_ALLOWED_SECRET_REF_PREFIXES = ("env://", "vault://", "secret://")
_SECRET_VALUE_RE = re.compile(
    r"(-----BEGIN [A-Z ]*PRIVATE KEY-----|(?:AKIA|ASIA)[0-9A-Z]{16}|sk-(?:or-v1-)?[A-Za-z0-9_-]{20,}|AIza[0-9A-Za-z_-]{35}|ghp_[0-9A-Za-z]{36})"
)


def _normalize_key(key: str) -> str:
    return str(key).lower().replace("_", "").replace("-", "")


def _has_embedded_uri_password(val: str) -> bool:
    if "://" not in val:
        return False
    try:
        return bool(urlsplit(val).password)
    except ValueError:
        return False


def validate_no_raw_secrets(config: Any, path: str = "") -> None:
    """Reject literal secret values (including in lists/tuples and URI passwords); require env:// or vault://."""
    if isinstance(config, dict):
        for key, val in config.items():
            full_key = f"{path}.{key}" if path else str(key)
            key_norm = _normalize_key(str(key))
            if isinstance(val, (dict, list, tuple)):
                validate_no_raw_secrets(val, full_key)
            elif isinstance(val, str):
                stripped = val.strip()
                if _has_embedded_uri_password(stripped):
                    raise SchemaValidationError(
                        f"URI with embedded password rejected at source config key {full_key!r}; "
                        "use an env:// or vault:// reference instead."
                    )
                if _SECRET_VALUE_RE.search(stripped):
                    raise SchemaValidationError(
                        f"Raw secret pattern rejected at source config key {full_key!r}; "
                        "use an env:// or vault:// reference instead."
                    )
                if any(tok in key_norm for tok in _SENSITIVE_KEY_TOKENS):
                    if stripped and not stripped.startswith(_ALLOWED_SECRET_REF_PREFIXES):
                        raise SchemaValidationError(
                            f"Raw credential value rejected at source config key {full_key!r}; "
                            "use an env:// or vault:// reference instead."
                        )
    elif isinstance(config, (list, tuple)):
        for idx, item in enumerate(config):
            item_path = f"{path}[{idx}]"
            if isinstance(item, (dict, list, tuple)):
                validate_no_raw_secrets(item, item_path)
            elif isinstance(item, str) and _has_embedded_uri_password(item.strip()):
                raise SchemaValidationError(
                    f"URI with embedded password rejected at source config key {item_path!r}; "
                    "use an env:// or vault:// reference instead."
                )


def redact_source_config(config: Any) -> Any:
    """Return a copy of source config with sensitive keys and URI passwords redacted for safe display."""
    if isinstance(config, dict):
        redacted: dict[str, Any] = {}
        for key, val in config.items():
            key_norm = _normalize_key(str(key))
            if isinstance(val, (dict, list, tuple)):
                redacted[key] = redact_source_config(val)
            elif isinstance(val, str) and _has_embedded_uri_password(val.strip()):
                redacted[key] = "***REDACTED_URI***"
            elif any(tok in key_norm for tok in _SENSITIVE_KEY_TOKENS):
                if isinstance(val, str) and val.strip().startswith(_ALLOWED_SECRET_REF_PREFIXES):
                    redacted[key] = val
                else:
                    redacted[key] = "***REDACTED***"
            else:
                redacted[key] = val
        return redacted
    if isinstance(config, list):
        return [redact_source_config(x) for x in config]
    if isinstance(config, str) and _has_embedded_uri_password(config.strip()):
        return "***REDACTED_URI***"
    return config


class SchemaValidationError(ValueError):
    """Raised when a schema or mapping definition is malformed or introduces a breaking change."""


class RegistryStore:
    """Manages versioned operator schemas with single-active-version and breaking-change checks."""

    def __init__(self, store: InMemoryStore) -> None:
        self.store = store

    def _pg_db(self) -> Any:
        if isinstance(self.store, PostgresBackedStore) and not self.store.readonly:
            return self.store.db
        return None

    # --- Entity Types ---
    def create_entity_type(
        self,
        spec: EntityTypeSpec,
        *,
        created_by: str = "operator",
        activate: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        with self.store.lock:
            existing = [e for e in self.store.entity_types if e["name"] == spec.name]
            version = max((e["version"] for e in existing), default=0) + 1
            active = next((e for e in existing if e["status"] == "active"), None)
            if active is not None:
                self._check_non_breaking_entity_change(active, spec)

            status = "active" if activate else "draft"
            record = {
                "id": str(uuid.uuid4()),
                "name": spec.name,
                "version": version,
                "status": status,
                "attributes": [a.model_dump() for a in spec.attributes],
                "key_fields": list(spec.key_fields),
                "aliases": list(spec.aliases),
                "extraction_guidance": spec.extraction_guidance,
                "examples": list(spec.examples),
                "survivorship": spec.survivorship.model_dump(),
                "created_at": datetime.now(UTC).isoformat(),
                "created_by": created_by,
            }
            if dry_run:
                return record

            if activate:
                for e in existing:
                    if e["status"] == "active":
                        e["status"] = "deprecated"
                self.store.age_vlabels.add(spec.name)
            self.store.entity_types.append(record)
            return record

    def update_entity_type(
        self,
        name: str,
        spec: EntityTypeSpec,
        *,
        created_by: str = "operator",
        activate: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        if spec.name != name:
            raise SchemaValidationError(f"Spec name {spec.name!r} does not match target {name!r}")
        if not any(e["name"] == name for e in self.store.entity_types):
            raise SchemaValidationError(f"EntityType {name!r} does not exist")
        return self.create_entity_type(spec, created_by=created_by, activate=activate, dry_run=dry_run)

    def _check_non_breaking_entity_change(self, active: dict[str, Any], new_spec: EntityTypeSpec) -> None:
        if set(active["key_fields"]) != set(new_spec.key_fields):
            raise SchemaValidationError(
                f"Breaking change on EntityType {new_spec.name!r}: cannot alter key_fields "
                f"from {active['key_fields']} to {new_spec.key_fields}"
            )
        old_required = {a["name"]: a["type"] for a in active["attributes"] if a.get("required")}
        new_attrs = {a.name: a for a in new_spec.attributes}
        for req_name, req_type in old_required.items():
            if req_name not in new_attrs:
                raise SchemaValidationError(
                    f"Breaking change on EntityType {new_spec.name!r}: required attribute {req_name!r} removed"
                )
            if new_attrs[req_name].type != req_type:
                raise SchemaValidationError(
                    f"Breaking change on EntityType {new_spec.name!r}: attribute {req_name!r} "
                    f"type changed from {req_type} to {new_attrs[req_name].type}"
                )

    def list_entity_types(self, status: str | None = None) -> list[dict[str, Any]]:
        if status is None:
            return list(self.store.entity_types)
        return [e for e in self.store.entity_types if e["status"] == status]

    def get_active_entity_type(self, name: str) -> dict[str, Any] | None:
        return next(
            (e for e in self.store.entity_types if e["name"] == name and e["status"] == "active"),
            None,
        )

    def activate_entity_type(self, name: str, version: int) -> dict[str, Any]:
        target = next(
            (e for e in self.store.entity_types if e["name"] == name and e["version"] == version),
            None,
        )
        if target is None:
            raise SchemaValidationError(f"EntityType {name!r} v{version} not found")
        for e in self.store.entity_types:
            if e["name"] == name and e["status"] == "active":
                e["status"] = "deprecated"
        target["status"] = "active"
        self.store.age_vlabels.add(name)
        return target

    def deprecate_entity_type(self, name: str) -> dict[str, Any]:
        active = self.get_active_entity_type(name)
        if active is None:
            raise SchemaValidationError(f"No active EntityType {name!r}")
        active["status"] = "deprecated"
        return active

    def delete_entity_type(self, name: str) -> bool:
        if any(e["name"] == name and e["status"] == "active" for e in self.store.entity_types):
            raise SchemaValidationError(f"Cannot delete active EntityType {name!r}; deprecate it first")
        if any(v["entity_type"] == name for v in self.store.vertices.values()):
            raise SchemaValidationError(f"Cannot delete EntityType {name!r} while vertices exist")
        before = len(self.store.entity_types)
        self.store.entity_types = [e for e in self.store.entity_types if e["name"] != name]
        return len(self.store.entity_types) < before

    def active_schema_version_hash(self) -> str:
        active_et = sorted(
            (e["name"], e["version"]) for e in self.store.entity_types if e["status"] == "active"
        )
        active_rt = sorted(
            (r["name"], r["version"]) for r in self.store.relationship_types if r["status"] == "active"
        )
        return json.dumps({"e": active_et, "r": active_rt}, separators=(",", ":"))

    # --- Relationship Types ---
    def create_relationship_type(
        self,
        spec: RelationshipTypeSpec,
        *,
        created_by: str = "operator",
        activate: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        existing = [r for r in self.store.relationship_types if r["name"] == spec.name]
        version = max((r["version"] for r in existing), default=0) + 1
        record = {
            "id": str(uuid.uuid4()),
            "name": spec.name,
            "version": version,
            "status": "active" if activate else "draft",
            "from_types": list(spec.from_types),
            "to_types": list(spec.to_types),
            "attributes": [a.model_dump() for a in spec.attributes],
            "extraction_guidance": spec.extraction_guidance,
            "created_at": datetime.now(UTC).isoformat(),
            "created_by": created_by,
        }
        if dry_run:
            return record
        if activate:
            for r in existing:
                if r["status"] == "active":
                    r["status"] = "deprecated"
            self.store.age_elabels.add(spec.name)
        self.store.relationship_types.append(record)
        return record

    def list_relationship_types(self, status: str | None = None) -> list[dict[str, Any]]:
        if status is None:
            return list(self.store.relationship_types)
        return [r for r in self.store.relationship_types if r["status"] == status]

    def get_active_relationship_type(self, name: str) -> dict[str, Any] | None:
        return next(
            (r for r in self.store.relationship_types if r["name"] == name and r["status"] == "active"),
            None,
        )

    # --- Sources ---
    def register_source(self, spec: SourceSpec) -> SourceRecord:
        validate_no_raw_secrets(spec.config)
        with self.store.lock:
            if spec.name in self.store.sources:
                existing = self.store.sources[spec.name]
                existing["config"] = dict(spec.config)
                existing["enabled"] = spec.enabled
                rec = existing
            else:
                rec = {
                    "id": str(uuid.uuid4()),
                    "name": spec.name,
                    "source_type": spec.source_type,
                    "config": dict(spec.config),
                    "enabled": spec.enabled,
                    "last_sync_at": None,
                    "last_sync_status": None,
                    "watermark": {},
                }
                self.store.sources[spec.name] = rec
            pg_db = self._pg_db()
            if pg_db is not None:
                with pg_db.rw_connection() as conn, conn.transaction(), conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO registry.source (id, name, source_type, config, enabled, watermark)
                        VALUES (%s::uuid, %s, %s, %s::jsonb, %s, %s::jsonb)
                        ON CONFLICT (name) DO UPDATE SET
                            config = EXCLUDED.config,
                            enabled = EXCLUDED.enabled
                        RETURNING id::text
                        """,
                        (
                            rec["id"],
                            rec["name"],
                            rec["source_type"],
                            json.dumps(rec["config"]),
                            rec["enabled"],
                            json.dumps(rec.get("watermark", {})),
                        ),
                    )
                    row = cur.fetchone()
                    if row:
                        rec["id"] = row[0]
            return SourceRecord.model_validate(rec)

    def get_source(self, name: str) -> SourceRecord | None:
        raw = self.store.sources.get(name)
        return SourceRecord.model_validate(raw) if raw else None

    def list_sources(self) -> list[SourceRecord]:
        return [SourceRecord.model_validate(r) for r in self.store.sources.values()]

    def remove_source(self, name: str) -> bool:
        return self.store.sources.pop(name, None) is not None

    # --- Mappings ---
    def validate_mapping_spec(self, spec: MappingSpec) -> list[str]:
        errors: list[str] = []
        if spec.node_mapping:
            if self.get_active_entity_type(spec.node_mapping.entity_type) is None:
                errors.append(f"Unknown or inactive EntityType: {spec.node_mapping.entity_type}")
        for em in spec.edge_mappings:
            if self.get_active_entity_type(em.to_entity_type) is None:
                errors.append(f"Unknown or inactive target EntityType: {em.to_entity_type}")
            if self.get_active_relationship_type(em.edge_type) is None:
                errors.append(f"Unknown or inactive RelationshipType: {em.edge_type}")
        if spec.join_table_mapping:
            jm = spec.join_table_mapping
            for et in (jm.from_entity_type, jm.to_entity_type):
                if self.get_active_entity_type(et) is None:
                    errors.append(f"Unknown or inactive join EntityType: {et}")
            if self.get_active_relationship_type(jm.edge_type) is None:
                errors.append(f"Unknown or inactive join RelationshipType: {jm.edge_type}")
        for c2n in spec.column_to_node:
            if self.get_active_entity_type(c2n.entity_type) is None:
                errors.append(f"Unknown or inactive promoted EntityType: {c2n.entity_type}")
            if self.get_active_relationship_type(c2n.edge_type) is None:
                errors.append(f"Unknown or inactive promoted RelationshipType: {c2n.edge_type}")
        return errors

    def create_mapping(
        self,
        spec: MappingSpec,
        *,
        source_id: str,
        created_by: str = "operator",
        activate: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        errors = self.validate_mapping_spec(spec)
        if errors:
            raise SchemaValidationError("; ".join(errors))
        existing = [m for m in self.store.mappings if m["name"] == spec.name]
        version = max((m["version"] for m in existing), default=0) + 1
        record = {
            "id": str(uuid.uuid4()),
            "name": spec.name,
            "version": version,
            "status": "active" if activate else "draft",
            "source_id": source_id,
            "spec": spec.model_dump(),
            "created_at": datetime.now(UTC).isoformat(),
            "created_by": created_by,
        }
        if dry_run:
            return record
        if activate:
            for m in existing:
                if m["status"] == "active":
                    m["status"] = "deprecated"
        self.store.mappings.append(record)
        pg_db = self._pg_db()
        if pg_db is not None:
            with pg_db.rw_connection() as conn, conn.transaction(), conn.cursor() as cur:
                if activate:
                    cur.execute(
                        "UPDATE registry.mapping SET status = 'deprecated' WHERE name = %s AND status = 'active'",
                        (spec.name,),
                    )
                cur.execute(
                    """
                    INSERT INTO registry.mapping (id, name, version, status, source_id, spec, created_by)
                    VALUES (%s::uuid, %s, %s, %s, %s::uuid, %s::jsonb, %s)
                    ON CONFLICT (name, version) DO UPDATE SET
                        status = EXCLUDED.status,
                        spec = EXCLUDED.spec
                    RETURNING id::text
                    """,
                    (
                        record["id"],
                        record["name"],
                        record["version"],
                        record["status"],
                        record["source_id"],
                        json.dumps(record["spec"]),
                        record["created_by"],
                    ),
                )
                row = cur.fetchone()
                if row:
                    record["id"] = row[0]
        return record

    def list_mappings(
        self, source_name: str | None = None, status: str | None = None
    ) -> list[dict[str, Any]]:
        res = list(self.store.mappings)
        if source_name is not None:
            res = [m for m in res if m["spec"].get("source") == source_name]
        if status is not None:
            res = [m for m in res if m["status"] == status]
        return res

    def activate_mapping(self, name: str, version: int) -> dict[str, Any]:
        target = next(
            (m for m in self.store.mappings if m["name"] == name and m["version"] == version),
            None,
        )
        if target is None:
            raise SchemaValidationError(f"Mapping {name!r} v{version} not found")
        errors = self.validate_mapping_spec(MappingSpec.model_validate(target["spec"]))
        if errors:
            raise SchemaValidationError("; ".join(errors))
        for m in self.store.mappings:
            if m["name"] == name and m["status"] == "active":
                m["status"] = "deprecated"
        target["status"] = "active"
        return target

    # --- Linkage Rulesets ---
    def register_linkage_ruleset(
        self,
        spec: dict[str, Any],
        *,
        created_by: str = "operator",
        activate: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        name = spec["name"]
        existing = [r for r in self.store.linkage_rulesets if r["name"] == name]
        version = max((r["version"] for r in existing), default=0) + 1
        record = {
            "id": str(uuid.uuid4()),
            "name": name,
            "version": version,
            "status": "active" if activate else "draft",
            "kind": spec.get("kind", "pair"),
            "entity_types": list(spec.get("entity_types", [])),
            "spec": dict(spec),
            "created_at": datetime.now(UTC).isoformat(),
            "created_by": created_by,
        }
        if dry_run:
            return record
        if activate:
            for r in existing:
                if r["status"] == "active":
                    r["status"] = "deprecated"
        self.store.linkage_rulesets.append(record)
        return record

    def list_linkage_rulesets(self, status: str | None = None) -> list[dict[str, Any]]:
        if status is None:
            return list(self.store.linkage_rulesets)
        return [r for r in self.store.linkage_rulesets if r["status"] == status]

    @staticmethod
    def load_yaml_or_json(path: Path) -> dict[str, Any]:
        text = path.read_text(encoding="utf-8")
        if path.suffix.lower() == ".json":
            return json.loads(text)
        return yaml.safe_load(text)
