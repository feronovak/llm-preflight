"""Draft an output contract from the Python models a project already has.

The code is read with `ast` and `json` only: nothing from the target project is
imported or run. Every rule carries the file and line it came from; a shape the
output-schema subset cannot express goes to `not_inferred` and is never guessed.
"""

from __future__ import annotations

import ast
import json
import math
import os
import re
import shlex
import warnings
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from . import redaction
from .config import validate_config_validations
from .contracts import (
    OUTPUT_SCHEMA_KEYWORDS,
    SCHEMA_TYPES,
    check_contract,
    validate_output_schema,
    validation_evaluator,
)
from .draft_classes import (
    LIST_TYPES,
    VALIDATOR_DECORATORS,
    At,
    Call,
    Class,
    Index,
    base_class,
    base_classes,
    base_name,
    call_keywords,
    calls_in,
    class_named,
    class_reference,
    class_statements,
    classes_named,
    constant_value,
    decorator_name,
    field_call,
    index_classes,
    kind_is_sure,
    model_class,
    order_decides,
    own_kind,
    reached,
    restore_names,
)
from .model_data import is_finite_number
from .profiles import evaluate_consumer_response, evaluate_response
from .redaction import redact_secrets
from .scan.files import project_files
from .scan.python import dotted_name, is_none

SCHEMA_VERSION = 1
MAX_FILE_BYTES = 1024 * 1024
MAX_FILES = 5000
MAX_TOTAL_BYTES = 32 * 1024 * 1024
MAX_REPO_FIXTURES = 3
MAX_CONFLICTS = 20
MAX_RESPONSES = 20
# Reading a tree recurses a few frames per level, so deeper code is not read.
MAX_DEPTH = 200
# Nested models are written out at each place they are used, so a small file can
# ask for a huge draft. Past either limit a further model or enum is left out.
MAX_NESTED = 32
MAX_WRITTEN = 10_000  # fields and enum values, each times its depth, and notes
MAX_SAMPLE = 100_000  # characters of a sample reply

_READ_SUFFIXES = {".py", ".json"}
# `_sunder_` and `__dunder__`, as `enum` tells them apart from members.
_RESERVED_NAME = re.compile(r"_[^_](.*[^_])?_|__[^_](.*[^_])?__")
_CALL_KEYWORDS = {"response_format", "response_model", "text_format", "output_type"}
_PARSE_METHODS = {"model_validate_json", "parse_raw"}
_FENCE_STRIPPERS = {
    "strip",
    "lstrip",
    "rstrip",
    "removeprefix",
    "removesuffix",
    "replace",
    "sub",
    "subn",
}
_FENCE_SPLITTERS = {
    "search",
    "findall",
    "finditer",
    "match",
    "fullmatch",
    "split",
    "partition",
}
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
_PLACEHOLDER_PROMPT = "TODO: replace with the prompt your application sends"
_SCALARS = {"str": "string", "int": "integer", "float": "number", "bool": "boolean"}
_TUPLES = {"tuple", "Tuple"}
_DICTS = {"dict", "Dict", "Mapping"}
_CONFIG_CALLS = {"ConfigDict", "SettingsConfigDict", "dict"}
_WRONG_LABEL = "__not_a_label__"
# Library bases that declare no field, so not reading them hides nothing.
_FIELDLESS_BASES = {
    "ABC",
    "BaseModel",
    "BaseSettings",
    "Generic",
    "GenericModel",
    "NamedTuple",
    "Protocol",
    "TypedDict",
    "object",
}
_HELD_FIELD = "it may stand for a Field, so the key and default are unknown"
_NOT_FOUND = "it is imported, and no class of this name was found where it comes from"
_ORDER = "which declaration is imported depends on which file runs first"
_SEVERAL = "its imports lead to more than one class of this name"
_OPEN = "it can accept a value of another shape, so what it validates is left out"
_TOO_DEEP = f"it is nested more than {MAX_NESTED} models deep, so it is left out"
_TOO_WRAPPED = (
    f"it is inside more than {MAX_NESTED} lists or annotations, so it is left out"
)
_TOO_LONG = (
    "the draft is too long to write out one more model, enum or long name, "
    "so it is left out"
)
_LONG_SAMPLE = "a sample reply of that length is too long to write"
_NO_BASE = "this base was not found in the files read, so its fields and validators are unknown"


_Options = dict[str, ast.expr]
_Fields = dict[str, tuple[Class, ast.AnnAssign]]


def _source(file: str, node: ast.AST) -> str:
    return f"{file}:{getattr(node, 'lineno', 1)}"


def _rule(path: str, value: Any, source: str, note: str) -> dict[str, Any]:
    """A rule of the report; a note is what makes it partial."""
    status = "partial" if note else "inferred"
    return {
        "path": path,
        "value": value,
        "status": status,
        "source": source,
        "note": note,
    }


def _not_inferred(source: str, construct: str, reason: str) -> dict[str, str]:
    return {"source": source, "construct": construct, "reason": reason}


def _skipped(path: str, reason: str) -> dict[str, str]:
    return {"path": path, "reason": reason}


@dataclass
class _Site:
    file: str
    line: int
    name: str
    shape: str
    scope: ast.AST
    patterns: set[str]  # the file's names for a fence regex
    parsing: set[int]  # the file's functions with a response parser in them
    classes: list[Class | None]  # what the name can mean


@dataclass
class _Mapped:
    schema: dict[str, Any] | None
    notes: list[str] = field(default_factory=list)
    opened: bool = False  # a validator takes the value first, in any shape
    limits: dict[str, Any] = field(default_factory=dict)  # by ge, gt, le, lt


@dataclass(frozen=True)
class _Model:
    """What the source says of a model, the same wherever it is used."""

    opened: set[str]  # the fields a validator takes first, "" for all of it
    config: _Options
    fields: _Fields
    defaulted: set[str]  # the names a base may give a default
    complete: bool  # every base was read
    notes: list[dict[str, str]]
    # by field name, as `_json_key` gives it
    keys: dict[str, tuple[str | None, str, str]] = field(default_factory=dict)


def _extra(text: str) -> int:
    """What long text counts on top, by its length as JSON writes it."""
    return (len(json.dumps(text)) - 2) // 80


@dataclass
class _Context:
    index: Index
    rules: list[dict[str, Any]] = field(default_factory=list)
    not_inferred: list[dict[str, str]] = field(default_factory=list)
    stack: list[int] = field(default_factory=list)
    models: dict[int, _Model] = field(default_factory=dict)  # each read once
    enums: dict[int, list[Any] | None] = field(default_factory=dict)  # their values
    parsed: dict[int, ast.expr | None] = field(default_factory=dict)  # if quoted
    written: int = 0  # against MAX_WRITTEN
    wrapped: int = 0  # against MAX_NESTED, over all models

    def skip(self, file: str, node: ast.AST, construct: str, reason: str) -> None:
        self.spend(0, construct)
        self.note([_not_inferred(_source(file, node), construct[:80], reason)])

    def note(self, notes: list[dict[str, str]]) -> None:
        self.not_inferred += notes
        self.written += len(notes)

    def spend(self, entries: int, text: str) -> None:
        """Count what is about to be written; long text counts per 80 characters."""
        self.written += (entries + _extra(text)) * len(self.stack)

    def full(self) -> str:
        """Why no further model or enum is written out; "" while there is room."""
        if len(self.stack) >= MAX_NESTED:
            return _TOO_DEEP
        return _TOO_LONG if self.written >= MAX_WRITTEN else ""

    def rule(self, path: str, value: Any, file: str, node: ast.AST, note: str) -> None:
        self.rules.append(_rule(path, value, _source(file, node), note))


@dataclass(frozen=True)
class _Where:
    """The place an annotation is mapped at."""

    file: str
    at: At  # where the names in it are read from
    path: str


class _Reader:
    """The files a draft may read, under the read limits."""

    def __init__(self, root: Path) -> None:
        self.root = root if root.is_dir() else root.parent
        self.top = self.root.as_posix()
        selected, _unlisted, selection, _reason = project_files(root)
        self.selection = selection
        self.skipped: list[dict[str, str]] = []
        self.limit_reached = False
        self.python: dict[str, ast.Module] = {}
        self.calls: dict[str, list[Call]] = {}
        self.exporting: set[str] = set()  # the files that may name `__all__`
        self.json_files: dict[str, Any] = {}
        self.read = 0
        with warnings.catch_warnings():  # those the source read would print
            warnings.simplefilter("ignore")
            self._load(selected)

    def _relative(self, path: Path) -> str:
        # Every path read starts with the root; `relative_to` is slow.
        return path.as_posix().removeprefix(self.top).lstrip("/")

    def _skip(self, name: str, reason: str) -> None:
        self.skipped.append(_skipped(name, reason))

    def _load(self, selected: list[Path]) -> None:
        total = 0
        for path in selected:
            suffix = path.suffix.casefold()
            if suffix not in _READ_SUFFIXES:
                continue
            name = self._relative(path)
            try:
                size = path.stat().st_size
            except OSError:
                self._skip(name, "could not be read")
                continue
            if size > MAX_FILE_BYTES:
                self._skip(name, "larger than the 1 MiB file cap")
                continue
            if self.read >= MAX_FILES or total + size > MAX_TOTAL_BYTES:
                self.limit_reached = True
                break
            total += size
            self.read += 1
            self._parse(path, name, suffix)

    def _parse(self, path: Path, name: str, suffix: str) -> None:
        try:
            text = path.read_bytes().decode("utf-8")
        except OSError:
            # A PATH that is this one file has nothing else to draft from.
            if self.selection == "file":
                raise
            self._skip(name, "could not be read")
            return
        except UnicodeDecodeError:
            self._skip(name, "not valid UTF-8")
            return
        try:
            if suffix == ".py":
                tree = ast.parse(text, name)
                calls = calls_in(tree, MAX_DEPTH)
                if calls is None:
                    self._skip(name, "nested too deeply to read")
                    return
                self.python[name] = tree
                self.calls[name] = calls
                # An identifier can also spell it in letters that are not ASCII.
                if "__all__" in text or not text.isascii():
                    self.exporting.add(name)
            else:
                self.json_files[name] = json.loads(text)
        except (SyntaxError, ValueError, RecursionError) as exc:
            self._skip(name, f"could not be parsed: {type(exc).__name__}")


