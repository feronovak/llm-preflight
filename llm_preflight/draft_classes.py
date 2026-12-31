"""The classes a project declares, and which one a name means.

Follows imports, `import *`, re-declarations and scopes with `ast` only; nothing
is imported or run. `contract_draft` drafts from what is found here.
"""

from __future__ import annotations

import ast
import builtins
import itertools
import os
import sys
from collections.abc import Generator, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple, TypeVar
from weakref import ref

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
_NO_CALLS = {ast.Name, ast.Constant, ast.Load, ast.alias, int, str, type(None)}
# The statements with no block of others in them
_PLAIN = {k for k in ast.stmt.__subclasses__() if not {"body", "cases"} & {*k._fields}}


@dataclass
class Class:
    name: str
    file: str
    node: ast.ClassDef
    index: ref[Index]  # weak: the trees are freed with the index, not by a later `gc`
    # The classes and functions the class is declared inside, outermost first.
    outer: tuple[ast.AST, ...] = ()
    known: str | None = None  # its kind, once worked out

    @property
    def kind(self) -> str:
        if self.known is None and (index := self.index()) and not index.settled:
            _resolve_kind(self, index)
        return self.known or ""


@dataclass(frozen=True)
class At:
    """Where a name is read from, which decides the bindings it can see."""

    outer: tuple[ast.AST, ...] = ()
    line: int | None = None  # None: whatever the module ends up binding
    base_of: ast.ClassDef | None = None  # set for a name in a base list


_T = TypeVar("_T")
# A call with its enclosing function (or the module) and its scopes
Call = tuple[ast.Call, ast.AST, tuple[ast.AST, ...]]
# What a name can stand for, by id: classes, and None under 0 for anything else.
# Three entries show an ambiguity, also without the class being defined.
_Meanings = dict[int, "Class | None"]
# (class, name) -> what the name means in it, within one lookup
_Met = dict[tuple[int, str], "list[Class | None]"]
# Asks for what a (file, name) means, is sent it, and returns `_T`; see `_follow`
_Asking = Generator[tuple[str, str], "_Meanings | None", _T]
# A name in a file, or in what a group of files hands on through `import *`.
_Place = tuple[str | int, str]
# name -> line, and the level and dotted parts of an import there
_Binding = tuple[int, int, tuple[str, ...]]
_Bound = dict[str, list[_Binding]]
# Where an import below a class stands, what it takes, and whether it surely does.
_Reimport = tuple[tuple[int, int], "_Place | None", bool]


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
    members: list[set[str]]  # group -> its files
    reach: list[int]  # group -> a bit for every group its names can come from
    sources: list[list[int]]  # group -> the other groups its files star-import
    taken: dict[str, list[int]]  # file -> the groups it star-imports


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
    # Whether every class has its kind, the classes looked at for theirs, and by base
    # the classes based on it; see `_settle_kinds`
    settled: bool = False
    resolved: set[int] = field(default_factory=set)
    takers: dict[int, list[Class]] = field(default_factory=dict)
    # What each place stands for, and each file's `import *` lookups, once known
    meanings: dict[_Place, _Meanings] = field(default_factory=dict)
    starred: dict[tuple[str, str], _Meanings] = field(default_factory=dict)
    stars: _Stars | None = None  # built on the first `import *` lookup
    binders: dict[str, set[str]] = field(default_factory=dict)  # see `_binders`
    trees: dict[str, ast.Module] = field(default_factory=dict)
    # file -> the names `restore_names` changes in it
    renamed: dict[str, dict[str, str]] = field(default_factory=dict)
    # name -> what it can lead to in the files read; see `reached`
    bound: dict[str, list[tuple[str, ast.AST]]] = field(default_factory=dict)
    nexts: dict[str, list[tuple[set[str], bool]]] = field(default_factory=dict)
    # (key, whether it is just another name) -> what it leads to
    leads: dict[tuple[str, bool], set[str]] = field(default_factory=dict)
    bindings: dict[str, _Bound] = field(default_factory=dict)
    runs: dict[str, list[tuple[int, str]]] = field(default_factory=dict)
    # (file, name, line) -> its imports below the line, last first; see `_reimports`
    reimports: dict[tuple[str, str, int], list[_Reimport]] = field(default_factory=dict)
    columns: dict[tuple[str, _Binding], int] = field(default_factory=dict)
    shared: dict[str, set[int]] = field(default_factory=dict)  # lines of two imports
    depth: int = 0  # the parts of the longest path
    # parts in a module name -> module name -> the files it can mean
    suffixes: dict[int, dict[tuple[str, ...], list[str]]] = field(default_factory=dict)
    # (level, module, the importer's folder) -> the read file it means
    found: dict[tuple[int, tuple[str, ...], str], str | None] = field(
        default_factory=dict
    )
    always: dict[str, set[int]] = field(default_factory=dict)  # see `_bindings`
    # file -> its `__all__`: None without one, empty when it is not one plain list
    listed: dict[str, list[Any] | None] = field(default_factory=dict)
    exporting: set[str] = field(default_factory=set)  # files that may name `__all__`
    rings: dict[str, int] = field(default_factory=dict)  # see `_ring`
    ordered: dict[tuple[Any, ...], bool] = field(
        default_factory=dict
    )  # `order_decides`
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


