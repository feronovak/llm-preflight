"""The classes a project declares, and which one a name means.

Follows imports, `import *`, re-declarations and scopes with `ast` only; nothing
is imported or run. `contract_draft` drafts from what is found here.
"""

from __future__ import annotations

import ast
import builtins
import os
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

from .scan.python import dotted_name

# Declarations of one class name kept per scope; the last ones are what the name
# means, and reading every one on every lookup does not finish.
_MAX_REDECLARED = 20
LIST_TYPES = {"list", "List", "Sequence", "Set", "set", "FrozenSet", "frozenset"}
VALIDATOR_DECORATORS = {
    "field_validator",
    "validator",
    "model_validator",
    "root_validator",
}
# `Annotated` metadata that sees the value before the type does
OPEN_VALIDATORS = {"BeforeValidator", "WrapValidator", "PlainValidator"}
CALLED_BY_NAME = {"Field", "field"} | VALIDATOR_DECORATORS | OPEN_VALIDATORS
_ENUM_BASES = {"Enum", "IntEnum", "StrEnum"}
_IMPORT_ERRORS = {"ImportError", "ModuleNotFoundError"}
_Scope = ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef


@dataclass
class Class:
    name: str
    file: str
    node: ast.ClassDef
    kind: str
    # The classes and functions the class is declared inside, outermost first.
    outer: tuple[ast.AST, ...] = ()


@dataclass(frozen=True)
class At:
    """Where a name is read from, which decides the bindings it can see."""

    outer: tuple[ast.AST, ...] = ()
    line: int | None = None  # None: whatever the module ends up binding
    base_of: ast.ClassDef | None = None  # set for a name in a base list


# What a name can stand for, by id: classes, and None under 0 for anything else.
# Three entries show an ambiguity, also without the class being defined.
_Meanings = dict[int, "Class | None"]
# (class, name) -> what the name means in it, within one lookup
_Met = dict[tuple[int, str], "list[Class | None]"]
# A name in a file, or in what a group of files hands on through `import *`.
_Place = tuple[str | int, str]
# name -> line, name where taken from, and the file an import there runs
_Bound = dict[str, list[tuple[int, str, str | None]]]


class Import(NamedTuple):
    """One import of a name, and the `try` statements that make it a fallback."""

    level: int
    target: tuple[str, ...]  # the dotted parts
    tried: frozenset[ast.AST]  # each `try` with an import handler it runs under
    after: frozenset[ast.AST]  # each `try` whose import handler it stands in


@dataclass
class _Stars:
    """The `import *` graph, with files that import each other as one group."""

    group: dict[str, int]  # file -> its group
    reach: list[int]  # group -> a bit for every group its names can come from
    taken: dict[str, list[int]]  # file -> the groups it star-imports
    binders: dict[str, set[str]]  # name -> the files that bind it themselves


@dataclass
class Index:
    """Classes by name, and what each file imports, to follow a reference."""

    classes: dict[str, list[Class]]
    # file -> local name -> each different import of it
    imports: dict[str, dict[str, list[Import]]]
    files: set[str]
    # last module part -> (module parts from the filesystem root, file)
    modules: dict[str, list[tuple[tuple[str, ...], str]]]
    # file -> names it binds other than by a class or an import
    assigned: dict[str, set[str]]
    # What each place stands for, and each file's `import *` lookups, once known
    meanings: dict[_Place, _Meanings] = field(default_factory=dict)
    starred: dict[tuple[str, str], _Meanings] = field(default_factory=dict)
    stars: _Stars | None = None  # built on the first `import *` lookup
    trees: dict[str, ast.Module] = field(default_factory=dict)
    # file -> name, or class.name -> each value, function and class bound to it
    values: dict[str, dict[str, list[ast.AST]]] = field(default_factory=dict)
    # Names that some file gives to one of `CALLED_BY_NAME`
    renamed: set[str] = field(default_factory=set)
    # What `effects` read from a name, so that each use need not follow it again
    effects: dict[tuple[Any, str, str, bool], set[Any]] = field(default_factory=dict)
    # file -> its classes and functions, and (scope, name) -> what it binds it to
    scopes: dict[str, list[_Scope]] = field(default_factory=dict)
    local: dict[tuple[ast.AST, str], set[str] | None] = field(default_factory=dict)
    # (file, `module.name`) -> what it means there
    attributes: dict[tuple[str, str], set[str]] = field(default_factory=dict)
    places: dict[tuple[str, str], tuple[set[str], list[tuple[str, str]]]] = field(
        default_factory=dict
    )  # see `_bound_at`
    own: dict[str, set[str]] = field(default_factory=dict)  # see `_own_names`
    # name -> the files an `import *` can bring it from; see `_bringers`
    brought: dict[str, list[str]] | None = None
    bindings: dict[str, _Bound] = field(default_factory=dict)
    # (file, name) -> the files that can run between two bindings of the name
    between: dict[tuple[str, str], set[str]] = field(default_factory=dict)
    # (file, reference) -> what its named imports lead to, and the `try`s
    # whose body found a class that way
    followed: dict[tuple[str, str], tuple[_Meanings | None, set[ast.AST]]] = field(
        default_factory=dict
    )


def base_name(node: ast.expr) -> str:
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Subscript):
        return base_name(node.value)
    return ""


def decorator_name(node: ast.expr) -> str:
    return base_name(node.func if isinstance(node, ast.Call) else node)