# --- call sites -----------------------------------------------------------


def _sites(reader: _Reader, index: Index) -> list[_Site]:
    sites: list[_Site] = []
    for file, tree in reader.python.items():
        fences: set[str] | None = None  # read once, for a file with a call site
        calls = reader.calls[file]
        parsing = {
            id(function)
            for call, _, outer in calls
            if _is_parser_call(call)
            for function in outer
        }
        for call, scope, outer in calls:
            # A function reads the module's names as they end up.
            line = call.lineno if scope is tree else None
            at = At(outer, line)
            references: list[tuple[str, str]] = []
            for key, value in call_keywords(call).items():
                if key in _CALL_KEYWORDS:
                    references.append(class_reference(value))
            func = call.func
            if isinstance(func, ast.Attribute):
                if func.attr in _PARSE_METHODS:
                    references.append((dotted_name(func.value, plain=True), "object"))
                if (
                    func.attr == "validate_json"
                    and isinstance(func.value, ast.Call)
                    and base_name(func.value.func) == "TypeAdapter"
                    and func.value.args
                ):
                    references.append(class_reference(func.value.args[0]))
            for name, shape in references:
                found = classes_named(index, name, file, at) if name else []
                if any(cls and cls.kind for cls in found):
                    fences = _fence_patterns(tree) if fences is None else fences
                    site = _Site(
                        file, call.lineno, name, shape, scope, fences, parsing, found
                    )
                    sites.append(site)
    return sorted(sites, key=lambda site: (site.file, site.line, site.name))


# --- consumer -------------------------------------------------------------


def _fence_patterns(module: ast.Module) -> set[str]:
    """Names assigned a compiled regex that mentions a Markdown fence."""
    names: set[str] = set()
    for node in ast.walk(module):
        if (
            isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Call)
            and base_name(node.value.func) == "compile"
            and any(_mentions_fence(arg) for arg in node.value.args)
        ):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
    return names


def _mentions_fence(node: ast.expr) -> bool:
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and "`" in node.value
    )


def _names(node: ast.AST) -> set[str]:
    return {item.id for item in ast.walk(node) if isinstance(item, ast.Name)}


def _is_parser_call(node: ast.Call) -> bool:
    func = node.func
    if not isinstance(func, ast.Attribute):
        return False
    is_json = func.attr == "loads" and base_name(func.value) == "json"
    return is_json or func.attr in _PARSE_METHODS | {"validate_json"}


_TRANSFORMS = {
    "strip",
    "lstrip",
    "rstrip",
    "removeprefix",
    "removesuffix",
    "replace",
    "split",
    "rsplit",
    "partition",
    "rpartition",
    "group",
    "groups",
    "lower",
    "upper",
    "decode",
    "encode",
}
_REGEX_CALLS = _FENCE_SPLITTERS | _FENCE_STRIPPERS


def _regex_subject(node: ast.Call, patterns: set[str]) -> ast.expr | None:
    """The text a regex call works on: `re.sub(p, r, TEXT)` or `PATTERN.sub(r, TEXT)`."""
    func = node.func
    if not (isinstance(func, ast.Attribute) and func.attr in _REGEX_CALLS):
        return None
    if not isinstance(func.value, ast.Name):
        return None
    if func.value.id == "re":
        index = 2 if func.attr in {"sub", "subn"} else 1
    elif func.value.id in patterns:
        index = 1 if func.attr in {"sub", "subn"} else 0
    else:
        return None
    keywords = {kw.arg: kw.value for kw in node.keywords}
    if index < len(node.args):
        return node.args[index]
    return keywords.get("string")


def _flow(node: ast.expr, patterns: set[str]) -> set[str]:
    """Names whose text the value is made from by string transforms alone.

    A call that is not a string transform or a regex call ends the flow, so the
    arguments of the LLM call that produced a reply (its prompt) never count.
    """
    if isinstance(node, ast.Name):
        return {node.id}
    if isinstance(node, (ast.Attribute, ast.Subscript, ast.Await, ast.Starred)):
        return _flow(node.value, patterns)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _flow(node.left, patterns) | _flow(node.right, patterns)
    if isinstance(node, ast.IfExp):
        return _flow(node.body, patterns) | _flow(node.orelse, patterns)
    if isinstance(node, ast.Call):
        subject = _regex_subject(node, patterns)
        if subject is not None:
            return _flow(subject, patterns)
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr in _TRANSFORMS:
            return _flow(func.value, patterns)
    return set()


def _scope_nodes(scope: ast.AST) -> list[ast.AST]:
    """The nodes of a scope; at module level, a function's body is not part of it."""
    if not isinstance(scope, ast.Module):
        return list(ast.walk(scope))
    nodes: list[ast.AST] = [scope]
    for node in nodes:
        nodes.extend(
            child
            for child in ast.iter_child_nodes(node)
            if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
        )
    return nodes


def _reply_names(
    parsers: list[ast.Call], nodes: list[ast.AST], patterns: set[str]
) -> set[str]:
    """Names the parser reads, and the names those were made from."""
    names = {
        n for call in parsers for arg in call.args[:1] for n in _flow(arg, patterns)
    }
    values: dict[str, list[ast.expr]] = {}
    for node in nodes:
        for targets, value in _assignments(node):
            for name in targets:
                values.setdefault(name, []).append(value)
    pending = list(names)
    read: set[int] = set()  # one value can be assigned to many names
    while pending:
        for value in values.pop(pending.pop(), []):
            if id(value) in read:
                continue
            read.add(id(value))
            found = _flow(value, patterns) - names
            names |= found
            pending += found
    return names


def _assignments(node: ast.AST) -> list[tuple[set[str], ast.expr]]:
    if isinstance(node, ast.Assign):
        return [({n for t in node.targets for n in _names(t)}, node.value)]
    if isinstance(node, (ast.AnnAssign, ast.AugAssign)) and node.value is not None:
        return [(_names(node.target), node.value)]
    if isinstance(node, ast.NamedExpr):
        return [(_names(node.target), node.value)]
    return []


def _fence_handling(node: ast.Call, patterns: set[str], reply: set[str]) -> str | None:
    """The consumer a call implies when it strips or looks for a fence in the reply."""
    func = node.func
    if not isinstance(func, ast.Attribute):
        return None
    pattern_given = any(_mentions_fence(arg) for arg in node.args)
    # `FENCE.sub(...)` on a compiled fence pattern has no fence argument.
    pattern_held = isinstance(func.value, ast.Name) and func.value.id in patterns
    if not (pattern_given or pattern_held):
        return None
    if not _flow(node, patterns) & reply:
        return None
    if func.attr in _FENCE_SPLITTERS:
        return "first_fenced_block"
    if func.attr in _FENCE_STRIPPERS and (
        pattern_given or func.attr in {"sub", "subn"}
    ):
        return "fenced_ok"
    return None


def _consumer(site: _Site) -> tuple[str | None, str | None]:
    """The parser the call site's function applies to the response text."""
    if not isinstance(site.scope, ast.Module) and id(site.scope) not in site.parsing:
        return None, None
    nodes = _scope_nodes(site.scope)
    calls = [n for n in nodes if isinstance(n, ast.Call)]
    parsers = [call for call in calls if _is_parser_call(call)]
    if not parsers:
        return None, None
    reply = _reply_names(parsers, nodes, site.patterns)
    for node in calls:
        handling = _fence_handling(node, site.patterns, reply)
        if handling:
            return handling, f"{site.file}:{node.lineno}"
    return "raw_json", f"{site.file}:{parsers[0].lineno}"


# --- mapping --------------------------------------------------------------


def _has_default(value: ast.expr | None) -> bool:
    if value is None or constant_value(value) is Ellipsis:
        return False
    call = field_call(value)
    if call is None:
        return True
    options = call_keywords(call)
    if "default_factory" in options:
        return True
    if "default" in options:
        return constant_value(options["default"]) is not Ellipsis
    return bool(call.args) and constant_value(call.args[0]) is not Ellipsis


_HARMLESS_OPTIONS = {
    "default",
    "default_factory",
    "alias",
    "validation_alias",
    "serialization_alias",
    "description",
    "title",
    "examples",
    "json_schema_extra",
    "exclude",
    "repr",
    "frozen",
    "deprecated",
    "init",
    "kw_only",
    "hash",
    "compare",
    "metadata",
}


def _literal_constant(node: ast.expr | None) -> Any:
    """Read a literal, including a minus applied to a numeric constant."""
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        value = constant_value(node.operand)
        return -value if is_finite_number(value) else None
    return constant_value(node)


def _set_limit(
    schema: dict[str, Any], limits: dict[str, Any], key: str, value: Any
) -> None:
    """Draft the stricter of a side's two limits; a repeated one replaces itself."""
    limits[key] = value
    keys, target, stricter = (
        (("ge", "gt"), "minimum", max)
        if key in {"ge", "gt"}
        else (("le", "lt"), "maximum", min)
    )
    schema[target] = stricter(limits[name] for name in keys if name in limits)