def _statements_in(node: ast.AST) -> list[ast.AST]:
    """What stands directly in `node`, its expressions aside: they bind no class."""
    # The statement lists, in the order the fields of a node are in.
    parts = ("body", "cases", "handlers", "orelse", "finalbody")
    return [item for part in parts for item in getattr(node, part, ())]


def _imports(tree: ast.Module) -> tuple[dict[str, list[Import]], list[ast.AST]]:
    """What the file imports, by local name; and every statement in it."""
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
        elif node.__class__ not in _PLAIN:
            pending += [(n, tried, after) for n in _statements_in(node)]
    statements = [node for node, _, _ in pending]
    return {name: list(items) for name, items in found.items()}, statements


def _module_parts(root: tuple[str, ...], file: str) -> tuple[str, ...]:
    parts = (*root, *file.rpartition(".")[0].split("/"))
    return parts[:-1] if parts[-1] == "__init__" else parts


def _declared_classes(
    node: ast.AST, outer: tuple[ast.AST, ...] = ()
) -> list[tuple[ast.ClassDef, tuple[ast.AST, ...]]]:
    """Every class under `node`, with the classes and functions around it."""
    found: list[tuple[ast.ClassDef, tuple[ast.AST, ...]]] = []
    for child in _statements_in(node):
        if child.__class__ in _PLAIN:
            continue
        inside = outer
        if isinstance(child, ast.ClassDef):
            found.append((child, outer))
        if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            inside = (*outer, child)
        found += _declared_classes(child, inside)
    return found


def _assigned_names(statements: list[ast.AST]) -> set[str]:
    """Names that `statements` bind with an assignment or a `type` statement."""
    alias = getattr(ast, "TypeAlias", ())  # Python 3.12 and later
    targets: list[ast.expr] = []
    for node in statements:
        if isinstance(node, ast.Assign):
            targets += node.targets
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets.append(node.target)
        elif isinstance(node, alias):
            targets.append(node.name)
    return {item.id for item in targets if isinstance(item, ast.Name)}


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


def _renamed(imports: dict[str, list[Import]]) -> dict[str, str]:
    """Local names that only ever import one of `CALLED_BY_NAME`, to that one."""
    renamed = {}
    for local, items in imports.items():
        names = {item.target[-1] for item in items}
        if len(names) == 1 and local not in names and names <= CALLED_BY_NAME:
            renamed[local] = names.pop()
    return renamed


def restore_names(tree: ast.AST, renamed: dict[str, str]) -> None:
    """Call each renamed import in `tree` by its own name, in place."""
    for node in ast.walk(tree) if renamed else ():
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            node.func.id = renamed.get(node.func.id, node.func.id)


def index_classes(
    python: dict[str, ast.Module], root: Path, exporting: set[str] | None = None
) -> Index:
    index = Index({}, {}, set(python), {}, {}, trees=python)
    index.exporting = index.files if exporting is None else exporting
    itself = ref(index)
    for file, tree in python.items():
        index.imports[file], statements = _imports(tree)
        index.renamed[file] = _renamed(index.imports[file])
        restore_names(tree, index.renamed[file])
        index.assigned[file] = _assigned_names(statements)
        parts = _module_parts(root.parts, file)
        index.modules.setdefault(parts[-1], []).append((parts, file))
        index.depth = max(index.depth, len(parts))
        for node, outer in _kept_classes(tree):
            index.classes.setdefault(node.name, []).append(
                Class(node.name, file, node, itself, outer)
            )
    return index


def _settle_kinds(index: Index) -> None:
    """Work out the kind of every class, in the order they were read.

    A kind is worked out when it is asked for, as most never are. That gives the same
    kind only while no name met has several meanings and no class is its own base:
    from there on, which meaning comes first depends on what was looked up before.
    """
    index.settled = True
    index.resolved, index.takers = set(), {}
    # With one meaning each, these hold whatever was looked up before them.
    before, index.meanings = index.meanings, {}
    # A lookup kept from before would be skipped, and the order would differ.
    for kept in (index.starred, index.followed, index.between, index.ordered):
        kept.clear()
    entries = [item for found in index.classes.values() for item in found]
    for entry in entries:
        entry.known = None
    for entry in entries:
        _resolve_kind(entry, index)
    _close_kinds(index, index.takers)
    index.meanings = {**before, **index.meanings}


def _resolve_kind(entry: Class, index: Index) -> None:
    """Set the kind of `entry`, working each class out once."""
    resolved, takers, settled = index.resolved, index.takers, index.settled
    if id(entry) in resolved:  # also ends a cycle of bases
        return
    resolved.add(id(entry))
    entry.known = own_kind(entry.node) or None
    # A stack, not recursion: a chain of bases can be longer than Python's.
    pending = [(entry, _parents(index, entry))]
    while pending:
        child, parents = pending[-1]
        parent = None if child.known else next(parents, None)
        if index.settled != settled:  # by a name in the base: every kind is set
            return
        if parent is None:
            child.known = child.known or ""
            pending.pop()
            if pending:
                pending[-1][0].known = child.known or None
            continue
        takers.setdefault(id(parent), []).append(child)
        if id(parent) not in resolved:
            resolved.add(id(parent))
            parent.known = own_kind(parent.node) or None
            pending.append((parent, _parents(index, parent)))
        elif parent.known is None and not settled:  # a cycle of bases
            _settle_kinds(index)
            return
        else:
            child.known = parent.known or None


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
                child.known = parent.kind
                known.append(child)