def own_kind(node: ast.ClassDef) -> str:
    bases = {base_name(base) for base in node.bases}
    if "BaseModel" in bases:
        return "pydantic"
    if "TypedDict" in bases:
        return "typeddict"
    if bases & _ENUM_BASES:
        return "enum"
    if any(decorator_name(item) == "dataclass" for item in node.decorator_list):
        return "dataclass"
    return ""


def _catches_import(handler: ast.ExceptHandler) -> bool:
    kind = handler.type
    caught = kind.elts if isinstance(kind, ast.Tuple) else [kind] if kind else []
    return any(base_name(item) in _IMPORT_ERRORS for item in caught)


def _imports(tree: ast.Module) -> dict[str, list[Import]]:
    # A dict of keys: a file can repeat one import in every function.
    found: dict[str, dict[Import, None]] = {}
    none: frozenset[ast.AST] = frozenset()
    pending: list[tuple[ast.AST, frozenset[ast.AST], frozenset[ast.AST]]]
    pending = [(tree, none, none)]
    for node, tried, after in pending:  # grows while it is read
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                # `import a.b` binds `a`; `import a.b as m` binds the module.
                local = alias.asname or parts[0]
                target = tuple(parts if alias.asname else parts[:1])
                found.setdefault(local, {})[Import(0, target, tried, after)] = None
        elif isinstance(node, ast.ImportFrom):
            module = node.module.split(".") if node.module else []
            for alias in node.names:
                item = Import(node.level, (*module, alias.name), tried, after)
                found.setdefault(alias.asname or alias.name, {})[item] = None
        elif isinstance(node, ast.Try) and any(map(_catches_import, node.handlers)):
            own = {node}
            pending += [(n, tried | own, after) for n in [*node.body, *node.orelse]]
            pending += [
                (n, tried, after | own if _catches_import(n) else after)
                for n in node.handlers
            ]
            pending += [(n, tried, after) for n in node.finalbody]
        else:
            pending += [(n, tried, after) for n in ast.iter_child_nodes(node)]
    return {name: list(items) for name, items in found.items()}


def _module_parts(path: Path) -> tuple[str, ...]:
    parts = path.with_suffix("").parts
    return parts[:-1] if parts[-1] == "__init__" else parts


def _declared_classes(
    node: ast.AST, outer: tuple[ast.AST, ...] = ()
) -> list[tuple[ast.ClassDef, tuple[ast.AST, ...]]]:
    """Every class under `node`, with the classes and functions around it."""
    found: list[tuple[ast.ClassDef, tuple[ast.AST, ...]]] = []
    for child in ast.iter_child_nodes(node):
        inside = outer
        if isinstance(child, ast.ClassDef):
            found.append((child, outer))
        if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            inside = (*outer, child)
        found += _declared_classes(child, inside)
    return found


def _targets(node: ast.AST) -> list[ast.expr]:
    """What an assignment or a `type` statement gives its value to."""
    if isinstance(node, ast.Assign):
        return node.targets
    if isinstance(node, ast.AnnAssign) and node.value is not None:
        return [node.target]
    if isinstance(node, getattr(ast, "TypeAlias", ())):  # Python 3.12 and later
        # mypy checks as Python 3.10, where `ast` has no `TypeAlias` to narrow to.
        return [node.name]  # type: ignore[attr-defined]
    return []


def _kept_classes(
    tree: ast.Module,
) -> list[tuple[ast.ClassDef, tuple[ast.AST, ...]]]:
    """The declared classes, without all but the last redeclarations of a name."""
    scopes: dict[
        tuple[str, tuple[ast.AST, ...]],
        list[tuple[ast.ClassDef, tuple[ast.AST, ...]]],
    ] = {}
    for node, outer in _declared_classes(tree):
        scopes.setdefault((node.name, outer), []).append((node, outer))
    return [item for found in scopes.values() for item in found[-_MAX_REDECLARED:]]


def class_statements(body: list[ast.stmt]) -> Iterator[ast.stmt]:
    """The statements of a class body, those inside its `if` and `try` too."""
    for item in body:
        if isinstance(item, (ast.If, ast.Try, getattr(ast, "TryStar", ast.Try))):
            handlers = getattr(item, "handlers", [])
            for block in (
                getattr(item, "body", []),
                *(handler.body for handler in handlers),
                getattr(item, "orelse", []),
                getattr(item, "finalbody", []),
            ):
                yield from class_statements(block)
        else:
            yield item


def _bound_by(node: ast.AST) -> list[tuple[str, ast.AST]]:
    """The names `node` binds, imports aside, each to the whole of the value."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return [(node.name, node)]
    held = (ast.Name, ast.Tuple, ast.List)
    names = [n for t in _targets(node) if isinstance(t, held) for n in ast.walk(t)]
    value = getattr(node, "value", None)
    return [
        (n.id, value)
        for n in names
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store) and value
    ]


def _values(nodes: list[ast.AST]) -> dict[str, list[ast.AST]]:
    """What the file binds each name, and each class attribute, to in any scope."""
    found: dict[str, list[ast.AST]] = {}
    for node in nodes:
        if not isinstance(node, ast.stmt):  # only a statement binds these
            continue
        for name, value in _bound_by(node):
            found.setdefault(name, []).append(value)
        if isinstance(node, ast.ClassDef):
            for item in class_statements(node.body):
                for name, value in _bound_by(item):
                    found.setdefault(f"{node.name}.{name}", []).append(value)
    return found


def _scope_imports(statements: list[ast.stmt]) -> dict[str, list[Import]]:
    """The imports that are statements of one scope."""
    found = [s for s in statements if isinstance(s, (ast.Import, ast.ImportFrom))]
    return _imports(ast.Module(list(found), []))


def _own_names(index: Index, file: str) -> set[str]:
    """The names that the module's own scope binds, star imports aside."""
    if file not in index.own:
        statements = list(class_statements(index.trees[file].body))
        names = {name for s in statements for name, _ in _bound_by(s)}
        index.own[file] = names | (set(_scope_imports(statements)) - {"*"})
    return index.own[file]


