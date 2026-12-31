"""Python read by its syntax tree."""

from __future__ import annotations

import ast
import re
import warnings
from bisect import bisect_right
from collections.abc import Iterator
from functools import cached_property
from itertools import accumulate
from typing import Any

from .positions import (
    QUOTED_ID,
    RUNTIME_ARGUMENTS,
    Hit,
    bundled_ids,
    hit_kind,
    is_bundled,
    is_known_id,
    is_model_key,
    line_starts,
    marks_secret,
    names_model,
    nested_hit,
)

# Calls whose model argument is positional or has another name; `model=`
# keywords need no row. A row applies only in a file that imports `module`.
# `callable` is matched on the end of the dotted call name, and `model_arg` is
# a position (from 0) or a keyword.
SDK_SHAPES: tuple[dict[str, Any], ...] = (
    # https://platform.claude.com/docs/en/api/messages/create
    # A row with a `provider` and an `api` is also read by the call-site check.
    *(
        {
            "module": "anthropic",
            "callable": f"messages.{method}",
            "model_arg": "model",
            "body_arg": "extra_body",  # merged into the request body
            "provider": "anthropic",
            "api": "messages",
        }
        for method in ("create", "stream", "parse")
    ),
    # https://github.com/openai/openai-python/blob/v0.28.1/README.md
    {"module": "openai", "callable": "Completion.create", "model_arg": "engine"},
    {"module": "openai", "callable": "ChatCompletion.create", "model_arg": "engine"},
    # https://github.com/google-gemini/deprecated-generative-ai-python/blob/main/docs/api/google/generativeai/GenerativeModel.md
    {"module": "google.generativeai", "callable": "GenerativeModel", "model_arg": 0},
    # https://docs.cloud.google.com/python/docs/reference/vertexai/latest
    {
        "module": "vertexai.generative_models",
        "callable": "GenerativeModel",
        "model_arg": 0,
    },
    # https://reference.langchain.com/python/langchain/chat_models/base/init_chat_model
    {"module": "langchain.chat_models", "callable": "init_chat_model", "model_arg": 0},
)


def _hidden_beside_secret(node: ast.expr) -> bool:
    """Whether a literal beside a secret lookup may be that secret's fallback."""
    text = literal_text(node)
    return bool(text) and not is_bundled(text)