def _module_file(index: Index, level: int, module: list[str], file: str) -> str | None:
    """The read file an import of `module` from `file` means, if exactly one."""
    key = level, tuple(module), file.rpartition("/")[0]
    if key not in index.found:
        index.found[key] = _find_module(index, level, module, file)
    return index.found[key]


def _find_module(index: Index, level: int, module: list[str], file: str) -> str | None:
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
    size = len(module)
    if size > index.depth:
        return None
    if size not in index.suffixes:
        paths = index.suffixes[size] = {}
        for parts, name in itertools.chain(*index.modules.values()):
            paths.setdefault(parts[-size:], []).append(name)
    matches = index.suffixes[size].get(tuple(module), [])
    if not matches:
        return None
    here = file.split("/")[:-1]
    near = {
        name: len(os.path.commonprefix([name.split("/")[:-1], here]))
        for name in matches
    }
    nearest = [name for name in matches if near[name] == max(near.values())]
    return nearest[0] if len(nearest) == 1 else None


def _source_file(index: Index, item: Import, file: str) -> str | None:
    """The read file that `item`, an import in `file`, takes its name from."""
    return _module_file(index, item.level, list(item.target[:-1]), file)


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
    return list((_follow(index, reference, file, at) or {}).values())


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
        _source_file(index, item, file)
        for item in index.imports.get(file, {}).get("*", [])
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
    taken = {
        file: sorted({group[source] for source in sources})
        for file, sources in edges.items()
    }
    sources = [
        sorted({source for file in members for source in taken[file]} - {number})
        for number, members in enumerate(groups)
    ]
    reach = [1 << number for number in range(len(groups))]
    for number in reversed(range(len(groups))):
        for source in sources[number]:
            reach[number] |= reach[source]
    return _Stars(group, [set(files) for files in groups], reach, sources, taken)


def _binders(index: Index, name: str) -> set[str]:
    """The files that bind `name` themselves."""
    if index.binders:
        return index.binders.get(name, set())
    binders = index.binders
    for name_, entries in index.classes.items():
        binders[name_] = {item.file for item in entries if not item.outer}
    for file in index.files:
        for name_ in [*index.imports.get(file, {}), *index.assigned.get(file, ())]:
            binders.setdefault(name_, set()).add(file)
    return binders.get(name, set())


def _imports_back(index: Index, file: str, binding: _Binding) -> bool:
    """Whether the file an import in `file` takes from imports `file` back."""
    source = _module_file(index, binding[1], list(binding[2][:-1]), file)
    if source is None:
        return False
    ring = _ring(index, source)
    # A file that `source` does not lead to got no group just now: not walked.
    return index.rings.get(file) == ring


def _stars_below(index: Index, file: str, name: str) -> list[_Place]:
    """What each `import *` in `file` can bind `name` to: those above a named
    import of it that surely runs are replaced.
    """
    stars = index.stars = index.stars or _build_stars(index)
    bound = _bindings(index, file)
    named = (
        _position(index, file, item)
        for item in bound.get(name, [])
        if item[0] in index.always[file] and not _imports_back(index, file, item)
    )
    last = max(named, default=(0, 0))
    found: list[_Place] = []
    for star in bound.get("*", []):
        source = _module_file(index, star[1], list(star[2][:-1]), file)
        below = _position(index, file, star) > last
        if source and below and _handed(index, source, name, file) is not False:
            found.append((stars.group[source], name))
    return found


def _binds(
    index: Index, place: _Place, stepwise: bool
) -> tuple[_Meanings, list[_Place]]:
    """What a place itself makes of its name, or else where it takes it from.

    A group takes it from every file it reaches; `stepwise`, from its own files and
    the groups next to it, each written as `~group`.
    """
    stars = index.stars = index.stars or _build_stars(index)
    file, name = place
    if isinstance(file, int):
        number, binders = file if file >= 0 else ~file, _binders(index, name)
        if stepwise:
            steps = [(~source, name) for source in stars.sources[number]]
            near = sorted(binders & stars.members[number])
            return {}, [*((binder, name) for binder in near), *steps]
        reach = stars.reach[number]
        return {}, [(b, name) for b in sorted(binders) if reach >> stars.group[b] & 1]
    declared = [
        item
        for item in index.classes.get(name, [])
        if item.file == file and not item.outer
    ]
    if declared:
        last = max(declared, key=lambda item: item.node.lineno)
        own: _Meanings = {id(last): last}
        over: list[_Place] = []
        for origin, always in _reimports(index, last, At()):
            if origin:
                over.append(origin)
            else:
                own[0] = None
            if always and not (origin and isinstance(origin[0], int)):
                del own[id(last)]
                break
        return own, over
    imports = index.imports.get(file, {})
    if name in imports:
        sources: list[_Place] = []
        other = False  # an import from a module not read, with no fallback
        for item in imports[name]:
            source = _source_file(index, item, file)
            if source:
                sources.append((source, item.target[-1]))
            else:
                other = other or not (item.tried or item.after)
        other = other or not sources
        sources += _stars_below(index, file, name)
        return ({0: None} if other else {}), sources
    if name in index.assigned.get(file, ()):
        return {0: None}, []
    return {}, [(group, name) for group in stars.taken[file]]


