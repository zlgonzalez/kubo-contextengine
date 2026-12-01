"""Closed, deterministic column transform evaluator (no arbitrary code execution)."""

from __future__ import annotations

import re
from typing import Any

from contextengine.registry.models import ColumnTransformSpec

ALLOWED_OPS = frozenset(
    {"rename", "cast", "trim", "lower", "upper", "regex_extract", "concat", "constant", "coalesce"}
)


def apply_transform(value: Any, transform: str | dict[str, Any], row: dict[str, Any]) -> Any:
    """Apply a single deterministic transform step."""
    if isinstance(transform, str):
        op = transform
        args: dict[str, Any] = {}
    else:
        op = str(transform.get("op", ""))
        args = transform

    if op not in ALLOWED_OPS:
        raise ValueError(f"Unsupported transform op: {op!r}")

    if op == "constant":
        return args.get("value")
    if op == "rename":
        return value
    if op == "coalesce":
        if value is not None and value != "":
            return value
        for col in args.get("columns", []):
            candidate = row.get(col)
            if candidate is not None and candidate != "":
                return candidate
        return args.get("default")
    if op == "concat":
        sep = str(args.get("sep", " "))
        cols = args.get("columns", [])
        parts = [str(row.get(c, "")) for c in cols if row.get(c) is not None]
        return sep.join(parts)

    if value is None:
        return None

    if op == "trim":
        return str(value).strip()
    if op == "lower":
        return str(value).lower()
    if op == "upper":
        return str(value).upper()
    if op == "regex_extract":
        pattern = str(args.get("pattern", ""))
        if len(pattern) > 256:
            raise ValueError("regex_extract pattern exceeds 256-character ReDoS safety limit")
        group = int(args.get("group", 1))
        text = str(value)[:4096]
        m = re.search(pattern, text)
        return m.group(group) if m else None
    if op == "cast":
        target = args.get("to", "string")
        if target == "string":
            return str(value)
        if target == "int":
            return int(value)
        if target == "float":
            return float(value)
        if target == "bool":
            if isinstance(value, bool):
                return value
            return str(value).strip().lower() in {"1", "true", "yes", "y"}
        raise ValueError(f"Unsupported cast target: {target!r}")
    return value


def evaluate_column_expr(expr: str | ColumnTransformSpec, row: dict[str, Any]) -> Any:
    """Evaluate a column name or ColumnTransformSpec deterministically against a row."""
    if isinstance(expr, str):
        return row.get(expr)
    if expr.constant is not None and not expr.column and not expr.columns:
        value: Any = expr.constant
    elif expr.column:
        value = row.get(expr.column)
    elif expr.columns:
        value = " ".join(str(row.get(c, "")) for c in expr.columns if row.get(c) is not None)
    else:
        value = None

    for step in expr.transforms:
        value = apply_transform(value, step, row)
    return value