def parse_source(text: str, filename: str = "<unknown>") -> ast.Module:
    """`ast.parse` without the warnings the scanned source would print."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return ast.parse(text, filename)


def parse_python(text: str) -> ast.Module | None:
    """The syntax tree of a Python source, or None when it does not parse."""
    try:
        return parse_source(text.removeprefix("\ufeff"))
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None


class SourceFile:
    """One file's text and what the readers share of it, each made once.

    Only Python has a tree: ask for it and the nodes in a Python file only.
    """

    def __init__(self, text: str) -> None:
        self.text = text

    @classmethod
    def of(cls, source: str | SourceFile) -> SourceFile:
        return source if isinstance(source, SourceFile) else cls(source)

    @cached_property
    def tree(self) -> ast.Module | None:
        return parse_python(self.text)

    @cached_property
    def nodes(self) -> list[ast.AST]:
        """`relevant_nodes` of a file that parses."""
        return relevant_nodes(self.tree) if self.tree else []


def python_hits(source: SourceFile) -> list[Hit] | None:
    """The hits of a Python file, or None when it does not parse."""
    text = source.text
    skip = 1 if text.startswith("\ufeff") else 0
    if source.tree is None:
        return None
    nodes = source.nodes
    mapped = _PythonSource(text, skip)
    imported = imported_names(nodes)
    slots = [
        (expression, key, runtime)
        for node in nodes
        for expression, key, runtime in _model_slots(node, imported)
        if runtime or is_model_key(key)  # no other slot gives a hit
    ]
    # Only a value counted when not literal asks for the bound names.
    counted = any(runtime for _, _, runtime in slots)
    bound = mapped.bound_names(nodes, slots) if counted else set()
    return [hit for slot in slots for hit in mapped.hits(*slot, bound)]


_SLOT_NODES = (ast.Assign, ast.AnnAssign, ast.arguments, ast.Dict, ast.Call)
_IMPORT_NODES = (ast.Import, ast.ImportFrom)
_WANTED = frozenset(_SLOT_NODES + _IMPORT_NODES)
# Exact classes, which `ast.parse` builds: these hold nothing that is wanted.
_LEAVES = frozenset({ast.Constant, ast.Name, ast.Load, ast.Store, ast.Del})


def relevant_nodes(tree: ast.AST) -> list[ast.AST]:
    """The imports and the nodes with a model slot, without recursion."""
    found: list[ast.AST] = []
    stack = [tree]
    while stack:
        node = stack.pop()
        if node.__class__ in _WANTED:
            found.append(node)
        # The fields in their order; the positions beside them are no nodes.
        for child in node.__dict__.values():
            for item in child if child.__class__ is list else (child,):
                if item.__class__ not in _LEAVES and isinstance(item, ast.AST):
                    stack.append(item)
    found.reverse()
    return found


class _PythonSource:
    """Maps `ast` positions (UTF-8 columns, `\\n`-style lines) to text offsets."""

    def __init__(self, text: str, skip: int) -> None:
        self.text = text
        self.starts = [skip, *line_starts(text)[1:]]
        self.ends: dict[int, list[int] | None] = {}  # bytes up to each character

    def offset(self, line: int, column: int) -> int:
        start = self.starts[line - 1]
        if line not in self.ends:
            end = self.starts[line] if line < len(self.starts) else len(self.text)
            code = self.text[start:end]
            # In an ASCII line a byte column already is a character column.
            self.ends[line] = (
                None
                if code.isascii()
                else list(accumulate(len(c.encode("utf-8")) for c in code))
            )
        ends = self.ends[line]
        return start + (column if ends is None else bisect_right(ends, column))

    def span(self, node: ast.expr) -> tuple[int, int]:
        return (
            self.offset(node.lineno, node.col_offset),
            self.offset(node.end_lineno or node.lineno, node.end_col_offset or 0),
        )

    def hits(
        self, expression: ast.expr, key: str, runtime: bool, bound: set[str]
    ) -> list[Hit]:
        """The literals an expression can give; with none, whether it is built."""
        slot = runtime or is_model_key(key)
        literals: list[Hit] = []
        entries: list[Hit] = []
        built = False
        for node in _values(expression):
            if isinstance(node, ast.Constant):
                if isinstance(node.value, str) and node.value:
                    literals.append(self.literal(node, node.value, key))
            elif isinstance(node, ast.JoinedStr):
                built = built or slot
            elif runtime and _name_of(node) not in bound:
                built = True
            elif isinstance(node, ast.Dict) and names_model(key):
                entries.extend(self.entries(node))
        if literals or not built:
            return literals + entries
        start, end = self.span(expression)
        return [Hit(start, end, "", key, runtime=True)]

    def entries(self, node: ast.Dict) -> Iterator[Hit]:
        for name, value in zip(node.keys, node.values, strict=True):
            if name and (key := literal_text(name)) and (text := literal_text(value)):
                yield nested_hit(self.literal(value, text, key))

    def bound_names(
        self, nodes: list[ast.AST], slots: list[tuple[ast.expr, str, bool]]
    ) -> set[str]:
        """Names bound to a literal the scan reports: passing one on adds nothing."""
        bundled = bundled_ids()
        at_position = {
            id(part)
            for expression, key, _ in slots
            for part in _values(expression)
            if (value := literal_text(part))
            and hit_kind(Hit(0, 0, value, key), bundled) is not None
        }
        return {
            name
            for node in nodes
            for name, value in _assignments(node)
            if any(
                id(part) in at_position or self.is_known_string(part, bundled)
                for part in _values(value)
            )
        }

    def is_known_string(self, node: ast.expr, bundled: frozenset[str]) -> bool:
        """Whether the known-ID rule reports exactly this literal."""
        value = literal_text(node)
        named = value.partition("@")[0]  # the known-ID rule drops a date suffix
        if not is_known_id(named, bundled):
            return False
        written = self.text[slice(*self.span(node))]
        return any(match["value"] == named for match in QUOTED_ID.finditer(written))

    def literal(self, node: ast.expr, value: str, key: str) -> Hit:
        """The span inside the quotes; the whole expression when they differ."""
        start, end = self.span(node)
        quoted = re.fullmatch(
            r"(?s)[rRuU]*(\"\"\"|'''|\"|')(.*)\1", self.text[start:end]
        )
        if quoted and quoted[2] == value:
            start, end = start + quoted.start(2), start + quoted.end(2)
        return Hit(start, end, value, key)


def literal_text(node: ast.expr) -> str:
    """The string a literal holds; empty for anything else."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return ""