def _meanings(index: Index, start: _Place) -> _Meanings:
    """What a name stands for at a place, following imports of every kind.

    Each place reached is worked out once for the whole read, so import cycles
    end and a package that imports itself is not walked over and over.
    """
    if start not in index.meanings:
        found = _spread(index, start, stepwise=True)
        # Which meanings are kept, and their order, follow the full listing. It grows
        # with the square of a chain of `import *`; one meaning does not need it.
        stepped = any(isinstance(file, int) and file < 0 for file, _ in found)
        if stepped and len(set().union(*found.values())) > 1:
            found = _spread(index, start, stepwise=False)
        if not index.settled and any(len(meant) > 1 for meant in found.values()):
            _settle_kinds(index)
            return _meanings(index, start)
        index.meanings.update(found)
    return index.meanings[start]


_MAX_IMPORT_MEANINGS = 3


def _spread(index: Index, start: _Place, stepwise: bool) -> dict[_Place, _Meanings]:
    """What the name stands for at `start` and at each place it can come from."""
    found: dict[_Place, _Meanings] = {}
    takers: dict[_Place, list[_Place]] = {}
    pending, seen = [start], {start}
    while pending:
        place = pending.pop()
        if place in index.meanings:
            found[place] = index.meanings[place]
            continue
        found[place], sources = _binds(index, place, stepwise)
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
            if len(found[taker]) < _MAX_IMPORT_MEANINGS and len(merged) > len(
                found[taker]
            ):
                found[taker] = dict(list(merged.items())[:_MAX_IMPORT_MEANINGS])
                changed.append(taker)
    return found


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


def _run_statements(body: list[ast.stmt]) -> Iterator[ast.stmt]:
    """What a module runs as it is imported, its blocks too, in the order written."""
    for node in body:
        yield node
        if node.__class__ in _PLAIN:
            continue
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        checked = isinstance(node, ast.If) and base_name(node.test) == "TYPE_CHECKING"
        for part in ("body", "handlers", "cases", "orelse", "finalbody"):
            for item in (
                getattr(node, part, []) if part != "body" or not checked else ()
            ):
                inner = [item] if isinstance(item, ast.stmt) else item.body
                yield from _run_statements(inner)


def _bindings(index: Index, file: str) -> _Bound:
    """The classes and imports `file` binds as it is imported, functions aside."""
    if file in index.bindings:
        return index.bindings[file]
    bound = index.bindings[file] = {}
    kinds = (ast.ClassDef, ast.Import, ast.ImportFrom)
    # The lines of those in no block: an `if` or a `try` may not run its own.
    index.always[file] = {
        node.lineno for node in index.trees[file].body if isinstance(node, kinds)
    }
    seen: set[int] = set()
    shared = index.shared[file] = set()
    for node in _run_statements(index.trees[file].body):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            (shared if node.lineno in seen else seen).add(node.lineno)
        if isinstance(node, ast.ClassDef):
            bound.setdefault(node.name, []).append((node.lineno, 0, ()))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                parts = tuple(alias.name.split("."))
                bound.setdefault(alias.asname or parts[0], []).append(
                    (node.lineno, 0, parts if alias.asname else parts[:1])
                )
                if not alias.asname:  # runs `a.b` too, and binds `a` only
                    bound.setdefault("", []).append((node.lineno, 0, parts))
        elif isinstance(node, ast.ImportFrom):
            head = tuple(node.module.split(".")) if node.module else ()
            for alias in node.names:
                binding = (node.lineno, node.level, (*head, alias.name))
                index.columns[file, binding] = node.col_offset
                bound.setdefault(alias.asname or alias.name, []).append(binding)
    return bound


def _position(index: Index, file: str, binding: _Binding) -> tuple[int, int]:
    """The line and column of a binding, to put two on one line in order."""
    return binding[0], index.columns.get((file, binding), 0)


def _runs(index: Index, file: str) -> list[tuple[int, str]]:
    """The files each import in `file` runs, `__init__.py` files included."""
    if file not in index.runs:
        found = {
            (line, _module_file(index, level, list(target[:size]), file))
            for items in _bindings(index, file).values()
            for line, level, target in items
            for size in range(1, len(target) + 1)
        }
        index.runs[file] = [
            (line, to) for line, to in found if to and not _holds(to, file)
        ]
    return index.runs[file]


def _holds(package: str, file: str) -> bool:
    """Whether `package` is an `__init__.py` that starts before `file` does."""
    folder, _, name = package.rpartition("/")
    return name == "__init__.py" and file.startswith(folder and f"{folder}/")


def _runs_among(index: Index, source: str, lines: list[int]) -> list[str]:
    """The files that an import between the first and last of `lines` runs."""
    runs = _runs(index, source) if len(lines) > 1 else []
    # An import on the line of a binding can run before it is bound.
    return [
        to
        for line, to in runs
        if min(lines) < line < max(lines)
        or (line in lines and line in index.shared[source])
    ]


