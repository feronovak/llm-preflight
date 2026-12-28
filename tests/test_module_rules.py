"""Rules about the package source: module imports and suppression comments."""

from __future__ import annotations

import ast
import io
import re
import tokenize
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
SUPPRESSION = re.compile(
    r"\b(?:noqa\b(?::\s*[A-Z]+\d+(?:,\s*[A-Z]+\d+)*)?"
    r"|type: ignore\b(?:\[[^\]]*\])?"
    r"|nosec\b(?:\s+B\d+(?:,\s*B\d+)*)?"
    r"|pragma: allowlist(?:\s+secret)?)"
)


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
        if (used in (cli, commands) or used.startswith(f"{commands}."))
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


def _unexplained(source: str) -> list[int]:
    """The lines with a suppression comment that has no reason beside or above.

    Suppressed lines that follow each other may share the comment above them.
    """
    comments = {
        token.start[0]: token.string
        for token in tokenize.generate_tokens(io.StringIO(source).readline)
        if token.type == tokenize.COMMENT
    }
    suppressed = {n for n, text in comments.items() if SUPPRESSION.search(text)}
    lines = source.splitlines()

    def explained(number: int) -> bool:
        if SUPPRESSION.sub("", comments[number]).strip(" #-:"):
            return True
        above = number - 1
        while above in suppressed:
            above -= 1
        return above in comments and lines[above - 1].lstrip().startswith("#")

    return sorted(number for number in suppressed if not explained(number))


def test_every_suppression_has_a_reason():
    found = [
        f"{path.relative_to(ROOT).as_posix()}:{number}"
        for module, path in SOURCES.items()
        if module.split(".")[0] == PACKAGE
        for number in _unexplained(path.read_text(encoding="utf-8"))
    ]

    assert found == []


def test_the_suppression_rule_sees_a_missing_reason():
    source = (
        "a = 1  # noqa: E501\n"
        "b = 2  # type: ignore[index]  # why\n"
        "c = 3  # nosec B105 - why\n"
        "# why\n"
        "d = 4  # type: ignore\n"
        "e = 5  # pragma: allowlist secret\n"
        "f = 6\n"
        "g = 7  # nosec\n"
        'h = "# noqa"  # nanoseconds\n'
    )

    assert _unexplained(source) == [1, 8]


# The clock reads that only `llm_preflight/clock.py` may make.
CLOCK_READS = {"datetime.now", "datetime.utcnow", "datetime.today", "date.today"}


def _clock_reads(source: str) -> list[int]:
    """The lines that read the wall clock, however `datetime` was imported."""
    tree = ast.parse(source)
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "datetime":
            aliases.update({a.asname or a.name: a.name for a in node.names})
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            owner = _dotted(node.value).removeprefix("datetime.")
            if f"{aliases.get(owner, owner)}.{node.attr}" in CLOCK_READS:
                found.append(node.lineno)
    return sorted(found)


def test_only_clock_reads_the_time():
    found = [
        f"{path.relative_to(ROOT).as_posix()}:{number}"
        for module, path in SOURCES.items()
        if module.split(".")[0] == PACKAGE and module != f"{PACKAGE}.clock"
        for number in _clock_reads(path.read_text(encoding="utf-8"))
    ]

    assert found == []


def test_the_clock_rule_sees_every_way_of_reading_the_time():
    source = (
        "import datetime\n"
        "from datetime import date, datetime as moment\n"
        "a = moment.now()\n"
        "b = date.today()\n"
        "c = datetime.datetime.utcnow()\n"
        "d = datetime.date.today()\n"
        "e = moment.fromisoformat('2026-01-01')\n"
    )

    assert _clock_reads(source) == [3, 4, 5, 6]
