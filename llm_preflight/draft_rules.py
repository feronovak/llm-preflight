"""Shared size limits and source annotations for inferred contracts."""

from __future__ import annotations

import ast
from typing import Any

# Nested models are written out at each place they are used, so a small file can
# ask for a huge draft. Past either limit a further model or enum is left out.
MAX_NESTED = 32
MAX_WRITTEN = 10_000  # fields and enum values, each times its depth, and notes
MAX_SAMPLE = 100_000  # characters of a sample reply


TOO_DEEP = f"it is nested more than {MAX_NESTED} models deep, so it is left out"
TOO_WRAPPED = (
    f"it is inside more than {MAX_NESTED} lists or annotations, so it is left out"
)
DRAFT_TOO_LONG = (
    "the draft is too long to write out one more model, enum or long name, "
    "so it is left out"
)
LONG_SAMPLE = "a sample reply of that length is too long to write"


def source_location(file: str, node: ast.AST) -> str:
    return f"{file}:{getattr(node, 'lineno', 1)}"


def draft_rule(path: str, value: Any, source: str, note: str) -> dict[str, Any]:
    """A rule of the report; a note is what makes it partial."""
    status = "partial" if note else "inferred"
    return {
        "path": path,
        "value": value,
        "status": status,
        "source": source,
        "note": note,
    }


def inference_gap(source: str, construct: str, reason: str) -> dict[str, str]:
    return {"source": source, "construct": construct, "reason": reason}


def skipped_file(path: str, reason: str) -> dict[str, str]:
    return {"path": path, "reason": reason}


def referenced_names(node: ast.AST) -> set[str]:
    return {item.id for item in ast.walk(node) if isinstance(item, ast.Name)}


def enum_type(values: Any) -> str | None:
    if not isinstance(values, list) or not values:
        return None
    if all(isinstance(item, str) for item in values):
        return "string"
    return "integer" if all(type(item) is int for item in values) else None