def _run_between(index: Index, source: str, name: str) -> set[str]:
    """The files that can run between two bindings of `name` in `source`."""
    if (source, name) not in index.between:
        bound = _bindings(index, source)
        lines = [line for line, _, _ in bound.get(name, [])]
        pending = _runs_among(index, source, lines)
        if lines and "*" in bound:
            wider = [*lines, *(line for line, _, _ in bound["*"])]
            more = _runs_among(index, source, wider)
            # What the `import *` bring is worked out only if it can matter.
            if more != pending and any(
                not cls or cls.file != source
                for cls in _starred(index, name, source, At()).values()
            ):
                pending = more
        found = index.between[source, name] = set()
        while pending:
            file = pending.pop()
            # `source` and the packages it is in are still loading
            if file != source and file not in found and not _holds(file, source):
                found.add(file)
                pending += [to for _, to in _runs(index, file)]
    return index.between[source, name]


def order_decides(
    index: Index, reference: str, file: str, meant: Class, at: At
) -> bool:
    """`_order_walk`, once: a class is asked about its base several times."""
    key = reference, file, meant.node, at.line, at.outer, at.base_of
    if key not in index.ordered:
        index.ordered[key] = _order_walk(index, reference, file, meant, at)
    return index.ordered[key]


def _order_walk(index: Index, reference: str, file: str, meant: Class, at: At) -> bool:
    """Whether an import can run a file that `reference`, read `at` a place in `file`, comes
    through between two bindings of the name that file takes.
    """
    name = meant.node.name
    # A class `file` declares and reads by its own name; through an import it can differ.
    # An import between the class and the place it is read can bring an earlier one.
    if (meant.file, reference) == (file, name) and (
        meant.outer
        or (
            any(not to for _, _, to in _bindings(index, file).get(name, []))
            and not any(_reimports(index, meant, at))
        )
    ):
        return False
    start = (file, tuple(reference.split(".")))
    pending, seen = [start], {start}
    for reader, parts in pending:  # grows while it is read
        bound = _bindings(index, reader)
        taken = [(level, [*to, *parts[1:]]) for _, level, to in bound.get(parts[0], [])]
        # Most names have one binding: their `import *` need not be walked.
        if "*" in bound and any(
            parts[0] in index.imports[binder] or _run_between(index, binder, parts[0])
            for binder in _binders(index, parts[0])
        ):
            taken += [(level, [*to[:-1], *parts]) for _, level, to in bound["*"]]
        for level, full in taken:
            # No size below the module the import names: a step never grows, so this ends.
            for size in range(len(full) - 1, len(full) - len(parts) - 1, -1):
                source = _module_file(index, level, full[:size], reader)
                if source:
                    break
            else:
                continue
            if reader in _run_between(index, source, full[size]):
                return True
            step = (source, tuple(full[size:]))
            # The file of the class can read an earlier one back below it.
            last = step == (meant.file, (name,))
            if step not in seen and not (
                last and not any(_reimports(index, meant, At()))
            ):
                seen.add(step)
                pending.append(step)
    return False


def _ring(index: Index, file: str) -> int:
    """The group of files that import each other which `file` is in."""
    if file not in index.rings:
        edges: dict[str, list[str]] = {}
        pending = [file]
        for name in pending:  # grows while it is read
            # A file that has a group already cannot import its way back here.
            if name in edges or name in index.rings:
                continue
            found = edges[name] = []
            for _, level, to in itertools.chain(*_bindings(index, name).values()):
                for size in range(0 if level else 1, len(to) + 1):
                    source = _module_file(index, level, list(to[:size]), name)
                    # A package `name` is in has started: only what is taken from it.
                    if source and (size == len(to) - 1 or not _holds(source, name)):
                        found.append(source)
            pending += found
        new = {
            name: [to for to in found if to in edges] for name, found in edges.items()
        }
        for number, members in enumerate(_star_groups(new), len(index.rings)):
            index.rings.update(dict.fromkeys(members, number))
    return index.rings[file]


def _handed(index: Index, file: str, name: str, taker: str) -> bool | None:
    """Whether `import *` of `file` in `taker` binds `name`; None where that is
    not certain.
    """
    bound = _bindings(index, file)
    if file not in index.exporting:
        index.listed[file] = None
    if file not in index.listed:
        tree = index.trees[file]
        used = [n for n in ast.walk(tree) if getattr(n, "id", "") == "__all__"]
        lists = [
            getattr(n, "value", n) for n in tree.body if vars(n).get("targets") == used
        ]
        plain = lists and "__all__" not in bound
        items = getattr(lists[0], "elts", None) if plain else None
        names = [...]  # not one plain list: any name may be in it
        if items is not None and all(isinstance(item, ast.Constant) for item in items):
            names = [item.value for item in items]
        index.listed[file] = names if used or "__all__" in bound else None
    listed = index.listed[file]
    if listed is not None:
        # While the files import each other, `__all__` may not be set yet.
        loading = _ring(index, file) == _ring(index, taker)
        return None if loading or ... in listed else name in listed
    lines = {line for line, _, _ in bound.get(name, [])}
    return not name.startswith("_") and (bool(lines & index.always[file]) or None)


