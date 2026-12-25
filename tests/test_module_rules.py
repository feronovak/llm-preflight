"""Rules about which package modules may use which."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = "llm_preflight"

# Who may import the command line, beyond any command module using `common`.
ALLOWED_COMMAND_IMPORTS = {
    ("llm_preflight.__main__", "llm_preflight.cli"),
    ("llm_preflight.commands.retirement_pr", "llm_preflight.commands.migrate"),
    ("llm_preflight.commands.run", "llm_preflight.commands.catalog"),
    ("llm_preflight.commands.run", "llm_preflight.commands.init"),
}


def _module_name(path: Path) -> str:
    parts = path.relative_to(ROOT).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


SOURCES = {
    _module_name(path): path
    for folder in (PACKAGE, "scripts")
    for path in sorted((ROOT / folder).rglob("*.py"))
}


def _imported_from(node: ast.ImportFrom, module: str, is_package: bool) -> str:
    """The absolute name a `from ... import` reads, relative dots resolved."""
    if not node.level:
        return node.module or ""
    parts = module.split(".")
    base = parts[: len(parts) - node.level + is_package]
    return ".".join([*base, node.module] if node.module else base)


def _dotted(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_dotted(node.value)}.{node.attr}"
    return ""


def _uses(module: str, source: str, is_package: bool = False) -> Iterator[tuple]:
    """Every `(used module, name)` a module reaches in the package.

    A name of `""` is the import of the module itself. Command table targets
    (`"package.module:function"`) count as uses.
    """
    tree = ast.parse(source)
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            origin = _imported_from(node, module, is_package)
            for item in node.names:
                full = f"{origin}.{item.name}"
                if full in SOURCES:
                    aliases[item.asname or item.name] = full
                    yield full, ""
                else:
                    yield origin, ""
                    yield origin, item.name
        elif isinstance(node, ast.Import):
            for item in node.names:
                aliases[item.asname or item.name] = item.name
                yield item.name, ""
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            owner = aliases.get(_dotted(node.value))
            if owner:
                yield owner, node.attr
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            target, colon, name = node.value.partition(":")
            if colon and target in SOURCES:
                yield target, name


def _package_uses() -> Iterator[tuple[str, str, str]]:
    for module, path in SOURCES.items():
        source = path.read_text(encoding="utf-8")
        for used, name in _uses(module, source, path.name == "__init__.py"):
            if used.split(".")[0] == PACKAGE and used != module:
                yield module, used, name


def _is_private(name: str) -> bool:
    return name.startswith("_") and not name.startswith("__")


def test_no_private_names_between_modules():
    found = {
        f"{module} uses {used}.{name}"
        for module, used, name in _package_uses()
        if _is_private(name)
    }

    assert sorted(found) == []


def test_no_module_imports_cli_or_commands():
    cli, commands = f"{PACKAGE}.cli", f"{PACKAGE}.commands"

    def allowed(module: str, used: str) -> bool:
        if module == cli:
            return used == commands or used.startswith(f"{commands}.")
        shared = (commands, f"{commands}.common")
        if module.startswith(f"{commands}.") and used in shared:
            return True
        return (module, used) in ALLOWED_COMMAND_IMPORTS

    found = {
        f"{module} imports {used}"
        for module, used, _name in _package_uses()
        if (used == cli or used == commands or used.startswith(f"{commands}."))
        and not allowed(module, used)
    }

    assert sorted(found) == []


def test_the_rules_see_every_way_of_using_a_name():
    source = (
        "from .plan import _a\n"
        "from . import plan as planning\n"
        "import llm_preflight.compare\n"
        "def late():\n"
        "    from .commands import common\n"
        "    return planning._b, llm_preflight.compare._c, common._d\n"
        'TARGET = "llm_preflight.commands.gate:_e"\n'
    )

    uses = set(_uses("llm_preflight.sample", source))

    assert {
        ("llm_preflight.plan", "_a"),
        ("llm_preflight.plan", "_b"),
        ("llm_preflight.compare", "_c"),
        ("llm_preflight.commands.common", "_d"),
        ("llm_preflight.commands.gate", "_e"),
    } <= uses