def _name_of(node: ast.AST) -> str | None:
    """The name a value is stored under: `x`, `a.x` or `a["x"]`."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
        return str(node.slice.value)
    return None


def dotted_name(node: ast.expr, plain: bool = False) -> str:
    """The dotted name `node` ends in. With `plain`, subscripts are read through
    and anything that does not start at a name gives ""."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute) or (
        plain and isinstance(node, ast.Subscript)
    ):
        if isinstance(node, ast.Attribute):
            parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    elif plain:
        return ""
    return ".".join(reversed(parts))


def called_name(node: ast.Call) -> str:
    """The last part of `dotted_name(node.func)`, without building the rest."""
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    return func.id if isinstance(func, ast.Name) else ""


def keyword_value(node: ast.Call, name: str) -> ast.expr | None:
    return next((k.value for k in node.keywords if k.arg == name), None)


def _call_default(node: ast.AST) -> ast.expr | None:
    """The default of a lookup (`os.getenv`, `.get`) or a declared field."""
    if not isinstance(node, ast.Call):
        return None
    called = called_name(node)
    if called in {"get", "getenv"}:
        return node.args[1] if len(node.args) > 1 else keyword_value(node, "default")
    if not (called.endswith("Field") or called in {"field", "Option", "Argument"}):
        return None
    positional = called in {"Field", "Option", "Argument"} and bool(node.args)
    if positional and not literal_text(node.args[0]).startswith("-"):
        return node.args[0]
    return keyword_value(node, "default")


def _option_slots(node: ast.Call) -> Iterator[tuple[ast.expr, str, bool]]:
    """The default of a command line option such as `--model`."""
    if called_name(node) not in {"add_argument", "option"}:
        return
    default = keyword_value(node, "default")
    for argument in node.args:
        flag = literal_text(argument)
        if default and flag.startswith("-") and is_model_key(flag.lstrip("-")):
            yield default, flag.lstrip("-"), False


def _reads_secret(node: ast.expr) -> bool:
    """Whether this looks up a name that marks a secret."""
    if isinstance(node, ast.Subscript):
        return marks_secret(literal_text(node.slice))
    if not isinstance(node, ast.Call) or called_name(node) not in {"get", "getenv"}:
        return False
    return bool(node.args) and marks_secret(literal_text(node.args[0]))


def _values(expression: ast.expr) -> Iterator[ast.expr]:
    """What a value can be: through `or`, `if`, lists and lookup defaults."""
    stack = [expression]
    while stack:
        node = stack.pop()
        if isinstance(node, ast.BoolOp):
            # An unknown literal beside a secret lookup is that secret's fallback.
            secret = any(_reads_secret(value) for value in node.values)
            stack.extend(
                v for v in node.values if not (secret and _hidden_beside_secret(v))
            )
        elif isinstance(node, ast.IfExp):
            stack.extend((node.body, node.orelse))
        elif isinstance(node, ast.List | ast.Tuple | ast.Set):
            stack.extend(node.elts)
        elif (
            (default := _call_default(node))
            and not _is_empty(default)
            and not (_reads_secret(node) and not is_bundled(literal_text(default)))
        ):
            stack.append(default)
        else:
            yield node


def _is_empty(node: ast.expr) -> bool:
    if isinstance(node, ast.Constant):
        return not node.value
    if isinstance(node, ast.List | ast.Tuple | ast.Set):
        return not node.elts
    return isinstance(node, ast.Dict) and not node.keys


def assignment_targets(
    node: ast.Assign | ast.AnnAssign | ast.NamedExpr,
) -> list[ast.expr]:
    return node.targets if isinstance(node, ast.Assign) else [node.target]


def _assignments(node: ast.AST) -> Iterator[tuple[str, ast.expr]]:
    """Each name an assignment or parameter default gives a value."""
    if isinstance(node, ast.Assign | ast.AnnAssign) and node.value:
        for target in assignment_targets(node):
            if name := _name_of(target):
                yield name, node.value
    elif isinstance(node, ast.arguments):
        positional = [*node.posonlyargs, *node.args]
        defaulted = positional[len(positional) - len(node.defaults) :]
        for argument, value in zip(defaulted, node.defaults, strict=True):
            yield argument.arg, value
        for argument, default in zip(node.kwonlyargs, node.kw_defaults, strict=True):
            if default:
                yield argument.arg, default


def imported_names(nodes: list[ast.AST]) -> set[str]:
    names: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
            names.update(f"{node.module}.{alias.name}" for alias in node.names)
    return names