def _reimports(
    index: Index, cls: Class, at: At
) -> Iterator[tuple[_Place | None, bool]]:
    """Where each import that can bind the name of `cls` over it, as read `at` a
    place, takes it from, last first; and whether the class is then surely gone.
    """
    end = at.line or sys.maxsize
    # What a function reads can be bound below it. Elsewhere, a class declared below
    # the place is read there only if nothing else is.
    late = any(not isinstance(node, ast.ClassDef) for node in at.outer)
    start = cls.node.lineno if late or cls.node.lineno < end else 0
    file, name, _ = key = cls.file, cls.name, start
    if key not in index.reimports:
        bound = _bindings(index, file)
        found: list[_Reimport] = []
        for binding in [*bound.get(name, []), *bound.get("*", [])]:
            line, level, to = binding
            if not to or line <= start:
                continue
            source = _module_file(index, level, list(to[:-1]), file)
            place: _Place | None = (source, to[-1]) if source else None
            handed: bool | None = True
            if to[-1:] == ("*",):
                handed = _handed(index, source, name, file) if source else False
                if not source or handed is False:
                    continue  # an `import *` that was not read is not counted
                stars = index.stars = index.stars or _build_stars(index)
                binds = name in _bindings(index, source)
                place = (source if binds else stars.group[source], name)
            # An import that comes back here can bring the declared class.
            back = source and _ring(index, source) == _ring(index, file)
            sure = line in index.always[file] and handed is True and not back
            found.append((_position(index, file, binding), place, sure))
        index.reimports[key] = sorted(found, key=lambda item: item[0], reverse=True)
    for (line, _), place, gone in index.reimports[key] if not cls.outer else ():
        if late or line < end:
            yield place, gone and line < end


def _rebound(index: Index, cls: Class, at: At) -> _Meanings:
    """What the name of `cls`, declared in the file, means `at` a place there."""
    found: _Meanings = {}
    for place, always in _reimports(index, cls, at):
        led = _without(_meanings(index, place), at) if place else {}
        if place and isinstance(place[0], int) and not led:
            continue  # an `import *` that does not have the name
        found.update(led or {0: None})
        if always:
            return found if any(found.values()) else {}
    return {**found, id(cls): cls}


def _follow(index: Index, reference: str, file: str, at: At) -> _Meanings | None:
    """What a name can mean, following the file's imports.

    A name the file imports from somewhere that was not read is external: it
    never falls back to a class that only shares its name. None: an import
    cycle, which adds nothing.
    """
    if not reference:
        return {}
    start = file, reference
    seen: dict[tuple[str, str], _Meanings | None] = {start: None}
    # A stack, not recursion: a name can be passed on by more files than Python nests.
    pending = [(start, _meant(index, reference, file, at, True))]
    found: _Meanings | None = None
    while pending:
        place, steps = pending[-1]
        try:
            wanted = steps.send(found)
        except StopIteration as done:
            found = seen[place] = done.value
            pending.pop()
            continue
        if wanted not in seen:
            seen[wanted] = None
            pending.append((wanted, _meant(index, wanted[1], wanted[0], At(), False)))
        found = seen[wanted]
    return seen[start]


def _meant(
    index: Index,
    reference: str,
    file: str,
    at: At,
    first: bool,
) -> _Asking[_Meanings | None]:
    """What `_follow` works out for one file; `first` where the name is read."""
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
            return _rebound(index, bound, at)
        if head in index.assigned.get(file, ()) and head not in imported:
            return {}  # an alias or a variable, whatever else shares its name
        # Elsewhere, only a module's own names can be meant.
        entries = [item for item in entries if not item.outer]
    if head in imported:
        # A file can import one name in every function: walk those once.
        if first and (file, reference) in index.followed:
            named, tried = index.followed[file, reference]
        else:
            named, tried = yield from _named_imports(index, file, head, rest)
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
) -> _Asking[tuple[_Meanings | None, set[ast.AST]]]:
    """What the imports of `head` lead to, and the `try`s whose body found it.

    The meaning under 0 is an import that leads to no class that was read.
    None: every one of them only leads back here.
    """
    led: list[tuple[Import, _Meanings]] = []
    unread: list[Import] = []
    for item in index.imports[file][head]:
        full = [*item.target, *rest]
        source = _module_file(index, item.level, full[:-1], file)
        found = (yield source, full[-1]) if source else {}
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
    for item in index.imports[file]["*"]:
        source = _source_file(index, item, file)
        if source and not item.after & tried:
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


def calls_in(tree: ast.Module, deepest: int) -> list[Call] | None:
    """Every call with its enclosing function (or the module) and its scopes; None
    when `tree` is nested deeper than `deepest`.
    """
    found: list[Call] = []

    def visit(
        node: ast.AST, scope: ast.AST, outer: tuple[ast.AST, ...], depth: int
    ) -> bool:
        depth += 1  # from that of `node` to that of what it holds
        # The fields in their order, as `ast.iter_child_nodes`, which is slow.
        for value in node.__dict__.values():
            for child in value if value.__class__ is list else (value,):
                kind = child.__class__
                # These hold no call, and at most one level.
                if kind in _NO_CALLS and depth < deepest:
                    continue
                if not isinstance(child, ast.AST):
                    continue
                if depth > deepest:
                    return False
                if isinstance(child, ast.Call):
                    found.append((child, scope, outer))
                function = kind is ast.FunctionDef or kind is ast.AsyncFunctionDef
                holds = function or kind is ast.ClassDef
                if not visit(
                    child,
                    child if function else scope,
                    (*outer, child) if holds else outer,
                    depth,
                ):
                    return False
        return True

    return found if visit(tree, tree, (), 1) else None


