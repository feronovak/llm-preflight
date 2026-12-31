"""Generate sample responses and evaluate fixtures against inferred rules."""

from __future__ import annotations

import json
import math
from bisect import bisect_left
from typing import Any

from .draft_rules import LONG_SAMPLE, MAX_SAMPLE, skipped_file
from .profiles import evaluate_consumer_response, evaluate_response
from .redaction import redact_secrets

MAX_REPO_FIXTURES = 3
MAX_CONFLICTS = 20


_FIXTURE_HINTS = (
    "fixture",
    "sample",
    "response",
    "golden",
    "expected",
    "testdata",
    "test",
    "mock",
    "example",
)


_WRONG_LABEL = "__not_a_label__"
# Library bases that declare no field, so not reading them hides nothing.


# --- fixtures -------------------------------------------------------------


def _item_count(schema: dict[str, Any], dropped: frozenset[int]) -> int:
    """How many items a sample list gets; `dropped` lists ignore `minItems`."""
    fewest = 1 if "items" in schema else 0
    least = 0 if id(schema) in dropped else schema.get("minItems", 0)
    count = max(least, fewest)
    return int(min(count, schema.get("maxItems", count)))


def _json_length(value: Any) -> int:
    """The length of `value` as JSON escapes it, without spaces."""
    return len(json.dumps(value, separators=(",", ":")))


def sample_size(schema: dict[str, Any], dropped: frozenset[int]) -> int:
    """How long `synthesize`'s sample is as JSON, without writing its lists out.

    Each item or member counts 1 for its comma or the closing bracket, and the
    opening bracket counts 1 more; an empty list or object is 2.
    """
    if "enum" not in schema and schema["type"] == "array":
        items = schema.get("items")
        item = _json_length("example") if items is None else sample_size(items, dropped)
        return 1 + (_item_count(schema, dropped) * (item + 1) or 1)
    if "enum" not in schema and schema["type"] == "object":
        properties = schema.get("properties", {})
        members = sum(
            _json_length(key) + 2 + sample_size(child, dropped)
            for key, child in properties.items()
        )
        # `synthesize` also writes each required key that has no property.
        members += sum(
            _json_length(key) + 2 + _json_length("example")
            for key in schema.get("required", [])
            if key not in properties
        )
        return 1 + (members or 1)
    return _json_length(synthesize(schema))


def _minimums(rules: list[dict[str, Any]]) -> list[tuple[dict[str, Any], Any]]:
    """Each list with a `minItems` and its rule, the largest minimum first."""
    found: dict[int, tuple[dict[str, Any], Any]] = {}
    for rule in rules:
        # A rule holds the very schema that is drafted; a list in a list has none.
        inner = rule["value"].get("schema") or {}
        while inner.get("type") == "array":
            if "minItems" in inner:
                found.setdefault(id(inner), (inner, rule))
            inner = inner.get("items", {})
    return sorted(found.values(), key=lambda item: -item[0]["minItems"])


def drop_long_lists(schema: dict[str, Any], rules: list[dict[str, Any]]) -> None:
    """Leave out as few `minItems`, largest first, as keeps a sample reply short.

    The sample must pass the drafted schema, so it cannot just be cut.
    """
    lists = _minimums(rules)
    ids = [id(inner) for inner, _ in lists]
    limit = sample_size(schema, frozenset(ids)) + MAX_SAMPLE
    # Searched by halves: sizing the sample once per list would be quadratic.
    count = bisect_left(
        range(len(ids)),
        True,
        key=lambda n: sample_size(schema, frozenset(ids[:n])) <= limit,
    )
    for inner, rule in lists[:count]:
        note = f"at least {inner.pop('minItems')} items is not enforced: {LONG_SAMPLE}"
        rule["note"] = "; ".join(filter(None, (rule["note"], note)))
        rule["status"] = "partial"


def _integer_example(low: float | None, high: float | None) -> int:
    if low is not None:
        return math.ceil(low)
    return math.floor(high) if high is not None and high < 0 else 0


def synthesize(schema: dict[str, Any]) -> Any:
    if "enum" in schema:
        return schema["enum"][0]
    kind = schema["type"]
    if kind == "object":
        properties = schema.get("properties", {})
        found = {key: synthesize(child) for key, child in properties.items()}
        return {
            **found,
            **{
                key: "example" for key in schema.get("required", []) if key not in found
            },
        }
    if kind == "array":
        item = synthesize(schema["items"]) if "items" in schema else "example"
        return [item] * _item_count(schema, frozenset())
    if kind == "integer":
        return _integer_example(schema.get("minimum"), schema.get("maximum"))
    if kind == "number":
        value = schema.get("minimum", min(0, schema.get("maximum", 0)))
        return min(value, schema.get("maximum", value))
    return True if kind == "boolean" else "example"


