"""SDK calls with what they pass and read back, for the call-site check."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from ..model_data import provider_for
from . import python
from .python import (
    SourceFile,
    assignment_targets,
    called_shapes,
    dotted_name,
    imported_names,
    imports_module,
    is_none,
    literal_text,
)

if TYPE_CHECKING:
    from ..shapes import AuditReference

ABSENT = object()
UNKNOWN = object()
_MUTATORS = frozenset(
    {
        "append",
        "extend",
        "insert",
        "pop",
        "popitem",
        "remove",
        "clear",
        "update",
        "setdefault",
        "reverse",
        "sort",
        "__setitem__",
        "__delitem__",
    }
)
# Calls that only look at what they are given.
_READERS = frozenset({"len", "print", "repr", "str", "isinstance"})
# How many loops over loop variables are followed before giving up.
_LOOP_DEPTH = 20
# What a response or stream has that leaves its content blocks unread.
_SAFE_ATTRIBUTES = frozenset(
    {
        "_request_id",
        "close",
        "get_final_text",
        "id",
        "model",
        "parsed_output",
        "role",
        "stop_details",
        "stop_reason",
        "stop_sequence",
        "text_stream",
        "type",
        "until_done",
        "usage",
    }
)
_SCOPES = (
    ast.Module,
    ast.ClassDef,
    ast.FunctionDef,
    ast.AsyncFunctionDef,
    ast.Lambda,
)


@dataclass(frozen=True)
class _Value:
    """An expression, and whether it may differ from how it was written."""

    node: ast.expr
    changed: bool = False


@dataclass
class Call:
    """One SDK call as its file writes it."""

    line: int
    provider: str
    api: str
    imported: bool  # the file imports the SDK
    arguments: dict[str, _Value]
    unread: bool  # an argument list that could not be read in full
    scope: _Scope
    reads_first_block: bool = False
    response_leaves: bool = False
    path: str = ""
    unread_fields: frozenset[str] = frozenset()
    # The call as its file alone writes it, when other files' changes were applied.
    first: Call | None = None
    via_threads: bool = False  # `threads...create`, another API's shape
    body_read: bool = False  # `extra_body` is written and was read in full
    # Counts only if the scan shows the provider is used at all.
    needs_evidence: bool = False

    def literal(self, name: str) -> str | None:
        """The string an argument is written as; None for anything else."""
        value = self.arguments.get(name)
        return (literal_text(value.node) or None) if value else None

    def model_line(self) -> int | None:
        """The line that writes the model, which a name may be bound on."""
        value = self.arguments.get("model")
        return value.node.lineno if value else None

    def changed(self, name: str) -> bool:
        value = self.arguments.get(name)
        return bool(value and value.changed)

    def read(self, path: str) -> tuple[Any, bool]:
        """The value at `argument` or `argument.key`, and whether it may differ."""
        name, _, key = path.partition(".")
        value = self.arguments.get(name)
        if value is None:
            return ABSENT, False
        if not key:
            return _scalar(value.node), value.changed
        entries = _entries(value.node)
        if entries is None:
            return UNKNOWN, value.changed
        # An unread entry, such as a later `**spread`, can replace any key.
        changed = value.changed or entries[1]
        if key not in entries[0]:
            return (UNKNOWN if entries[1] else ABSENT), changed
        inner = self.scope.resolve(entries[0][key])
        return _scalar(inner.node), changed or inner.changed

    def written(self, path: str) -> str:
        """How `argument` or `argument.key` is passed: `absent`, `written` out,
        `built` at run time, or `unread` when it cannot be told."""
        name, _, key = path.partition(".")
        value = self.arguments.get(name)
        if value is None:
            return "absent"
        node, changed = value.node, value.changed
        if key and not is_none(node):
            entries = _entries(node)
            if entries is None:
                return "unread"
            changed = changed or entries[1]
            if key not in entries[0]:
                return "unread" if changed else "absent"
            inner = self.scope.resolve(entries[0][key])
            node, changed = inner.node, changed or inner.changed
        if is_none(node):
            return "unread" if changed else "absent"
        return "written" if _is_literal(node) and not changed else "built"

    def last_role(self, name: str) -> tuple[Any, bool]:
        """The role of the last message of a list argument."""
        value = self.arguments.get(name)
        if value is None:
            return ABSENT, False
        node = value.node
        if not isinstance(node, ast.List | ast.Tuple):
            return UNKNOWN, value.changed
        if not node.elts:
            return ABSENT, value.changed
        last = self.scope.resolve(node.elts[-1])
        entries = _entries(last.node)
        if entries is None or "role" not in entries[0]:
            return UNKNOWN, value.changed
        role = entries[0]["role"]
        inner = self.scope.resolve(role)
        changed = value.changed or last.changed or inner.changed or entries[1]
        return _scalar(inner.node), changed

    def _last_content(self, name: str) -> _Value | None:
        """What the last message of a list argument sends as its content."""
        messages = self.arguments[name].node
        # `last_role` already found a non-empty list.
        last = self.scope.resolve(messages.elts[-1])  # type: ignore[attr-defined]
        entries = _entries(last.node)
        if entries is None or "content" not in entries[0]:
            return None
        return self.scope.resolve(entries[0]["content"])

    def builds_last_turn(self, name: str) -> bool:
        """Whether the content of the last message is made at run time."""
        written = self._last_content(name)
        display = ast.Constant | ast.JoinedStr | ast.List | ast.Tuple | ast.Dict
        return written is not None and not isinstance(written.node, display)

    def writes_last_turn(self, name: str) -> bool:
        """Whether the last message of a list argument has its text written out.

        Anything else, such as a reply sent back to continue it, may hold no
        text of the caller's own.
        """
        written = self._last_content(name)
        if written is None or written.changed:
            return False
        content = written.node
        if _is_text(content):
            return True
        if not isinstance(content, ast.List | ast.Tuple):
            return False
        return bool(content.elts) and all(map(self._is_text_block, content.elts))

    def _is_text_block(self, node: ast.expr) -> bool:
        block = self.scope.resolve(node)
        entries = None if block.changed else _entries(block.node)
        if entries is None or "type" not in entries[0]:
            return False
        kind = _scalar(self.scope.resolve(entries[0]["type"]).node)
        return bool(kind == "text")


def _is_text(node: ast.expr) -> bool:
    if isinstance(node, ast.JoinedStr):
        return True
    return isinstance(node, ast.Constant) and isinstance(node.value, str)


@dataclass
class _Scope:
    """The names a function or module binds, and which may have been changed."""

    bindings: dict[str, list[ast.expr | None]] = field(default_factory=dict)
    mutated: set[str] = field(default_factory=set)
    escaped: set[str] = field(default_factory=set)  # may be held elsewhere
    declared: set[str] = field(default_factory=set)  # `global` or `nonlocal`
    # In a function or class: the module scope and the constants read from it.
    module: _Scope | None = None
    constants: frozenset[str] = frozenset()
    # Lists and dicts inside a dict that a copy of the dict may have changed.
    reached: set[ast.expr] = field(default_factory=set)

    def resolve(self, node: ast.expr) -> _Value:
        """A name bound once to a literal as that literal; else the node itself."""
        if not isinstance(node, ast.Name):
            return _Value(node, node in self.reached)
        if "*" in self.bindings:  # `import *` can rebind any name
            return _Value(node)
        if self.module is not None and node.id in self.constants:
            found = self.module.resolve(node)
            # A wrong value must never fail a build, so a changed one is unread.
            return _Value(node) if found.changed else found
        values = self.bindings.get(node.id, [])
        value = values[0] if len(values) == 1 else None
        if value is None or not _is_literal(value):
            return _Value(node)
        shared = not isinstance(value, ast.Constant) and node.id in self.escaped
        return _Value(value, node.id in self.mutated or shared)


def _is_literal(node: ast.expr) -> bool:
    if isinstance(node, ast.Call):
        return isinstance(node.func, ast.Name) and node.func.id == "dict"
    return isinstance(node, ast.Constant | ast.Dict | ast.List | ast.Tuple)


def _root_name(node: ast.AST) -> str | None:
    while isinstance(node, ast.Attribute | ast.Subscript | ast.Call):
        node = node.func if isinstance(node, ast.Call) else node.value
    return node.id if isinstance(node, ast.Name) else None


@dataclass(frozen=True)
class Outside:
    """The names of a module that other files change; `*` is any name."""

    rebound: frozenset[str] = frozenset()
    held: frozenset[str] = frozenset()  # matters for a dict or list only
    # An item is read and kept: matters for a dict or list that nests another.
    read: frozenset[str] = frozenset()


NOTHING_OUTSIDE = Outside()


class _Scopes:
    """Parents, scopes and name uses of a parsed file, without recursion."""

    def __init__(self, tree: ast.Module, outside: Outside = NOTHING_OUTSIDE) -> None:
        self.outside = outside
        self.parents: dict[ast.AST, ast.AST] = {}
        self.scope_of: dict[ast.AST, ast.AST] = {tree: tree}
        self.scopes: dict[ast.AST, _Scope] = {tree: _Scope()}
        # By scope and identifier, nested scopes included.
        self.names: dict[tuple[ast.AST, str], list[ast.Name]] = {}
        # Whether a loop variable's uses only read; decided once per name.
        self._read_only: dict[tuple[ast.AST, str], bool] = {}
        self._depth = 0
        self._item_depth = 0  # above 0 while the items of a loop are followed
        nodes: list[ast.AST] = [tree]
        for node in nodes:  # grows while it is walked: parents come first
            inner = node if isinstance(node, _SCOPES) else self.scope_of[node]
            for child in ast.iter_child_nodes(node):
                self.parents[child] = node
                self.scope_of[child] = inner
                nodes.append(child)
            if isinstance(node, _SCOPES):
                self.scopes.setdefault(node, _Scope())
            if isinstance(node, ast.Name):
                for scope in self._enclosing_nodes(node):  # closures read it too
                    self.names.setdefault((scope, node.id), []).append(node)
        self.lists = {  # names a list is assigned to
            node.id
            for node in nodes
            if isinstance(node, ast.Name)
            and isinstance(getattr(self.parents[node], "value", None), ast.List)
        }
        for node in nodes:
            self._bind(node)
        self._share_constants(tree, nodes)
        self._changed_keys: dict[tuple[ast.AST, str], set[Any]] = {}
        self._follow_dict_copies()

    def _share_constants(self, tree: ast.Module, nodes: list[ast.AST]) -> None:
        """Let every other scope read the module's constants.

        A name is one only when the module binds it once and nothing else binds
        it, nor any name inside its value: then it means the same everywhere.
        A dict or list also has to stay out of reach of code that could change it.
        """
        if any(_rebinds_by_text(node) for node in nodes):
            return
        module = self.scopes[tree]
        inner = [scope for scope in self.scopes.values() if scope is not module]
        local = {name for scope in inner for name in scope.bindings}
        constants = frozenset(
            name
            for name, values in module.bindings.items()
            if name not in local
            and not self.outside.rebound & {name, "*"}
            and len(values) == 1
            and values[0] is not None
            and (
                isinstance(values[0], ast.Constant)
                or (
                    name not in self.outside.held
                    and (name not in self.outside.read or _is_flat(values[0], module))
                    and all(
                        only_sends(self.parents, use)
                        for use in self.names.get((tree, name), [])
                        if isinstance(use.ctx, ast.Load)
                    )
                )
            )
            and not any(
                isinstance(part, ast.Name) and part.id in local
                for part in ast.walk(values[0])
            )
        )
        for scope in inner:
            scope.module, scope.constants = module, constants

    def _enclosing_nodes(self, node: ast.AST) -> Iterator[ast.AST]:
        """The scope of a node and every scope around it."""
        scope = self.scope_of[node]
        while True:
            yield scope
            if isinstance(scope, ast.Module):
                return
            scope = self.scope_of[scope]

    def _enclosing(self, node: ast.AST) -> Iterator[_Scope]:
        return (self.scopes[scope] for scope in self._enclosing_nodes(node))

    def _bind(self, node: ast.AST) -> None:
        own = self.scopes[self.scope_of[node]]
        for name in _declared_names(node):
            own.bindings.setdefault(name, []).append(None)
        if isinstance(node, ast.Name):
            self._bind_name(node, own)
        elif isinstance(node, ast.Attribute | ast.Subscript) and not isinstance(
            node.ctx, ast.Load
        ):
            self._change(node, _root_name(node))
        elif isinstance(node, ast.Global | ast.Nonlocal):
            own.declared.update(node.names)
            for name in node.names:  # rebound from inside: not the one value
                self._change(node, name)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in _MUTATORS
        ):
            self._change(node, _root_name(node.func.value))

    def _bind_name(self, node: ast.Name, own: _Scope) -> None:
        parent = self.parents[node]
        if isinstance(node.ctx, ast.Del) or isinstance(parent, ast.AugAssign):
            self._change(node, node.id)
        elif isinstance(node.ctx, ast.Store):
            single = isinstance(parent, ast.AnnAssign) or (
                isinstance(parent, ast.Assign) and parent.targets == [node]
            )
            value = getattr(parent, "value", None) if single else None
            own.bindings.setdefault(node.id, []).append(value)
        elif not self._keeps(node):
            for scope in self._enclosing(node):
                scope.escaped.add(node.id)

    def _keeps(self, node: ast.AST) -> bool:
        """Whether this use of a mutable value is known to leave it as it is."""
        parent = self.parents[node]
        if isinstance(parent, ast.keyword):
            # `**name` hands over a copy.
            return parent.arg is None or _only_reads(self.parents[parent])
        if isinstance(parent, ast.Call):
            return _only_reads(parent)
        if isinstance(parent, ast.Starred | ast.Dict | ast.BinOp):
            return self._keeps_collection(node, parent)
        return self._keeps_access(node, parent)

    def _keeps_collection(
        self, node: ast.AST, parent: ast.Starred | ast.Dict | ast.BinOp
    ) -> bool:
        """Check unpacking and operations that may copy a collection."""
        if isinstance(parent, ast.Starred):
            outer = self.parents[parent]
            if isinstance(outer, ast.List | ast.Tuple | ast.Set):
                return self._keeps_copy(outer)
            return not isinstance(outer, ast.Call)
        if isinstance(parent, ast.Dict):
            return any(
                k is None and v is node
                for k, v in zip(parent.keys, parent.values, strict=True)
            )
        if isinstance(parent.op, ast.Mult) and self._item_depth:
            return True  # an item is taken for a number or text, not a list
        copies = isinstance(parent.op, ast.Add | ast.Mult)
        return not copies or self._keeps_copy(parent)

    def _keeps_access(self, node: ast.AST, parent: ast.AST) -> bool:
        """Check member access, indexing and iteration for escaping items."""
        if isinstance(parent, ast.Attribute):
            if parent.attr == "copy":
                listed = getattr(node, "id", None) in self.lists
                return not listed or self._keeps_copy(self.parents[parent])
            return parent.attr in {"count", "index", "keys"}
        if isinstance(parent, ast.Subscript) and node is parent.value:
            outer = self.parents[parent]
            if isinstance(outer, ast.Call):
                return _only_reads(outer)
            return _only_looks(parent, outer)
        if (
            isinstance(parent, ast.For | ast.AsyncFor | ast.comprehension)
            and node is parent.iter
        ):
            return self._keeps_items(parent)
        return isinstance(parent, ast.Return) or _only_looks(node, parent)

    def _keeps_items(self, loop: ast.For | ast.AsyncFor | ast.comprehension) -> bool:
        """Whether the items a loop hands out are only read."""
        target = loop.target
        if not isinstance(target, ast.Name):
            return False
        key = (self.scope_of[loop.iter], target.id)
        if key not in self._read_only:
            if self._depth >= _LOOP_DEPTH:
                return False
            self._read_only[key] = False  # until shown, and for a loop onto itself
            self._depth += 1
            self._item_depth += 1
            self._read_only[key] = all(
                self._keeps(use)
                if isinstance(use.ctx, ast.Load)
                # `item |= ...` changes the item in place
                else not isinstance(self.parents[use], ast.AugAssign)
                for use in self.names.get(key, [])
            )
            self._item_depth -= 1
            self._depth -= 1
        return self._read_only[key]

    def _keeps_copy(self, copy: ast.AST) -> bool:
        """Whether a shallow copy, which shares its items, is only read in place."""
        if self._depth >= _LOOP_DEPTH or isinstance(self.parents[copy], ast.Return):
            return False
        self._depth += 1
        kept = self._keeps(copy)
        self._depth -= 1
        return kept

    def _follow_dict_copies(self) -> None:
        """Mark each list or dict a dict shares with a copy that may change it."""
        for (place, name), uses in self.names.items():
            values = self.scopes[place].bindings.get(name, [])
            entries = _entries(values[0]) if len(values) == 1 and values[0] else None
            shared = {
                key: value
                for key, value in (entries[0] if entries else {}).items()
                if _is_literal(value) and not isinstance(value, ast.Constant)
            }
            for copy, new in filter(None, map(self._dict_copy, uses if shared else [])):
                changed = self._changes(copy)
                keys = shared.keys() if UNKNOWN in changed else changed & shared.keys()
                for key in keys - new:
                    self.scopes[place].reached.add(shared.pop(key))

    def _dict_copy(self, use: ast.expr) -> tuple[ast.expr, set[str]] | None:
        """The shallow dict copy a use makes, and the keys it writes anew."""
        parent = self.parents[use]
        outer = self.parents.get(parent)
        copy: Any = parent
        written: ast.expr | None = None
        if isinstance(parent, ast.Dict):  # later entries replace a first `**name`
            written = parent if parent.values[0] is use else None
        elif isinstance(parent, ast.BinOp) and isinstance(parent.op, ast.BitOr):
            written = parent.right
        elif isinstance(parent, ast.Attribute) and parent.attr == "copy":
            # A method that is not called here stands for the copies it will make.
            copy = outer if getattr(outer, "func", None) is parent else parent
        elif (
            isinstance(parent, ast.keyword)
            and isinstance(outer, ast.Call)
            and dotted_name(outer.func) == "dict"
        ):
            copy = outer  # a key it names again raises, so none is written anew
        else:
            return None
        entries = _entries(written) if written else None
        return copy, set(entries[0]) if entries else set()

    def _changes(self, copy: ast.expr) -> set[Any]:
        """The keys whose value a dict copy may change; UNKNOWN stands for any."""
        parent, place = self.parents[copy], self.scope_of[copy]
        target = getattr(parent, "target", None)
        if isinstance(parent, ast.Assign) and len(parent.targets) == 1:
            target = parent.targets[0]
        if (
            not isinstance(parent, ast.Assign | ast.AnnAssign)
            or not isinstance(target, ast.Name)
            or isinstance(place, ast.ClassDef)
            or target.id in self.scopes[place].declared
        ):
            return self._changes_through(copy)
        name = (place, target.id)
        if name not in self._changed_keys:
            uses = [use for use in self.names[name] if isinstance(use.ctx, ast.Load)]
            self._changed_keys[name] = set().union(*map(self._changes_through, uses))
        return self._changed_keys[name]

    def _changes_through(self, node: ast.expr) -> set[Any]:
        """The same for one use of the copy."""
        parent = item = self.parents[node]
        key = None
        if isinstance(parent, ast.Subscript) and node is parent.value:
            key = parent.slice
        elif isinstance(parent, ast.Attribute):
            if parent.attr in {"clear", "keys", "update"}:
                return set()
            item = self.parents[parent]
            if parent.attr in {"get", "pop", "setdefault"}:
                key = next(iter(getattr(item, "args", [])), None)
        elif isinstance(parent, ast.For | ast.comprehension):
            return set()  # its keys
        else:
            return set() if only_sends(self.parents, node) else {UNKNOWN}
        user = self.parents[item]
        if isinstance(getattr(item, "ctx", None), ast.Store | ast.Del):
            kept = not isinstance(user, ast.AugAssign)  # else replaced or dropped
        else:
            # Returned, copied or changed by a method, it is out of sight.
            hidden = isinstance(user, ast.Return | ast.Dict | ast.Attribute)
            hidden |= isinstance(getattr(user, "op", None), ast.BitOr)
            if isinstance(user, ast.keyword):  # `**item` hands over what it holds
                hidden = not _only_reads(self.parents[user])
            kept = not hidden and self._keeps(item)
        if kept:
            return set()
        return {key.value if isinstance(key, ast.Constant) else UNKNOWN}

    def _change(self, node: ast.AST, name: str | None) -> None:
        if name:
            for scope in self._enclosing(node):
                scope.mutated.add(name)


_NAMESPACE_WRITERS = frozenset({"exec", "globals", "locals", "vars"})


def _rebinds_by_text(node: ast.AST) -> bool:
    """Whether a node can bind a module name the file does not spell as one."""
    if isinstance(node, ast.Name):
        return node.id in _NAMESPACE_WRITERS
    if isinstance(node, ast.Attribute):  # `builtins.globals()`
        return node.attr in _NAMESPACE_WRITERS
    # `sys.modules[__name__]`, the module as an object.
    return (
        isinstance(node, ast.Subscript)
        and isinstance(node.slice, ast.Name)
        and node.slice.id == "__name__"
    )


def _declared_names(node: ast.AST) -> list[str]:
    """The names a node binds without an `ast.Name`."""
    if isinstance(node, ast.arg):
        return [node.arg]
    if isinstance(node, ast.Import | ast.ImportFrom):
        return [(a.asname or a.name).split(".")[0] for a in node.names]
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
        return [node.name]
    if isinstance(node, ast.ExceptHandler | ast.MatchAs | ast.MatchStar):
        return [node.name] if node.name else []
    if isinstance(node, ast.MatchMapping):
        return [node.rest] if node.rest else []
    return []


def _only_reads(call: ast.AST) -> bool:
    """Whether a call is known not to change what it is given."""
    return isinstance(call, ast.Call) and (
        _sdk_shape(call) is not None or dotted_name(call.func) in _READERS
    )


def only_sends(parents: dict[ast.AST, ast.AST], use: ast.expr) -> bool:
    """Whether a use passes the value to an SDK call or only looks at it."""
    parent = parents[use]
    if isinstance(parent, ast.keyword):
        return _only_reads(parents[parent])
    return _only_reads(parent) or _only_looks(use, parent)


def _is_flat(node: ast.expr, module: _Scope) -> bool:
    """Whether a container holds only strings and numbers, so that nothing read
    out of it can change it."""
    if isinstance(node, ast.Dict) and None not in node.keys:
        items = node.values
    elif isinstance(node, ast.List | ast.Tuple):
        items = node.elts
    elif isinstance(node, ast.Call) and not node.args:
        if any(keyword.arg is None for keyword in node.keywords):
            return False
        items = [keyword.value for keyword in node.keywords]
    else:
        return False
    return all(_is_scalar(item, module) for item in items)


def _is_scalar(node: ast.expr, module: _Scope) -> bool:
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        node = node.operand
    if isinstance(node, ast.Name):
        values = module.bindings.get(node.id, [])
        return len(values) == 1 and isinstance(values[0], ast.Constant)
    return isinstance(node, ast.Constant)


# Methods of a dict or list that hand out what it holds and change nothing.
_ITEM_READERS = frozenset({"count", "get", "index", "items", "keys", "values"})


def item_read(parents: dict[ast.AST, ast.AST], node: ast.expr) -> ast.expr | None:
    """The expression that reads an item of `node`; None if it does anything else."""
    parent = parents[node]
    if isinstance(parent, ast.Subscript) and node is parent.value:
        # A slice is a copy.
        reads = isinstance(parent.ctx, ast.Load) and not isinstance(
            parent.slice, ast.Slice
        )
        return parent if reads else None
    if isinstance(parent, ast.Attribute) and parent.attr in _ITEM_READERS:
        call = parents[parent]
        return call if isinstance(call, ast.Call) and call.func is parent else None
    return None


def _only_looks(node: ast.AST, parent: ast.AST) -> bool:
    """Whether the value is only tested, compared, printed into text or dropped."""
    if isinstance(parent, ast.Expr | ast.Compare | ast.FormattedValue):
        return True
    if isinstance(parent, ast.UnaryOp):
        return isinstance(parent.op, ast.Not)
    if isinstance(parent, ast.If | ast.While | ast.IfExp | ast.Assert):
        return node is parent.test
    return isinstance(parent, ast.comprehension) and node in parent.ifs


def _entries(node: ast.expr) -> tuple[dict[str, ast.expr], bool] | None:
    """The literal keys of `{...}` or `dict(...)`, and whether any are unread."""
    if isinstance(node, ast.Dict):
        pairs: list[tuple[Any, ast.expr]] = [
            (key.value if isinstance(key, ast.Constant) else None, value)
            for key, value in zip(node.keys, node.values, strict=True)
        ]
    elif isinstance(node, ast.Call) and dotted_name(node.func) == "dict":
        pairs = [(keyword.arg, keyword.value) for keyword in node.keywords]
        pairs.extend((None, argument) for argument in node.args)
    else:
        return None
    found = {key: value for key, value in pairs if isinstance(key, str)}
    return found, len(found) != len(pairs)


def _arguments(node: ast.Call, scope: _Scope) -> tuple[dict[str, _Value], bool]:
    """What the call passes, through `**name` where that name can be read."""
    found: dict[str, _Value] = {}
    unread = any(isinstance(argument, ast.Starred) for argument in node.args)
    for keyword in node.keywords:
        if keyword.arg:
            continue
        spread = scope.resolve(keyword.value)
        entries = _entries(spread.node)
        if entries is None:
            unread = True
            continue
        changed = spread.changed or entries[1]
        unread = unread or changed
        for name, value in entries[0].items():
            inner = scope.resolve(value)
            found[name] = _Value(inner.node, inner.changed or changed)
    for keyword in node.keywords:
        if keyword.arg:
            found[keyword.arg] = scope.resolve(keyword.value)
    return found, unread


def _merge_body(
    arguments: dict[str, _Value], name: str | None, scope: _Scope
) -> frozenset[str]:
    """Put the entries of `extra_body` over the arguments, as the SDK sends them.

    Returns the argument's name when it could not be read in full.
    """
    body = arguments.pop(name, None) if name else None
    if body is None or (
        isinstance(body.node, ast.Constant) and body.node.value is None
    ):
        return frozenset()
    entries = _entries(body.node)
    if entries is None:
        return frozenset({str(name)})
    changed = body.changed or entries[1]
    for key, value in entries[0].items():
        inner = scope.resolve(value)
        arguments[key] = _Value(inner.node, inner.changed or changed)
    return frozenset({str(name)}) if changed else frozenset()


class _Response:
    """Follows what a call returns through its function.

    Only uses known to be safe are silent; any other means the response leaves.
    """

    def __init__(self, tree: _Scopes, call: ast.Call) -> None:
        self.parents = tree.parents
        scope = tree.scope_of[call]
        self.declared = tree.scopes[scope].declared
        self.in_class = isinstance(scope, ast.ClassDef)
        # A name, and whether it holds the response's `content`.
        self.names: list[tuple[str, bool]] = []
        self.reads_first_block = False
        self.leaves = False
        self._use(call, content=False)
        looped = self._in_loop(call, scope)
        for name, content in self.names:  # grows with each alias
            for use in tree.names.get((scope, name), []):
                if (
                    isinstance(use.ctx, ast.Load)
                    # a loop or a nested function may read above the call
                    and (
                        looped
                        or use.lineno >= call.lineno
                        or tree.scope_of[use] != scope
                    )
                ):
                    self._use(use, content)

    def _in_loop(self, node: ast.AST, scope: ast.AST) -> bool:
        while node is not scope:
            node = self.parents[node]
            if isinstance(node, ast.For | ast.AsyncFor | ast.While):
                return True
        return False

    def _alias(self, target: ast.AST, content: bool) -> None:
        if not isinstance(target, ast.Name):
            self.leaves = True
            return
        if self.in_class or target.id in self.declared:
            self.leaves = True
        if (target.id, content) not in self.names:
            self.names.append((target.id, content))

    def _use(self, node: ast.AST, content: bool) -> None:
        parent = self.parents[node]
        while isinstance(parent, ast.Await | ast.BoolOp) or (
            isinstance(parent, ast.IfExp) and node is not parent.test
        ):
            node, parent = parent, self.parents[parent]
        if isinstance(parent, ast.Attribute) and not content:
            self._attribute(parent)
        elif isinstance(parent, ast.Subscript) and content and node is parent.value:
            self._block(parent)
        elif isinstance(parent, ast.NamedExpr):
            self._alias(parent.target, content)
            self._use(parent, content)
        elif isinstance(parent, ast.Assign | ast.AnnAssign):
            for target in assignment_targets(parent):
                self._alias(target, content)
        elif isinstance(parent, ast.withitem):
            if parent.optional_vars:
                self._alias(parent.optional_vars, content)
        elif isinstance(parent, ast.For | ast.AsyncFor | ast.comprehension) and (
            node is parent.iter
        ):
            # A loop over the reply or stream itself reads events, not followed.
            self.leaves |= not (content and self._selects_by_type(parent))
        elif isinstance(parent, ast.Call) and node is not parent.func:
            self.leaves |= dotted_name(parent.func) not in _READERS
        elif not _only_looks(node, parent):
            self.leaves = True

    def _attribute(self, node: ast.Attribute) -> None:
        parent = self.parents[node]
        if node.attr == "content":
            self._use(node, content=True)
        elif node.attr == "get_final_message" and isinstance(parent, ast.Call):
            self._use(parent, content=False)
        elif node.attr not in _SAFE_ATTRIBUTES:
            self.leaves = True

    def _block(self, node: ast.Subscript) -> None:
        """`content[...]`: the first block, the last, or one not followed."""
        outer = self.parents[node]
        if isinstance(node.slice, ast.Constant) and node.slice.value == 0:
            typed = isinstance(outer, ast.Attribute) and outer.attr == "type"
            self.reads_first_block |= not typed
        elif _scalar(node.slice) != -1:
            self.leaves = True

    def _selects_by_type(self, loop: ast.AST) -> bool:
        """Whether a loop over `content` looks at each block's type."""
        if isinstance(loop, ast.comprehension):
            target, body = loop.target, self.parents[loop]
        else:
            # Anything but a comprehension is a `for` loop here.
            target, body = loop.target, loop  # type: ignore[attr-defined]
        if not isinstance(target, ast.Name):
            return False
        for node in ast.walk(body):
            if isinstance(node, ast.Attribute) and node.attr == "type":
                checked: ast.expr = node.value
            elif isinstance(node, ast.Call) and node.args:
                if dotted_name(node.func) not in {"isinstance", "hasattr", "getattr"}:
                    continue
                checked = node.args[0]
            else:
                continue
            if isinstance(checked, ast.Name) and checked.id == target.id:
                return True
        return False