def field_call(value: ast.expr | None) -> ast.Call | None:
    if isinstance(value, ast.Call) and base_name(value.func) in {"Field", "field"}:
        return value
    return None


def opened_by(decorator: ast.expr) -> set[str]:
    """The fields a validator takes before their type does, so in any shape.

    "*" stands for every field, "" for the model itself.
    """
    if not isinstance(decorator, ast.Call):
        return set()
    options = call_keywords(decorator)
    mode = options.get("mode", options.get("pre", options.get("**")))
    if mode is None or constant_value(mode) in ("after", False):
        return set()
    if decorator_name(decorator) in {"model_validator", "root_validator"}:
        return {""}
    names = [constant_value(arg) for arg in decorator.args]
    return {name if isinstance(name, str) else "*" for name in names} or {"*"}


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


# What a name can lead to: "metadata" (an open validator in `Annotated`), "Field" (one
# that sets a key or default), and "@" with what `opened_by` says of a decorator.
_CORE_SCHEMA = "__get_pydantic_core_schema__"
_UNREAD = "unread"  # from a module that was not read, so it can be anything
_UNBOUND = "unbound"  # bound in a way that is not followed
_LEADS: dict[str, set[str]] = {
    **{name: {"metadata"} for name in [*OPEN_VALIDATORS, _CORE_SCHEMA]},
    **{name: {"@*"} for name in VALIDATOR_DECORATORS},  # every field
    **{name: {"@"} for name in ("model_validator", "root_validator")},
    "Field": {"Field"},
    "field": {"Field"},
    _UNREAD: {_UNREAD},
    _UNBOUND: {_UNREAD, _UNBOUND},
}
_KEY_OPTIONS = {"default", "default_factory", "alias", "validation_alias", "**"}


def _keys(index: Index, file: str, node: ast.expr) -> set[str]:
    """What `node`, a name or an attribute, is looked up by in `reached`.

    `file:name` for a name, `.name` for an attribute of something not known, and
    a validator's own name, also for what comes from a module that was not read.
    """
    name = base_name(node)
    head, *path = dotted_name(node, plain=True).split(".")
    imported = index.imports.get(file, {})
    if head not in imported:
        if isinstance(node, ast.Attribute):
            builtin = hasattr(builtins, head) and not (
                _keys(index, file, ast.Name(head)) & index.bound.keys()
            )  # such as `str.strip`
            return set() if builtin else {f".{name}"}
        files = [_source_file(index, item, file) for item in imported.get("*", [])]
        found = {
            f"{other}:{name}"
            for other in [file, *files]
            if other
            and (
                f"{other}:{name}" in index.bound
                or {name, "*"} & index.imports[other].keys()
            )
        } or {f"{file}:{name}"}
        passed = files and name in _LEADS and f"{file}:{name}" not in index.bound
        if passed or None in files or name in index.renamed.get(file, {}).values():
            found.add(name)
        return found
    found = set()
    if f"{file}:{head}" in index.bound:  # such as a fallback beside the import
        found |= {f"{file}:{head}", *([f".{name}"] if path else [])}
    for item in imported[head]:
        level, target = item.level, item.target
        module = [*target, *path]
        if module[-1] in _LEADS:  # also when a file read is named like its module
            found.add(module[-1])
        source = _module_file(index, level, module[:-1], file)
        itself = _module_file(index, level, list(target), file)
        if source:
            found.add(f"{source}:{module[-1]}")
        elif itself and not path:
            continue  # a module read here is no value of its own
        elif itself or _source_file(index, item, file):
            found.add(f".{name}")  # an attribute of what was imported, or a module
        elif module[-1] not in _LEADS:
            found.add(_UNREAD)
    return found


def _mentions(index: Index, file: str, *nodes: ast.AST | None) -> set[str]:
    """The keys used in `nodes`; a call of a validator or `Field` as "=" and its effects."""
    found: set[str] = set()
    pending = [node for node in nodes if node]
    for node in pending:  # grows while it is read
        children = list(ast.iter_child_nodes(node))
        if isinstance(node, (ast.Name, ast.Attribute)):
            found |= _keys(index, file, node)
        if isinstance(node, ast.Call):
            name = base_name(node.func)
            keys = _keys(index, file, node.func)
            known = name in _LEADS and name in keys
            if known and name in VALIDATOR_DECORATORS:
                found |= {f"=@{opened}" for opened in opened_by(node)}
            elif (
                known
                and name in {"Field", "field"}
                and (node.args or _KEY_OPTIONS & call_keywords(node).keys())
            ):
                found.add("=Field")
            if known:  # a module read may bind the name itself, as a wrapper
                found |= keys & index.bound.keys()
            if known or name == "AfterValidator":  # read here, or harmless
                children = [node.func] if name in OPEN_VALIDATORS else []
        pending += children
    return found


def _stored(file: str, target: ast.AST | None) -> set[str]:
    """The keys an assignment to `target` changes; the attribute for `a.b`."""
    if isinstance(target, ast.Attribute):
        return {f".{target.attr}"}
    if isinstance(target, (ast.Subscript, ast.Starred)):
        return _stored(file, target.value)
    if isinstance(target, (ast.Tuple, ast.List)):
        return set().union(*(_stored(file, item) for item in target.elts))
    return {f"{file}:{target.id}"} if isinstance(target, ast.Name) else set()


