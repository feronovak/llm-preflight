"""Module constants that a call reads and another scanned file changes."""

from __future__ import annotations

import ast
import re
from collections.abc import Callable, Iterator
from collections.abc import Set as AbstractSet
from pathlib import Path, PurePath

from .calls import Call, Outside, item_read, only_sends
from .python import called_name, dotted_name, keyword_value, literal_text, parse_python


def _use_of_imported(parents: dict[ast.AST, ast.AST], node: ast.expr) -> str | None:
    """What another file's use of a value may do to it.

    None when it cannot change it, `read` when it keeps an item of it, else
    `held`.
    """
    if only_sends(parents, node):
        return None
    parent = parents[node]
    looped = isinstance(parent, ast.For | ast.AsyncFor | ast.comprehension)
    # mypy does not narrow through `looped`.
    if looped and node is parent.iter:  # type: ignore[attr-defined]
        return "read"
    item = item_read(parents, node)
    if item is None:
        return "held"
    while (inner := item_read(parents, item)) is not None:
        item = inner
    return None if only_sends(parents, item) else "read"


# A module's dotted name, in parts.
Module = tuple[str, ...]
# No module path is this deep, and reading every level of a longer chain would
# take time with the square of its length.
_DEEPEST = 32
_ATTRIBUTE_WRITERS = frozenset(
    {"delattr", "setattr", "builtins.delattr", "builtins.setattr"}
)


class _Imports:
    """Which dotted names the expressions of a file can stand for.

    `file` is the file's own dotted name, `root` that of the scanned directory.
    """

    def __init__(self, tree: ast.Module, file: Module, root: str) -> None:
        self.names: dict[str, set[Module]] = {}
        self.stars: set[Module] = set()
        self.looks_up = False  # a module is looked up by its name
        self.spelled: set[str] = set(file[:-1])  # a relative import's package
        assigned: list[ast.Assign | ast.AnnAssign | ast.NamedExpr] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                self._import(node)
            elif isinstance(node, ast.ImportFrom):
                package = (file[: -node.level] or (root,)) if node.level else ()
                self._import_from(node, package)
            elif isinstance(node, ast.Assign | ast.AnnAssign | ast.NamedExpr):
                assigned.append(node)
            elif _looks_up_a_module(node):
                self.looks_up = True
        self._follow(assigned)

    def _add(self, name: str, module: Module) -> None:
        self.names.setdefault(name, set()).add(module)

    def _import(self, node: ast.Import) -> None:
        for item in node.names:
            parts = tuple(item.name.split("."))
            self.spelled.update(parts)
            # `import a.b` binds `a` only.
            self._add(item.asname or parts[0], parts if item.asname else parts[:1])

    def _import_from(self, node: ast.ImportFrom, package: Module) -> None:
        base = package + (tuple(node.module.split(".")) if node.module else ())
        self.spelled.update(base)
        for item in node.names:
            if item.name == "*":
                self.stars.add(base)
            else:
                self.spelled.add(item.name)
                self._add(item.asname or item.name, (*base, item.name))

    def _follow(
        self, assigned: list[ast.Assign | ast.AnnAssign | ast.NamedExpr]
    ) -> None:
        """A second name for a module: one hop, from the imports alone, so a
        chain of names cannot grow the sets."""
        found = [
            (node, self.of(node.value)) for node in assigned if node.value is not None
        ]
        for node, modules in found:
            for target in (
                node.targets if isinstance(node, ast.Assign) else [node.target]
            ):
                if isinstance(target, ast.Name):
                    for module in modules:
                        self._add(target.id, module)

    def reach(self, stems: AbstractSet[str]) -> bool:
        """Whether an import, or a module looked up by name, can be one of these."""
        return self.looks_up or not stems.isdisjoint(self.spelled)

    def of(self, node: ast.expr) -> set[Module]:
        after: list[str] = []
        while isinstance(node, ast.Attribute):
            if len(after) == _DEEPEST:
                return set()
            after.append(node.attr)
            node = node.value
        roots: set[Module] = set()
        if isinstance(node, ast.Name):
            roots = self.names.get(node.id) or {(*m, node.id) for m in self.stars}
        elif isinstance(node, ast.Call) and called_name(node) == "import_module":
            roots = _imported_module(node)
        elif (
            isinstance(node, ast.Subscript) and dotted_name(node.value) == "sys.modules"
        ):
            roots = _module_named(literal_text(node.slice))
        return {(*root, *reversed(after)) for root in roots}


def _looks_up_a_module(node: ast.AST) -> bool:
    if isinstance(node, ast.Call):
        return called_name(node) == "import_module"
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "modules"
        and isinstance(node.value, ast.Name)
        and node.value.id == "sys"
    )


def _module_named(name: str) -> set[Module]:
    return {tuple(name.split("."))} if name else set()


def _imported_module(call: ast.Call) -> set[Module]:
    """What `import_module` is asked for. A relative name starts at its package
    argument; without a literal one, an empty first part marks the rest."""
    name = literal_text(call.args[0]) if call.args else ""
    rest = name.lstrip(".")
    above = len(name) - len(rest) - 1
    if above < 0:
        return _module_named(name)
    argument = call.args[1] if len(call.args) > 1 else keyword_value(call, "package")
    package = literal_text(argument) if argument else ""
    base = tuple(package.split(".")) if package else ("",)
    if package:
        base = base[: max(len(base) - above, 0)]
    return {base + module for module in _module_named(rest)}