def _brought(index: Index, file: str) -> set[str]:
    """The names an `import *` of `file` can bring: those bound for the module."""
    pending: list[ast.AST] = [*index.trees[file].body]
    for node in pending:  # grows while it is read
        if not isinstance(node, (_Scope, ast.expr)):  # into `with` and `for`
            pending += ast.iter_child_nodes(node)
    statements = [n for n in pending if isinstance(n, ast.stmt)]
    names = {name for s in statements for name, _ in _bound_by(s)}
    for node in ast.walk(index.trees[file]):
        if isinstance(node, ast.Global):  # a function binds it for the module
            names.update(node.names)
    return names | set(_scope_imports(statements))


def _bringers(index: Index, name: str) -> list[str]:
    """The files whose `import *` can bring `name`, found once for all names."""
    if index.brought is None:
        index.brought = {}
        for file in index.trees:
            for bound in _brought(index, file):
                index.brought.setdefault(bound, []).append(file)
    return index.brought.get(name, [])


def _led(index: Index, node: ast.expr, file: str) -> list[tuple[ast.AST, str]]:
    """What a name stands for, one step on, and the file that is in; "": not read."""
    name = dotted_name(node, plain=True)
    head, *rest = name.split(".")
    imports = index.imports.get(file, {})
    led = [(item, file) for item in index.values[file].get(name, [])]
    for level, target, *_ in imports.get(head, []):
        full = [*target, *rest]
        for cut in (1, 2):  # a name in a module, or a class attribute in one
            source = _module_file(index, level, full[:-cut], file)
            if source:
                led.append((ast.Name(".".join(full[-cut:])), source))
                break
        else:
            led.append((ast.Name(full[-1]), ""))
    if not led and len(rest) == 1:  # an instance's attribute is looked up on its class
        led = [
            (ast.Name(f"{value.func.id}.{rest[0]}"), file)
            for value in index.values[file].get(head, [])
            if isinstance(value, ast.Call) and isinstance(value.func, ast.Name)
        ]
    if led and head in _own_names(index, file):
        return led
    stars = index.stars = index.stars or _build_stars(index)
    near = [stars.reach[group] for group in stars.taken[file]]
    # A local of a file is not passed on, so it leads nowhere.
    for source in _bringers(index, head) if near else ():
        if any(reach >> stars.group[source] & 1 for reach in near):
            led.append((node, source))
    # A builtin, such as `str.strip`, is known and opens nothing.
    return led or ([] if hasattr(builtins, head) else [(node, "")])


def _parts(item: ast.AST) -> list[ast.expr]:
    """What a value that holds others, or chooses between them, is made of."""
    if isinstance(item, (ast.Subscript, ast.Starred)):
        return [item.value]
    if isinstance(item, (ast.Tuple, ast.List)):
        return item.elts
    if isinstance(item, (ast.Dict, ast.BoolOp)):
        return item.values
    if isinstance(item, ast.IfExp):
        return [item.body, item.orelse]
    return []


def origins(index: Index, node: ast.expr, file: str, call: bool) -> list[ast.AST]:
    """What `node` can stand for, following names, and calls to what they return.

    A name that leads out of the files read stays a name, unless it is called.
    Of a value that holds others, such as a tuple, each one counts.
    """
    found: list[ast.AST] = []
    pending: list[tuple[ast.AST, str, bool]] = [(node, file, call)]
    seen: set[tuple[str, str, bool]] = set()
    for item, where, called in pending:  # grows while it is read
        parts: list[ast.expr] = []
        if isinstance(item, (ast.Name, ast.Attribute)):
            key = (dotted_name(item, plain=True), where, called)
            if where and key not in seen:
                seen.add(key)
                pending += [(*led, called) for led in _led(index, item, where)]
            elif not (where or called):
                found.append(item)
        elif parts := _parts(item):
            pass  # read below, each as `item` itself would be
        elif called and isinstance(item, (ast.FunctionDef, ast.Lambda)):
            returns = [n for n in ast.walk(item) if isinstance(n, ast.Return)]
            values = [item.body] if isinstance(item, ast.Lambda) else []
            values += [n.value for n in returns if n.value]
            pending += [(value, where, False) for value in values]
        else:
            found.append(item)
            if isinstance(item, ast.Call):
                pending.append((item.func, where, True))
            elif isinstance(item, ast.ClassDef):  # what a base defines counts too
                pending += [(base, where, True) for base in item.bases]
        pending += [(part, where, called) for part in parts]
    return found


def _passed_from(index: Index, node: ast.expr, file: str) -> tuple[ast.expr, str]:
    """Where a name that is only passed on comes from, so that it is read once."""
    seen: set[tuple[str, str]] = set()
    while isinstance(node, ast.Name) and (node.id, file) not in seen:
        seen.add((node.id, file))
        led = _led(index, node, file)
        if len(led) != 1:
            break
        item, where = led[0]
        if not (isinstance(item, ast.Name) and where):
            break
        node, file = item, where
    return node, file


