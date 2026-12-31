"""Map JSON Schema files to the supported contract subset."""

from __future__ import annotations

import json
from bisect import bisect_right
from typing import Any

from .contracts import (
    OUTPUT_SCHEMA_KEYWORDS,
    SCHEMA_TYPES,
    validate_output_schema,
)
from .draft_rules import draft_rule, enum_type, inference_gap
from .model_data import is_finite_number

# --- JSON Schema files ----------------------------------------------------

# Annotations carry no constraint, so leaving them out changes no verdict.
_SCHEMA_ANNOTATIONS = {
    "$schema",
    "$id",
    "$comment",
    "$defs",
    "definitions",
    "title",
    "description",
    "default",
    "examples",
    "deprecated",
    "readOnly",
    "writeOnly",
}
_APPLIES_TO = {
    "properties": {"object"},
    "required": {"object"},
    "additionalProperties": {"object"},
    "items": {"array"},
    "minItems": {"array"},
    "maxItems": {"array"},
    "minimum": {"integer", "number"},
    "maximum": {"integer", "number"},
}
_INTEGER_NOTE = "JSON Schema accepts 1.0 as an integer; this validator rejects it"
_MAX_SCHEMA_PATH = 64


def schema_key_lines(text: str) -> dict[tuple[Any, ...], int]:
    """The line of every key and value of a JSON text that json.loads accepted."""
    newlines = [at for at, char in enumerate(text) if char == "\n"]
    lines: dict[tuple[Any, ...], int] = {}
    decoder = json.JSONDecoder()

    def blank(at: int) -> int:
        while text[at] in " \t\r\n":
            at += 1
        return at

    def walk(at: int, path: tuple[Any, ...]) -> int:
        at = blank(at)
        lines.setdefault(path, bisect_right(newlines, at) + 1)
        if text[at] == "{":
            at = blank(at + 1)
            while text[at] != "}":
                key, end = decoder.raw_decode(text, at)
                lines[(*path, key)] = bisect_right(newlines, at) + 1
                at = blank(walk(blank(end) + 1, (*path, key)))
                at = blank(at + 1) if text[at] == "," else at
            return at + 1
        if text[at] == "[":
            at = blank(at + 1)
            index = 0
            while text[at] != "]":
                at = blank(walk(at, (*path, index)))
                at = blank(at + 1) if text[at] == "," else at
                index += 1
            return at + 1
        return decoder.raw_decode(text, at)[1]

    try:
        walk(0, ())
    except (ValueError, IndexError, RecursionError):
        return {}
    return lines


def has_constraints(schema: dict[str, Any]) -> bool:
    return bool(schema.get("properties") or "items" in schema or "enum" in schema)