def _apply_bounds(mapped: _Mapped, options: dict[str, ast.expr]) -> None:
    schema, notes = mapped.schema, mapped.notes
    if schema is None:
        return
    kind = schema.get("type")
    handled: set[str] = set()
    for key in ("ge", "le"):
        bound = _literal_constant(options.get(key))
        if key in options and is_finite_number(bound) and kind in {"integer", "number"}:
            round_ = (
                (math.ceil if key == "ge" else math.floor)
                if kind == "integer"
                else None
            )
            _set_limit(schema, mapped.limits, key, round_(bound) if round_ else bound)
            handled.add(key)
    for key in ("gt", "lt"):
        bound = _literal_constant(options.get(key))
        if key in options and is_finite_number(bound) and kind == "integer":
            inward = math.floor(bound) + 1 if key == "gt" else math.ceil(bound) - 1
            _set_limit(schema, mapped.limits, key, inward)
            handled.add(key)
    for key, target in (("min_length", "minItems"), ("max_length", "maxItems")):
        bound = _literal_constant(options.get(key))
        if key in options and kind == "array" and type(bound) is int:
            schema[target] = bound
            handled.add(key)
    for key in options:
        if key not in handled and key not in _HARMLESS_OPTIONS:
            name = "an unpacked option" if key == "**" else key
            notes.append(f"{name} is not enforced; the rule is weaker than the code")


def _literal_values(node: ast.expr) -> list[Any] | None:
    # The caller passes only `Literal[...]`.
    items = node.slice.elts if isinstance(node.slice, ast.Tuple) else [node.slice]  # type: ignore[attr-defined]
    values = [constant_value(item) for item in items]
    if any(not isinstance(item, ast.Constant) or item.value is None for item in items):
        return None
    return values


def _enum_type(values: Any) -> str | None:
    if not isinstance(values, list) or not values:
        return None
    if all(isinstance(item, str) for item in values):
        return "string"
    return "integer" if all(type(item) is int for item in values) else None


def _enum_schema(values: list[Any]) -> dict[str, Any] | None:
    kind = _enum_type(values)
    return {"type": kind, "enum": values} if kind else None


def _annotation(
    node: ast.expr, ctx: _Context, where: _Where, options: dict[str, ast.expr]
) -> _Mapped:
    mapped = _map(node, ctx, where)
    if options:
        _apply_bounds(mapped, options)
    return mapped


def _unquoted(node: ast.expr, file: str, ctx: _Context) -> ast.expr | None:
    """The expression a quoted annotation holds, or None when it does not parse."""
    if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
        return node
    if id(node) not in ctx.parsed:
        ctx.parsed[id(node)] = _parse_quoted(node, node.value, file, ctx)
    return ctx.parsed[id(node)]


def _parse_quoted(
    node: ast.expr, text: str, file: str, ctx: _Context
) -> ast.expr | None:
    try:
        parsed = ast.parse(text, mode="eval").body
    except SyntaxError:
        return None
    restore_names(parsed, ctx.index.renamed.get(file, {}))
    for child in ast.walk(parsed):
        ast.copy_location(child, node)  # parsed alone, it would say line 1
    return parsed


def _unquoted_field(item: ast.AnnAssign, file: str, ctx: _Context) -> ast.AnnAssign:
    """The field with a quoted annotation as the expression it holds."""
    annotation = _unquoted(item.annotation, file, ctx) or item.annotation
    field_ = ast.AnnAssign(item.target, annotation, item.value, item.simple)
    return ast.copy_location(field_, item)


def _map(node: ast.expr, ctx: _Context, where: _Where) -> _Mapped:
    parsed = _unquoted(node, where.file, ctx)
    if parsed is None:
        return _unmapped(ctx, where.file, node, str(constant_value(node)))
    node = parsed
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return _union([node.left, node.right], ctx, where, node)
    if isinstance(node, ast.Name | ast.Attribute):
        return _named(dotted_name(node, plain=True), ctx, where, node)
    if isinstance(node, ast.Subscript):
        return _subscript(node, ctx, where)
    return _unmapped(ctx, where.file, node, ast.unparse(node))


def _unmapped(
    ctx: _Context, file: str, node: ast.AST, construct: str, reason: str = ""
) -> _Mapped:
    ctx.skip(
        file,
        node,
        construct,
        reason or "this annotation has no equivalent in the output-schema subset",
    )
    return _Mapped(None)


def _named(reference: str, ctx: _Context, where: _Where, node: ast.AST) -> _Mapped:
    name = reference.rpartition(".")[2]
    if name in _SCALARS:
        return _Mapped({"type": _SCALARS[name]})
    if name in LIST_TYPES | _TUPLES:
        return _Mapped({"type": "array"})
    if name in _DICTS:
        return _dict_schema()
    file, at = where.file, where.at
    target = model_class(ctx.index, reference, file, at)
    reason = ""
    if target is not None:
        ordered = order_decides(ctx.index, reference, file, target, at)
        reason = _ORDER if ordered else ctx.full()
        if not reason:
            return _class_schema(target, ctx, where.path)
        return _unmapped(ctx, file, node, reference, reason)
    prefix = reference.rpartition(".")[0]
    if len(classes_named(ctx.index, reference, file, at)) > 1:
        reason = _SEVERAL
    elif reference.partition(".")[0] in ctx.index.imports.get(file, {}):
        reason = _NOT_FOUND
    elif prefix and class_named(ctx.index, prefix, file, at) is not None:
        reason = "no class of this name was found in its outer class"
    return _unmapped(ctx, file, node, reference or ast.unparse(node), reason)


def _dict_schema() -> _Mapped:
    return _Mapped({"type": "object"}, notes=["dict values are not constrained"])


def _union(
    parts: list[ast.expr], ctx: _Context, where: _Where, node: ast.AST
) -> _Mapped:
    return _unmapped(
        ctx,
        where.file,
        node,
        ast.unparse(node),
        "null is accepted here and the subset has no null type"
        if any(is_none(item) for item in parts)
        and len([i for i in parts if not is_none(i)]) == 1
        else "a Union has no equivalent in the subset",
    )


def _subscript(node: ast.Subscript, ctx: _Context, where: _Where) -> _Mapped:
    head = base_name(node.value)
    inner = node.slice.elts if isinstance(node.slice, ast.Tuple) else [node.slice]
    if not inner:
        return _unmapped(
            ctx,
            where.file,
            node,
            ast.unparse(node),
            "an empty subscript names no type",
        )
    if head == "Literal":
        return _literal(node, ctx, where)
    if head == "Optional":
        return _union([inner[0], ast.Constant(None)], ctx, where, node)
    if head == "Union":
        return _union(list(inner), ctx, where, node)
    if head in {"Annotated", "Required", "NotRequired"}:
        return _annotated(inner, ctx, where)
    if head in LIST_TYPES | _TUPLES:
        return _sequence(node, inner, ctx, where)
    if head in _DICTS:
        return _dict_schema()
    return _unmapped(ctx, where.file, node, ast.unparse(node))


def _literal(node: ast.Subscript, ctx: _Context, where: _Where) -> _Mapped:
    values = _literal_values(node)
    schema = _enum_schema(values) if values is not None else None
    if schema is None:
        return _unmapped(
            ctx, where.file, node, ast.unparse(node), "mixed Literal values"
        )
    ctx.spend(len(values or []), str(values))
    return _Mapped(schema)


def _annotated(inner: list[ast.expr], ctx: _Context, where: _Where) -> _Mapped:
    """The type in `Annotated`, `Required` or `NotRequired`, under its metadata."""
    file = where.file
    for extra in inner[1:]:
        if reached(ctx.index, file, extra) & {"metadata", "unread"}:
            ctx.skip(file, extra, ast.unparse(extra), _OPEN)
            return _Mapped(None, opened=True)
    mapped = _wrapped(inner[0], ctx, where)
    for extra in inner[1:]:
        call = field_call(extra)
        if call is not None:
            _apply_bounds(mapped, call_keywords(call))
        else:
            construct = ast.unparse(extra)
            ctx.skip(
                file,
                extra,
                construct,
                "annotation metadata cannot be expressed in the output-schema subset",
            )
            mapped.notes.append(f"{construct[:80]} is not enforced")
    return mapped


def _wrapped(node: ast.expr, ctx: _Context, where: _Where) -> _Mapped:
    """The type inside a list or `Annotated`, unless too many are around it."""
    if ctx.wrapped >= MAX_NESTED:
        name = base_name(node) or ast.unparse(node)
        return _unmapped(ctx, where.file, node, name, _TOO_WRAPPED)
    ctx.wrapped += 1
    try:
        return _map(node, ctx, where)
    finally:
        ctx.wrapped -= 1


def _sequence(
    node: ast.Subscript, inner: list[ast.expr], ctx: _Context, where: _Where
) -> _Mapped:
    """A list or set of one type, or a `tuple[X, ...]`."""
    if base_name(node.value) in _TUPLES and not (
        len(inner) == 2 and constant_value(inner[1]) is Ellipsis
    ):
        return _unmapped(
            ctx,
            where.file,
            node,
            ast.unparse(node),
            "a fixed-length tuple has no equivalent",
        )
    if where.path.endswith("[][]"):
        ctx.spend(1, "")  # three lists deep or more
    items = _wrapped(inner[0], ctx, replace(where, path=f"{where.path}[]"))
    if items.schema is None:
        return _Mapped({"type": "array"}, notes=["item type not inferred"])
    return _Mapped({"type": "array", "items": items.schema}, notes=items.notes)


