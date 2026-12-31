"""Map Python annotations and model declarations to contract rules."""

from __future__ import annotations

import ast
import json
import math
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from typing import Any

from .draft_classes import (
    LIST_TYPES,
    VALIDATOR_DECORATORS,
    At,
    Class,
    Index,
    base_class,
    base_classes,
    base_name,
    call_keywords,
    class_named,
    class_statements,
    classes_named,
    constant_value,
    decorator_name,
    field_call,
    model_class,
    order_decides,
    own_kind,
    reached,
    restore_names,
)
from .draft_rules import (
    DRAFT_TOO_LONG,
    MAX_NESTED,
    MAX_WRITTEN,
    TOO_DEEP,
    TOO_WRAPPED,
    draft_rule,
    enum_type,
    inference_gap,
    referenced_names,
    source_location,
)
from .model_data import is_finite_number
from .scan.python import dotted_name, is_none

# `_sunder_` and `__dunder__`, as `enum` tells them apart from members.
_RESERVED_NAME = re.compile(r"_[^_](.*[^_])?_|__[^_](.*[^_])?__")


_SCALARS = {"str": "string", "int": "integer", "float": "number", "bool": "boolean"}
_VARIADIC_TUPLE_ARITY = 2
_TUPLES = {"tuple", "Tuple"}
_DICTS = {"dict", "Dict", "Mapping"}
_CONFIG_CALLS = {"ConfigDict", "SettingsConfigDict", "dict"}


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


_NO_BASE = "this base was not found in the files read, so its fields and validators are unknown"


_Options = dict[str, ast.expr]
_Fields = dict[str, tuple[Class, ast.AnnAssign]]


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
class AnnotationContext:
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
        self.note([inference_gap(source_location(file, node), construct[:80], reason)])

    def note(self, notes: list[dict[str, str]]) -> None:
        self.not_inferred += notes
        self.written += len(notes)

    def spend(self, entries: int, text: str) -> None:
        """Count what is about to be written; long text counts per 80 characters."""
        self.written += (entries + _extra(text)) * len(self.stack)

    def full(self) -> str:
        """Why no further model or enum is written out; "" while there is room."""
        if len(self.stack) >= MAX_NESTED:
            return TOO_DEEP
        return DRAFT_TOO_LONG if self.written >= MAX_WRITTEN else ""

    def rule(self, path: str, value: Any, file: str, node: ast.AST, note: str) -> None:
        self.rules.append(draft_rule(path, value, source_location(file, node), note))


@dataclass(frozen=True)
class _Where:
    """The place an annotation is mapped at."""

    file: str
    at: At  # where the names in it are read from
    path: str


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


def _enum_schema(values: list[Any]) -> dict[str, Any] | None:
    kind = enum_type(values)
    return {"type": kind, "enum": values} if kind else None


def _annotation(
    node: ast.expr, ctx: AnnotationContext, where: _Where, options: dict[str, ast.expr]
) -> _Mapped:
    mapped = _map(node, ctx, where)
    if options:
        _apply_bounds(mapped, options)
    return mapped


def _unquoted(node: ast.expr, file: str, ctx: AnnotationContext) -> ast.expr | None:
    """The expression a quoted annotation holds, or None when it does not parse."""
    if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
        return node
    if id(node) not in ctx.parsed:
        ctx.parsed[id(node)] = _parse_quoted(node, node.value, file, ctx)
    return ctx.parsed[id(node)]


def _parse_quoted(
    node: ast.expr, text: str, file: str, ctx: AnnotationContext
) -> ast.expr | None:
    try:
        parsed = ast.parse(text, mode="eval").body
    except SyntaxError:
        return None
    restore_names(parsed, ctx.index.renamed.get(file, {}))
    for child in ast.walk(parsed):
        ast.copy_location(child, node)  # parsed alone, it would say line 1
    return parsed


def _unquoted_field(
    item: ast.AnnAssign, file: str, ctx: AnnotationContext
) -> ast.AnnAssign:
    """The field with a quoted annotation as the expression it holds."""
    annotation = _unquoted(item.annotation, file, ctx) or item.annotation
    field_ = ast.AnnAssign(item.target, annotation, item.value, item.simple)
    return ast.copy_location(field_, item)


def _map(node: ast.expr, ctx: AnnotationContext, where: _Where) -> _Mapped:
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
    ctx: AnnotationContext, file: str, node: ast.AST, construct: str, reason: str = ""
) -> _Mapped:
    ctx.skip(
        file,
        node,
        construct,
        reason or "this annotation has no equivalent in the output-schema subset",
    )
    return _Mapped(None)