class SchemaMapper:
    """Map a JSON Schema onto the output-schema subset the validator enforces.

    Every keyword written is one the validator enforces as JSON Schema does;
    every other keyword is reported with its file:line and left out. Dropping a
    constraint only makes the draft weaker, except where another keyword widens
    what a written one means. Those are handled one by one:
    `additionalProperties: false` is dropped when a property, a required key or
    `patternProperties` was not written; `items` is dropped beside `prefixItems`;
    keywords next to `$ref` are dropped unless `$schema` is 2019-09 or 2020-12,
    because older drafts ignore them.
    """

    def __init__(
        self, file: str, lines: dict[tuple[Any, ...], int], modern: bool = False
    ) -> None:
        self.file = file
        self.lines = lines
        self.modern = modern
        self.rules: list[dict[str, Any]] = []
        self.not_inferred: list[dict[str, str]] = []

    def _source(self, path: tuple[Any, ...]) -> str:
        return f"{self.file}:{self.lines.get(path, 1)}"

    def _skip(self, path: tuple[Any, ...], construct: str, reason: str) -> None:
        self.not_inferred.append(inference_gap(self._source(path), construct, reason))

    def node(
        self,
        value: Any,
        path: tuple[Any, ...],
        shown: str,
        required: bool | None = None,
    ) -> dict[str, Any] | None:
        if not isinstance(value, dict):
            self._skip(path, shown, "a schema must be an object; it was not written")
            return None
        if len(path) > _MAX_SCHEMA_PATH:
            self._skip(path, shown, "is nested too deeply to read; not written")
            return None
        dropped = self._unsupported(value, path, shown)
        if "$ref" in value and not self.modern:
            self._skip(
                path,
                shown,
                "keywords next to $ref are ignored before draft 2019-09; not written",
            )
            return None
        kind = self._kind(value, path, shown)
        if kind is None:
            return None
        out: dict[str, Any] = {"type": kind}
        incomplete = False
        for key in value:
            if key in _APPLIES_TO and kind not in _APPLIES_TO[key]:
                dropped.append(key)
                self._skip(
                    (*path, key), key, f"does not apply to type {kind}; not written"
                )
        if kind == "object":
            incomplete = self._object(value, path, shown, out, dropped)
        elif kind == "array":
            incomplete = self._array(value, path, shown, out, dropped)
        else:
            self._bounds(value, path, kind, out, dropped)
        if "enum" in value and not self._enum(value, path, out):
            dropped.append("enum")
        try:
            validate_output_schema(out, shown)
        except ValueError as exc:
            self._skip(path, shown, f"was refused by the validator: {exc}")
            return None
        self._record(out, path, shown, required, self._notes(out, dropped, incomplete))
        return out

    def _unsupported(
        self, value: dict[str, Any], path: tuple[Any, ...], shown: str
    ) -> list[str]:
        dropped = []
        for key in value:
            if key not in OUTPUT_SCHEMA_KEYWORDS and key not in _SCHEMA_ANNOTATIONS:
                dropped.append(key)
                self._skip(
                    (*path, key),
                    key,
                    f"is not in the output-schema subset; the constraint at {shown} was not written",
                )
        return dropped

    def _kind(
        self, value: dict[str, Any], path: tuple[Any, ...], shown: str
    ) -> str | None:
        declared = value.get("type")
        if "type" not in value:
            inferred = enum_type(value.get("enum"))
            if inferred is None:
                self._skip(path, shown, "has no type the subset can state; not written")
            return inferred
        if isinstance(declared, str) and declared in SCHEMA_TYPES:
            return declared
        self._skip(
            (*path, "type"), "type", f"{shown} has a type the subset cannot state"
        )
        return None

    def _enum(
        self, value: dict[str, Any], path: tuple[Any, ...], out: dict[str, Any]
    ) -> bool:
        values = value["enum"]
        if isinstance(values, list) and values:
            out["enum"] = values
            return True
        self._skip((*path, "enum"), "enum", "must be a non-empty list; not written")
        return False

    def _bounds(
        self,
        value: dict[str, Any],
        path: tuple[Any, ...],
        kind: str,
        out: dict[str, Any],
        dropped: list[str],
    ) -> None:
        for key in ("minimum", "maximum"):
            if key not in value or kind not in _APPLIES_TO[key]:
                continue
            if is_finite_number(value[key]):
                out[key] = value[key]
            else:
                dropped.append(key)
                self._skip((*path, key), key, "must be a finite number; not written")

    def _array(
        self,
        value: dict[str, Any],
        path: tuple[Any, ...],
        shown: str,
        out: dict[str, Any],
        dropped: list[str],
    ) -> bool:
        for key in ("minItems", "maxItems"):
            if key not in value:
                continue
            if type(value[key]) is int and value[key] >= 0:
                out[key] = value[key]
            else:
                dropped.append(key)
                self._skip(
                    (*path, key), key, "must be a non-negative integer; not written"
                )
        if "items" not in value:
            return False
        if "prefixItems" in value:
            dropped.append("items")
            self._skip(
                (*path, "items"),
                "items",
                "applies only after prefixItems, which is not in the subset; not written",
            )
            return True
        if not isinstance(value["items"], dict):
            dropped.append("items")
            self._skip(
                (*path, "items"), "items", "only one schema for items can be written"
            )
            return True
        items = self.node(value["items"], (*path, "items"), f"{shown}[]")
        if items is None:
            return True
        out["items"] = items
        return False

    def _required(
        self, value: dict[str, Any], path: tuple[Any, ...], dropped: list[str]
    ) -> list[str]:
        names = value.get("required", [])
        if (
            isinstance(names, list)
            and all(isinstance(item, str) and item for item in names)
            and len(set(names)) == len(names)
        ):
            return names
        dropped.append("required")
        self._skip(
            (*path, "required"),
            "required",
            "must be unique non-empty names; not written",
        )
        return []

    def _object(
        self,
        value: dict[str, Any],
        path: tuple[Any, ...],
        shown: str,
        out: dict[str, Any],
        dropped: list[str],
    ) -> bool:
        required = self._required(value, path, dropped) if "required" in value else []
        properties: dict[str, Any] = {}
        incomplete = False
        raw = value.get("properties", {})
        if not isinstance(raw, dict):
            dropped.append("properties")
            self._skip(
                (*path, "properties"), "properties", "must be an object; not written"
            )
            raw = {}
            incomplete = True
        for name, child in raw.items():
            mapped = self.node(
                child,
                (*path, "properties", name),
                f"{shown}.{name}",
                name in required,
            )
            if mapped is None:
                incomplete = True
            else:
                properties[name] = mapped
        if "properties" in value:
            out["properties"] = properties
        if required:
            out["required"] = required
        if "additionalProperties" in value:
            unwritten = (
                incomplete
                or "patternProperties" in value
                or bool(set(required) - set(properties))
            )
            self._additional(value, path, out, dropped, unwritten)
        return incomplete

    def _additional(
        self,
        value: dict[str, Any],
        path: tuple[Any, ...],
        out: dict[str, Any],
        dropped: list[str],
        unwritten: bool,
    ) -> None:
        setting = value["additionalProperties"]
        if setting is True:
            return
        if setting is False and not unwritten:
            out["additionalProperties"] = False
            return
        dropped.append("additionalProperties")
        reason = (
            "a property, required key or patternProperties was not written, so extra keys stay allowed"
            if setting is False
            else "only true or false can be written; extra keys stay allowed"
        )
        self._skip((*path, "additionalProperties"), "additionalProperties", reason)

    def _record(
        self,
        out: dict[str, Any],
        path: tuple[Any, ...],
        shown: str,
        required: bool | None,
        notes: str,
    ) -> None:
        detail: dict[str, Any] = {"schema": out}
        if required is not None:
            detail["required"] = required
        self.rules.append(draft_rule(shown, detail, self._source(path), notes))

    @staticmethod
    def _notes(out: dict[str, Any], dropped: list[str], incomplete: bool) -> str:
        notes = []
        if dropped:
            notes.append(f"not written: {', '.join(dict.fromkeys(dropped))}")
        if incomplete:
            notes.append("a property or item was not inferred and is not checked")
        if out["type"] == "integer":
            notes.append(_INTEGER_NOTE)
        return "; ".join(notes)