def _model_slots(
    node: ast.AST, imported: set[str]
) -> Iterator[tuple[ast.expr, str, bool]]:
    """Expressions at a model position: (value, key, counted when not literal)."""
    for name, value in _assignments(node):
        yield value, name, False
    if isinstance(node, ast.Dict):
        for key, value in zip(node.keys, node.values, strict=True):
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                yield value, key.value, False
    elif isinstance(node, ast.Call):
        for keyword in node.keywords:
            if keyword.arg:
                counted = keyword.arg in RUNTIME_ARGUMENTS
                yield keyword.value, keyword.arg, counted
        first = node.args[0] if node.args else None
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            default = _call_default(node)
            if default and called_name(node) in {"get", "getenv"}:
                yield default, first.value, False
        yield from _option_slots(node)
        yield from _shape_slots(node, imported)


def called_shapes(node: ast.Call) -> Iterator[dict[str, Any]]:
    """The SDK shapes whose callable ends the call's dotted name."""
    last = called_name(node)
    # Most calls end like no callable, and their dotted name is not needed.
    shapes = [s for s in SDK_SHAPES if s["callable"].endswith(last)]
    called = f".{dotted_name(node.func)}" if shapes else ""
    return (s for s in shapes if called.endswith(f".{s['callable']}"))


def imports_module(imported: set[str], module: str) -> bool:
    return any(n == module or n.startswith(f"{module}.") for n in imported)


def _shape_slots(
    node: ast.Call, imported: set[str]
) -> Iterator[tuple[ast.expr, str, bool]]:
    for shape in called_shapes(node):
        argument = shape["model_arg"]
        if not imports_module(imported, shape["module"]):
            continue
        if isinstance(argument, int):
            if len(node.args) > argument:
                yield node.args[argument], "model", True
        else:
            for keyword in node.keywords:
                if keyword.arg == argument:
                    yield keyword.value, "model", True


# Names: a key, comparison or lookup names a model without using it.

_PYTHON_NAME_METHODS = {
    "count",
    "endswith",
    "get",
    "index",
    "pop",
    "setdefault",
    "startswith",
}
# `m in set([...])` compares with the items, as `m in {...}` does.
_PYTHON_COLLECTIONS = {"frozenset", "list", "set", "tuple"}


def joined_literals(text: str, tree: ast.Module) -> Iterator[tuple[int, int]]:
    """Strings used as part of a concatenation, including parenthesized operands."""
    source = _PythonSource(text, int(text.startswith("\ufeff")))
    # Keep only outer spans so chained additions have no overlapping ranges.
    pending: list[ast.AST] = [tree]
    while pending:
        node = pending.pop()
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            yield source.span(node)
        else:
            pending.extend(ast.iter_child_nodes(node))


def python_names(text: str, tree: ast.Module) -> Iterator[tuple[int, int]]:
    source = _PythonSource(text, 1 if text.startswith("\ufeff") else 0)
    for parent in ast.walk(tree):
        stack = list(_named_expressions(parent))
        while stack:
            node = stack.pop()
            if isinstance(node, ast.List | ast.Tuple | ast.Set):
                stack.extend(node.elts)
            elif (
                isinstance(node, ast.Call)
                and dotted_name(node.func) in _PYTHON_COLLECTIONS
            ):
                stack.extend(node.args)
            elif literal_text(node):
                yield source.span(node)


def _named_expressions(node: ast.AST) -> Iterator[ast.expr]:
    """What `node` uses as a key, compares or looks up."""
    if isinstance(node, ast.Dict):
        yield from (key for key in node.keys if key)
    elif isinstance(node, ast.DictComp):
        yield node.key
    elif isinstance(node, ast.Compare):
        left = node.left
        for operator, right in zip(node.ops, node.comparators, strict=True):
            if isinstance(operator, ast.Eq | ast.NotEq | ast.In | ast.NotIn):
                yield from (left, right)
            left = right
    elif isinstance(node, ast.MatchValue):
        yield node.value
    elif isinstance(node, ast.MatchMapping):
        yield from node.keys
    elif isinstance(node, ast.Subscript):
        # `Literal["..."]` is a type, as a TypeScript union is.
        if dotted_name(node.value).rsplit(".", 1)[-1] != "Literal":
            yield node.slice
    elif (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in _PYTHON_NAME_METHODS
    ):
        yield from node.args[:1]


def is_none(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and node.value is None