def _scalar(node: ast.expr) -> Any:
    """A literal string, number or flag; None and anything built is unknown."""
    signs = 0  # a loop: a file can nest more signs than the stack holds
    while isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        node, signs = node.operand, signs + 1
    if not isinstance(node, ast.Constant):
        return UNKNOWN
    value = node.value
    if not isinstance(value, str | int | float):
        return UNKNOWN
    if not signs:
        return value
    if isinstance(value, str):
        return UNKNOWN
    return -value if signs % 2 else +value


def _sdk_shape(node: ast.Call) -> dict[str, Any] | None:
    """The shape of a call whose rules can be checked."""
    return next((s for s in called_shapes(node) if "provider" in s), None)


def python_calls(
    source: str | SourceFile, outside: Outside = NOTHING_OUTSIDE
) -> list[Call] | None:
    """The calls of a Python file to an SDK whose rules can be checked.

    None when a file that may hold one does not parse.
    """
    source = SourceFile.of(source)
    text = source.text
    callables = [
        shape["callable"].split(".")
        for shape in python.SDK_SHAPES
        if "provider" in shape
    ]
    if not any(words[-1] in text for words in callables):
        return []
    tree = source.tree
    if tree is None:
        return None
    # A call is written with every word of its callable: else nothing to walk for.
    if not any(all(word in text for word in words) for words in callables):
        return []
    nodes = source.nodes
    imported = imported_names(nodes)
    found = [
        (node, shape)
        for node in nodes
        if isinstance(node, ast.Call) and (shape := _sdk_shape(node))
    ]
    if not found:
        return []
    scopes = _Scopes(tree, outside)
    calls = [_call(scopes, node, shape, imported) for node, shape in found]
    return sorted(calls, key=lambda call: call.line)