def _class_schema(cls: Class, ctx: _Context, path: str) -> _Mapped:
    if id(cls) in ctx.stack:
        return _unmapped(ctx, cls.file, cls.node, cls.name, "recursive model")
    ctx.stack.append(id(cls))
    try:
        if cls.kind == "enum":
            return _enum_class(cls, ctx)
        model = ctx.models.get(id(cls)) or _model(cls, ctx)
        ctx.note(model.notes)
        if "" in model.opened:
            return _Mapped(None, opened=True)
        return _Mapped(_object_schema(cls, ctx, path, model))
    finally:
        ctx.stack.pop()


def _model(cls: Class, ctx: _Context) -> _Model:
    """Read the class with its bases, once for all the places that use it."""
    own = _Context(ctx.index)
    opened: set[str] = set()
    # Pydantic runs those of a plain mixin too; bases are listed first.
    for entry in reversed(_lineage(cls, ctx)):
        opened |= _note_validators(entry, own)
    declared = ({}, {}, set(), True) if "" in opened else _declared(cls, own)
    model = ctx.models[id(cls)] = _Model(opened, *declared, own.not_inferred)
    return model


def _ignored_names(assigns: list[ast.Assign]) -> set[str]:
    """The names listed in the string value of `_ignore_`."""
    ignored: set[str] = set()
    for item in assigns:
        value = constant_value(item.value)
        if isinstance(value, str) and any(
            isinstance(t, ast.Name) and t.id == "_ignore_" for t in item.targets
        ):
            ignored.update(value.replace(",", " ").split())
    return ignored


def _is_enum_setting(item: ast.Assign, ignored: set[str]) -> bool:
    """A constant that only names `Enum` never makes members of."""
    return (
        isinstance(item.value, ast.Constant)
        or type(_literal_constant(item.value)) is int
    ) and all(
        isinstance(t, ast.Name) and (t.id in ignored or _RESERVED_NAME.fullmatch(t.id))
        for t in item.targets
    )


def _is_enum_private(item: ast.Assign, owner: str) -> bool:
    """Private names only, which `Enum` makes no members of from Python 3.11.

    In a class named `_...` Python still makes them members.
    """
    return not owner.startswith("_") and all(
        isinstance(t, ast.Name) and t.id.startswith("__") and not t.id.endswith("__")
        for t in item.targets
    )


def _enum_class(cls: Class, ctx: _Context) -> _Mapped:
    if id(cls) not in ctx.enums:
        ctx.enums[id(cls)] = _enum_values(cls)
    values = ctx.enums[id(cls)]
    if values is None:
        return _unmapped(
            ctx, cls.file, cls.node, cls.name, "enum values are not literals"
        )
    ctx.spend(len(values), str(values))
    return _Mapped(_enum_schema(values))


def _enum_assignments(node: ast.ClassDef) -> Iterable[ast.Assign]:
    """Normalize valued annotations without making a bare annotation a member."""
    for item in node.body:
        if isinstance(item, ast.Assign):
            yield item
        elif isinstance(item, ast.AnnAssign) and item.value is not None:
            yield ast.Assign(targets=[item.target], value=item.value)


def _enum_values(cls: Class) -> list[Any] | None:
    """The values of the members, or None when they make no `enum` schema."""
    assigns = [
        item
        for item in _enum_assignments(cls.node)
        if not _is_enum_private(item, cls.node.name)
    ]
    ignored = _ignored_names(assigns)
    values = [
        _literal_constant(item.value)
        for item in assigns
        if not _is_enum_setting(item, ignored)
    ]
    return values if _enum_type(values) else None


def _header(cls: Class) -> At:
    """Where the base list of `cls` is read."""
    return At(cls.outer, cls.node.lineno)


def _bases(cls: Class, ctx: _Context) -> list[Class]:
    """The direct bases that are models and were read, as written."""
    found = ((base, base_class(ctx.index, cls, base)) for base in cls.node.bases)
    return [
        parent
        for base, parent in found
        if parent is not None
        and parent.kind
        and not order_decides(
            ctx.index, dotted_name(base, plain=True), cls.file, parent, _header(cls)
        )
    ]


def _walk(
    cls: Class, parents: Callable[[Class], Iterable[Class | None]]
) -> tuple[list[Class], list[Class]]:
    """`cls` and all `parents` leads to, each once: as met, and as left. No recursion."""
    seen, met, left = {id(cls)}, [cls], []
    pending = [(cls, iter(parents(cls)))]
    while pending:
        rest = pending[-1][1]
        parent = next((p for p in rest if p is not None and id(p) not in seen), None)
        if parent is None:
            left.append(pending.pop()[0])
        else:
            seen.add(id(parent))
            met.append(parent)
            pending.append((parent, iter(parents(parent))))
    return met, left


def _ancestors(cls: Class, ctx: _Context) -> list[Class]:
    """`cls` after every model it inherits from, each once."""
    return _walk(cls, lambda item: _bases(item, ctx))[1]


def _lineage(cls: Class, ctx: _Context) -> list[Class]:
    """`cls` and every class it inherits from that was read, plain ones too."""
    return _walk(cls, lambda i: (base_class(ctx.index, i, b) for b in i.node.bases))[0]


def _annotated_types(cls: Class) -> dict[str, str]:
    """The fields the class body annotates, each with its type as written."""
    fields: _Fields = {}
    _own_fields(cls, fields)
    return {name: ast.dump(item.annotation) for name, (_, item) in fields.items()}


def _class_attributes(cls: Class) -> set[str]:
    """Names the class body gives a value to, `field()` without one aside."""
    found: set[str] = set()
    for item in cls.node.body:
        if isinstance(item, ast.Assign):
            found.update(t.id for t in item.targets if isinstance(t, ast.Name))
        elif isinstance(item, ast.AnnAssign) and item.value is not None:
            value = item.value
            if not (
                isinstance(value, ast.Call)
                and base_name(value.func) == "field"
                and "default" not in call_keywords(value)
            ):
                found |= _names(item.target)
        elif isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            found.add(item.name)
    return found


def _note_unknown_bases(
    cls: Class, ctx: _Context, fields: _Fields, defaulted: set[str]
) -> bool:
    """Note each base whose part in the fields is unknown, and say if any is.

    Pydantic takes a plain class's attribute as the default of a field of that
    name, so those names go into `defaulted`.

    That is a base that was not read, and for Pydantic a plain class with
    annotations: it adds fields, and where it stands in the resolution order can
    change the type of one. A field it types differently is taken out of
    `fields`, unless the drafted class declares that field itself.
    """
    noted = False
    for entry in _lineage(cls, ctx):
        for base in entry.node.bases:
            reference = dotted_name(base, plain=True)
            parent = base_class(ctx.index, entry, base)
            if parent is None:
                if reference.rpartition(".")[2] in _FIELDLESS_BASES:
                    continue
                several = len(base_classes(ctx.index, entry, base)) > 1
                reason = _SEVERAL if several else _NO_BASE
            elif order_decides(
                ctx.index, reference, entry.file, parent, _header(entry)
            ):
                reason = _ORDER
            elif cls.kind == "pydantic" and not parent.kind:
                defaulted |= _class_attributes(parent)
                types = _annotated_types(parent)
                if not types:
                    continue
                for name in types.keys() & fields.keys():
                    owner, item = fields[name]
                    if owner is not cls and types[name] != ast.dump(item.annotation):
                        del fields[name]
                reason = "the fields of a base that is not a model are not read"
            else:
                continue
            ctx.skip(
                entry.file,
                base,
                (reference or ast.unparse(base))[:80],
                reason,
            )
            noted = True
    return noted


def _config_value(value: ast.expr) -> dict[str, ast.expr]:
    """The options a `model_config` value states.

    What hides other options is kept: unpacked under "**", the rest under "?".
    """
    if isinstance(value, ast.Call) and base_name(value.func) in _CONFIG_CALLS:
        options = call_keywords(value)
        if value.args:
            options["?"] = value.args[0]
        return options
    if not isinstance(value, ast.Dict):
        return {"?": value}
    options = {}
    for key, child in zip(value.keys, value.values, strict=True):
        if key is None:
            options["**"] = child
        elif isinstance(key, ast.Constant) and isinstance(key.value, str):
            options[key.value] = child
        else:
            options["?"] = key
    return options


def _config_class(node: ast.ClassDef) -> dict[str, ast.expr]:
    """The options of a `class Config`; a base of it may set others."""
    options: dict[str, ast.expr] = {}
    for line in node.body:
        if isinstance(line, ast.Assign):
            targets, value = line.targets, line.value
        elif isinstance(line, ast.AnnAssign) and line.value is not None:
            targets, value = [line.target], line.value
        else:
            continue
        options.update({t.id: value for t in targets if isinstance(t, ast.Name)})
    for base in node.bases:
        if base_name(base) != "object":
            options["?"] = base
    return options


def _config_options(node: ast.ClassDef) -> dict[str, ast.expr]:
    """Options of `model_config = ConfigDict(...)`, a dict, or a `Config` class."""
    options: dict[str, ast.expr] = {}
    for item in node.body:
        targets: list[ast.expr] = []
        if isinstance(item, ast.Assign):
            targets = item.targets
        elif isinstance(item, ast.AnnAssign):
            targets = [item.target]
        if isinstance(item, (ast.Assign, ast.AnnAssign)) and item.value is not None:
            names = {t.id for t in targets if isinstance(t, ast.Name)}
            if "model_config" in names:
                options.update(_config_value(item.value))
            if "Config" in names:
                options["?"] = item.value
        if isinstance(item, (ast.Import, ast.ImportFrom)):
            for alias in item.names:
                if (alias.asname or alias.name) == "Config":
                    options["?"] = ast.Name(alias.name)
        if isinstance(item, ast.ClassDef) and item.name == "Config":
            options.update(_config_class(item))
    # `class Reply(BaseModel, extra="forbid")` overrides what the body says.
    keywords = {kw.arg or "**": kw.value for kw in node.keywords}
    options.update(keywords)
    return options