def effects(
    index: Index,
    node: ast.expr,
    file: str,
    read: Callable[[ast.AST], set[Any]],
    called: bool = False,
) -> set[Any]:
    """`read` of all that `node` can stand for, worked out once for each name."""
    if isinstance(node, ast.Call):  # its arguments differ, what it calls does not
        return read(node) | effects(index, node.func, file, read, True)
    key = (read, file, ast.dump(node), called)
    if key not in index.effects:
        source, where = _passed_from(index, node, file)
        end = (read, where, ast.dump(source), called)
        if end not in index.effects:
            found = map(read, origins(index, source, where, called))
            index.effects[end] = set().union(*found)
        index.effects[key] = index.effects[end]
    return index.effects[key]


def _own_name(item: ast.AST) -> set[str]:
    if isinstance(item, ast.Constant):  # `F = None` is nothing a call can mean
        return set()
    return {base_name(item) if isinstance(item, ast.expr) else ""}


# (module, name) places still to read
_Places = list[tuple[str, str]]


def _bound_in(
    index: Index, scope: ast.Module | _Scope, name: str, file: str
) -> tuple[set[str], _Places] | None:
    """What `scope` binds `name` to, and what it imports it from; None if unbound."""
    statements = list(class_statements(scope.body))
    imported = _scope_imports(statements).get(name, [])
    values = [v for s in statements for bound, v in _bound_by(s) if bound == name]
    if not (imported or values):
        return None
    meant: set[str] = set()
    for value in values:
        if isinstance(value, ast.expr):
            meant |= effects(index, value, file, _own_name)
        else:  # a function or class of that name
            meant |= _own_name(value)
    places = []
    for level, target, *_ in imported:
        source = _module_file(index, level, list(target[:-1]), file)
        if source:
            places.append((source, target[-1]))
        else:
            meant.add(target[-1])
    return meant, places


def _starred_places(index: Index, name: str, file: str) -> _Places:
    """Where an `import *` of `file` may bring `name` from."""
    return [(source, name) for source in _star_sources(index, file)]


def _bound_at(index: Index, file: str, name: str) -> tuple[set[str], _Places]:
    """What the module `file` binds `name` to and takes it from, worked out once."""
    if (file, name) not in index.places:
        bound = _bound_in(index, index.trees[file], name, file)
        if bound is None:  # not bound by the module itself: a star may pass it on
            bound = set(), _starred_places(index, name, file)
        index.places[file, name] = bound
    return index.places[file, name]


def _read_on(index: Index, meant: set[str], places: _Places) -> set[str]:
    """`meant`, and what the scope of each module in `places` binds, and onward."""
    seen = set(places)
    for file, name in places:  # grows while it is read
        bound = _bound_at(index, file, name)
        meant |= bound[0]
        onward = [place for place in bound[1] if place not in seen]
        seen.update(onward)
        places += onward
    return meant


def _scope_meaning(
    index: Index, scope: ast.Module | _Scope, name: str, file: str
) -> set[str] | None:
    """What `name` means by `scope`, worked out once; None if it has no say."""
    if (scope, name) not in index.local:
        bound = _bound_in(index, scope, name, file)
        if bound is None and isinstance(scope, ast.Module):
            bound = set(), _starred_places(index, name, file)
        index.local[scope, name] = None if bound is None else _read_on(index, *bound)
    return index.local[scope, name]


def _through_module(index: Index, func: ast.Attribute, file: str) -> set[str]:
    """What `module.name` means, by the scope of the module imported as `module`."""
    key = (file, dotted_name(func, plain=True))
    if key not in index.attributes:
        head, *rest = dotted_name(func.value, plain=True).split(".")
        places = []
        for level, target, *_ in index.imports.get(file, {}).get(head, []):
            source = _module_file(index, level, [*target, *rest], file)
            if source:
                places.append((source, func.attr))
        index.attributes[key] = _read_on(index, set(), places)
    return index.attributes[key]


def _nearest(index: Index, name: str, call: ast.Call, file: str) -> set[str]:
    """What `name` means to `call`: by the nearest scope around it that binds it."""
    tree = index.trees[file]
    if file not in index.scopes:
        index.scopes[file] = [n for n in ast.walk(tree) if isinstance(n, _Scope)]
    around = [  # outermost first
        scope
        for scope in index.scopes[file]
        if scope.lineno <= call.lineno <= (scope.end_lineno or scope.lineno)
    ]
    # A class body's names are not seen from the functions and classes inside it.
    seen = [s for s in around if s is around[-1] or not isinstance(s, ast.ClassDef)]
    for scope in [*reversed(seen), tree]:
        meant = _scope_meaning(index, scope, name, file)
        if meant is not None:
            return meant
    return set()


def _renamed_to(index: Index, call: ast.Call, file: str) -> str:
    """The one of `CALLED_BY_NAME` that `call` is read as; "" when none."""
    func = call.func
    meant: set[str] = effects(index, func, file, _own_name)
    # One validator among the meanings is enough: any of them may be the one.
    validators = meant & (OPEN_VALIDATORS | VALIDATOR_DECORATORS)
    if validators:
        return min(validators)
    name = func.id if isinstance(func, ast.Name) else ""
    imported = {item.target[-1] for item in index.imports.get(file, {}).get(name, [])}
    for names in (imported, meant):  # an import rename stands beside other bindings
        if len(names) == 1 and names <= CALLED_BY_NAME:
            return min(names)
    if meant & CALLED_BY_NAME:  # they differ: the binding the call sees decides
        names = set()
        if name:
            names = _nearest(index, name, call, file)
        elif isinstance(func, ast.Attribute):
            names = _through_module(index, func, file)
        if len(names) == 1 and names <= CALLED_BY_NAME:
            return min(names)
    return ""