def imported_providers(source: SourceFile, seen: set[str]) -> set[str]:
    """The providers whose SDK a Python file imports, but for those already `seen`."""
    sdks = {
        (shape["module"], provider)
        for shape in python.SDK_SHAPES
        if (provider := shape.get("provider"))
        and provider not in seen
        and shape["module"] in source.text
    }
    if not sdks or source.tree is None:
        return set()
    imported = imported_names(source.nodes)
    return {provider for module, provider in sdks if imports_module(imported, module)}


def _call(
    scopes: _Scopes, node: ast.Call, shape: dict[str, Any], imported: set[str]
) -> Call:
    scope = scopes.scopes[scopes.scope_of[node]]
    arguments, unread = _arguments(node, scope)
    body_name = shape.get("body_arg")
    body = arguments.get(body_name) if body_name else None  # merging removes it
    unread_fields = _merge_body(arguments, body_name, scope)
    body_read = body is not None and not body.changed and not unread_fields
    response = _Response(scopes, node)
    return Call(
        node.lineno,
        shape["provider"],
        shape["api"],
        imports_module(imported, shape["module"]),
        arguments,
        unread,
        scope,
        response.reads_first_block,
        response.leaves,
        unread_fields=unread_fields,
        via_threads="threads" in dotted_name(node.func).split("."),
        body_read=body_read,
    )