def _named(
    reference: str, ctx: AnnotationContext, where: _Where, node: ast.AST
) -> _Mapped:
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
            return class_schema(target, ctx, where.path)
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
    parts: list[ast.expr], ctx: AnnotationContext, where: _Where, node: ast.AST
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


def _subscript(node: ast.Subscript, ctx: AnnotationContext, where: _Where) -> _Mapped:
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
    if head in {"Optional", "Union"}:
        variants = [inner[0], ast.Constant(None)] if head == "Optional" else list(inner)
        return _union(variants, ctx, where, node)
    if head in {"Annotated", "Required", "NotRequired"}:
        return _annotated(inner, ctx, where)
    if head in LIST_TYPES | _TUPLES:
        return _sequence(node, inner, ctx, where)
    return (
        _dict_schema()
        if head in _DICTS
        else _unmapped(ctx, where.file, node, ast.unparse(node))
    )


def _literal(node: ast.Subscript, ctx: AnnotationContext, where: _Where) -> _Mapped:
    values = _literal_values(node)
    schema = _enum_schema(values) if values is not None else None
    if schema is None:
        return _unmapped(
            ctx, where.file, node, ast.unparse(node), "mixed Literal values"
        )
    ctx.spend(len(values or []), str(values))
    return _Mapped(schema)


def _annotated(inner: list[ast.expr], ctx: AnnotationContext, where: _Where) -> _Mapped:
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


def _wrapped(node: ast.expr, ctx: AnnotationContext, where: _Where) -> _Mapped:
    """The type inside a list or `Annotated`, unless too many are around it."""
    if ctx.wrapped >= MAX_NESTED:
        name = base_name(node) or ast.unparse(node)
        return _unmapped(ctx, where.file, node, name, TOO_WRAPPED)
    ctx.wrapped += 1
    try:
        return _map(node, ctx, where)
    finally:
        ctx.wrapped -= 1


def _sequence(
    node: ast.Subscript, inner: list[ast.expr], ctx: AnnotationContext, where: _Where
) -> _Mapped:
    """A list or set of one type, or a `tuple[X, ...]`."""
    if base_name(node.value) in _TUPLES and not (
        len(inner) == _VARIADIC_TUPLE_ARITY and constant_value(inner[1]) is Ellipsis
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


def class_schema(cls: Class, ctx: AnnotationContext, path: str) -> _Mapped:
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


def _model(cls: Class, ctx: AnnotationContext) -> _Model:
    """Read the class with its bases, once for all the places that use it."""
    own = AnnotationContext(ctx.index)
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


def _enum_class(cls: Class, ctx: AnnotationContext) -> _Mapped:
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
    return values if enum_type(values) else None


def _header(cls: Class) -> At:
    """Where the base list of `cls` is read."""
    return At(cls.outer, cls.node.lineno)


def _bases(cls: Class, ctx: AnnotationContext) -> list[Class]:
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


def _ancestors(cls: Class, ctx: AnnotationContext) -> list[Class]:
    """`cls` after every model it inherits from, each once."""
    return _walk(cls, lambda item: _bases(item, ctx))[1]


def _lineage(cls: Class, ctx: AnnotationContext) -> list[Class]:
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
                found |= referenced_names(item.target)
        elif isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            found.add(item.name)
    return found


def _note_unknown_bases(
    cls: Class, ctx: AnnotationContext, fields: _Fields, defaulted: set[str]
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


def _held_field(item: ast.AnnAssign, file: str, ctx: AnnotationContext) -> str:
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


def _inherited(cls: Class, ctx: AnnotationContext) -> tuple[_Options, _Fields]:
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


def _always_required(node: ast.expr, file: str, ctx: AnnotationContext, at: At) -> bool:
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


def _declared(
    cls: Class, ctx: AnnotationContext
) -> tuple[_Options, _Fields, set[str], bool]:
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
    ctx: AnnotationContext,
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
    item: ast.AnnAssign, ctx: AnnotationContext, where: _Where, opened: bool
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
    ctx: AnnotationContext,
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
    cls: Class,
    ctx: AnnotationContext,
    path: str,
    schema: dict[str, Any],
    complete: bool,
) -> None:
    """Reject extra keys, when every field is there to tell them apart."""
    note = ""
    if complete:
        schema["additionalProperties"] = False
    else:
        note = "extra fields are forbidden, but a field was not inferred, so extra keys are not rejected"
    ctx.rule(path or "$", {"additionalProperties": False}, cls.file, cls.node, note)


def _object_schema(
    cls: Class, ctx: AnnotationContext, path: str, model: _Model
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
            ctx.skip(entry.file, item, name[:80], DRAFT_TOO_LONG)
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


def _note_validators(cls: Class, ctx: AnnotationContext) -> set[str]:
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