def _is_forbid(node: ast.expr) -> bool:
    return constant_value(node) == "forbid" or base_name(node) == "forbid"


def _annotated_fields(annotation: ast.expr) -> list[ast.Call]:
    """The `Field(...)` calls inside an `Annotated[...]` annotation."""
    if not (
        isinstance(annotation, ast.Subscript)
        and base_name(annotation.value) == "Annotated"
        and isinstance(annotation.slice, ast.Tuple)
    ):
        return []
    calls = (field_call(extra) for extra in annotation.slice.elts[1:])
    return [call for call in calls if call is not None]


def _field_options(item: ast.AnnAssign) -> dict[str, ast.expr]:
    """Field options from the assigned `Field(...)` and from `Annotated` metadata."""
    options: dict[str, ast.expr] = {}
    for call in _annotated_fields(item.annotation):
        options.update(call_keywords(call))
    assigned = field_call(item.value)
    if assigned is not None:
        options.update(call_keywords(assigned))
    return options


def _field_key(
    options: dict[str, ast.expr], name: str, generated: bool, by_name: str
) -> tuple[str | None, str]:
    """The JSON key a field is read from, or None with the construct that hides it."""
    for option in ("validation_alias", "alias"):
        if option in options:
            value = constant_value(options[option])
            if isinstance(value, str) and value:
                # With by-name validation the field name is accepted too.
                return (None, by_name) if by_name else (value, "")
            return None, ast.unparse(options[option])
    if generated:
        return None, "alias_generator"
    return name, ""


def _by_name_option(config: dict[str, ast.expr]) -> str:
    """The config option that lets a field be read by its name as well as its alias."""
    for option in ("populate_by_name", "validate_by_name"):
        if option in config and constant_value(config[option]) is not False:
            return option
    return ""


def _unreadable(
    kind: str, config: dict[str, ast.expr], options: dict[str, ast.expr]
) -> tuple[str, str]:
    """What keeps a field's key or presence unknown, and why; "" when nothing does."""
    if kind == "pydantic":
        for mark, prefix in (("**", "**"), ("?", "")):
            if mark in config:
                return (
                    prefix + ast.unparse(config[mark]),
                    "the model config cannot be read, so the keys of its fields are unknown",
                )
    if "**" in options:
        return (
            f"**{ast.unparse(options['**'])}",
            "unpacked field options cannot be read, so the key and default are unknown",
        )
    init = options.get("init")
    if kind == "dataclass" and init is not None and constant_value(init) is not True:
        return f"init={ast.unparse(init)}", "the constructor does not take this field"
    return "", ""


def _held_field(item: ast.AnnAssign, file: str, ctx: _Context) -> str:
    """The value or metadata that may be a `Field` whose options cannot be read."""
    held = [item.value] if item.value else []
    note = item.annotation
    if isinstance(note, ast.Subscript) and base_name(note.value) == "Annotated":
        held += note.slice.elts[1:] if isinstance(note.slice, ast.Tuple) else []
    for value in held:
        if not field_call(value) and "Field" in reached(ctx.index, file, value):
            return ast.unparse(value)
    return ""


def _field_has_default(item: ast.AnnAssign) -> bool:
    return _has_default(item.value) or any(
        _has_default(call) for call in _annotated_fields(item.annotation)
    )


def _field_name(cls: Class, name: str) -> str | None:
    """TypedDict stores underscore keys, with Python name mangling at declaration."""
    if cls.kind == "typeddict":
        owner = cls.node.name.lstrip("_")
        if owner and name.startswith("__") and not name.endswith("__"):
            return f"_{owner}{name}"
        return name
    if name.startswith("_") or name == "model_config":
        return None
    return name


def _own_fields(cls: Class, fields: _Fields) -> None:
    """Apply the fields the class declares itself over the inherited ones."""
    if cls.kind == "dataclass" and own_kind(cls.node) != "dataclass":
        return  # without the decorator, Python makes no field of them
    for item in cls.node.body:
        if not isinstance(item, ast.AnnAssign) or not isinstance(item.target, ast.Name):
            continue
        name = _field_name(cls, item.target.id)
        if name is None:
            continue
        if "ClassVar" in ast.dump(item.annotation):
            fields.pop(name, None)
        else:
            fields[name] = (cls, item)


def _inherited(cls: Class, ctx: _Context) -> tuple[_Options, _Fields]:
    """The config and fields the class ends up with.

    Both come from each direct base's own result, not from the resolution order:
    a later base's config wins, and for fields the first base wins, except in a
    TypedDict, where the last does.
    """
    done: dict[int, tuple[_Options, _Fields]] = {}
    for item in _ancestors(cls, ctx):  # bases first; one in a cycle adds nothing
        bases = _bases(item, ctx)
        config: _Options = {}
        for parent in bases:
            config.update(done.get(id(parent), ({}, {}))[0])
        config.update(_config_options(item.node))
        fields: _Fields = {}
        for parent in bases if item.kind == "typeddict" else reversed(bases):
            fields.update(done.get(id(parent), ({}, {}))[1])
        _own_fields(item, fields)
        done[id(item)] = (config, fields)
    return done[id(cls)]


def _always_required(node: ast.expr, file: str, ctx: _Context, at: At) -> bool:
    """Whether every Pydantic requires a field of this type that has no default.

    Pydantic 1 does not require one that takes None or anything. An alias or a
    name not known here may, so only the types listed here and models count.
    """
    parsed = _unquoted(node, file, ctx)
    if isinstance(parsed, ast.Subscript):
        inner = parsed.slice
        if base_name(parsed.value) in {"Annotated", "Required", "NotRequired"}:
            first = inner.elts[0] if isinstance(inner, ast.Tuple) else inner
            return _always_required(first, file, ctx, at)
        parsed = parsed.value
    if parsed is None:
        return False
    if base_name(parsed) in {*_SCALARS, *LIST_TYPES, *_TUPLES, *_DICTS, "Literal"}:
        return True
    reference = dotted_name(parsed, plain=True)
    return model_class(ctx.index, reference, file, at) is not None


def _declared(cls: Class, ctx: _Context) -> tuple[_Options, _Fields, set[str], bool]:
    """The config and fields of the model, the names a base may give a default,
    and whether every base was read.
    """
    config, fields = _inherited(cls, ctx)
    fields = dict(fields)
    defaulted: set[str] = set()
    complete = not _note_unknown_bases(cls, ctx, fields, defaulted)
    if cls.kind == "dataclass":
        # A field declared again without a default still finds the base's.
        for base in _lineage(cls, ctx)[1:]:
            defaulted |= _class_attributes(base)
    return config, fields, defaulted, complete


def _json_key(
    kind: str,
    config: _Options,
    name: str,
    declared_as: tuple[Class, ast.AnnAssign],
    ctx: _Context,
) -> tuple[str | None, str, str]:
    """The JSON key of a field, or None with the construct that hides it and why."""
    entry, item = declared_as
    declared = _field_options(item)
    hidden, reason = _unreadable(kind, config, declared)
    if hidden:
        return None, hidden, reason
    held = _held_field(item, entry.file, ctx)
    if held:
        return None, held, _HELD_FIELD
    generated = "alias_generator" in config
    key, hidden = _field_key(declared, name, generated, _by_name_option(config))
    return (
        key,
        hidden,
        "the key this field is read from is not one name that can be stated",
    )


def _field_schema(
    item: ast.AnnAssign, ctx: _Context, where: _Where, opened: bool
) -> _Mapped:
    if opened:
        return _Mapped(None, opened=True)
    call = field_call(item.value)
    options = call_keywords(call) if call is not None else {}
    return _annotation(item.annotation, ctx, where, options)


def _typed_dict_required(entry: Class, annotation: ast.expr) -> bool:
    """Only Annotated is transparent to the key's presence qualifier."""
    while (
        isinstance(annotation, ast.Subscript)
        and base_name(annotation.value) == "Annotated"
    ):
        inner = annotation.slice
        if not isinstance(inner, ast.Tuple) or not inner.elts:
            break
        annotation = inner.elts[0]
    wrapper = base_name(annotation)
    if wrapper in {"Required", "NotRequired"}:
        return wrapper == "Required"
    return not any(
        kw.arg == "total" and constant_value(kw.value) is False
        for kw in entry.node.keywords
    )


def _is_required(
    cls: Class,
    entry: Class,
    item: ast.AnnAssign,
    base_default: bool,
    notes: list[str],
) -> bool:
    """Whether `cls` requires the field that `entry` declares."""
    if entry.kind == "typeddict":
        required = _typed_dict_required(entry, item.annotation)
    else:
        required = not _field_has_default(item)
    # A dataclass's own field() hides the class attribute of a base.
    hides = cls.kind == "dataclass" and field_call(item.value) is not None
    if required and base_default and not hides:
        notes.append("a base may give it a default")
        return False
    return required


def _skip_key(
    ctx: _Context,
    entry: Class,
    item: ast.AnnAssign,
    why: tuple[str, str],
    noted: set[str],
) -> None:
    """Note a field whose key is unknown; `noted` holds what is listed once."""
    hidden, reason = why
    if hidden in noted:
        return
    ctx.skip(entry.file, item, hidden[:80], reason)
    if hidden == "alias_generator" or reason.startswith("the model config"):
        noted.add(hidden)


def _forbid_extra(
    cls: Class, ctx: _Context, path: str, schema: dict[str, Any], complete: bool
) -> None:
    """Reject extra keys, when every field is there to tell them apart."""
    note = ""
    if complete:
        schema["additionalProperties"] = False
    else:
        note = "extra fields are forbidden, but a field was not inferred, so extra keys are not rejected"
    ctx.rule(path or "$", {"additionalProperties": False}, cls.file, cls.node, note)