def _bound(file: str, node: ast.AST) -> set[str]:
    """The keys that `node` binds or changes."""
    if isinstance(node, ast.arg):
        return {f"{file}:{node.arg}"}
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return {f"{file}:{node.name}"}
    if isinstance(node, ast.withitem):
        return _stored(file, node.optional_vars)
    if isinstance(node, ast.Expr):  # `x.append(y)`
        func = getattr(node.value, "func", None)
        return _stored(file, func.value) if isinstance(func, ast.Attribute) else set()
    targets = [*getattr(node, "targets", []), getattr(node, "target", None)]
    return set().union(*(_stored(file, target) for target in targets))


def _led_by(index: Index, file: str, node: ast.AST) -> set[str]:
    """The keys of what `node` gives to the names it binds."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return _returned(index, file, node)
    if isinstance(node, ast.ClassDef):
        used = _mentions(index, file, *node.bases, *node.decorator_list)
        for item in node.body:
            if getattr(item, "name", "") == "__call__":
                used |= _returned(index, file, item)
            elif getattr(item, "name", "") == _CORE_SCHEMA:
                used.add(_CORE_SCHEMA)
        return used
    if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
        return _mentions(index, file, *node.value.args, *node.value.keywords)
    parts = (getattr(node, name, None) for name in ("value", "iter", "context_expr"))
    return _mentions(index, file, *parts)


def _returned(index: Index, file: str, function: ast.AST) -> set[str]:
    """The keys that what `function` returns is made from, its own locals followed."""
    local: dict[str, list[ast.AST]] = {}
    returned = list(getattr(function, "decorator_list", []))
    for node in ast.walk(function):
        if isinstance(node, (ast.Return, ast.Yield)):
            returned.append(node.value)
        elif node is not function:
            for name in _bound(file, node):
                local.setdefault(name, []).append(node)
    pending = list(_mentions(index, file, *returned))
    seen = set(pending)
    for name in pending:  # grows while it is read
        for node in local.get(name, []):
            new = _led_by(index, file, node) - seen
            seen |= new
            pending += new
    return {name for name in seen if name[0] == "." or name not in local}


def _bound_names(index: Index) -> dict[str, list[tuple[str, ast.AST]]]:
    """Where each key is bound or changed. What a model declares is not listed: it
    is read from the model itself. Nor is what a function binds for itself: only
    its own `return` and a class inside it can use that.
    """
    found: dict[str, list[tuple[str, ast.AST]]] = {}
    for file, tree in index.trees.items():
        pending: list[tuple[ast.AST, bool]] = [(tree, True)]
        for node, shared in pending:  # grows while it is read
            function = isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            inside = isinstance(node, ast.ClassDef) or (shared and not function)
            pending.extend(
                (child, inside)
                for child in ast.iter_child_nodes(node)
                if isinstance(
                    child, (ast.stmt, ast.withitem, ast.NamedExpr, ast.excepthandler)
                )
            )
            if isinstance(node, ast.AnnAssign) and field_call(node.value):
                continue
            for name in _bound(file, node):
                found.setdefault(name, []).append((file, node))
                if (
                    shared and name[0] != "."
                ):  # also an attribute of its module or class
                    found.setdefault(f".{name.rpartition(':')[2]}", []).append(
                        (file, node)
                    )
    return found


def _next(index: Index, name: str) -> list[tuple[set[str], bool]]:
    """What the key `name` is made from; whether it is just another name for it."""
    file, _, local = name.rpartition(":")
    found = []
    known = _keys(index, file, ast.Name(local)) - {name} if file else set()
    if known:
        found.append((known, True))
    for source, node in index.bound.get(name, []):
        same = isinstance(getattr(node, "value", None), (ast.Name, ast.Attribute))
        found.append((_led_by(index, source, node), same))
    if not found and not hasattr(builtins, local):  # bound in no way read here
        unread = not file or name[0] == "."
        found.append(({_UNREAD if unread else _UNBOUND}, True))
    return found


def reached(index: Index, file: str, node: ast.expr) -> set[str]:
    """What `node`, in `file`, can lead to in the files read, by the names it uses.

    The order and the scopes of one file are not told apart, nor are objects with an
    attribute of one name: it can say more than is so.
    """
    index.bound = index.bound or _bound_names(index)
    same = isinstance(node, (ast.Name, ast.Attribute))
    used = _mentions(index, file, node)
    return set().union(*(_leads(index, name, same) for name in used))


def _leads(index: Index, start: str, same: bool) -> set[str]:
    """What the key `start` can lead to; worked out once."""
    if (start, same) in index.leads:
        return index.leads[start, same]
    found: set[str] = set()
    pending = [(start, same)]
    seen = set(pending)
    for name, plain in pending:  # grows while it is read
        if name[0] == "=":
            found.add(name[1:])
        elif name in _LEADS:
            found |= _LEADS[name] if plain or name not in {_UNREAD, _UNBOUND} else set()
        elif (name, plain) in index.leads:
            found |= index.leads[name, plain]
        else:
            if name not in index.nexts:
                index.nexts[name] = _next(index, name)
            new = {(n, plain and s) for used, s in index.nexts[name] for n in used}
            pending += new - seen
            seen |= new
    index.leads[start, pending[0][1]] = found
    if not found:
        index.leads.update(dict.fromkeys(seen, found))
    return found