def restore_names(nodes: Iterable[ast.AST], index: Index, file: str) -> None:
    """Call each renamed one of `CALLED_BY_NAME` among `nodes` by its own name."""
    for node in nodes if index.renamed else ():
        if isinstance(node, ast.Call) and base_name(node.func) in index.renamed:
            name = _renamed_to(index, node, file)
            if name:
                node.func = ast.copy_location(ast.Name(name), node.func)


def index_classes(python: dict[str, ast.Module], root: Path) -> Index:
    index = Index({}, {}, set(python), {}, {}, trees=python)
    calls: dict[str, list[ast.Call]] = {}
    for file, tree in python.items():
        nodes = list(ast.walk(tree))  # walked once for all that read it
        calls[file] = [node for node in nodes if isinstance(node, ast.Call)]
        index.imports[file] = _imports(tree)
        index.values[file] = _values(nodes)
        targets = [item for node in nodes for item in _targets(node)]
        index.assigned[file] = {i.id for i in targets if isinstance(i, ast.Name)}
        given = [
            (name, _own_name(part))
            for name, values in index.values[file].items()
            for value in values
            for part in _parts(value)
            or ([value] if isinstance(value, ast.expr) else [])
        ]
        for name, items in index.imports[file].items():
            given += [(name, {item.target[-1]}) for item in items]
        index.renamed |= {n for n, own in given if own & CALLED_BY_NAME - {n}}
        parts = _module_parts(root / file)
        index.modules.setdefault(parts[-1], []).append((parts, file))
        for node, outer in _kept_classes(tree):
            index.classes.setdefault(node.name, []).append(
                Class(node.name, file, node, "", outer)
            )
    for file, found in calls.items():
        restore_names(found, index, file)
    resolved: set[int] = set()
    takers: dict[int, list[Class]] = {}  # base -> the classes based on it
    for entries in index.classes.values():
        for entry in entries:
            _resolve_kind(entry, index, resolved, takers)
    _close_kinds(index, takers)
    return index


def _resolve_kind(
    entry: Class,
    index: Index,
    resolved: set[int],
    takers: dict[int, list[Class]],
) -> None:
    """Set the kind of `entry`, working each class out once."""
    if id(entry) in resolved:  # also ends a cycle of bases
        return
    resolved.add(id(entry))
    entry.kind = own_kind(entry.node)
    # A stack, not recursion: a chain of bases can be longer than Python's.
    pending = [(entry, _parents(index, entry))]
    while pending:
        child, parents = pending[-1]
        parent = None if child.kind else next(parents, None)
        if parent is None:
            pending.pop()
            if pending:
                pending[-1][0].kind = child.kind
            continue
        takers.setdefault(id(parent), []).append(child)
        if id(parent) in resolved:
            child.kind = parent.kind
        else:
            resolved.add(id(parent))
            parent.kind = own_kind(parent.node)
            pending.append((parent, _parents(index, parent)))


def _parents(index: Index, cls: Class) -> Iterator[Class]:
    """Every class that a base of `cls` can mean, in the order written."""
    for node in cls.node.bases:
        yield from filter(None, base_classes(index, cls, node))


def kind_is_sure(index: Index, cls: Class) -> bool:
    """Whether `cls` is a model whichever classes its base names mean."""
    pending, seen = [cls], {id(cls)}
    for item in pending:  # grows while it is read
        if own_kind(item.node):
            return True
        for node in item.node.bases:
            parents = base_classes(index, item, node)
            if len({parent.kind if parent else "" for parent in parents}) == 1:
                new = [p for p in parents if p and id(p) not in seen]
                pending += new
                seen.update(map(id, new))
    return False


def _close_kinds(index: Index, takers: dict[int, list[Class]]) -> None:
    """Give a kind to each class that was reached while its base was still open."""
    known = [item for found in index.classes.values() for item in found if item.kind]
    for parent in known:  # grows while it is read
        for child in takers.get(id(parent), []):
            if not child.kind:
                child.kind = parent.kind
                known.append(child)


def _module_file(index: Index, level: int, module: list[str], file: str) -> str | None:
    """The read file an import of `module` from `file` means, if exactly one."""
    if level:
        folder = file.split("/")[:-1]
        if level - 1 > len(folder):
            return None
        stem = "/".join([*folder[: len(folder) - level + 1], *module])
        names = [f"{stem}.py", f"{stem}/__init__.py" if stem else "__init__.py"]
        return next((name for name in names if name in index.files), None)
    if not module:
        return None
    # The path read may be inside a source root or above it, so the module is
    # matched on the end of each file's path; the nearest to the importer wins.
    matches = [
        name
        for parts, name in index.modules.get(module[-1], [])
        if list(parts[-len(module) :]) == module
    ]
    if not matches:
        return None
    here = file.split("/")[:-1]
    near = {
        name: len(os.path.commonprefix([name.split("/")[:-1], here]))
        for name in matches
    }
    nearest = [name for name in matches if near[name] == max(near.values())]
    return nearest[0] if len(nearest) == 1 else None


def class_named(
    index: Index,
    reference: str,
    file: str,
    at: At | None = None,
    seen: set[tuple[str, str, int]] | None = None,
) -> Class | None:
    """The class `reference` means when read `at` a place in `file`, if only one."""
    found = classes_named(index, reference, file, at, seen)
    return found[0] if len(found) == 1 else None


