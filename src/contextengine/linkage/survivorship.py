"""Query-time resolved-view survivorship projection with ACL filtering (FR-019, FR-046)."""

from __future__ import annotations

from typing import Any

from contextengine.registry.models import SurvivorshipSpec


def _pick_attribute_value(
    candidates: list[dict[str, Any]],
    strategy: str,
    source_order: list[str],
) -> dict[str, Any]:
    """Select the winning attribute value + provenance from ACL-visible candidates."""
    if len(candidates) == 1:
        return candidates[0]

    if strategy == "mapped_first":
        ranked = sorted(
            candidates,
            key=lambda c: (
                0 if c["origin"] == "mapped" else 1,
                source_order.index(c["source_system"]) if c["source_system"] in source_order else 999,
                c.get("updated_at") or "",
            ),
        )
        # Prefer newest among same origin/priority
        top_origin = ranked[0]["origin"]
        same_origin = [c for c in ranked if c["origin"] == top_origin]
        return max(same_origin, key=lambda c: c.get("updated_at") or "")

    if strategy == "most_recent":
        return max(candidates, key=lambda c: c.get("updated_at") or "")

    if strategy == "source_priority":
        return min(
            candidates,
            key=lambda c: (
                source_order.index(c["source_system"]) if c["source_system"] in source_order else 999,
                0 if c["origin"] == "mapped" else 1,
            ),
        )

    if strategy == "longest":
        return max(candidates, key=lambda c: len(str(c["value"])))

    if strategy == "most_complete":
        return max(
            candidates,
            key=lambda c: (1 if c["value"] not in (None, "", [], {}) else 0, len(str(c["value"]))),
        )

    return candidates[0]


def resolve_cluster_attributes(
    visible_members: list[dict[str, Any]],
    principals: set[str],
    survivorship: SurvivorshipSpec | None = None,
) -> dict[str, dict[str, Any]]:
    """Combine attributes across ACL-visible cluster members, stripping restricted-only attributes (FR-046)."""
    spec = survivorship or SurvivorshipSpec()
    by_attr: dict[str, list[dict[str, Any]]] = {}

    for member in visible_members:
        prov_map = member.get("property_provenance") or {}
        for attr, val in (member.get("properties") or {}).items():
            if val is None:
                continue
            prov_entries = prov_map.get(attr)
            if prov_entries:
                visible_entries = [
                    p
                    for p in prov_entries
                    if set(p.get("allowed_principals", [])) & principals
                ]
                if not visible_entries:
                    continue
                chosen_prov = visible_entries[-1]
                origin = chosen_prov.get("origin", member.get("origin", "mapped"))
                updated_at = chosen_prov.get("updated_at", member.get("updated_at", ""))
                chosen_val = chosen_prov["value"] if "value" in chosen_prov else val
            else:
                if not (set(member.get("allowed_principals", [])) & principals):
                    continue
                origin = member.get("origin", "mapped")
                updated_at = member.get("updated_at", "")
                chosen_val = val

            by_attr.setdefault(attr, []).append(
                {
                    "value": chosen_val,
                    "origin": origin,
                    "source_system": member.get("source_system", ""),
                    "source_item_id": member.get("source_item_id", ""),
                    "node_id": member["node_id"],
                    "updated_at": updated_at,
                }
            )

    resolved: dict[str, dict[str, Any]] = {}
    for attr, candidates in by_attr.items():
        strategy = spec.overrides.get(attr, spec.default_strategy)
        winner = _pick_attribute_value(candidates, strategy, spec.source_order)
        resolved[attr] = {
            "value": winner["value"],
            "origin": winner["origin"],
            "source_node_id": winner["node_id"],
            "source_system": winner["source_system"],
        }
    return resolved