def _object_schema(
    cls: Class, ctx: _Context, path: str, model: _Model
) -> dict[str, Any]:
    opened, config, defaulted = model.opened, model.config, model.defaulted
    complete = model.complete
    properties: dict[str, Any] = {}
    required: dict[str, None] = {}  # an ordered set
    noted: set[str] = set()  # reasons that hold for every field, listed once
    for name, (entry, item) in model.fields.items():
        item = _unquoted_field(item, entry.file, ctx)
        found = model.keys.get(name) or _json_key(
            cls.kind, config, name, (entry, item), ctx
        )
        key, hidden, reason = model.keys[name] = found
        text = f"{path}{key or name}"
        if ctx.written >= MAX_WRITTEN and _extra(text):
            complete = False
            ctx.skip(entry.file, item, name[:80], _TOO_LONG)
            continue
        ctx.spend(1, text)
        if key is None:
            complete = False
            _skip_key(ctx, entry, item, (hidden, reason), noted)
            continue
        at = At((*entry.outer, entry.node), item.lineno)
        where = _Where(entry.file, at, f"{path}.{key}")
        mapped = _field_schema(item, ctx, where, bool(opened & {name, "*"}))
        if mapped.schema is None:
            complete = False
            if not mapped.opened:
                continue
        is_required = _is_required(cls, entry, item, name in defaulted, mapped.notes)
        if mapped.schema is None:
            if not (
                is_required and _always_required(item.annotation, entry.file, ctx, at)
            ):
                continue
            mapped.notes.append(
                "a validator can accept any shape; only the key is checked"
            )
        else:
            properties[key] = mapped.schema
        if is_required:
            required.setdefault(key)
        else:
            required.pop(key, None)
        note = "; ".join(dict.fromkeys(mapped.notes))
        ctx.written += _extra(note[240:])  # a few short notes count nothing
        ctx.rule(
            where.path,
            {"schema": mapped.schema, "required": is_required},
            entry.file,
            item,
            note,
        )
    schema: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        schema["required"] = list(required)
    if "extra" in config and _is_forbid(config["extra"]):
        _forbid_extra(cls, ctx, path, schema, complete)
    return schema


def _note_validators(cls: Class, ctx: _Context) -> set[str]:
    """List the validators of the class; the fields they open, as `_opened_by`."""
    opening: set[str] = set()  # what the validators lead to, "@" and a field
    for item in class_statements(cls.node.body):
        name = ""
        uses: list[ast.expr]
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            name, decorators = (
                item.name,
                [
                    deco  # `@x.setter` is of a property, whatever that returns
                    for deco in item.decorator_list
                    if base_name(deco) not in {"setter", "deleter"}
                ],
            )
            uses = [ast.Call(deco, [], []) for deco in decorators]
        elif isinstance(item, (ast.Assign, ast.AnnAssign)) and item.value:
            uses = [item.value]
            decorators = [getattr(item.value, "func", item.value)]
        else:
            continue
        found = [d for d in decorators if decorator_name(d) in VALIDATOR_DECORATORS]
        marker = sorted({decorator_name(deco) for deco in found})
        effects = set().union(*(reached(ctx.index, cls.file, use) for use in uses))
        if name and any(
            "unbound" in reached(ctx.index, cls.file, d) for d in decorators
        ):
            effects |= {"@", "@*"}  # the decorator can be anything
        opens = any(effect[0] == "@" for effect in effects)
        if opens and not marker:
            marker = [ast.unparse(decorators[0])[:80]]
        if marker or name == "__get_validators__":
            opening |= effects
            ctx.skip(
                cls.file,
                item,
                marker[0] if marker else name,
                _OPEN
                if opens
                else "validator logic cannot be expressed in the output-schema subset",
            )
    return {effect[1:] for effect in opening if effect[0] == "@"}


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


def _sample_size(schema: dict[str, Any], dropped: frozenset[int]) -> int:
    """How long `_synth`'s sample is as JSON, without writing its lists out.

    Each item or member counts 1 for its comma or the closing bracket, and the
    opening bracket counts 1 more; an empty list or object is 2.
    """
    if "enum" not in schema and schema["type"] == "array":
        items = schema.get("items")
        item = (
            _json_length("example") if items is None else _sample_size(items, dropped)
        )
        return 1 + (_item_count(schema, dropped) * (item + 1) or 1)
    if "enum" not in schema and schema["type"] == "object":
        properties = schema.get("properties", {})
        members = sum(
            _json_length(key) + 2 + _sample_size(child, dropped)
            for key, child in properties.items()
        )
        # `_synth` also writes each required key that has no property.
        members += sum(
            _json_length(key) + 2 + _json_length("example")
            for key in schema.get("required", [])
            if key not in properties
        )
        return 1 + (members or 1)
    return _json_length(_synth(schema))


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


def _drop_long_lists(schema: dict[str, Any], rules: list[dict[str, Any]]) -> None:
    """Leave out as few `minItems`, largest first, as keeps a sample reply short.

    The sample must pass the drafted schema, so it cannot just be cut.
    """
    lists = _minimums(rules)
    ids = [id(inner) for inner, _ in lists]
    limit = _sample_size(schema, frozenset(ids)) + MAX_SAMPLE
    # Searched by halves: sizing the sample once per list would be quadratic.
    count = bisect_left(
        range(len(ids)),
        True,
        key=lambda n: _sample_size(schema, frozenset(ids[:n])) <= limit,
    )
    for inner, rule in lists[:count]:
        note = f"at least {inner.pop('minItems')} items is not enforced: {_LONG_SAMPLE}"
        rule["note"] = "; ".join(filter(None, (rule["note"], note)))
        rule["status"] = "partial"


def _synth(schema: dict[str, Any]) -> Any:
    if "enum" in schema:
        return schema["enum"][0]
    kind = schema["type"]
    if kind == "object":
        properties = schema.get("properties", {})
        found = {key: _synth(child) for key, child in properties.items()}
        return {
            **found,
            **{
                key: "example" for key in schema.get("required", []) if key not in found
            },
        }
    if kind == "array":
        item = _synth(schema["items"]) if "items" in schema else "example"
        return [item] * _item_count(schema, frozenset())
    if kind == "integer":
        low, high = schema.get("minimum"), schema.get("maximum")
        if low is not None:
            return math.ceil(low)
        return math.floor(high) if high is not None and high < 0 else 0
    if kind == "number":
        value = schema.get("minimum", min(0, schema.get("maximum", 0)))
        return min(value, schema.get("maximum", value))
    return True if kind == "boolean" else "example"


def _text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _accepts(response: str, evaluator: dict[str, Any]) -> bool:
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


def _repo_fixtures(
    reader: _Reader,
    schema: dict[str, Any],
    evaluator: dict[str, Any],
    exclude: str | None = None,
) -> tuple[list[dict[str, str]], list[dict[str, str]], list[dict[str, str]]]:
    passes: list[dict[str, str]] = []
    conflicts: list[dict[str, str]] = []
    skipped: list[dict[str, str]] = []
    names = _property_names(schema)
    for name, value in sorted(reader.json_files.items()):
        sample = value[0] if isinstance(value, list) and value else value
        if name == exclude or not _is_fixture_path(name):
            continue
        if not isinstance(sample, dict):
            continue
        if names and not names & set(sample):
            continue
        text = _text(value)
        if redact_secrets(text) != text:
            skipped.append(_skipped(name, "looks like it holds a secret"))
        elif not _accepts(text, evaluator):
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
        broken = json.loads(_text(sample))
        # The sample holds an object, so its copy does too.
        _first_object(broken).pop(key, None)  # type: ignore[union-attr]
        found.append((f"missing required key {key}", broken))
    slot = _enum_slot(sample, schema)
    if slot is not None:
        broken = json.loads(_text(sample))
        _, key = slot
        enum = target["properties"][key]["enum"]
        # The sample holds an object, so its copy does too.
        _first_object(broken)[key] = (  # type: ignore[index]
            _WRONG_LABEL if isinstance(enum[0], str) else max(enum) + 1
        )
        found.append((f"wrong label for {key}", broken))
    return found


def _fail_fixtures(
    schema: dict[str, Any], pass_text: str, evaluator: dict[str, Any]
) -> list[dict[str, str]]:
    sample = json.loads(pass_text)
    candidates: list[tuple[str, str]] = [
        (name, _text(value)) for name, value in _mutations(schema, sample)
    ]
    candidates.append(("fenced payload", f"```json\n{pass_text}\n```"))
    fails = [
        {"name": name, "response": text, "origin": "synthesized", "source": "mutation"}
        for name, text in candidates
        if not _accepts(text, evaluator)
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


def _key_lines(text: str) -> dict[tuple[Any, ...], int]:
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


def _informative(schema: dict[str, Any]) -> bool:
    return bool(schema.get("properties") or "items" in schema or "enum" in schema)


class _SchemaMapper:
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
        self.not_inferred.append(_not_inferred(self._source(path), construct, reason))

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
        self._record(out, path, shown, required, dropped, incomplete)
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
            inferred = _enum_type(value.get("enum"))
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
        dropped: list[str],
        incomplete: bool,
    ) -> None:
        notes = []
        if dropped:
            notes.append(f"not written: {', '.join(dict.fromkeys(dropped))}")
        if incomplete:
            notes.append("a property or item was not inferred and is not checked")
        if out["type"] == "integer":
            notes.append(_INTEGER_NOTE)
        detail: dict[str, Any] = {"schema": out}
        if required is not None:
            detail["required"] = required
        self.rules.append(_rule(shown, detail, self._source(path), "; ".join(notes)))