def classes_named(
    index: Index,
    reference: str,
    file: str,
    at: At | None = None,
    seen: set[tuple[str, str, int]] | None = None,
    met: _Met | None = None,
) -> list[Class | None]:
    """Every class `reference` can mean; imports of one name can lead to several.

    None beside a class stands for a meaning that is not a class that was read.
    """
    at = at or At()
    seen = set() if seen is None else seen
    met = {} if met is None else met
    key = (file, reference, id(at.base_of))
    if key in seen:  # classes that name each other as bases
        return []
    seen.add(key)
    prefix, _, name = reference.rpartition(".")
    if prefix:
        outers = classes_named(index, prefix, file, at, seen, met)
        if outers:
            return _either(
                [_nested(index, o, name, seen, met) if o else [] for o in outers]
            )
    return list((_follow(index, reference, file, {}, at) or {}).values())


def base_class(
    index: Index,
    cls: Class,
    node: ast.expr,
    seen: set[tuple[str, str, int]] | None = None,
) -> Class | None:
    """The class that a base of `cls` means, if only one."""
    found = base_classes(index, cls, node, seen)
    return found[0] if len(found) == 1 else None


def base_classes(
    index: Index,
    cls: Class,
    node: ast.expr,
    seen: set[tuple[str, str, int]] | None = None,
    met: _Met | None = None,
) -> list[Class | None]:
    """Every class that a base of `cls` can mean."""
    at = At(cls.outer, cls.node.lineno, cls.node)
    reference = dotted_name(node, plain=True)
    return classes_named(index, reference, cls.file, at, seen, met)


def _either(lookups: list[list[Class | None]]) -> list[Class | None]:
    """What a name means across the classes its prefix can stand for.

    One that shows no class of this name may still have one, so it counts as a
    further meaning.
    """
    meant = {id(item) if item else 0: item for found in lookups for item in found}
    if not all(lookups):
        meant[0] = None
    return list(meant.values()) if any(meant.values()) else []


def _nested(
    index: Index,
    outer: Class,
    name: str,
    seen: set[tuple[str, str, int]],
    met: _Met,
) -> list[Class | None]:
    """The class `name` declared in `outer` or in one of its bases."""
    for entry in index.classes.get(name, []):
        if entry.file == outer.file and entry.node in outer.node.body:
            return [entry]
    # Classes can share a base: it answers each of them the same.
    key = (id(outer.node), name)
    if key in met:
        return met[key]
    met[key] = []  # a cycle of bases adds nothing
    for base in outer.node.bases:
        lookups = []
        # A loop, not a helper: a chain of bases costs one frame a class.
        for parent in base_classes(index, outer, base, seen, met):
            lookups.append(_nested(index, parent, name, seen, met) if parent else [])
        found = _either(lookups)
        if found:
            met[key] = found
            break
    return met[key]


def _visible(cls: Class, at: At) -> bool:
    """Whether the bare name of `cls` is in scope `at` that place.

    A class body's names are seen in that body only; a function's also in
    what it contains.
    """
    if not cls.outer:
        return True
    holder = cls.outer[-1]
    if isinstance(holder, ast.ClassDef):
        return bool(at.outer) and holder is at.outer[-1]
    return holder in at.outer


def _binding(entries: list[Class], at: At, imported: bool) -> Class | None:
    """The binding among same-file classes that the place reads."""
    visible = [item for item in entries if _visible(item, at)]
    above = [item for item in visible if at.line is None or item.node.lineno < at.line]
    # A class is not bound while its body runs, so an earlier binding of an
    # enclosing class's name wins. With none, an annotation refers to the class.
    others = [item for item in above if item.node not in at.outer]
    if others or imported or at.base_of is not None:
        above = others
    # An annotation may name a class declared later; a base list cannot.
    if not above and at.base_of is None and not imported:
        above = visible
    return max(
        above, key=lambda item: (len(item.outer), item.node.lineno), default=None
    )


def _star_sources(index: Index, file: str) -> list[str]:
    """The read files that `file` takes every name from."""
    found = (
        _module_file(index, level, list(target[:-1]), file)
        for level, target, *_ in index.imports.get(file, {}).get("*", [])
    )
    return [source for source in found if source]


def _star_groups(edges: dict[str, list[str]]) -> list[list[str]]:
    """The files that import each other, each group ahead of what it imports."""
    finished: list[str] = []
    seen: set[str] = set()
    for root in sorted(edges):
        pending = [(root, False)]
        while pending:
            file, done = pending.pop()
            if done:
                finished.append(file)
            elif file not in seen:
                seen.add(file)
                pending.append((file, True))
                pending += [(source, False) for source in edges[file]]
    takers: dict[str, list[str]] = {file: [] for file in edges}
    for file, sources in edges.items():
        for source in sources:
            takers[source].append(file)
    groups: list[list[str]] = []
    placed: set[str] = set()
    for root in reversed(finished):
        if root in placed:
            continue
        placed.add(root)
        members = [root]
        for file in members:  # grows while it is read
            for taker in takers[file]:
                if taker not in placed:
                    placed.add(taker)
                    members.append(taker)
        groups.append(members)
    return groups


def _build_stars(index: Index) -> _Stars:
    edges = {file: _star_sources(index, file) for file in sorted(index.files)}
    groups = _star_groups(edges)
    group = {file: number for number, members in enumerate(groups) for file in members}
    reach = [0] * len(groups)
    for number in reversed(range(len(groups))):
        mask = 1 << number
        for file in groups[number]:
            for source in edges[file]:
                mask |= reach[group[source]]
        reach[number] = mask
    taken = {
        file: sorted({group[source] for source in sources})
        for file, sources in edges.items()
    }
    binders: dict[str, set[str]] = {}
    for name, entries in index.classes.items():
        binders[name] = {item.file for item in entries if not item.outer}
    for file in index.files:
        for name in [*index.imports.get(file, {}), *index.assigned.get(file, ())]:
            binders.setdefault(name, set()).add(file)
    return _Stars(group, reach, taken, binders)