def outside_changes(
    text: str, file: Module, root: str, stems: AbstractSet[str]
) -> Iterator[tuple[Module, str, str]]:
    """What a file may change in the modules whose last name is in `stems`.

    Yields the module, the name (`*` for one built at run time) and the field of
    `Outside` it belongs to.
    """
    tree = parse_python(text)
    if tree is None:
        return
    imports = _Imports(tree, file, root)
    if not imports.reach(stems):
        return
    parents = {
        child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)
    }
    for node, parent in parents.items():
        if isinstance(node, ast.Call):
            if dotted_name(node.func) in _ATTRIBUTE_WRITERS and len(node.args) > 1:
                name = literal_text(node.args[1]) or "*"
                modules = imports.of(node.args[0])
                yield from ((module, name, "rebound") for module in modules)
        elif isinstance(node, ast.Attribute | ast.Name):
            kind: str | None = "rebound"
            if isinstance(node.ctx, ast.Load):
                kind = _use_of_imported(parents, node)
            elif isinstance(node, ast.Name):
                if not isinstance(parent, ast.AugAssign):
                    continue  # this file's own name
                kind = "held"  # `+=` changes an imported list in place
            if kind is None:
                continue
            for dotted in imports.of(node):
                # A module that is only the empty marker names nothing.
                if any(dotted[:-1]):
                    yield dotted[:-1], dotted[-1], kind


def read_again(file: Path) -> str | None:
    """The text of a file the scan has read; None if it is gone since."""
    try:
        return file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def changed_outside(
    calls: list[Call], sources: dict[str, Path], root: str
) -> dict[str, Outside]:
    """By path, the module constants of `calls` that a scanned file changes.

    `sources` are the scanned Python files, and `root` the scanned directory's name.
    Their texts are read again here: keeping them all would take the memory of
    the whole project.
    """
    wanted: dict[str, set[str]] = {}
    for call in calls:
        if call.scope.constants:
            wanted.setdefault(call.path, set()).update(call.scope.constants)
    if not wanted:
        return {}
    modules = {path: _module(path, root) for path in sources}
    by_name: dict[str, list[str]] = {}
    for path, module in modules.items():
        by_name.setdefault(module[-1], []).append(path)
    spelled = [_spells(path, modules[path], names) for path, names in wanted.items()]
    stems = {modules[path][-1] for path in wanted}
    known = set(modules.values()) - {(root,)}  # the scanned directory itself
    found: dict[str, dict[str, set[str]]] = {}
    for path, file in sources.items():
        text = read_again(file)
        if text is None or not any(spells(text) for spells in spelled):
            continue
        init = ("__init__",) if _is_package(path) else ()
        changes = set(outside_changes(text, modules[path] + init, root, stems))
        for module, name, kind in changes:
            for target in _named(module, path, modules, by_name, known):
                if target in wanted and name in wanted[target] | {"*"}:
                    found.setdefault(target, {}).setdefault(kind, set()).add(name)
    return {
        path: Outside(**{kind: frozenset(names) for kind, names in kinds.items()})
        for path, kinds in found.items()
    }


def _is_package(path: str) -> bool:
    return PurePath(path).stem == "__init__"


def _module(path: str, root: str) -> Module:
    """A file's dotted name below the scanned root; a package is its directory."""
    file = PurePath(path)
    parts = (*file.parent.parts, file.stem)  # `with_suffix` rejects `..py`
    return (parts[:-1] if _is_package(path) else parts) or (root,)


def _spells(path: str, module: Module, names: set[str]) -> Callable[[str], bool]:
    """Whether a text can name the module and one of its constants at all.

    A cheap test that spares parsing every file a second time.
    """
    words = sorted({*names, "setattr", "delattr"})
    constant = re.compile(rf"\b(?:{'|'.join(map(re.escape, words))})\b")

    def changes(text: str) -> bool:
        return any(w in text for w in words) and bool(constant.search(text))

    if _is_package(path):  # `from . import NAME` does not spell the package
        return changes
    last = module[-1]
    stem = re.compile(rf"\b{re.escape(last)}\b")
    # The plain search first: it is far cheaper over many files.
    return lambda text: last in text and bool(stem.search(text)) and changes(text)


def _named(
    module: Module,
    importer: str,
    modules: dict[str, Module],
    by_name: dict[str, list[str]],
    known: set[Module],
) -> list[str]:
    """The files an import in `importer` can mean.

    A module beside the importer comes first, with any of the same name in a
    directory above it: which one is meant depends on where Python is started.
    Then every file whose path ends in the whole name. Last, a file whose whole
    path ends the name, as with `app.py` scanned inside `pkg`, unless the part
    before it is a scanned module, which then holds the name itself.
    """
    here: Module | None = PurePath(importer).parent.parts
    if not module[0]:  # relative to a package named at run time
        module, here = module[1:], None
    paths = by_name.get(module[-1], [])
    if here is not None and any(modules[p] == here + module for p in paths):
        above = {here[:depth] + module for depth in range(len(here) + 1)}
        return [p for p in paths if modules[p] in above]
    if fits := [p for p in paths if modules[p][-len(module) :] == module]:
        return fits
    for size in range(len(module) - 1, 0, -1):
        if fits := [p for p in paths if modules[p] == module[-size:]]:
            before = module[:-size]
            holds = before in known or (here is not None and here + before in known)
            return [] if holds else fits
    return []
