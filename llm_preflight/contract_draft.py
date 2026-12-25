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
import shlex
from bisect import bisect_right
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import redaction
from .config import validate_config_validations
from .contracts import (
    SCHEMA_TYPES,
    check_contract,
    validate_output_schema,
    validation_evaluator,
)
from .profiles import evaluate_consumer_response, evaluate_response
from .redaction import redact_secrets
from .scan.files import project_files
from .scan.python import dotted_name, is_none, parse_source

SCHEMA_VERSION = 1
MAX_FILE_BYTES = 1024 * 1024
MAX_FILES = 5000
MAX_TOTAL_BYTES = 32 * 1024 * 1024
MAX_REPO_FIXTURES = 3
MAX_CONFLICTS = 20
MAX_RESPONSES = 20
# Reading a tree recurses a few frames per level, so deeper code is not read.
MAX_DEPTH = 200
# Declarations of one class name kept per scope; the last ones are what the name
# means, and reading every one on every lookup does not finish.
_MAX_REDECLARED = 20

_READ_SUFFIXES = {".py", ".json"}
_CALL_KEYWORDS = {"response_format", "response_model", "text_format", "output_type"}
_PARSE_METHODS = {"model_validate_json", "parse_raw"}
_VALIDATOR_DECORATORS = {
    "field_validator",
    "validator",
    "model_validator",
    "root_validator",
}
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
_LISTS = {"list", "List", "Sequence", "Set", "set", "FrozenSet", "frozenset"}
_TUPLES = {"tuple", "Tuple"}
_DICTS = {"dict", "Dict", "Mapping"}
_ENUM_BASES = {"Enum", "IntEnum", "StrEnum"}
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
_NOT_FOUND = "it is imported, and no class of this name was found where it comes from"


@dataclass
class _Class:
    name: str
    file: str
    node: ast.ClassDef
    kind: str
    # The classes and functions the class is declared inside, outermost first.
    outer: tuple[ast.AST, ...] = ()


@dataclass(frozen=True)
class _At:
    """Where a name is read from, which decides the bindings it can see."""

    outer: tuple[ast.AST, ...] = ()
    line: int | None = None  # None: whatever the module ends up binding
    base_of: ast.ClassDef | None = None  # set for a name in a base list


_Options = dict[str, ast.expr]
# What a name can stand for, by id: classes, and None under 0 for anything else.
# Three entries show an ambiguity, also without the class being defined.
_Meanings = dict[int, "_Class | None"]
# A name in a file, or in what a group of files hands on through `import *`.
_Place = tuple[str | int, str]
_Fields = dict[str, tuple[_Class, ast.AnnAssign]]
# name -> line, name where taken from, and the file an import there runs
_Bound = dict[str, list[tuple[int, str, str | None]]]


@dataclass
class _Site:
    file: str
    line: int
    name: str
    shape: str
    scope: ast.AST
    module: ast.Module
    at: _At


@dataclass
class _Mapped:
    schema: dict[str, Any] | None
    notes: list[str] = field(default_factory=list)


@dataclass
class _Stars:
    """The `import *` graph, with files that import each other as one group."""

    group: dict[str, int]  # file -> its group
    reach: list[int]  # group -> a bit for every group its names can come from
    taken: dict[str, list[int]]  # file -> the groups it star-imports
    binders: dict[str, set[str]]  # name -> the files that bind it themselves


@dataclass
class _Index:
    """Classes by name, and what each file imports, to follow a reference."""

    classes: dict[str, list[_Class]]
    # file -> local name -> (relative level, dotted parts) of each import of it
    imports: dict[str, dict[str, list[tuple[int, list[str]]]]]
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
    bindings: dict[str, _Bound] = field(default_factory=dict)
    # (file, around) -> what running the file can run while `around` is loading
    reached: dict[tuple[str, str], set[str]] = field(default_factory=dict)


@dataclass
class _Context:
    index: _Index
    rules: list[dict[str, Any]] = field(default_factory=list)
    not_inferred: list[dict[str, str]] = field(default_factory=list)
    stack: list[int] = field(default_factory=list)
    at: _At = _At()  # where the annotation being mapped is written

    def skip(self, file: str, node: ast.AST, construct: str, reason: str) -> None:
        self.not_inferred.append(
            {
                "source": f"{file}:{getattr(node, 'lineno', 1)}",
                "construct": construct,
                "reason": reason,
            }
        )

    def rule(
        self, path: str, value: Any, status: str, file: str, node: ast.AST, note: str
    ) -> None:
        self.rules.append(
            {
                "path": path,
                "value": value,
                "status": status,
                "source": f"{file}:{getattr(node, 'lineno', 1)}",
                "note": note,
            }
        )


class _Reader:
    """The files a draft may read, under the read limits."""

    def __init__(self, root: Path) -> None:
        self.root = root if root.is_dir() else root.parent
        selected, _unlisted, selection, _reason = project_files(root)
        self.selection = selection
        self.skipped: list[dict[str, str]] = []
        self.limit_reached = False
        self.python: dict[str, ast.Module] = {}
        self.json_files: dict[str, Any] = {}
        self.read = 0
        self._load(selected)

    def _relative(self, path: Path) -> str:
        return path.relative_to(self.root).as_posix()

    def _skip(self, name: str, reason: str) -> None:
        self.skipped.append({"path": name, "reason": reason})

    def _load(self, selected: list[Path]) -> None:
        total = 0
        for path in selected:
            if path.suffix.casefold() not in _READ_SUFFIXES:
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
            self._parse(path, name)

    def _parse(self, path: Path, name: str) -> None:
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
            if path.suffix.casefold() == ".py":
                tree = parse_source(text, name)
                if _too_deep(tree):
                    self._skip(name, "nested too deeply to read")
                    return
                self.python[name] = tree
            else:
                self.json_files[name] = json.loads(text)
        except (SyntaxError, ValueError, RecursionError) as exc:
            self._skip(name, f"could not be parsed: {type(exc).__name__}")