# Arguments other SDKs' `messages.create` takes and Anthropic's does not.
_OTHER_SDKS = frozenset({"body", "from_", "thread_id", "to"})


def read_calls(
    source: SourceFile, path: str, outside: Outside = NOTHING_OUTSIDE
) -> list[Call] | None:
    """The calls of one Python file to judge; None when it does not parse.

    A call counts when its file imports the SDK module, when its literal model
    belongs to the SDK's provider, or when it passes `max_tokens` and a model
    that cannot be read. A call with unreadable arguments that meets none of
    these is marked `needs_evidence` (see `with_evidence`).
    """
    calls = python_calls(source)
    if calls is None:
        return None
    again = calls
    if outside != NOTHING_OUTSIDE:
        # Paired by position: the file alone decides which calls count.
        reread = python_calls(source, outside) or calls
        again = [
            replace(new, first=old) for old, new in zip(calls, reread, strict=False)
        ]
    found = []
    for old, new in zip(calls, again, strict=False):
        if _counts(old):
            found.append(replace(new, path=path))
        elif _may_count(old):
            found.append(replace(new, path=path, needs_evidence=True))
    return found


def _counts(call: Call) -> bool:
    """Whether a call counts on what its own file shows."""
    if "model" not in call.arguments and not call.unread:
        return False
    return call.imported or _may_be_providers(call)


def _may_count(call: Call) -> bool:
    """Whether unreadable arguments may hide a call to the provider."""
    return (
        call.unread
        and not call.imported
        and call.literal("model") is None
        and not call.via_threads
        and not _OTHER_SDKS & call.arguments.keys()
    )


def with_evidence(
    calls: list[Call], references: list[AuditReference], imported: set[str]
) -> list[Call]:
    """The calls, without those marked `needs_evidence` for a provider that no
    scanned file imports or names a model of.

    `imported` are the providers whose SDK a scanned Python file imports.
    """
    used = imported | {item["provider"] for item in references}
    return [call for call in calls if not call.needs_evidence or call.provider in used]


def _may_be_providers(call: Call) -> bool:
    """Without the import: the provider's literal model, or an unreadable one
    in a call that passes `max_tokens`, which the SDK requires."""
    model = call.literal("model")
    if model is None:
        return "model" in call.arguments and "max_tokens" in call.arguments
    return provider_for(model) == call.provider
