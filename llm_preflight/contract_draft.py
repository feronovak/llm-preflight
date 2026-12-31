"""Draft an output contract from the Python models a project already has.

The code is read with `ast` and `json` only: nothing from the target project is
imported or run. Every rule carries the file and line it came from; a shape the
output-schema subset cannot express goes to `not_inferred` and is never guessed.
"""

from __future__ import annotations

import ast
import json
import os
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import validate_config_validations
from .contracts import (
    check_contract,
    validate_output_schema,
    validation_evaluator,
)
from .draft_annotations import AnnotationContext, class_schema
from .draft_classes import (
    At,
    Call,
    Class,
    Index,
    base_name,
    call_keywords,
    calls_in,
    class_reference,
    classes_named,
    index_classes,
    kind_is_sure,
)
from .draft_fixtures import (
    MAX_CONFLICTS,
    MAX_REPO_FIXTURES,
    accepts_response,
    drop_long_lists,
    failure_fixtures,
    fixture_text,
    repository_fixtures,
    synthesize,
)
from .draft_presentation import format_report, next_commands
from .draft_rules import (
    MAX_NESTED,
    MAX_SAMPLE,
    MAX_WRITTEN,
    draft_rule,
    referenced_names,
    skipped_file,
)
from .draft_schema import SchemaMapper, has_constraints, schema_key_lines
from .redaction import redact_secrets
from .scan.files import project_files
from .scan.python import dotted_name

__all__ = [
    "MAX_CONFLICTS",
    "MAX_DEPTH",
    "MAX_FILES",
    "MAX_FILE_BYTES",
    "MAX_NESTED",
    "MAX_REPO_FIXTURES",
    "MAX_RESPONSES",
    "MAX_SAMPLE",
    "MAX_TOTAL_BYTES",
    "MAX_WRITTEN",
    "SCHEMA_VERSION",
    "build_report",
    "exit_code",
    "format_report",
    "next_commands",
    "read_responses",
    "refuse_output",
    "validate_output_schema",
    "validation_evaluator",
    "write_config",
]


SCHEMA_VERSION = 1
MAX_FILE_BYTES = 1024 * 1024
MAX_FILES = 5000
MAX_TOTAL_BYTES = 32 * 1024 * 1024
MAX_RESPONSES = 20
# Reading a tree recurses a few frames per level, so deeper code is not read.
MAX_DEPTH = 200
_READ_SUFFIXES = {".py", ".json"}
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
_PLACEHOLDER_PROMPT = "TODO: replace with the prompt your application sends"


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
        self.skipped.append(skipped_file(name, reason))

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
        func = node.func
        if (
            subject is None
            and isinstance(func, ast.Attribute)
            and func.attr in _TRANSFORMS
        ):
            subject = func.value
        if subject is not None:
            return _flow(subject, patterns)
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
        return [({n for t in node.targets for n in referenced_names(t)}, node.value)]
    if isinstance(node, (ast.AnnAssign, ast.AugAssign)) and node.value is not None:
        return [(referenced_names(node.target), node.value)]
    if isinstance(node, ast.NamedExpr):
        return [(referenced_names(node.target), node.value)]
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
                skipped.append(skipped_file(relative, "is a symlink"))
        for name in [*dirs, *files]:
            if name.startswith("."):
                relative = (Path(current) / name).relative_to(root).as_posix()
                skipped.append(skipped_file(relative, "hidden"))
        dirs[:] = sorted(name for name in dirs if not name.startswith("."))
        found += [Path(current) / name for name in files if not name.startswith(".")]
        if len(found) > MAX_FILES:
            reason = f"more than {MAX_FILES} files; the rest were not read"
            skipped.append(skipped_file(".", reason))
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
            recorded.skipped.append(skipped_file(name, "is a symlink"))
            continue
        if not file.is_file():
            continue
        if file.stat().st_size > MAX_FILE_BYTES:
            recorded.skipped.append(
                skipped_file(name, "larger than the 1 MiB file cap")
            )
            continue
        try:
            text = file.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            recorded.skipped.append(skipped_file(name, "not valid UTF-8"))
            continue
        pieces = _response_pieces(file, text)
        if not pieces:
            recorded.skipped.append(skipped_file(name, "empty"))
        for number, piece in pieces:
            source = f"{name}:{number}"
            if redact_secrets(piece) != piece:
                recorded.skipped.append(
                    skipped_file(source, "looks like it holds a secret")
                )
            elif len(recorded.items) >= MAX_RESPONSES:
                reason = f"more than {MAX_RESPONSES} responses; the rest were not read"
                recorded.skipped.append(skipped_file(name, reason))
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
        if accepts_response(item["response"], evaluator):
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
        chosen.extend(
            (cls, shape, [s for s in own if s.shape == shape])
            for shape in sorted(shapes) or ["object"]
        )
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
    inputs = _DraftInputs(reader, recorded, "target" if target else "call_site")
    return _draft(report, inputs, index, chosen[0])


@dataclass(frozen=True)
class _DraftInputs:
    reader: _Reader
    recorded: _Responses
    selected_by: str


def _draft(
    report: dict[str, Any],
    inputs: _DraftInputs,
    index: Index,
    candidate: tuple[Class, str, list[_Site]],
) -> dict[str, Any]:
    cls, shape, found = candidate
    ctx = AnnotationContext(index)
    mapped = class_schema(cls, ctx, "$")
    report["target"] = {
        "file": cls.file,
        "line": cls.node.lineno,
        "name": cls.name,
        "kind": cls.kind,
        "selected_by": inputs.selected_by,
    }
    report["not_inferred"] = ctx.not_inferred
    report["rules"] = ctx.rules
    schema = mapped.schema
    if schema is None or (
        cls.kind != "enum" and not (schema["properties"] or schema.get("required"))
    ):
        report["todo"] = ["No field of the model could be inferred; see not_inferred."]
        return report
    drop_long_lists(schema, ctx.rules)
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
    ctx.rules.append(
        draft_rule("validation.consumer", consumer, source or fallback, note)
    )
    _finish(report, inputs.reader, validation, inputs.recorded)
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
    mapper = SchemaMapper(file, schema_key_lines(text), modern)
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
    if schema is None or not has_constraints(schema):
        report["todo"] = [
            "No constraint of the schema could be inferred; see not_inferred."
        ]
        return report
    drop_long_lists(schema, mapper.rules)
    note = "a schema file has no call site, so no response parser is declared"
    mapper.rules.append(draft_rule("validation.consumer", None, f"{file}:1", note))
    _finish(report, reader, {"json_schema": schema}, recorded, exclude=file)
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
    repo_passes, repo_conflicts, skipped = repository_fixtures(
        reader.json_files, schema, evaluator, exclude
    )
    passes += repo_passes
    conflicts = (conflicts + repo_conflicts)[:MAX_CONFLICTS]
    if not passes:
        text = fixture_text(synthesize(schema))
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
    fails = failure_fixtures(
        schema, base or fixture_text(synthesize(schema)), evaluator
    )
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
    config = _draft_config(report["target"]["name"], validation, fixtures)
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


def exit_code(report: dict[str, Any]) -> int:
    return 0 if report["ok"] else 1