def _too_deep(tree: ast.AST) -> bool:
    pending = [(tree, 1)]
    while pending:
        node, depth = pending.pop()
        if depth > MAX_DEPTH:
            return True
        pending += [(child, depth + 1) for child in ast.iter_child_nodes(node)]
    return False


def _base_name(node: ast.expr) -> str:
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Subscript):
        return _base_name(node.value)
    return ""


def _decorator_name(node: ast.expr) -> str:
    return _base_name(node.func if isinstance(node, ast.Call) else node)


def _own_kind(node: ast.ClassDef) -> str:
    bases = {_base_name(base) for base in node.bases}
    if "BaseModel" in bases:
        return "pydantic"
    if "TypedDict" in bases:
        return "typeddict"
    if bases & _ENUM_BASES:
        return "enum"
    if any(_decorator_name(item) == "dataclass" for item in node.decorator_list):
        return "dataclass"
    return ""


def _imports(tree: ast.Module) -> dict[str, list[tuple[int, list[str]]]]:
    found: dict[str, list[tuple[int, list[str]]]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                # `import a.b` binds `a`; `import a.b as m` binds the module.
                local = alias.asname or parts[0]
                target = parts if alias.asname else parts[:1]
                found.setdefault(local, []).append((0, target))
        elif isinstance(node, ast.ImportFrom):
            module = node.module.split(".") if node.module else []
            for alias in node.names:
                found.setdefault(alias.asname or alias.name, []).append(
                    (node.level, [*module, alias.name])
                )
    return found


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


def _assigned_names(tree: ast.Module) -> set[str]:
    """Names the file binds with an assignment or a `type` statement."""
    alias = getattr(ast, "TypeAlias", ())  # Python 3.12 and later
    targets: list[ast.expr] = []
    for node in ast.walk(tree):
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


def _index_classes(python: dict[str, ast.Module], root: Path) -> _Index:
    index = _Index({}, {}, set(python), {}, {}, trees=python)
    for file, tree in python.items():
        index.imports[file] = _imports(tree)
        index.assigned[file] = _assigned_names(tree)
        parts = _module_parts(root / file)
        index.modules.setdefault(parts[-1], []).append((parts, file))
        for node, outer in _kept_classes(tree):
            index.classes.setdefault(node.name, []).append(
                _Class(node.name, file, node, "", outer)
            )
    resolved: set[int] = set()
    takers: dict[int, list[_Class]] = {}  # base -> the classes based on it
    for entries in index.classes.values():
        for entry in entries:
            _resolve_kind(entry, index, resolved, takers)
    _close_kinds(index, takers)
    return index


def _resolve_kind(
    entry: _Class,
    index: _Index,
    resolved: set[int],
    takers: dict[int, list[_Class]],
) -> None:
    """Set the kind of `entry`, working each class out once."""
    if id(entry) in resolved:  # also ends a cycle of bases
        return
    resolved.add(id(entry))
    entry.kind = _own_kind(entry.node)
    # A stack, not recursion: a chain of bases can be longer than Python's.
    pending = [(entry, iter(entry.node.bases))]
    while pending:
        child, bases = pending[-1]
        base = None if child.kind else next(bases, None)
        if base is None:
            pending.pop()
            if pending:
                pending[-1][0].kind = child.kind
            continue
        parent = _base(index, child, base)
        if parent is None:
            continue
        takers.setdefault(id(parent), []).append(child)
        if id(parent) in resolved:
            child.kind = parent.kind
        else:
            resolved.add(id(parent))
            parent.kind = _own_kind(parent.node)
            pending.append((parent, iter(parent.node.bases)))


def _close_kinds(index: _Index, takers: dict[int, list[_Class]]) -> None:
    """Give a kind to each class that was reached while its base was still open."""
    known = [item for found in index.classes.values() for item in found if item.kind]
    for parent in known:  # grows while it is read
        for child in takers.get(id(parent), []):
            if not child.kind:
                child.kind = parent.kind
                known.append(child)


def _module_file(index: _Index, level: int, module: list[str], file: str) -> str | None:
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


def _lookup(
    index: _Index,
    reference: str,
    file: str,
    at: _At | None = None,
    seen: set[tuple[str, str, int]] | None = None,
) -> _Class | None:
    """The class `reference` means when read `at` a place in `file`."""
    at = at or _At()
    seen = set() if seen is None else seen
    key = (file, reference, id(at.base_of))
    if key in seen:  # classes that name each other as bases
        return None
    seen.add(key)
    prefix, _, name = reference.rpartition(".")
    if prefix:
        outer = _lookup(index, prefix, file, at, seen)
        if outer is not None:
            return _nested(index, outer, name, seen)
    return _follow(index, reference, file, set(), at)


def _base(
    index: _Index,
    cls: _Class,
    node: ast.expr,
    seen: set[tuple[str, str, int]] | None = None,
) -> _Class | None:
    """The class that a base of `cls` means."""
    at = _At(cls.outer, cls.node.lineno, cls.node)
    return _lookup(index, dotted_name(node, plain=True), cls.file, at, seen)


def _nested(
    index: _Index, outer: _Class, name: str, seen: set[tuple[str, str, int]]
) -> _Class | None:
    """The class `name` declared in `outer` or in one of its bases."""
    for entry in index.classes.get(name, []):
        if entry.file == outer.file and entry.node in outer.node.body:
            return entry
    for base in outer.node.bases:
        parent = _base(index, outer, base, seen)
        if parent is not None:
            found = _nested(index, parent, name, seen)
            if found is not None:
                return found
    return None


def _visible(cls: _Class, at: _At) -> bool:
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


def _binding(entries: list[_Class], at: _At, imported: bool) -> _Class | None:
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


def _star_sources(index: _Index, file: str) -> list[str]:
    """The read files that `file` takes every name from."""
    found = (
        _module_file(index, level, target[:-1], file)
        for level, target in index.imports.get(file, {}).get("*", [])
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


def _build_stars(index: _Index) -> _Stars:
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


def _binds(index: _Index, place: _Place) -> tuple[_Meanings, list[_Place]]:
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
        sources: list[_Place] = [
            (source, target[-1])
            for level, target in imports[name]
            if (source := _module_file(index, level, target[:-1], file))
        ]
        return ({} if sources else {0: None}), sources
    if name in index.assigned.get(file, ()):
        return {0: None}, []
    return {}, [(group, name) for group in stars.taken[file]]


def _meanings(index: _Index, start: _Place) -> _Meanings:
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


def _starred(index: _Index, name: str, file: str, at: _At) -> _Class | None:
    """The one class that the star imports of `file` can mean by `name`."""
    if (file, name) not in index.starred:
        stars = index.stars = index.stars or _build_stars(index)
        found: _Meanings = {}
        for group in stars.taken[file]:
            found.update(_meanings(index, (group, name)))
        index.starred[(file, name)] = found
    classes = [
        item
        for item in index.starred[(file, name)].values()
        if item is None or item.node is not at.base_of
    ]
    return classes[0] if len(classes) == 1 else None


def _bindings(index: _Index, file: str) -> _Bound:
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


def _runs(index: _Index, file: str) -> list[tuple[int, str]]:
    found = (item for items in _bindings(index, file).values() for item in items)
    return [(line, other) for line, _, other in found if other]


def _taken(index: _Index, cls: _Class, name: str) -> tuple[str, str | None]:
    """The name, and the file it is in, that `name` above `cls` is imported from."""
    bound = _bindings(index, cls.file)
    found = bound.get(name, []) + [
        (line, name, source)
        for line, _, source in bound.get("*", [])
        if source and name in _bindings(index, source)
    ]
    above = [item for item in found if item[0] < cls.node.lineno]
    _, there, source = max(above, key=lambda item: item[0], default=(0, "", None))
    return there, source


def _reaches(index: _Index, start: str, end: str, around: str) -> bool:
    """Whether running `start` can run `end` while `around` is still loading."""
    if (start, around) not in index.reached:
        found = {around, start}
        pending = [start] if start != around else []
        while pending:
            new = {to for _, to in _runs(index, pending.pop())} - found
            found |= new
            pending += new
        index.reached[start, around] = found - {around}
    return end in index.reached[start, around]


def _order_decides(index: _Index, cls: _Class, base: ast.expr, parent: _Class) -> bool:
    """Whether an import can run `cls` between two bindings of its base."""
    there, source = _taken(index, cls, dotted_name(base, plain=True))
    if not source or parent.file == cls.file:
        return False
    lines = [line for line, _, _ in _bindings(index, source).get(there, [])]
    return len(lines) > 1 and any(
        lines[0] < line < lines[-1] and _reaches(index, to, cls.file, source)
        for line, to in _runs(index, source)
    )


def _follow(
    index: _Index,
    reference: str,
    file: str,
    seen: set[tuple[str, str]],
    at: _At,
) -> _Class | None:
    """The class a name means, following the file's imports.

    A name the file imports from somewhere that was not read is external: it
    never falls back to a class that only shares its name.
    """
    if not reference or (file, reference) in seen:
        return None
    seen.add((file, reference))
    head, *rest = reference.split(".")
    name = rest[-1] if rest else head
    entries = [
        item for item in index.classes.get(name, []) if item.node is not at.base_of
    ]
    if not rest:
        local = [item for item in entries if item.file == file]
        bound = _binding(local, at, head in index.imports.get(file, {}))
        if bound is not None:
            return bound
        if head in index.assigned.get(file, ()) and head not in index.imports.get(
            file, {}
        ):
            return None  # an alias or a variable, whatever else shares its name
        # Elsewhere, only a module's own names can be meant.
        entries = [item for item in entries if not item.outer]
    imported = index.imports.get(file, {})
    for level, target in imported.get(head, []):
        full = [*target, *rest]
        source = _module_file(index, level, full[:-1], file)
        found = _follow(index, full[-1], source, seen, _At()) if source else None
        if found is not None:
            return found
    # With a star import, the name comes through it or is not known.
    if not rest and head not in imported and "*" in imported:
        return _starred(index, head, file, at)
    # A module reached through another import can only pass a name on by
    # importing it.
    if head in imported or len(seen) > 1:
        return None
    return entries[0] if len(entries) == 1 else None


def _model(
    index: _Index, reference: str, file: str, at: _At | None = None
) -> _Class | None:
    found = _lookup(index, reference, file, at)
    return found if found is not None and found.kind else None


def _constant(node: ast.expr | None) -> Any:
    return node.value if isinstance(node, ast.Constant) else None


def _keywords(call: ast.Call) -> dict[str, ast.expr]:
    # `**options` is kept under "**": it may set anything.
    return {item.arg or "**": item.value for item in call.keywords}


# --- call sites -----------------------------------------------------------


def _class_reference(node: ast.expr) -> tuple[str, str]:
    """The class reference and shape (object or list) of a type expression."""
    if isinstance(node, ast.Subscript) and _base_name(node.value) in _LISTS:
        inner = node.slice
        if isinstance(inner, ast.Tuple) and inner.elts:
            inner = inner.elts[0]
        if isinstance(inner, (ast.Name, ast.Attribute)):
            return dotted_name(inner, plain=True), "list"
    if isinstance(node, (ast.Name, ast.Attribute)):
        return dotted_name(node, plain=True), "object"
    return "", ""


def _calls_in(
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


def _sites(reader: _Reader, index: _Index) -> list[_Site]:
    sites: list[_Site] = []
    for file, tree in reader.python.items():
        for call, scope, outer in _calls_in(tree):
            # A function reads the module's names as they end up.
            line = call.lineno if scope is tree else None
            at = _At(outer, line)
            references: list[tuple[str, str]] = []
            for key, value in _keywords(call).items():
                if key in _CALL_KEYWORDS:
                    references.append(_class_reference(value))
            func = call.func
            if isinstance(func, ast.Attribute):
                if func.attr in _PARSE_METHODS:
                    references.append((dotted_name(func.value, plain=True), "object"))
                if (
                    func.attr == "validate_json"
                    and isinstance(func.value, ast.Call)
                    and _base_name(func.value.func) == "TypeAdapter"
                    and func.value.args
                ):
                    references.append(_class_reference(func.value.args[0]))
            for name, shape in references:
                if name and _model(index, name, file, at) is not None:
                    sites.append(_Site(file, call.lineno, name, shape, scope, tree, at))
    return sorted(sites, key=lambda site: (site.file, site.line, site.name))


# --- consumer -------------------------------------------------------------


def _fence_patterns(module: ast.Module) -> set[str]:
    """Names assigned a compiled regex that mentions a Markdown fence."""
    names: set[str] = set()
    for node in ast.walk(module):
        if (
            isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Call)
            and _base_name(node.value.func) == "compile"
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
    is_json = func.attr == "loads" and _base_name(func.value) == "json"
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
_REGEX_CALLS = _FENCE_SPLITTERS | _FENCE_STRIPPERS | {"sub", "subn"}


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
    parsers: list[ast.Call], scope: ast.AST, patterns: set[str]
) -> set[str]:
    """Names the parser reads, and the names those were made from."""
    names = {
        n for call in parsers for arg in call.args[:1] for n in _flow(arg, patterns)
    }
    assigned = [pair for node in _scope_nodes(scope) for pair in _assignments(node)]
    changed = True
    while changed:
        changed = False
        for targets, value in assigned:
            if targets & names and not _flow(value, patterns) <= names:
                names |= _flow(value, patterns)
                changed = True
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
    calls = [n for n in _scope_nodes(site.scope) if isinstance(n, ast.Call)]
    parsers = [call for call in calls if _is_parser_call(call)]
    if not parsers:
        return None, None
    patterns = _fence_patterns(site.module)
    reply = _reply_names(parsers, site.scope, patterns)
    for node in calls:
        handling = _fence_handling(node, patterns, reply)
        if handling:
            return handling, f"{site.file}:{node.lineno}"
    return "raw_json", f"{site.file}:{parsers[0].lineno}"


# --- mapping --------------------------------------------------------------


def _field_call(value: ast.expr | None) -> ast.Call | None:
    if isinstance(value, ast.Call) and _base_name(value.func) in {"Field", "field"}:
        return value
    return None


def _has_default(value: ast.expr | None) -> bool:
    if value is None or _constant(value) is Ellipsis:
        return False
    call = _field_call(value)
    if call is None:
        return True
    options = _keywords(call)
    if "default_factory" in options:
        return True
    if "default" in options:
        return _constant(options["default"]) is not Ellipsis
    return bool(call.args) and _constant(call.args[0]) is not Ellipsis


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


def _is_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _bound(node: ast.expr | None) -> Any:
    """A limit's value; `-5` is a minus applied to a constant, not a constant."""
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        value = _constant(node.operand)
        return -value if _is_number(value) else None
    return _constant(node)


def _apply_bounds(
    schema: dict[str, Any], options: dict[str, ast.expr], notes: list[str]
) -> None:
    kind = schema.get("type")
    handled: set[str] = set()
    for key, target in (("ge", "minimum"), ("le", "maximum")):
        bound = _bound(options.get(key))
        if key in options and _is_number(bound) and kind in {"integer", "number"}:
            round_ = (
                (math.ceil if key == "ge" else math.floor)
                if kind == "integer"
                else None
            )
            schema[target] = round_(bound) if round_ else bound
            handled.add(key)
    for key, target in (("gt", "minimum"), ("lt", "maximum")):
        bound = _bound(options.get(key))
        if key in options and _is_number(bound) and kind == "integer":
            schema[target] = (
                math.floor(bound) + 1 if key == "gt" else math.ceil(bound) - 1
            )
            handled.add(key)
    for key, target in (("min_length", "minItems"), ("max_length", "maxItems")):
        bound = _bound(options.get(key))
        if key in options and kind == "array" and type(bound) is int:
            schema[target] = bound
            handled.add(key)
    for key in options:
        if key not in handled and key not in _HARMLESS_OPTIONS:
            name = "an unpacked option" if key == "**" else key
            notes.append(f"{name} is not enforced; the rule is weaker than the code")


def _literal_values(node: ast.expr) -> list[Any] | None:
    items = node.slice.elts if isinstance(node.slice, ast.Tuple) else [node.slice]  # type: ignore[attr-defined]
    values = [_constant(item) for item in items]
    if any(not isinstance(item, ast.Constant) or item.value is None for item in items):
        return None
    return values


def _enum_schema(values: list[Any]) -> dict[str, Any] | None:
    if values and all(isinstance(item, str) for item in values):
        return {"type": "string", "enum": values}
    if values and all(type(item) is int for item in values):
        return {"type": "integer", "enum": values}
    return None


def _annotation(
    node: ast.expr, file: str, ctx: _Context, path: str, options: dict[str, ast.expr]
) -> _Mapped:
    mapped = _map(node, file, ctx, path)
    if mapped.schema is not None and options:
        _apply_bounds(mapped.schema, options, mapped.notes)
    return mapped


def _map(node: ast.expr, file: str, ctx: _Context, path: str) -> _Mapped:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        text = node.value
        try:
            node = ast.parse(text, mode="eval").body
        except SyntaxError:
            return _unmapped(ctx, file, node, text)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return _union([node.left, node.right], file, ctx, path, node)
    if isinstance(node, ast.Name | ast.Attribute):
        return _named(dotted_name(node, plain=True), file, ctx, path, node)
    if isinstance(node, ast.Subscript):
        return _subscript(node, file, ctx, path)
    return _unmapped(ctx, file, node, ast.unparse(node))


def _unmapped(
    ctx: _Context, file: str, node: ast.AST, construct: str, reason: str = ""
) -> _Mapped:
    ctx.skip(
        file,
        node,
        construct[:80],
        reason or "this annotation has no equivalent in the output-schema subset",
    )
    return _Mapped(None)


def _named(
    reference: str, file: str, ctx: _Context, path: str, node: ast.AST
) -> _Mapped:
    name = reference.rpartition(".")[2]
    if name in _SCALARS:
        return _Mapped({"type": _SCALARS[name]})
    if name in _LISTS | _TUPLES:
        return _Mapped({"type": "array"})
    if name in _DICTS:
        return _Mapped({"type": "object"}, notes=["dict values are not constrained"])
    target = _model(ctx.index, reference, file, ctx.at)
    if target is not None:
        return _class_schema(target, ctx, path)
    reason = ""
    prefix = reference.rpartition(".")[0]
    if reference.partition(".")[0] in ctx.index.imports.get(file, {}):
        reason = _NOT_FOUND
    elif prefix and _lookup(ctx.index, prefix, file, ctx.at) is not None:
        reason = "no class of this name was found in its outer class"
    return _unmapped(ctx, file, node, reference or ast.unparse(node), reason)


def _union(
    parts: list[ast.expr], file: str, ctx: _Context, path: str, node: ast.AST
) -> _Mapped:
    return _unmapped(
        ctx,
        file,
        node,
        ast.unparse(node),
        "null is accepted here and the subset has no null type"
        if any(is_none(item) for item in parts)
        and len([i for i in parts if not is_none(i)]) == 1
        else "a Union has no equivalent in the subset",
    )


def _subscript(node: ast.Subscript, file: str, ctx: _Context, path: str) -> _Mapped:
    head = _base_name(node.value)
    inner = node.slice.elts if isinstance(node.slice, ast.Tuple) else [node.slice]
    if not inner:
        return _unmapped(
            ctx, file, node, ast.unparse(node), "an empty subscript names no type"
        )
    if head == "Literal":
        values = _literal_values(node)
        schema = _enum_schema(values) if values is not None else None
        if schema is None:
            return _unmapped(ctx, file, node, ast.unparse(node), "mixed Literal values")
        return _Mapped(schema)
    if head == "Optional":
        return _union([inner[0], ast.Constant(None)], file, ctx, path, node)
    if head == "Union":
        return _union(list(inner), file, ctx, path, node)
    if head in {"Annotated", "Required", "NotRequired"}:
        mapped = _map(inner[0], file, ctx, path)
        for extra in inner[1:]:
            call = _field_call(extra)
            if call is not None and mapped.schema is not None:
                _apply_bounds(mapped.schema, _keywords(call), mapped.notes)
            elif call is None:
                construct = ast.unparse(extra)
                ctx.skip(
                    file,
                    extra,
                    construct[:80],
                    "annotation metadata cannot be expressed in the output-schema subset",
                )
                mapped.notes.append(f"{construct[:80]} is not enforced")
        return mapped
    if head in _TUPLES:
        if not (len(inner) == 2 and _constant(inner[1]) is Ellipsis):
            return _unmapped(
                ctx,
                file,
                node,
                ast.unparse(node),
                "a fixed-length tuple has no equivalent",
            )
        head = "list"
    if head in _LISTS | {"list"}:
        items = _map(inner[0], file, ctx, f"{path}[]")
        if items.schema is None:
            return _Mapped({"type": "array"}, notes=["item type not inferred"])
        return _Mapped({"type": "array", "items": items.schema}, notes=items.notes)
    if head in _DICTS:
        return _Mapped({"type": "object"}, notes=["dict values are not constrained"])
    return _unmapped(ctx, file, node, ast.unparse(node))


def _class_schema(cls: _Class, ctx: _Context, path: str) -> _Mapped:
    if id(cls) in ctx.stack:
        return _unmapped(ctx, cls.file, cls.node, cls.name, "recursive model")
    ctx.stack.append(id(cls))
    try:
        if cls.kind == "enum":
            return _enum_class(cls, ctx)
        return _Mapped(_object_schema(cls, ctx, path))
    finally:
        ctx.stack.pop()


def _enum_class(cls: _Class, ctx: _Context) -> _Mapped:
    values = [
        _constant(item.value)
        for item in cls.node.body
        if isinstance(item, ast.Assign) and isinstance(item.value, ast.Constant)
    ]
    members = [item for item in cls.node.body if isinstance(item, ast.Assign)]
    schema = _enum_schema(values) if len(values) == len(members) else None
    if schema is None:
        return _unmapped(
            ctx, cls.file, cls.node, cls.name, "enum values are not literals"
        )
    return _Mapped(schema)


def _bases(cls: _Class, ctx: _Context) -> list[_Class]:
    """The direct bases that are models and were read, as written."""
    found = ((base, _base(ctx.index, cls, base)) for base in cls.node.bases)
    return [
        parent
        for base, parent in found
        if parent is not None
        and parent.kind
        and not _order_decides(ctx.index, cls, base, parent)
    ]


def _walk(
    cls: _Class, parents: Callable[[_Class], Iterable[_Class | None]]
) -> tuple[list[_Class], list[_Class]]:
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


def _ancestors(cls: _Class, ctx: _Context) -> list[_Class]:
    """`cls` after every model it inherits from, each once."""
    return _walk(cls, lambda item: _bases(item, ctx))[1]


def _lineage(cls: _Class, ctx: _Context) -> list[_Class]:
    """`cls` and every class it inherits from that was read, plain ones too."""
    return _walk(cls, lambda i: (_base(ctx.index, i, b) for b in i.node.bases))[0]


def _annotated_types(cls: _Class) -> dict[str, str]:
    """The fields the class body annotates, each with its type as written."""
    fields: _Fields = {}
    _own_fields(cls, fields)
    return {name: ast.dump(item.annotation) for name, (_, item) in fields.items()}


def _class_attributes(cls: _Class) -> set[str]:
    """Names the class body gives a value to, `field()` without one aside."""
    found: set[str] = set()
    for item in cls.node.body:
        if isinstance(item, ast.Assign):
            found.update(t.id for t in item.targets if isinstance(t, ast.Name))
        elif isinstance(item, ast.AnnAssign) and item.value is not None:
            value = item.value
            if not (
                isinstance(value, ast.Call)
                and _base_name(value.func) == "field"
                and "default" not in _keywords(value)
            ):
                found |= _names(item.target)
        elif isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            found.add(item.name)
    return found


def _note_unknown_bases(
    cls: _Class, ctx: _Context, fields: _Fields, defaulted: set[str]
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
            parent = _base(ctx.index, entry, base)
            if parent is None:
                if reference.rpartition(".")[2] in _FIELDLESS_BASES:
                    continue
                reason = "this base was not found in the files read, so its fields are unknown"
            elif _order_decides(ctx.index, entry, base, parent):
                reason = (
                    "which declaration is imported depends on which file runs first"
                )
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
    if isinstance(value, ast.Call) and _base_name(value.func) in _CONFIG_CALLS:
        options = _keywords(value)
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
        if _base_name(base) != "object":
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
    return _constant(node) == "forbid" or _base_name(node) == "forbid"


def _annotated_fields(annotation: ast.expr) -> list[ast.Call]:
    """The `Field(...)` calls inside an `Annotated[...]` annotation."""
    if not (
        isinstance(annotation, ast.Subscript)
        and _base_name(annotation.value) == "Annotated"
        and isinstance(annotation.slice, ast.Tuple)
    ):
        return []
    calls = (_field_call(extra) for extra in annotation.slice.elts[1:])
    return [call for call in calls if call is not None]


def _field_options(item: ast.AnnAssign) -> dict[str, ast.expr]:
    """Field options from the assigned `Field(...)` and from `Annotated` metadata."""
    options: dict[str, ast.expr] = {}
    for call in _annotated_fields(item.annotation):
        options.update(_keywords(call))
    assigned = _field_call(item.value)
    if assigned is not None:
        options.update(_keywords(assigned))
    return options


def _field_key(
    options: dict[str, ast.expr], name: str, generated: bool, by_name: str
) -> tuple[str | None, str]:
    """The JSON key a field is read from, or None with the construct that hides it."""
    for option in ("validation_alias", "alias"):
        if option in options:
            value = _constant(options[option])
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
        if option in config and _constant(config[option]) is not False:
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
    if kind == "dataclass" and init is not None and _constant(init) is not True:
        return f"init={ast.unparse(init)}", "the constructor does not take this field"
    return "", ""


def _field_has_default(item: ast.AnnAssign) -> bool:
    return _has_default(item.value) or any(
        _has_default(call) for call in _annotated_fields(item.annotation)
    )


def _own_fields(cls: _Class, fields: _Fields) -> None:
    """Apply the fields the class declares itself over the inherited ones."""
    if cls.kind == "dataclass" and _own_kind(cls.node) != "dataclass":
        return  # without the decorator, Python makes no field of them
    for item in cls.node.body:
        if not isinstance(item, ast.AnnAssign) or not isinstance(item.target, ast.Name):
            continue
        name = item.target.id
        if name.startswith("_") or name == "model_config":
            continue
        if "ClassVar" in ast.dump(item.annotation):
            fields.pop(name, None)
        else:
            fields[name] = (cls, item)


def _inherited(cls: _Class, ctx: _Context) -> tuple[_Options, _Fields]:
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


def _object_schema(cls: _Class, ctx: _Context, path: str) -> dict[str, Any]:
    properties: dict[str, Any] = {}
    required: list[str] = []
    complete = True
    config, fields = _inherited(cls, ctx)
    forbid = "extra" in config and _is_forbid(config["extra"])
    generated = "alias_generator" in config
    noted: set[str] = set()  # reasons that hold for every field, listed once
    for entry in _ancestors(cls, ctx):
        _note_validators(entry, ctx)
    fields = dict(fields)
    defaulted: set[str] = set()
    if _note_unknown_bases(cls, ctx, fields, defaulted):
        complete = False
    if cls.kind == "dataclass":
        # A field declared again without a default still finds the base's.
        for base in _lineage(cls, ctx)[1:]:
            defaulted |= _class_attributes(base)
    for name, (entry, item) in fields.items():
        declared = _field_options(item)
        key = None
        hidden, reason = _unreadable(cls.kind, config, declared)
        if not hidden:
            key, hidden = _field_key(declared, name, generated, _by_name_option(config))
            reason = (
                "the key this field is read from is not one name that can be stated"
            )
        if key is None:
            complete = False
            if hidden not in noted:
                ctx.skip(entry.file, item, hidden[:80], reason)
                if hidden == "alias_generator" or reason.startswith("the model config"):
                    noted.add(hidden)
            continue
        call = _field_call(item.value)
        options = _keywords(call) if call is not None else {}
        ctx.at = _At((*entry.outer, entry.node), item.lineno)
        mapped = _annotation(item.annotation, entry.file, ctx, f"{path}.{key}", options)
        if mapped.schema is None:
            complete = False
            continue
        wrapper = _base_name(item.annotation)
        if entry.kind == "typeddict":
            keywords = {kw.arg: kw.value for kw in entry.node.keywords}
            total = _constant(keywords.get("total")) is not False
            is_required = wrapper != "NotRequired" and (total or wrapper == "Required")
        else:
            is_required = not _field_has_default(item)
        # A dataclass's own field() hides the class attribute of a base.
        hides = cls.kind == "dataclass" and call is not None
        if is_required and name in defaulted and not hides:
            is_required = False
            mapped.notes.append("a base may give it a default")
        properties[key] = mapped.schema
        if is_required and key not in required:
            required.append(key)
        if not is_required and key in required:
            required.remove(key)
        ctx.rule(
            f"{path}.{key}",
            {"schema": mapped.schema, "required": is_required},
            "partial" if mapped.notes else "inferred",
            entry.file,
            item,
            "; ".join(dict.fromkeys(mapped.notes)),
        )
    schema: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    if forbid and complete:
        schema["additionalProperties"] = False
        ctx.rule(
            path or "$",
            {"additionalProperties": False},
            "inferred",
            cls.file,
            cls.node,
            "",
        )
    elif forbid:
        ctx.rule(
            path or "$",
            {"additionalProperties": False},
            "partial",
            cls.file,
            cls.node,
            "extra fields are forbidden, but a field was not inferred, so extra keys are not rejected",
        )
    return schema


def _note_validators(cls: _Class, ctx: _Context) -> None:
    for item in cls.node.body:
        if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        names = {_decorator_name(deco) for deco in item.decorator_list}
        marker = sorted(names & _VALIDATOR_DECORATORS)
        if marker or item.name == "__get_validators__":
            ctx.skip(
                cls.file,
                item,
                marker[0] if marker else item.name,
                "validator logic cannot be expressed in the output-schema subset",
            )


# --- fixtures -------------------------------------------------------------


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
        count = max(schema.get("minItems", 0), 1 if "items" in schema else 0)
        count = min(count, schema.get("maxItems", count))
        item = _synth(schema["items"]) if "items" in schema else "example"
        return [item for _ in range(count)]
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


def _property_names(schema: dict[str, Any]) -> set[str]:
    target = schema.get("items", schema) if schema["type"] == "array" else schema
    return set(target.get("properties", {}))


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
            skipped.append({"path": name, "reason": "looks like it holds a secret"})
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
    target = schema.get("items", schema) if schema["type"] == "array" else schema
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
    target = schema.get("items", schema) if schema["type"] == "array" else schema
    found: list[tuple[str, Any]] = []
    holder = _first_object(sample)
    if holder is not None and target.get("required"):
        key = target["required"][0]
        broken = json.loads(_text(sample))
        _first_object(broken).pop(key, None)  # type: ignore[union-attr]
        found.append((f"missing required key {key}", broken))
    slot = _enum_slot(sample, schema)
    if slot is not None:
        broken = json.loads(_text(sample))
        _, key = slot
        enum = target["properties"][key]["enum"]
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

_SCHEMA_KEYWORDS = {
    "type",
    "properties",
    "required",
    "items",
    "minItems",
    "maxItems",
    "enum",
    "additionalProperties",
    "minimum",
    "maximum",
}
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


def _enum_type(values: Any) -> str | None:
    if not isinstance(values, list) or not values:
        return None
    if all(isinstance(item, str) for item in values):
        return "string"
    return "integer" if all(type(item) is int for item in values) else None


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
        self.not_inferred.append(
            {"source": self._source(path), "construct": construct, "reason": reason}
        )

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
            if key not in _SCHEMA_KEYWORDS and key not in _SCHEMA_ANNOTATIONS:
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
            if _is_number(value[key]):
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
        self.rules.append(
            {
                "path": shown,
                "value": detail,
                "status": "partial" if notes else "inferred",
                "source": self._source(path),
                "note": "; ".join(notes),
            }
        )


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
                skipped.append(
                    {
                        "path": (Path(current) / name).relative_to(root).as_posix(),
                        "reason": "is a symlink",
                    }
                )
        for name in [*dirs, *files]:
            if name.startswith("."):
                skipped.append(
                    {
                        "path": (Path(current) / name).relative_to(root).as_posix(),
                        "reason": "hidden",
                    }
                )
        dirs[:] = sorted(name for name in dirs if not name.startswith("."))
        found += [Path(current) / name for name in files if not name.startswith(".")]
        if len(found) > MAX_FILES:
            skipped.append(
                {
                    "path": ".",
                    "reason": f"more than {MAX_FILES} files; the rest were not read",
                }
            )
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
            recorded.skipped.append({"path": name, "reason": "is a symlink"})
            continue
        if not file.is_file():
            continue
        if file.stat().st_size > MAX_FILE_BYTES:
            recorded.skipped.append(
                {"path": name, "reason": "larger than the 1 MiB file cap"}
            )
            continue
        try:
            text = file.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            recorded.skipped.append({"path": name, "reason": "not valid UTF-8"})
            continue
        pieces = _response_pieces(file, text)
        if not pieces:
            recorded.skipped.append({"path": name, "reason": "empty"})
        for number, piece in pieces:
            source = f"{name}:{number}"
            if redact_secrets(piece) != piece:
                recorded.skipped.append(
                    {"path": source, "reason": "looks like it holds a secret"}
                )
            elif len(recorded.items) >= MAX_RESPONSES:
                recorded.skipped.append(
                    {
                        "path": name,
                        "reason": f"more than {MAX_RESPONSES} responses; the rest were not read",
                    }
                )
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


def _candidate(cls: _Class, shape: str, sites: list[_Site]) -> dict[str, Any]:
    return {
        "file": cls.file,
        "line": cls.node.lineno,
        "name": cls.name,
        "kind": cls.kind,
        "shape": shape,
        "call_sites": [f"{site.file}:{site.line}" for site in sites],
    }


def _candidates(
    index: _Index, sites: list[_Site]
) -> dict[tuple[str, int, str], tuple[_Class, str, list[_Site]]]:
    found: dict[tuple[str, int, str], tuple[_Class, str, list[_Site]]] = {}
    for site in sites:
        cls = _model(index, site.name, site.file, site.at)
        if cls is None:
            continue
        key = (cls.file, cls.node.lineno, site.shape)
        found.setdefault(key, (cls, site.shape, []))[2].append(site)
    return found


def _explicit(
    target: str,
    index: _Index,
    files: set[str],
    sites: list[_Site],
) -> list[tuple[_Class, str, list[_Site]]]:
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
    chosen: list[tuple[_Class, str, list[_Site]]] = []
    for cls in sorted(options, key=lambda c: c.node.lineno):
        own = [
            site
            for site in sites
            if _model(index, site.name, site.file, site.at) is cls
        ]
        for shape in sorted({site.shape for site in own}) or ["object"]:
            chosen.append((cls, shape, [s for s in own if s.shape == shape]))
    return chosen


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


def _not_selected(chosen: list[tuple[_Class, str, list[_Site]]]) -> str:
    if not chosen:
        return (
            "No LLM call site with a known model was found; "
            "name the model with --target FILE:NAME."
        )
    if len({id(cls) for cls, _, _ in chosen}) == 1:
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
    index = _index_classes(reader.python, reader.root)
    sites = _sites(reader, index)
    if target:
        chosen = _explicit(target, index, set(reader.python), sites)
    else:
        chosen = list(_candidates(index, sites).values())
    listed = [_candidate(cls, shape, found) for cls, shape, found in chosen]
    report = _empty_report(reader, listed)
    if len(chosen) != 1:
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
    index: _Index,
    cls: _Class,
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
    if schema is None or (cls.kind != "enum" and not schema.get("properties")):
        report["todo"] = ["No field of the model could be inferred; see not_inferred."]
        return report
    if shape == "list":
        schema = {"type": "array", "items": schema}
    sites = found
    consumer, source = next(
        ((value, src) for value, src in map(_consumer, sites) if value), (None, None)
    )
    validation: dict[str, Any] = {"json_schema": schema}
    if consumer is not None:
        validation["consumer"] = consumer
        if consumer != "raw_json":
            validation["allow_fenced_json"] = True
    report["consumer"] = {"value": consumer, "source": source}
    anchor = sites[0] if sites else None
    fallback = (
        f"{anchor.file}:{anchor.line}" if anchor else f"{cls.file}:{cls.node.lineno}"
    )
    ctx.rules.append(
        {
            "path": "validation.consumer",
            "value": consumer,
            "status": "inferred" if consumer else "partial",
            "source": source or fallback,
            "note": ""
            if consumer
            else "no response parser was found at the call site, so none is declared",
        }
    )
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
    mapper.rules.append(
        {
            "path": "validation.consumer",
            "value": None,
            "status": "partial",
            "source": f"{file}:1",
            "note": "a schema file has no call site, so no response parser is declared",
        }
    )
    _finish(report, reader, {"json_schema": schema}, name, recorded, exclude=file)
    return report


def _finish(
    report: dict[str, Any],
    reader: _Reader,
    validation: dict[str, Any],
    name: str,
    recorded: _Responses,
    exclude: str | None = None,
) -> None:
    schema = validation["json_schema"]
    try:
        validate_output_schema(schema, "validation.json_schema")
    except ValueError as exc:
        report["todo"] = [f"The drafted schema was refused by the validator: {exc}"]
        return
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
    fixtures = [
        {"name": item["name"], "response": item["response"], "expect": expect}
        for group, expect in ((passes, "pass"), (fails, "fail"))
        for item in group
    ]
    slug = (
        "".join(ch if ch.isalnum() else "-" for ch in name.casefold()).strip("-")
        or "model"
    )
    config = {
        "name": f"{slug}-contract-draft",
        "prompts": [
            {
                "name": slug,
                "prompt": _PLACEHOLDER_PROMPT,
                "validation": validation,
                "validation_fixtures": fixtures,
            }
        ],
        "models": [
            {
                "name": "local-mock",
                "provider": "mock",
                "model": "local",
                "response": passes[0]["response"],
            }
        ],
        "repetitions": 1,
        "warmups": 0,
        "max_requests": 2,
        "request": {"max_output_tokens": 512, "retry": {"max_attempts": 1}},
    }
    try:
        validate_config_validations(config)
        proven = check_contract(config)["ok"]
    except ValueError as exc:
        report["todo"] = [f"The drafted config was refused by the validator: {exc}"]
        return
    if not proven:
        report["todo"] = [
            (
                "The drafted fixtures do not match the drafted validator; "
                "the draft was dropped. Name a simpler model with --target."
            )
        ]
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
        for group, expect in ((passes, "pass"), (fails, "fail"))
        for item in group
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