def fixture_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def accepts_response(response: str, evaluator: dict[str, Any]) -> bool:
    if not evaluate_response(response, evaluator)["valid"]:
        return False
    consumed = evaluate_consumer_response(response, evaluator)
    return consumed is None or bool(consumed["valid"])


def _item_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """The schema of one record: the items of a list, else the schema itself."""
    return schema.get("items", schema) if schema["type"] == "array" else schema


def _property_names(schema: dict[str, Any]) -> set[str]:
    target = _item_schema(schema)
    return set(target.get("properties", {})) | set(target.get("required", []))


def _is_fixture_path(name: str) -> bool:
    return any(
        hint in part.casefold() for part in name.split("/") for hint in _FIXTURE_HINTS
    )


def repository_fixtures(
    json_files: dict[str, Any],
    schema: dict[str, Any],
    evaluator: dict[str, Any],
    exclude: str | None = None,
) -> tuple[list[dict[str, str]], list[dict[str, str]], list[dict[str, str]]]:
    passes: list[dict[str, str]] = []
    conflicts: list[dict[str, str]] = []
    skipped: list[dict[str, str]] = []
    names = _property_names(schema)
    for name, value in sorted(json_files.items()):
        sample = value[0] if isinstance(value, list) and value else value
        if name == exclude or not _is_fixture_path(name):
            continue
        if not isinstance(sample, dict):
            continue
        if names and not names & set(sample):
            continue
        text = fixture_text(value)
        if redact_secrets(text) != text:
            skipped.append(skipped_file(name, "looks like it holds a secret"))
        elif not accepts_response(text, evaluator):
            conflicts.append(
                {"source": f"{name}:1", "reason": "fails the inferred schema"}
            )
        elif len(passes) < MAX_REPO_FIXTURES:
            passes.append(
                {
                    "name": name,
                    "response": text,
                    "origin": "repo",
                    "source": f"{name}:1",
                }
            )
    return passes, conflicts[:MAX_CONFLICTS], skipped


def _first_object(value: Any) -> dict[str, Any] | None:
    if isinstance(value, list):
        return _first_object(value[0]) if value else None
    return value if isinstance(value, dict) else None


def _enum_slot(value: Any, schema: dict[str, Any]) -> tuple[dict[str, Any], str] | None:
    target = _item_schema(schema)
    holder = _first_object(value)
    if holder is None:
        return None
    for key, child in target.get("properties", {}).items():
        if "enum" in child and key in holder and _is_label_enum(child["enum"]):
            return holder, key
    return None


def _is_label_enum(values: list[Any]) -> bool:
    if all(isinstance(item, str) for item in values):
        return True
    return all(
        isinstance(item, (int, float)) and not isinstance(item, bool) for item in values
    )


def _mutations(schema: dict[str, Any], sample: Any) -> list[tuple[str, Any]]:
    target = _item_schema(schema)
    found: list[tuple[str, Any]] = []
    holder = _first_object(sample)
    if holder is not None and target.get("required"):
        key = target["required"][0]
        broken = json.loads(fixture_text(sample))
        # The sample holds an object, so its copy does too.
        _first_object(broken).pop(key, None)  # type: ignore[union-attr]
        found.append((f"missing required key {key}", broken))
    slot = _enum_slot(sample, schema)
    if slot is not None:
        broken = json.loads(fixture_text(sample))
        _, key = slot
        enum = target["properties"][key]["enum"]
        # The sample holds an object, so its copy does too.
        _first_object(broken)[key] = (  # type: ignore[index]
            _WRONG_LABEL if isinstance(enum[0], str) else max(enum) + 1
        )
        found.append((f"wrong label for {key}", broken))
    return found


def failure_fixtures(
    schema: dict[str, Any], pass_text: str, evaluator: dict[str, Any]
) -> list[dict[str, str]]:
    sample = json.loads(pass_text)
    candidates: list[tuple[str, str]] = [
        (name, fixture_text(value)) for name, value in _mutations(schema, sample)
    ]
    candidates.append(("fenced payload", f"```json\n{pass_text}\n```"))
    fails = [
        {"name": name, "response": text, "origin": "synthesized", "source": "mutation"}
        for name, text in candidates
        if not accepts_response(text, evaluator)
    ]
    if not fails:
        fails.append(
            {
                "name": "not json",
                "response": "not json",
                "origin": "synthesized",
                "source": "mutation",
            }
        )
    return fails