def _binds(index: Index, place: _Place) -> tuple[_Meanings, list[_Place]]:
    """What a place itself makes of its name, or else where it takes it from."""
    stars = index.stars = index.stars or _build_stars(index)
    file, name = place
    if isinstance(file, int):
        return {}, [
            (binder, name)
            for binder in sorted(stars.binders.get(name, ()))
            if stars.reach[file] >> stars.group[binder] & 1
        ]
    declared = [
        item
        for item in index.classes.get(name, [])
        if item.file == file and not item.outer
    ]
    if declared:
        last = max(declared, key=lambda item: item.node.lineno)
        return {id(last): last}, []
    imports = index.imports.get(file, {})
    if name in imports:
        sources: list[_Place] = []
        other = False  # an import from a module not read, with no fallback
        for level, target, tried, after in imports[name]:
            source = _module_file(index, level, list(target[:-1]), file)
            if source:
                sources.append((source, target[-1]))
            else:
                other = other or not (tried or after)
        return ({0: None} if other or not sources else {}), sources
    if name in index.assigned.get(file, ()):
        return {0: None}, []
    return {}, [(group, name) for group in stars.taken[file]]


def _meanings(index: Index, start: _Place) -> _Meanings:
    """What a name stands for at a place, following imports of every kind.

    Each place reached is worked out once for the whole read, so import cycles
    end and a package that imports itself is not walked over and over.
    """
    if start in index.meanings:
        return index.meanings[start]
    found: dict[_Place, _Meanings] = {}
    takers: dict[_Place, list[_Place]] = {}
    pending, seen = [start], {start}
    while pending:
        place = pending.pop()
        if place in index.meanings:
            found[place] = index.meanings[place]
            continue
        found[place], sources = _binds(index, place)
        for source in sources:
            takers.setdefault(source, []).append(place)
            if source not in seen:
                seen.add(source)
                pending.append(source)
    changed = [place for place in found if found[place]]
    while changed:
        place = changed.pop()
        for taker in takers.get(place, []):
            merged = {**found[taker], **found[place]}
            if len(found[taker]) < 3 and len(merged) > len(found[taker]):
                found[taker] = dict(list(merged.items())[:3])
                changed.append(taker)
    index.meanings.update(found)
    return found[start]


def _starred(index: Index, name: str, file: str, at: At) -> _Meanings:
    """The classes that the star imports of `file` can mean by `name`."""
    if (file, name) not in index.starred:
        stars = index.stars = index.stars or _build_stars(index)
        found: _Meanings = {}
        for group in stars.taken[file]:
            found.update(_meanings(index, (group, name)))
        index.starred[(file, name)] = found
    meant = _without(index.starred[(file, name)], at)
    return meant if any(meant.values()) else {}


def _without(meant: _Meanings, at: At) -> _Meanings:
    """`meant`, less the class whose base list is being read."""
    return {k: cls for k, cls in meant.items() if not cls or cls.node is not at.base_of}


def _bindings(index: Index, file: str) -> _Bound:
    """What `file` binds as it is imported, blocks and functions aside."""
    if file in index.bindings:
        return index.bindings[file]
    bound = index.bindings[file] = {}
    for node in index.trees[file].body:
        if isinstance(node, ast.ClassDef):
            bound.setdefault(node.name, []).append((node.lineno, "", None))
        if not isinstance(node, ast.Import | ast.ImportFrom):
            continue
        level = getattr(node, "level", 0)
        module = getattr(node, "module", None)
        head = module.split(".") if module else []
        for alias in node.names:
            other = _module_file(index, level, [*head, *alias.name.split(".")], file)
            other = other or _module_file(index, level, head, file)
            name = alias.asname or alias.name
            bound.setdefault(name, []).append((node.lineno, alias.name, other))
    return bound


def _runs(index: Index, file: str) -> list[tuple[int, str]]:
    found = (item for items in _bindings(index, file).values() for item in items)
    return [(line, other) for line, _, other in found if other]


def _taken(index: Index, cls: Class, name: str) -> tuple[str, str | None]:
    """The name, and the file it is in, that `cls` finds imported as `name`."""
    bound = _bindings(index, cls.file)
    found = bound.get(name, []) + [
        (line, name, source)
        for line, _, source in bound.get("*", [])
        if source and name in _bindings(index, source)
    ]
    above = [item for item in found if cls.outer or item[0] < cls.node.lineno]
    _, there, source = max(above, key=lambda item: item[0], default=(0, "", None))
    return there, source


def order_decides(index: Index, cls: Class, base: ast.expr, parent: Class) -> bool:
    """Whether an import can run `cls` between two bindings of its base."""
    there, source = _taken(index, cls, dotted_name(base, plain=True))
    if not source or parent.file == cls.file:
        return False
    if (source, there) not in index.between:
        lines = [line for line, _, _ in _bindings(index, source).get(there, [])]
        runs = _runs(index, source) if lines else []
        pending = [to for line, to in runs if lines[0] < line < lines[-1]]
        found = index.between[source, there] = set()
        while pending:
            file = pending.pop()
            if file != source and file not in found:  # `source` is still loading
                found.add(file)
                pending += [to for _, to in _runs(index, file)]
    return cls.file in index.between[source, there]