def _schema_target(target: str, reader: _Reader) -> str | None:
    name = target.removeprefix("./")
    if name in reader.json_files:
        return name
    if name.rpartition(":")[0] in reader.json_files:
        raise ValueError("a JSON Schema target takes the file only, with no :NAME")
    return None


# --- recorded responses -----------------------------------------------------


@dataclass
class _Responses:
    items: list[dict[str, str]] = field(default_factory=list)
    skipped: list[dict[str, str]] = field(default_factory=list)


def _response_files(root: Path, skipped: list[dict[str, str]]) -> list[Path]:
    found: list[Path] = []
    for current, dirs, files in os.walk(root):
        for name in dirs:
            if (Path(current) / name).is_symlink():
                relative = (Path(current) / name).relative_to(root).as_posix()
                skipped.append(_skipped(relative, "is a symlink"))
        for name in [*dirs, *files]:
            if name.startswith("."):
                relative = (Path(current) / name).relative_to(root).as_posix()
                skipped.append(_skipped(relative, "hidden"))
        dirs[:] = sorted(name for name in dirs if not name.startswith("."))
        found += [Path(current) / name for name in files if not name.startswith(".")]
        if len(found) > MAX_FILES:
            reason = f"more than {MAX_FILES} files; the rest were not read"
            skipped.append(_skipped(".", reason))
            return sorted(found)[:MAX_FILES]
    return sorted(found)


def _response_pieces(file: Path, text: str) -> list[tuple[int, str]]:
    if file.suffix.casefold() == ".jsonl":
        # Only "\n" ends a line: U+2028 and the like are text inside a response.
        return [
            (number, line.removesuffix("\r"))
            for number, line in enumerate(text.split("\n"), 1)
            if line.strip()
        ]
    return [(1, text)] if text.strip() else []


def read_responses(path: Path) -> _Responses:
    """Recorded model responses under `path`: one file, or a folder of files.

    A `.jsonl` file is one response per line; any other file is one response,
    kept as recorded. Symlinks inside a folder, hidden files, files over the
    size cap and anything that looks like a secret are skipped with a note.
    """
    if not path.exists():
        raise ValueError(f"responses path does not exist: {path}")
    recorded = _Responses()
    is_folder = path.is_dir()
    for file in _response_files(path, recorded.skipped) if is_folder else [path]:
        name = file.relative_to(path).as_posix() if is_folder else file.name
        if is_folder and file.is_symlink():
            recorded.skipped.append(_skipped(name, "is a symlink"))
            continue
        if not file.is_file():
            continue
        if file.stat().st_size > MAX_FILE_BYTES:
            recorded.skipped.append(_skipped(name, "larger than the 1 MiB file cap"))
            continue
        try:
            text = file.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            recorded.skipped.append(_skipped(name, "not valid UTF-8"))
            continue
        pieces = _response_pieces(file, text)
        if not pieces:
            recorded.skipped.append(_skipped(name, "empty"))
        for number, piece in pieces:
            source = f"{name}:{number}"
            if redact_secrets(piece) != piece:
                recorded.skipped.append(
                    _skipped(source, "looks like it holds a secret")
                )
            elif len(recorded.items) >= MAX_RESPONSES:
                reason = f"more than {MAX_RESPONSES} responses; the rest were not read"
                recorded.skipped.append(_skipped(name, reason))
                return recorded
            else:
                label = source if file.suffix.casefold() == ".jsonl" else name
                recorded.items.append(
                    {"name": f"responses:{label}", "response": piece, "source": source}
                )
    return recorded