def _follow(
    index: Index,
    reference: str,
    file: str,
    seen: dict[tuple[str, str], _Meanings | None],
    at: At,
) -> _Meanings | None:
    """What a name can mean, following the file's imports.

    A name the file imports from somewhere that was not read is external: it
    never falls back to a class that only shares its name. None: an import
    cycle, which adds nothing.
    """
    if not reference:
        return {}
    if (file, reference) in seen:
        return seen[file, reference]
    first = not seen
    seen[file, reference] = None
    seen[file, reference] = _meant(index, reference, file, seen, at, first)
    return seen[file, reference]


def _meant(
    index: Index,
    reference: str,
    file: str,
    seen: dict[tuple[str, str], _Meanings | None],
    at: At,
    first: bool,
) -> _Meanings | None:
    head, *rest = reference.split(".")
    name = rest[-1] if rest else head
    imported = index.imports.get(file, {})
    entries = [
        item for item in index.classes.get(name, []) if item.node is not at.base_of
    ]
    if not rest:
        local = [item for item in entries if item.file == file]
        bound = _binding(local, at, head in imported)
        if bound is not None:
            return {id(bound): bound}
        if head in index.assigned.get(file, ()) and head not in imported:
            return {}  # an alias or a variable, whatever else shares its name
        # Elsewhere, only a module's own names can be meant.
        entries = [item for item in entries if not item.outer]
    if head in imported:
        # A file can import one name in every function: walk those once.
        if first and (file, reference) in index.followed:
            named, tried = index.followed[file, reference]
        else:
            named, tried = _named_imports(index, file, head, rest, seen)
            if first:
                index.followed[file, reference] = named, tried
        found = dict(named or {})
        if not rest and "*" in imported:
            found.update(_later_stars(index, head, file, at, tried))
        if any(found.values()):
            return found
        return None if named is None else {}
    # With a star import, the name comes through it or is not known.
    if not rest and "*" in imported:
        return _starred(index, head, file, at)
    # A module reached through another import can only pass a name on by
    # importing it.
    if not first:
        return {}
    return {id(entries[0]): entries[0]} if len(entries) == 1 else {}


def _named_imports(
    index: Index,
    file: str,
    head: str,
    rest: list[str],
    seen: dict[tuple[str, str], _Meanings | None],
) -> tuple[_Meanings | None, set[ast.AST]]:
    """What the imports of `head` lead to, and the `try`s whose body found it.

    The meaning under 0 is an import that leads to no class that was read.
    None: every one of them only leads back here.
    """
    led: list[tuple[Import, _Meanings]] = []
    unread: list[Import] = []
    for item in index.imports[file][head]:
        full = [*item.target, *rest]
        source = _module_file(index, item.level, full[:-1], file)
        found = _follow(index, full[-1], source, seen, At()) if source else {}
        if found is None:
            continue
        if any(found.values()):
            led.append((item, found))
        else:
            unread.append(item)
    body = {node for item, _ in led for node in item.tried}
    handler = {node for item, _ in led for node in item.after}
    meant: _Meanings = {}
    # What stands in an `except ImportError` counts when the body found nothing.
    for item, found in led:
        if not item.after & body:
            meant.update(found)
    # So does an import that leads nowhere, unless its `try` found a class.
    if any(not (item.tried & handler or item.after & body) for item in unread):
        meant[0] = None
    return (meant if led or unread else None), body


def _later_stars(
    index: Index, name: str, file: str, at: At, tried: set[ast.AST]
) -> _Meanings:
    """What the star imports beside a named import of `name` can mean by it.

    One in an `except ImportError` of a `try` that found the name is a fallback.
    """
    stars = index.stars = index.stars or _build_stars(index)
    found: _Meanings = {}
    for level, target, _, after in index.imports[file]["*"]:
        source = _module_file(index, level, list(target[:-1]), file)
        if source and not after & tried:
            found.update(_meanings(index, (stars.group[source], name)))
    return _without(found, at)


def model_class(
    index: Index, reference: str, file: str, at: At | None = None
) -> Class | None:
    found = class_named(index, reference, file, at)
    return found if found is not None and found.kind else None


def constant_value(node: ast.expr | None) -> Any:
    return node.value if isinstance(node, ast.Constant) else None


def call_keywords(call: ast.Call) -> dict[str, ast.expr]:
    # `**options` is kept under "**": it may set anything.
    return {item.arg or "**": item.value for item in call.keywords}


def class_reference(node: ast.expr) -> tuple[str, str]:
    """The class reference and shape (object or list) of a type expression."""
    if isinstance(node, ast.Subscript) and base_name(node.value) in LIST_TYPES:
        inner = node.slice
        if isinstance(inner, ast.Tuple) and inner.elts:
            inner = inner.elts[0]
        if isinstance(inner, (ast.Name, ast.Attribute)):
            return dotted_name(inner, plain=True), "list"
    if isinstance(node, (ast.Name, ast.Attribute)):
        return dotted_name(node, plain=True), "object"
    return "", ""


def calls_in(
    tree: ast.Module,
) -> list[tuple[ast.Call, ast.AST, tuple[ast.AST, ...]]]:
    """Every call with its enclosing function (or the module) and its scopes."""
    found: list[tuple[ast.Call, ast.AST, tuple[ast.AST, ...]]] = []

    def visit(node: ast.AST, scope: ast.AST, outer: tuple[ast.AST, ...]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.Call):
                found.append((child, scope, outer))
            function = isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
            holds = function or isinstance(child, ast.ClassDef)
            visit(
                child,
                child if function else scope,
                (*outer, child) if holds else outer,
            )

    visit(tree, tree, ())
    return found