def _response_fixtures(
    recorded: _Responses, evaluator: dict[str, Any]
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    passes: list[dict[str, str]] = []
    conflicts: list[dict[str, str]] = []
    for item in recorded.items:
        if _accepts(item["response"], evaluator):
            passes.append({**item, "origin": "responses"})
        else:
            conflicts.append(
                {"source": item["source"], "reason": "fails the inferred schema"}
            )
    return passes, conflicts


def _is_json(text: str) -> bool:
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


# --- report ---------------------------------------------------------------


def _candidate(cls: Class, shape: str, sites: list[_Site]) -> dict[str, Any]:
    return {
        "file": cls.file,
        "line": cls.node.lineno,
        "name": cls.name,
        "kind": cls.kind,
        "shape": shape,
        "call_sites": [f"{site.file}:{site.line}" for site in sites],
    }


def _candidates(sites: list[_Site]) -> list[tuple[Class, str, list[_Site]]]:
    found: dict[tuple[str, int, str], tuple[Class, str, list[_Site]]] = {}
    for site in sites:
        for cls in site.classes:
            if cls and cls.kind:
                key = (cls.file, cls.node.lineno, site.shape)
                found.setdefault(key, (cls, site.shape, []))[2].append(site)
    return list(found.values())


def _explicit(
    target: str,
    index: Index,
    files: set[str],
    sites: list[_Site],
) -> list[tuple[Class, str, list[_Site]]]:
    name = ""
    file = target.removeprefix("./")
    if file not in files:
        file, _, name = file.rpartition(":")
    if file not in files:
        raise ValueError(f"target file was not read: {target}")
    options = [
        item
        for entries in index.classes.values()
        for item in entries
        if item.file == file and item.kind and (not name or item.name == name)
    ]
    if name and not options:
        raise ValueError(f"target model {name} not found in {file}")
    chosen: list[tuple[Class, str, list[_Site]]] = []
    for cls in sorted(options, key=lambda c: c.node.lineno):
        own = [site for site in sites if any(item is cls for item in site.classes)]
        # A site that can mean several classes says less than one that cannot.
        sure = {site.shape for site in own if len(site.classes) == 1}
        shapes = sure or {site.shape for site in own}
        if not sure and len(shapes) > 1:
            own, shapes = [], set()
        for shape in sorted(shapes) or ["object"]:
            chosen.append((cls, shape, [s for s in own if s.shape == shape]))
    return chosen


def _parser(sites: list[_Site]) -> tuple[str | None, str | None]:
    """The reply parser of the call sites, and where it stands.

    Sites that can each mean several classes give one only when all agree.
    """
    sure = [site for site in sites if len(site.classes) == 1]
    # Each function is read once.
    scopes = {id(site.scope): site for site in sure or sites}.values()
    if sure:
        return next((item for item in map(_consumer, scopes) if item[0]), (None, None))
    found = [_consumer(site) for site in scopes]
    return found[0] if len({value for value, _ in found}) == 1 else (None, None)


def _empty_report(reader: _Reader, candidates: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "ok": False,
        "review_required": True,
        "target": None,
        "candidates": candidates,
        "consumer": {"value": None, "source": None},
        "rules": [],
        "not_inferred": [],
        "fixtures": [],
        "conflicts": [],
        "files": {
            "selection": reader.selection,
            "read": reader.read,
            "skipped": reader.skipped,
            "limit_reached": reader.limit_reached,
        },
        "todo": [],
        "config": None,
        "written": None,
        "next_commands": [],
    }


def _not_selected(chosen: list[tuple[Class, str, list[_Site]]]) -> str:
    if not chosen:
        return (
            "No LLM call site with a known model was found; "
            "name the model with --target FILE:NAME."
        )
    if len(chosen) > 1 and len({id(cls) for cls, _, _ in chosen}) == 1:
        return (
            "The call sites of this model disagree on its shape (list or object); "
            "no draft was made. Make them agree or draft each call site's model."
        )
    return "Name the model with --target FILE:NAME."


def build_report(
    path: Path, target: str | None = None, responses: Path | None = None
) -> dict[str, Any]:
    """Read the project at `path` and draft a contract; nothing is written.

    `target` names a Python file or model, or a JSON Schema file. `responses`
    is a file or folder of recorded responses that become pass fixtures.
    """
    if not path.exists():
        raise ValueError(f"path does not exist: {path}")
    recorded = read_responses(responses) if responses is not None else _Responses()
    root = path.resolve()
    reader = _Reader(root)
    schema_file = _schema_target(target, reader) if target else None
    if schema_file is not None:
        return _draft_schema_file(reader, schema_file, recorded)
    index = index_classes(reader.python, reader.root, reader.exporting)
    sites = _sites(reader, index)
    if target:
        chosen = _explicit(target, index, set(reader.python), sites)
    else:
        chosen = _candidates(sites)
    listed = [_candidate(cls, shape, found) for cls, shape, found in chosen]
    report = _empty_report(reader, listed)
    unsure = not target and any(len(site.classes) > 1 for site in sites)
    if len(chosen) != 1 or unsure or not (target or kind_is_sure(index, chosen[0][0])):
        report["todo"] = [_not_selected(chosen)]
        return report
    cls, shape, found = chosen[0]
    return _draft(
        report,
        reader,
        index,
        cls,
        shape,
        found,
        recorded,
        selected_by="target" if target else "call_site",
    )


def _draft(
    report: dict[str, Any],
    reader: _Reader,
    index: Index,
    cls: Class,
    shape: str,
    found: list[_Site],
    recorded: _Responses,
    *,
    selected_by: str,
) -> dict[str, Any]:
    ctx = _Context(index)
    mapped = _class_schema(cls, ctx, "$")
    report["target"] = {
        "file": cls.file,
        "line": cls.node.lineno,
        "name": cls.name,
        "kind": cls.kind,
        "selected_by": selected_by,
    }
    report["not_inferred"] = ctx.not_inferred
    report["rules"] = ctx.rules
    schema = mapped.schema
    if schema is None or (
        cls.kind != "enum" and not (schema["properties"] or schema.get("required"))
    ):
        report["todo"] = ["No field of the model could be inferred; see not_inferred."]
        return report
    _drop_long_lists(schema, ctx.rules)
    if shape == "list":
        schema = {"type": "array", "items": schema}
    consumer, source = _parser(found)
    validation: dict[str, Any] = {"json_schema": schema}
    if consumer is not None:
        validation["consumer"] = consumer
        if consumer != "raw_json":
            validation["allow_fenced_json"] = True
    report["consumer"] = {"value": consumer, "source": source}
    anchor = found[0] if found else None
    fallback = (
        f"{anchor.file}:{anchor.line}" if anchor else f"{cls.file}:{cls.node.lineno}"
    )
    note = (
        ""
        if consumer
        else "no response parser was found at the call site, so none is declared"
    )
    ctx.rules.append(_rule("validation.consumer", consumer, source or fallback, note))
    _finish(report, reader, validation, cls.name, recorded)
    return report


def _draft_schema_file(
    reader: _Reader, file: str, recorded: _Responses
) -> dict[str, Any]:
    """Draft from a JSON Schema file; nothing in it is run or fetched."""
    value = reader.json_files[file]
    try:
        text = (reader.root / file).read_text(encoding="utf-8")
    except OSError:
        text = ""
    dialect = value.get("$schema") if isinstance(value, dict) else None
    modern = isinstance(dialect, str) and any(
        year in dialect for year in ("2019-09", "2020-12")
    )
    mapper = _SchemaMapper(file, _key_lines(text), modern)
    schema = mapper.node(value, (), "$")
    title = value.get("title") if isinstance(value, dict) else None
    name = (
        title.strip()[:80]
        if isinstance(title, str) and title.strip()
        else Path(file).stem
    )
    shape = schema["type"] if schema else "unknown"
    report = _empty_report(
        reader,
        [
            {
                "file": file,
                "line": 1,
                "name": name,
                "kind": "json_schema",
                "shape": shape,
                "call_sites": [],
            }
        ],
    )
    report["target"] = {
        "file": file,
        "line": 1,
        "name": name,
        "kind": "json_schema",
        "selected_by": "target",
    }
    report["not_inferred"] = mapper.not_inferred
    report["rules"] = mapper.rules
    if schema is None or not _informative(schema):
        report["todo"] = [
            "No constraint of the schema could be inferred; see not_inferred."
        ]
        return report
    _drop_long_lists(schema, mapper.rules)
    note = "a schema file has no call site, so no response parser is declared"
    mapper.rules.append(_rule("validation.consumer", None, f"{file}:1", note))
    _finish(report, reader, {"json_schema": schema}, name, recorded, exclude=file)
    return report


def _draft_fixtures(
    reader: _Reader,
    validation: dict[str, Any],
    recorded: _Responses,
    exclude: str | None,
) -> tuple[
    list[tuple[dict[str, str], str]], list[dict[str, str]], list[dict[str, str]]
]:
    """The fixtures with what each should do, the conflicts, and the files skipped."""
    schema = validation["json_schema"]
    evaluator = validation_evaluator(validation)
    passes, conflicts = _response_fixtures(recorded, evaluator)
    repo_passes, repo_conflicts, skipped = _repo_fixtures(
        reader, schema, evaluator, exclude
    )
    passes += repo_passes
    conflicts = (conflicts + repo_conflicts)[:MAX_CONFLICTS]
    if not passes:
        text = _text(_synth(schema))
        passes = [
            {
                "name": "synthesized pass",
                "response": text,
                "origin": "synthesized",
                "source": "schema",
            }
        ]
    base = next(
        (item["response"] for item in passes if _is_json(item["response"])), None
    )
    fails = _fail_fixtures(schema, base or _text(_synth(schema)), evaluator)
    fixtures = [(item, "pass") for item in passes]
    fixtures += [(item, "fail") for item in fails]
    return fixtures, conflicts, skipped


def _draft_config(
    name: str,
    validation: dict[str, Any],
    fixtures: list[tuple[dict[str, str], str]],
) -> dict[str, Any]:
    slug = (
        "".join(ch if ch.isalnum() else "-" for ch in name.casefold()).strip("-")
        or "model"
    )
    return {
        "name": f"{slug}-contract-draft",
        "prompts": [
            {
                "name": slug,
                "prompt": _PLACEHOLDER_PROMPT,
                "validation": validation,
                "validation_fixtures": [
                    {
                        "name": item["name"],
                        "response": item["response"],
                        "expect": expect,
                    }
                    for item, expect in fixtures
                ],
            }
        ],
        "models": [
            {
                "name": "local-mock",
                "provider": "mock",
                "model": "local",
                "response": fixtures[0][0]["response"],  # a pass comes first
            }
        ],
        "repetitions": 1,
        "warmups": 0,
        "max_requests": 2,
        "request": {"max_output_tokens": 512, "retry": {"max_attempts": 1}},
    }


def _refusal(config: dict[str, Any]) -> str:
    """Why the drafted config cannot be handed out; "" when it proves itself."""
    try:
        validate_config_validations(config)
        proven = check_contract(config)["ok"]
    except ValueError as exc:
        return f"The drafted config was refused by the validator: {exc}"
    if not proven:
        return (
            "The drafted fixtures do not match the drafted validator; "
            "the draft was dropped. Name a simpler model with --target."
        )
    return ""


def _finish(
    report: dict[str, Any],
    reader: _Reader,
    validation: dict[str, Any],
    name: str,
    recorded: _Responses,
    exclude: str | None = None,
) -> None:
    try:
        validate_output_schema(validation["json_schema"], "validation.json_schema")
    except ValueError as exc:
        report["todo"] = [f"The drafted schema was refused by the validator: {exc}"]
        return
    fixtures, conflicts, skipped = _draft_fixtures(
        reader, validation, recorded, exclude
    )
    config = _draft_config(name, validation, fixtures)
    refused = _refusal(config)
    if refused:
        report["todo"] = [refused]
        return
    report["ok"] = True
    report["config"] = config
    report["conflicts"] = conflicts
    report["files"]["skipped"] = [*reader.skipped, *skipped, *recorded.skipped]
    report["fixtures"] = [
        {
            "name": item["name"],
            "expect": expect,
            "origin": item["origin"],
            "source": item["source"],
        }
        for item, expect in fixtures
    ]
    report["todo"] = [
        "Replace the placeholder prompt in prompts[0].prompt with the prompt your application sends.",
        "Review every rule: this is a draft, not a verified contract.",
        "The mock model returns a pass fixture; point models at the model you want to test.",
    ]


def refuse_output(output: Path, replace: bool) -> None:
    """Refuse a write target that is a symlink, or exists without --replace."""
    if output.is_symlink():
        raise ValueError(f"--output must not be a symlink: {output}")
    if output.exists() and not replace:
        raise ValueError(f"{output} exists; pass --replace to overwrite it")


def write_config(report: dict[str, Any], output: Path, replace: bool) -> None:
    """Write the draft config; the caller has already called refuse_output."""
    text = json.dumps(report["config"], indent=2, ensure_ascii=False) + "\n"
    with output.open("w" if replace else "x", encoding="utf-8") as handle:
        handle.write(text)
    report["written"] = str(output)


def next_commands(
    report: dict[str, Any],
    path: str | Path,
    target: str | None,
    responses: str | Path | None = None,
) -> list[str]:
    if not report["ok"]:
        return []
    if report["written"]:
        return [
            f"llm-preflight {shlex.quote(str(report['written']))} --contract-check --no-save"
        ]
    command = f"llm-preflight draft-contract {shlex.quote(str(path))}"
    if target:
        command += f" --target {shlex.quote(target)}"
    if responses:
        command += f" --responses {shlex.quote(str(responses))}"
    return [f"{command} --output benchmark.json"]


def format_report(report: dict[str, Any]) -> str:
    target = report["target"]
    lines = [
        "draft-contract: review required; this is a draft, not a verified contract"
    ]
    if target:
        lines.append(
            f"Target: {target['name']} ({target['kind']}) at {target['file']}:{target['line']}, selected by {target['selected_by']}"
        )
    else:
        lines.append("No single target model was selected.")
        lines += [
            f"  candidate: {item['name']} ({item['shape']}) at {item['file']}:{item['line']}"
            for item in report["candidates"]
        ]
    consumer = report["consumer"]
    if consumer["value"]:
        lines.append(f"Consumer: {consumer['value']} ({consumer['source']})")
    lines += [
        f"Rule {item['status']}: {item['path']} ({item['source']})"
        + (f" - {item['note']}" if item["note"] else "")
        for item in report["rules"]
    ]
    lines += [
        f"Not inferred: {item['construct']} at {item['source']} - {item['reason']}"
        for item in report["not_inferred"]
    ]
    lines += [
        f"Fixture {item['expect']}: {item['name']} ({item['origin']})"
        for item in report["fixtures"]
    ]
    lines += [
        f"Conflict: {item['source']} {item['reason']}" for item in report["conflicts"]
    ]
    files = report["files"]
    lines.append(
        f"Files read: {files['read']} ({files['selection']}), skipped {len(files['skipped'])}"
        + (", read limit reached" if files["limit_reached"] else "")
    )
    lines += [f"To do: {item}" for item in report["todo"]]
    config_at = len(lines)
    if report["written"]:
        lines.append(f"Wrote {report['written']}")
    lines += [f"Next: {item}" for item in report["next_commands"]]
    # Names come from the project's files, so control characters are escaped;
    # the JSON block already escapes them.
    shown = [redaction.printable(line) for line in lines]
    if report["config"] is not None:
        shown.insert(
            config_at, json.dumps(report["config"], indent=2, ensure_ascii=False)
        )
    return "\n".join(shown) + "\n"


def exit_code(report: dict[str, Any]) -> int:
    return 0 if report["ok"] else 1
