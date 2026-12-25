"""Where a source file names a model, as exact text spans.

A model is found by its position: a config key with a word such as `model`,
`models` or `modelname`, a Python model argument, assignment or default, or an SDK call shape.
Elsewhere only a string with a known family prefix is reported. The audit and
the retirement fix read the same spans, so what is edited is what is reported.
Nothing here imports or runs the scanned code.
"""

from __future__ import annotations

import ast
import re
import warnings
from bisect import bisect_left, bisect_right
from collections.abc import Iterable, Iterator
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field, replace
from functools import lru_cache
from itertools import accumulate, pairwise
from typing import Any

from . import pricing, retirements
from .redaction import redact_secrets

MODEL_PREFIX = re.compile(
    r"^(?:openrouter/(?:[A-Za-z0-9_-]+/)?)?(?:(?:anthropic|openai|google|gemini|xai|x-ai|deepseek|qwen|alibaba|typesafe|z-ai|zai|moonshot|minimax|mistral|meta|cohere)/|models/(?=gemini-))?(?:kimi-[A-Za-z0-9]|muse-[A-Za-z0-9]|minimax-m[0-9]|mistral-large-[0-9]|command-a-plus-[0-9]|gpt-[A-Za-z0-9]|claude-[A-Za-z0-9]|gemini-[A-Za-z0-9]|grok-[A-Za-z0-9]|deepseek-[A-Za-z0-9]|qwen[A-Za-z0-9]|glm-[A-Za-z0-9]|jev-[A-Za-z0-9]|o[1-9](?:-|$))",
    re.IGNORECASE,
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

# A file holding none of these words has no model position, so it is not parsed.
_CLUES = {"model"} | {
    str(
        shape["model_arg"] if isinstance(shape["model_arg"], str) else shape["callable"]
    ).casefold()
    for shape in SDK_SHAPES
}
_JS_SUFFIXES = {".js", ".mjs", ".cjs", ".ts", ".tsx"}
_YAML_SUFFIXES = {".yaml", ".yml"}
# Vertex AI writes a model's date after `@`. The value is the ID before it.
_DATE_SUFFIX = r"(?:@[0-9]{8})?"
_QUOTED = re.compile(
    r"(?P<quote>['\"])(?P<value>[A-Za-z0-9][A-Za-z0-9._:/-]*)"
    + _DATE_SUFFIX
    + r"(?P=quote)"
)
_BACKTICKED = re.compile(
    r"`(?P<value>[A-Za-z0-9][A-Za-z0-9._:/-]*)" + _DATE_SUFFIX + "`"
)
_YAML_MODEL = re.compile(
    r"\bmodel(?:_id)?\s*:\s*(?P<value>[A-Za-z0-9][A-Za-z0-9._:/-]*)"
)

# A key that ends in one of these describes a model; it does not name one.
_NOT_A_NAME = {
    "class",
    "config",
    "description",
    "dir",
    "directory",
    "error",
    "family",
    "file",
    "format",
    "help",
    "kind",
    "label",
    "message",
    "path",
    "paths",
    "prompt",
    "provider",
    "size",
    "type",
    "types",
    "uri",
    "url",
    "version",
}
# A key with one of these names a credential and not a model, so only a bundled
# ID is read from it by position. This keeps `MODEL_API_KEY` out of the counts.
# It is not a safety measure: the audit names only bundled models anyway.
_SECRET_PARTS = ("apikey", "credential", "passphrase", "passwd", "password", "secret")
# Whole words.
_SECRET_WORDS = {
    "access",
    "auth",
    "authorization",
    "bearer",
    "cred",
    "creds",
    "jwt",
    "oauth",
    "pass",
    "passcode",
    "pin",
    "pw",
    "pwd",
    "sas",
    "signature",
}
# `model`, `models`, `model2` and one-word forms such as `llmmodel` or `modelname`.
_MODEL_WORD = re.compile(r"[a-z0-9]*model(?:s|names?|ids?)?[0-9]*")
_RUNTIME_ARGUMENTS = {"model", "model_id", "model_name"}
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@-]*")
_MAX_ID_LENGTH = 128
_NEWLINE = re.compile(r"\r\n|\r|\n")
_FILE_NAME = re.compile(
    r"\.(?:bin|ckpt|csv|gguf|h5|joblib|js|json|md|onnx|pkl|pt|pth|py|safetensors|"
    r"toml|ts|txt|yaml|yml)$",
    re.IGNORECASE,
)
_VARIABLE_NAME = re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+")
_TEMPLATE = re.compile(r"\$\{|\{\{|\$\(|^\$[A-Za-z_]|^process\.env\b")


@dataclass(frozen=True)
class Position:
    line: int
    start: int
    end: int
    value: str
    kind: str  # reference, runtime_built or skipped
    by_position: bool = True


@dataclass(frozen=True)
class _Hit:
    """A value found at a model position, before it is classed."""

    start: int
    end: int
    value: str
    key: str
    runtime: bool = False
    nested: bool = False  # a value in a mapping under a model key: counted only


@lru_cache(maxsize=4096)  # a file repeats the same few keys
def _words(key: str) -> tuple[str, ...]:
    spaced = re.sub(r"([a-z0-9])([A-Z])|([A-Z])(?=[A-Z][a-z])", r"\1\3 \2", key)
    return tuple(word for word in re.split(r"[_\-.\s]+", spaced.casefold()) if word)


def _is_model_key(key: str) -> bool:
    return any(_MODEL_WORD.fullmatch(word) for word in _words(key))


def _marks_secret(key: str) -> bool:
    # `token2` is `token`; a word that is only a number drops out.
    words = [w for word in _words(key) if (w := word.rstrip("0123456789"))]
    return any(
        word in _SECRET_WORDS
        or word.endswith(("key", "keys", "token", "tokens"))
        or any(part in word for part in _SECRET_PARTS)
        for word in words
    )


def _names_model(key: str) -> bool:
    return _is_model_key(key) and not _marks_secret(key)


def bundled_ids() -> frozenset[str]:
    """Every ID a bundled price or retirement row has, case-folded.

    Collect it once per file: walking the tables for each value is too slow.
    """
    return frozenset(
        model.casefold()
        for table in (pricing.PUBLIC_PRICING, retirements.PUBLIC_RETIREMENTS)
        for _, model in table
    )


def _is_bundled(value: str) -> bool:
    return value.casefold() in bundled_ids()


def _hidden_beside_secret(node: ast.expr) -> bool:
    """Whether a literal beside a secret lookup may be that secret's fallback."""
    text = _text(node)
    return bool(text) and not _is_bundled(text)


def _kind(hit: _Hit, bundled: frozenset[str]) -> str | None:
    """How a value at a model key is reported; None when it is not reported."""
    if not (_is_model_key(hit.key) or hit.runtime or hit.nested):
        return None
    value = hit.value
    if redact_secrets(value) != value:
        return None
    if _marks_secret(hit.key):
        return _secret_kind(hit, bundled)
    family = bool(MODEL_PREFIX.match(value))
    token = bool(_TOKEN.fullmatch(value)) and len(value) <= _MAX_ID_LENGTH
    if hit.nested:
        described = _words(hit.key)[-1:] and _words(hit.key)[-1] in _NOT_A_NAME
        text = any(character.isalpha() for character in value)
        return "skipped" if text and not described else None
    if _words(hit.key)[-1] in _NOT_A_NAME and not family:
        return None
    if hit.runtime or _TEMPLATE.search(value):
        return "runtime_built"
    if family and token:
        return "reference"
    if not any(character.isalpha() for character in value):
        return None
    named = any(character.isdigit() or character == "-" for character in value)
    if token and named and "://" not in value and not _FILE_NAME.search(value):
        return "reference"
    return "skipped"


def _secret_kind(hit: _Hit, bundled: frozenset[str]) -> str | None:
    """The kind of a value under a secret-marked key, whose name is withheld.

    A family prefix is no proof here: `o1-…` can start a password. Quoted
    family strings are still reported by `_family_strings`. A value that is not
    reported is counted where the key holds a model: `first_pass_model`, or an
    entry below a model key.
    """
    if _is_model_key(hit.key) and not hit.nested and hit.value.casefold() in bundled:
        return "reference"
    if hit.nested:
        # A description, or the name of the variable that holds a credential.
        if _words(hit.key)[-1:] and _words(hit.key)[-1] in _NOT_A_NAME:
            return None
        if _VARIABLE_NAME.fullmatch(hit.value):
            return None
    elif not _MODEL_WORD.fullmatch(_words(hit.key)[-1]):
        return None
    if hit.runtime or _TEMPLATE.search(hit.value):
        return "runtime_built"
    return "skipped" if any(character.isalpha() for character in hit.value) else None


def scan_positions(text: str, suffix: str) -> list[Position]:
    """Every model reference, runtime-built model and skipped value in `text`."""
    suffix = suffix.casefold()
    starts = line_starts(text)
    found: dict[tuple[int, int], Position] = {}
    covered: list[tuple[int, int]] = []
    family = list(_family_strings(text, suffix))
    ends = {start: end for start, end, _ in family}
    bundled = bundled_ids()
    # Nested values come last: one already reported is not counted again.
    for hit in sorted(_position_hits(text, suffix), key=lambda item: item.nested):
        kind = _kind(hit, bundled)
        # A value counted without its name is one the family rule may report.
        unnamed = hit.nested or (kind != "reference" and _marks_secret(hit.key))
        if kind is None or (unnamed and hit.start in ends):
            continue
        end = ends.get(hit.start, hit.end)
        if kind == "reference" and end < hit.end and text[end] == "@":
            continue  # `gpt-4@001` keeps the verdict of `gpt-4`
        line = bisect_right(starts, hit.start)
        span = (hit.start, hit.end)
        # Two keys can read one value: a reference is not hidden by a count.
        if span not in found or (kind == "reference" != found[span].kind):
            found[span] = Position(line, hit.start, hit.end, hit.value, kind)
        if kind == "reference":
            covered.append(span)
    covered.sort()
    begins = [start for start, _ in covered]
    for start, end, value in family:
        index = bisect_right(begins, start) - 1
        if (index >= 0 and start < covered[index][1]) or (start, end) in found:
            continue
        line = bisect_right(starts, start)
        found[(start, end)] = Position(
            line, start, end, value, "reference", by_position=False
        )
    return sorted(found.values(), key=lambda item: (item.start, item.end))


def line_starts(text: str) -> list[int]:
    """Offsets where each line begins, counted as Python counts lines.

    A form feed or a Unicode separator ends no line.
    """
    return [0, *(match.end() for match in _NEWLINE.finditer(text))]


def _lines(text: str) -> Iterator[tuple[int, str]]:
    offset = 0
    for line in text.splitlines(keepends=True):
        yield offset, line.splitlines()[0]
        offset += len(line)


def _family_strings(text: str, suffix: str) -> Iterator[tuple[int, int, str]]:
    """Strings with a known family prefix, wherever they are on a line."""
    for offset, line in _lines(text):
        matches = list(_QUOTED.finditer(line))
        if suffix in _JS_SUFFIXES:
            matches.extend(_BACKTICKED.finditer(line))
        if suffix in _YAML_SUFFIXES:
            matches.extend(_YAML_MODEL.finditer(line.split("#", 1)[0]))
        for match in matches:
            value = match.group("value")
            if MODEL_PREFIX.match(value):
                start, end = match.span("value")
                yield offset + start, offset + end, value


def _position_hits(text: str, suffix: str) -> Iterable[_Hit]:
    folded = text.casefold()
    if not any(clue in folded for clue in _CLUES):
        return []
    if suffix == ".py":
        hits = _python_hits(text)
        return _script_hits(text) if hits is None else hits
    if suffix in _JS_SUFFIXES:
        return _script_hits(text)
    if suffix in _YAML_SUFFIXES:
        return _yaml_hits(text)
    if suffix == ".json":
        return _token_hits(text, _JSON_TOKEN, ":")
    if suffix == ".toml":
        return [*_token_hits(text, _TOML_TOKEN, "="), *_toml_table_hits(text)]
    return []


# JSON and TOML: a key is the token before the separator.

_JSON_TOKEN = re.compile(
    r'(?P<string>"(?:[^"\\\n]|\\.)*")|(?P<comment>//[^\n]*|/\*(?s:.*?)(?:\*/|\Z))'
    r"|(?P<punct>[\[\]{}:,])|(?P<bare>[^\s\[\]{}:,\"/]+)"
)
_TOML_TOKEN = re.compile(
    r'(?P<block>"""(?s:.*?)"""|' + r"'''(?s:.*?)''')"
    r"|(?P<string>\"(?:[^\"\\\n]|\\.)*\"|'[^'\n]*')|(?P<comment>#[^\n]*)"
    r"|(?P<punct>[\[\]{}=,])|(?P<bare>[^\s\[\]{}=,\"'#]+)"
)


def _token_hits(text: str, pattern: re.Pattern[str], separator: str) -> Iterator[_Hit]:
    tokens = [m for m in pattern.finditer(text) if m.lastgroup != "comment"]
    closers = _closers(tokens)
    for index in range(1, len(tokens) - 1):
        if tokens[index].group() != separator:
            continue
        name = tokens[index - 1]
        if name.lastgroup not in {"string", "bare"}:
            continue
        key = name.group().strip("\"'")
        if not _is_model_key(key):
            continue
        value = tokens[index + 1]
        if value.lastgroup == "string":
            yield _quoted_hit(value.start(), value.group(), key)
        elif value.group() == "[":
            yield from _listed_hits(tokens, index + 2, key, closers)
        elif value.group() == "{" and _names_model(key):
            yield from _mapped_hits(tokens, index + 2, separator, closers)


def _mapped_hits(
    tokens: list[re.Match[str]],
    index: int,
    separator: str,
    closers: dict[int, int],
) -> Iterator[_Hit]:
    """The string values that are direct entries of the object at `index`."""
    while index < len(tokens) and tokens[index].group() not in ("]", "}"):
        token = tokens[index]
        if token.group() in ("[", "{"):
            index = closers.get(index, len(tokens))
        elif token.group() == separator and index + 1 < len(tokens):
            value = tokens[index + 1]
            if value.lastgroup == "string":
                key = tokens[index - 1].group().strip("\"'")
                yield _nested(_quoted_hit(value.start(), value.group(), key))
        index += 1


def _nested(hit: _Hit) -> _Hit:
    return replace(hit, nested=True)


_TOML_HEADER = re.compile(r"\[+([\w.\-\"' ]+)\]+[ \t]*(?:#.*)?")
_TOML_ENTRY = re.compile(
    r"[ \t]*(?P<key>[\w.\-\"']+)[ \t]*=[ \t]*"
    r"(?P<value>\"(?:[^\"\\]|\\.)*\"|'[^']*')"
)


def _toml_table_hits(text: str) -> Iterator[_Hit]:
    """The strings of a table named for models, such as `[models]`."""
    listed = False
    for offset, line in _lines(text):
        if header := _TOML_HEADER.fullmatch(line):
            listed = _names_model(header[1].split(".")[-1].strip(" \"'"))
        elif listed and (entry := _TOML_ENTRY.match(line)):
            key = entry["key"].strip("\"'")
            start = offset + entry.start("value")
            yield _nested(_quoted_hit(start, entry["value"], key))


def _closers(tokens: list[re.Match[str]]) -> dict[int, int]:
    """Where each bracket closes, by token index."""
    closers: dict[int, int] = {}
    opened: list[int] = []
    for index, token in enumerate(tokens):
        if token.group() in ("[", "{"):
            opened.append(index)
        elif token.group() in ("]", "}") and opened:
            closers[opened.pop()] = index
    return closers


def _listed_hits(
    tokens: list[re.Match[str]], index: int, key: str, closers: dict[int, int]
) -> Iterator[_Hit]:
    """The strings that are direct items of the list starting at `index`."""
    while index < len(tokens) and tokens[index].group() not in ("]", "}"):
        token = tokens[index]
        if token.group() in ("[", "{"):
            index = closers.get(index, len(tokens))
        elif token.lastgroup == "string":
            yield _quoted_hit(token.start(), token.group(), key)
        index += 1


def _quoted_hit(offset: int, quoted: str, key: str) -> _Hit:
    return _Hit(offset + 1, offset + len(quoted) - 1, quoted[1:-1], key)


# YAML: line by line, since a bare value ends with its line.

_STRING = r"\"(?:[^\"\\]|\\.)*\"|'[^']*'"
# An apostrophe inside a word, as in `don't`, opens no string.
_YAML_QUOTED = re.compile(rf"(?<!\w)(?:{_STRING})")
# The first text of each line that has any.
_CONTENT_LINE = re.compile(r"^([ \t]*)(\S[^\r\n]*)", re.MULTILINE)
_YAML_COMMENT = re.compile(rf"(?P<string>{_STRING})|(?<!\S)#")
_YAML_KEY = re.compile(
    r"(?:^[ \t]*(?:-[ \t]+)*|[{,][ \t]*)"
    r"(?P<key>\"[^\"]*\"|'[^']*'|[^\s:#{}\[\],'\"&*!|>-][^\s:#{}\[\],'\"]*)"
    r"[ \t]*:(?=\s|$|[\"'\[{])"
)
_SPACES = re.compile(r"\s*")
_FLOW_END = re.compile(r"[,}\]]")
_YAML_DECORATION = re.compile(r"(?:[&!][^\s\[\]{},]*[ \t]*)*")
_YAML_ITEM = re.compile(r"(?P<indent>[ \t]*)-[ \t]+(?P<item>.*)")
_YAML_MAPPING = re.compile(r"(?:[^'\"\[{]*?|(?:" + _STRING + r")[ \t]*):(?:\s|$)")
_FLOW_TOKEN = re.compile(
    rf"(?P<string>{_STRING})|(?P<comment>(?<!\S)#[^\n]*)|(?P<punct>[\[\]{{}},])"
    r"|(?P<bare>[^\s\[\]{},'\"#][^\[\]{},#\r\n]*)"
)
# What can open or close a flow collection or a string, or start a comment.
_NODE_TOKEN = re.compile(r"[\[\]{},\"'#]")
# A quoted string from its opening quote, and what is left of one that began on
# an earlier line. Python 3.10 has no possessive quantifiers; each pattern can
# end in one place only.
_STRING_ENDS = {
    '"': re.compile(r'[^"\\]*(?:\\.[^"\\]*)*"'),
    "'": re.compile(r"[^']*(?:''[^']*)*'(?!')"),
}
# The `|` or `>` that opens a block string.
_BLOCK_MARK = re.compile(r"[|>][-+0-9]*")
# A line's content that starts with a key, spaces and other characters included.
_KEY_LINE = re.compile(
    r"(?:(?:\"(?:[^\"\\]|\\.)*\"|'[^']*(?:''[^']*)*')[ \t]*"
    # A plain key takes the spaces before its colon itself.
    r"|[^\"'\[{%#\s](?:[^:#]|:(?!\s|$)|(?<!\s)#)*)"
    r":(?:\s|$)"
)
# The templates that open a span in a YAML file, and what closes each.
_TEMPLATE_OPEN = re.compile(r"\{[{%]|(?<!\$)\{#")  # `${#x}` is a shell length
_TEMPLATE_ENDS = {"{{": "}}", "{%": "%}", "{#": "#}"}
# Every character but the ones that end a line.
_NO_LINE_END = re.compile("[^\r\n\x0b\x0c\x1c-\x1e\x85\u2028\u2029]")
_YAML_BLANK = re.compile(r"(?:\s+|#[^\n]*)*")
_YAML_NOT_TEXT = {"", "~", "null", "true", "false"}
_YAML_ENTRY = re.compile(
    r"[ \t]*(?P<key>\"[^\"]*\"|'[^']*'|[^\s:#\"'\[\]{}-][^\s:#]*)[ \t]*:[ \t]+"
    r"(?P<value>\S.*)"
)
# The key and the value of one entry of an object written as `{...}`. A bare
# value ends where a comment starts.
_PAIR_KEY = re.compile(r"\"[^\"\n]*\"|'[^'\n]*'|[\w$.\-]+")
_PAIR_STRING = r"(?P<string>" + _STRING + r"|`[^`]*`)"
_YAML_PAIR_VALUE = re.compile(
    _PAIR_STRING + r"|(?P<bare>[^\s,{}\[\]\"'`#](?:(?![ \t]#)[^,{}\[\]\n])*)"
)
_SCRIPT_PAIR_VALUE = re.compile(
    _PAIR_STRING + r"|(?P<bare>[^\s,{}\[\]\"'`](?:(?!//|/\*)[^,{}\[\]\n])*)"
)


def _without_comment(line: str) -> str:
    for match in _YAML_COMMENT.finditer(line):
        if not match.group("string"):
            return line[: match.start()]
    return line


def _without_templates(text: str) -> str:
    """The text with each template span as plain letters, at the same offsets.

    An opener whose closer never comes is left as it is.
    """
    parts: list[str] = []
    copied = position = 0
    missing: set[str] = set()
    while opener := _TEMPLATE_OPEN.search(text, position):
        start, closer = opener.start(), _TEMPLATE_ENDS[opener[0]]
        found = -1 if closer in missing else text.find(closer, start + 2)
        if found < 0:
            missing.add(closer)
            position = start + 1
            continue
        position = found + 2
        parts += [text[copied:start], _NO_LINE_END.sub("x", text[start:position])]
        copied = position
    return "".join(parts) + text[copied:]


def _yaml_hits(text: str) -> Iterator[_Hit]:
    block: int | None = None  # indent of the key that opened a block scalar
    listing: tuple[str, int, int | None] | None = None  # key, indent, item indent
    child: int | None = None  # indent of the entries of a mapping under it
    awaiting = False  # the value of the listing key may be on the next line
    depth = 0  # flow collections still open from earlier lines
    quote = ""  # of a string that is still open
    value_due = True  # whether a node may start on the next line
    scalar: int | None = None  # indent that the rest of a scalar is beyond
    block_scalar = False  # whether that scalar is a block, which may hold `a: b`
    # Flows and strings are followed without templates; keys are read with them.
    shapes = _without_templates(text)
    closing = _LastEnds(shapes)
    for (offset, line), (_, shape) in zip(_lines(text), _lines(shapes), strict=True):
        # A string that is open stops brackets being followed, not lines being read.
        rest = None  # what to follow of a line that a string reaches into
        also = ""  # the line where a string ends, read a second way
        if quote:
            end = _STRING_ENDS[quote].match(shape)
            rest = ""
            if end:
                quote = ""
                # Blanked, so that every offset on the line stays where it is.
                blanked = " " * end.end()
                rest = blanked + shape[end.end() :]
                also = blanked + line[end.end() :]
        indent = len(line) - len(line.lstrip())
        if block is not None:
            if not line.strip() or indent > block:
                continue
            block = None
        code = _without_comment(line).rstrip()
        also = _without_comment(also).rstrip()
        if not code and not also:
            continue
        structure = shape if rest is None else rest
        depth_after = depth
        if scalar is not None and (
            indent <= scalar or not block_scalar and _key_column(code) is not None
        ):
            scalar = None
        if scalar is None and structure.strip() and not quote:
            depth_after, opened, value_due = _follow_line(structure, depth, value_due)
            # A line deeper than one that has its value only continues that value.
            if rest is None and not depth and not depth_after and opened is None:
                value = _without_comment(structure).rstrip()
                block_scalar = _opens_block(value)
                # A line that starts in a template is no value of its own.
                templated = shape[indent : indent + 1] != line[indent : indent + 1]
                if block_scalar or not value_due and not templated:
                    scalar = _scalar_indent(value, block_scalar)
            if opened is not None:
                mark = structure[opened]
                if closing.has(mark, offset + opened + 1):
                    quote = mark
        item = _YAML_ITEM.fullmatch(code)
        next_line, awaiting = awaiting, False
        if listing and item and indent >= listing[1]:
            key, key_indent, item_indent = listing
            if item_indent in (None, indent):
                listing = (key, key_indent, indent)
                if not _YAML_MAPPING.match(item["item"]):
                    yield from _yaml_value(
                        text, offset + item.start("item"), item["item"], key
                    )
        elif (
            next_line
            and listing
            and (depth or indent > listing[1])
            and _is_next_line_value(code[indent:], in_flow=depth > 0)
        ):
            start = _YAML_DECORATION.match(code, indent).end()  # type: ignore[union-attr]
            value = _plain_value(code, start, in_flow=depth > 0)
            yield from _yaml_value(text, offset + start, value, listing[0])
        elif listing and indent <= listing[1]:
            listing = None
        elif listing and not item and listing[2] is None and _names_model(listing[0]):
            child = indent if child is None else child
            if indent == child and (entry := _YAML_ENTRY.fullmatch(code)):
                yield from _entry_hits(offset, entry)
        for read in (code, also):
            quoted = [m.span() for m in _YAML_QUOTED.finditer(read)]
            opens = [start for start, _ in quoted]
            for match in _YAML_KEY.finditer(read):
                column = match.start("key")
                inside = bisect_left(opens, column) - 1
                if inside >= 0 and column < quoted[inside][1]:
                    continue
                key = match["key"].strip("\"'")
                # Both patterns can match nothing, so `match` never returns None;
                # the type stubs cannot say so.
                after = _SPACES.match(read, match.end()).end()  # type: ignore[union-attr]
                start = _YAML_DECORATION.match(read, after).end()  # type: ignore[union-attr]
                if read.startswith(("|", ">"), start):
                    if not quote:  # in the text of a string, no block opens
                        block = column
                        if _is_model_key(key) and _BLOCK_MARK.fullmatch(read, start):
                            below = offset + len(line)
                            yield from _block_value(text, below, column, key)
                elif not _is_model_key(key):
                    continue
                elif start == len(read):
                    listing, child, awaiting = (key, column, None), None, True
                else:
                    in_flow = depth > 0 or match.group().lstrip().startswith(("{", ","))
                    value = _plain_value(read, start, in_flow)
                    yield from _yaml_value(text, offset + start, value, key)
        depth = depth_after


def _block_value(text: str, end: int, column: int, key: str) -> Iterator[_Hit]:
    """The value of the block string below `end`, if it is a single line."""
    lines = _CONTENT_LINE.finditer(text, end)
    first, second = next(lines, None), next(lines, None)
    lone = not second or len(second[1]) <= column
    if first and len(first[1]) > column and lone:
        yield from _yaml_value(text, first.start(2), first[2].rstrip(), key)


def _opens_block(code: str) -> bool:
    """Whether the line ends where a block string opens."""
    words = code.split()
    if not words or not _BLOCK_MARK.fullmatch(words.pop()):
        return False
    while words and words[-1].startswith(("&", "!")):
        words.pop()
    return not words or words[-1].endswith((":", "?", "-"))


def _key_column(code: str) -> int | None:
    """Where the key of a line starts, past its list markers."""
    content = code.lstrip(" \t-?")
    return len(code) - len(content) if _KEY_LINE.match(content) else None


_LIST_MARKERS = re.compile(r"(?:[ \t]*[-?](?=\s|$))*")


def _scalar_indent(code: str, block: bool) -> int | None:
    """What the further lines of the scalar on this line are indented beyond."""
    column = _key_column(code)
    if column is not None:
        return column
    content = code.lstrip(" \t-?")
    # A quoted or bracketed value ends on its line, and so does no scalar at all.
    if not block and content.startswith(('"', "'", "[", "{", "%", "<")):
        return None
    indent = len(code) - len(code.lstrip())
    if markers := _LIST_MARKERS.match(code)[0]:  # type: ignore[index]
        return len(markers) - 1  # the column of the last one
    # The value of an earlier line. A line at indent 0 ends it in any case.
    return max(indent - 1, 0)


def _follow_line(code: str, depth: int, node: bool) -> tuple[int, int | None, bool]:
    """Walk the flows, strings and comment of a line.

    A quote or a bracket counts where a node starts; in a plain value it is text.
    Returns the flows open after the line, where it opens a string it does not
    close, and whether a node may start on the next line.
    """
    end = 0  # of the last token; `node` says whether a node may start there
    closed = 0  # where the last quoted string ends
    for token in _NODE_TOKEN.finditer(code):
        position, character = token.start(), token[0]
        if position < end:  # inside a string
            continue
        if character == "#":
            if position and not code[position - 1].isspace():
                continue
            code = code[:position].rstrip()
            break
        gap = code[end:position]
        starts = _starts_node(
            gap, node, first=not end, in_flow=depth > 0, keyed=end == closed > 0
        )
        # A string that opens a block line may be a key, whatever came before.
        key = not end and not gap.strip()
        end, node = position + 1, False
        if character in "\"'":
            if starts or key:
                if string := _STRING_ENDS[character].match(code, end):
                    end = closed = string.end()
                elif starts:
                    return depth, position, False
        elif character in "[{":
            if depth or starts:
                depth, node = depth + 1, True
        elif character in "]}":
            depth = max(depth - 1, 0)
        else:
            node = depth > 0
    last = _starts_node(
        code[end:] + " ", node, first=not end, in_flow=depth > 0, keyed=False
    )
    return depth, None, last


def _starts_node(gap: str, node: bool, first: bool, in_flow: bool, keyed: bool) -> bool:
    """Whether a node may start after `gap`, the text that follows a token."""
    words = gap.split()
    while words and words[-1].startswith(("&", "!")):  # anchors and tags
        words.pop()
    if not words:
        return node
    markers = ("?",) if in_flow else ("-", "---", "?")
    # A document marker is one only at the start of its line.
    if first and all(word in markers for word in words) and gap.rfind("---") <= 0:
        return True
    # In a flow, a value may touch the colon only after a quoted key.
    return words[-1].endswith(":") and (gap[-1].isspace() or keyed and gap == ":")


class _LastEnds:
    """Whether a quote is closed later, so a stray one does not hide a file."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.last: dict[str, int] = {}

    def has(self, quote: str, position: int) -> bool:
        if quote not in self.last:
            self.last[quote] = self.text.rfind(quote)
        return self.last[quote] >= position


def _is_next_line_value(body: str, in_flow: bool) -> bool:
    """Whether a line under a key with nothing after it holds its value."""
    if body.startswith(("|", ">", "?", "]", "}")):
        return False
    # In a flow, entries may follow the value: only its own text can be a key.
    return not _YAML_MAPPING.match(_plain_value(body, 0, in_flow))


def _plain_value(code: str, start: int, in_flow: bool) -> str:
    """What a line holds of the value at `start`: in a flow, up to its end."""
    stop = None
    if in_flow and not code.startswith(("'", '"', "[", "{", "$"), start):
        stop = _FLOW_END.search(code, start)
    return code[start : stop.start() if stop else None].rstrip()


def _entry_hits(offset: int, entry: re.Match[str]) -> Iterator[_Hit]:
    value, key = entry["value"], entry["key"].strip("\"'")
    start = offset + entry.start("value")
    if value.startswith(("'", '"')):
        if quoted := re.match(_STRING, value):
            yield _nested(_quoted_hit(start, quoted[0], key))
    elif value[0] not in "[{|>&*!$" and value.casefold() not in _YAML_NOT_TEXT:
        yield _nested(_Hit(start, start + len(value), value, key))


def _past_yaml_blank(text: str, position: int) -> int:
    """The first offset from `position` that is no space and no YAML comment."""
    # The pattern can match nothing, so `match` never returns None.
    return _YAML_BLANK.match(text, position).end()  # type: ignore[union-attr]


def _pair_hits(
    text: str, offset: int, yaml: bool, read: _Read | None = None
) -> Iterator[_Hit]:
    """The entries of the `{...}` at `offset`, up to the first nested value.

    A bare value is text in YAML only; in a script it is a name.
    """
    past = _past_yaml_blank if yaml else _past_script_blank
    pattern = _YAML_PAIR_VALUE if yaml else _SCRIPT_PAIR_VALUE
    position = past(text, offset + 1)
    while entry := _PAIR_KEY.match(text, position):
        # The key of the mapping does not change how its entries are read.
        if read and read.again(position, "model"):
            return
        colon = past(text, entry.end())
        found = pattern.match(text, past(text, colon + 1))
        if not (text.startswith(":", colon) and found):
            return
        position = past(text, found.end())
        if not text.startswith((",", "}"), position):
            return
        key = entry[0].strip("\"'")
        if string := found["string"]:
            yield _nested(_quoted_hit(found.start("string"), string, key))
        elif yaml:
            value = found["bare"].rstrip()
            if value.casefold() not in _YAML_NOT_TEXT:
                start = found.start("bare")
                yield _nested(_Hit(start, start + len(value), value, key))
        if text.startswith("}", position):
            return
        position = past(text, position + 1)


def _yaml_value(text: str, offset: int, rest: str, key: str) -> Iterator[_Hit]:
    """The value that starts at `offset`; `rest` is what its line holds of it."""
    if rest.startswith(("${", "{{", "*")):
        yield _Hit(offset, offset + len(rest), rest, key, runtime=True)
    elif rest.startswith(("'", '"')):
        quoted = re.match(_STRING, rest)
        if quoted:
            yield _quoted_hit(offset, quoted[0], key)
    elif rest.startswith("["):
        yield from _flow_hits(text, offset + 1, key)
    elif rest.startswith("{"):
        if _names_model(key):
            yield from _pair_hits(text, offset, yaml=True)
    elif rest.casefold() not in _YAML_NOT_TEXT:
        yield _Hit(offset, offset + len(rest), rest, key)


def _flow_hits(text: str, offset: int, key: str) -> Iterator[_Hit]:
    """The scalar items of a `[...]` list, which may span lines."""
    for token in _FLOW_TOKEN.finditer(text, offset):
        if token.lastgroup == "punct" and token.group() != ",":
            return
        if token.lastgroup == "string":
            yield _quoted_hit(token.start(), token.group(), key)
        elif token.lastgroup == "bare":
            value = token.group().rstrip()
            if value.casefold() not in _YAML_NOT_TEXT:
                yield _Hit(token.start(), token.start() + len(value), value, key)


# JavaScript and TypeScript, and Python that does not parse.

_SCRIPT_STRING = _STRING + r"|`(?:[^`\\]|\\.)*`"
_SCRIPT_KEY = re.compile(
    r"(?<![\w$.\-])(?P<key>\"[\w$.\-]+\"|'[\w$.\-]+'|[A-Za-z_$][\w$.]*)"
    r"\??[ \t]*(?::[ \t]*string[ \t]*(?==))?(?:=(?![=>])|:)[ \t]*"
)
_SCRIPT_COMMENT = re.compile(r"[\"'`]|//|/\*")
_SCRIPT_QUOTED = re.compile(_SCRIPT_STRING)
_SCRIPT_ENV = re.compile(r"(?:process|import\.meta)\.env(?:\.\w+|\[[^\]]*\])")
_SCRIPT_OR = re.compile(r"\|\||\?\?")
_SCRIPT_ENV_NAME = re.compile(r"env(?:\.|\[\s*['\"`])([\w\-]+)")
_SCRIPT_ITEM = re.compile(rf"(?P<string>{_SCRIPT_STRING})|[\w$.]+")
_SCRIPT_BLANK = re.compile(r"(?:\s+|//[^\n]*)*")


@lru_cache(maxsize=1)  # asked at every comment of one file
def _comments(text: str) -> tuple[list[int], dict[int, int]]:
    """Where each `*/` is, and where reading goes on after those passed so far.

    Searching and passing over the same comments for every key is too slow.
    """
    return [match.start() for match in re.finditer(r"\*/", text)], {}


def _past_script_blank(text: str, position: int) -> int:
    """The first offset from `position` that is no space and no comment.

    A `/*` that never closes is no comment.
    """
    closes, landed = _comments(text)
    passed = []
    while True:
        # The pattern can match nothing, so `match` never returns None.
        position = _SCRIPT_BLANK.match(text, position).end()  # type: ignore[union-attr]
        if not text.startswith("/*", position):
            break
        index = bisect_left(closes, position + 2)
        if index == len(closes):
            break
        position = closes[index] + 2
        if position in landed:
            position = landed[position]
            break
        passed.append(position)
    for after in passed:
        landed[after] = position
    return position


def _script_code(line: str) -> str:
    """The line with its comments blanked, so that offsets stay where they are."""
    if line.lstrip().startswith("#"):
        return ""
    parts: list[str] = []
    copied = position = 0
    if line.lstrip().startswith("*"):  # inside a block comment until it closes
        end = line.find("*/")
        if end < 0:
            return ""
        position = end + 2
        parts.append(" " * position)
        copied = position
    unclosed: set[str] = set()  # no later quote of that kind can close either
    while found := _SCRIPT_COMMENT.search(line, position):
        position = found.end()
        if found[0] in "\"'`":
            if found[0] not in unclosed:
                if string := _SCRIPT_QUOTED.match(line, found.start()):
                    position = string.end()
                else:
                    unclosed.add(found[0])
            continue
        end = line.find("*/", position) if found[0] == "/*" else -1
        if end < 0:
            line = line[: found.start()]
            break
        position = end + 2
        parts += [line[copied : found.start()], " " * (position - found.start())]
        copied = position
    return "".join(parts) + line[copied:]


def _reads_like(key: str) -> tuple[bool, bool, bool]:
    """What of a model key decides how its value is reported."""
    last = _words(key)[-1]
    return _marks_secret(key), last in _NOT_A_NAME, bool(_MODEL_WORD.fullmatch(last))


class _Read:
    """The places values were read from.

    Keys inside one comment go on at the same place, and reading it again for
    each takes time with the square of the file, for the same result.
    """

    def __init__(self) -> None:
        self.places: set[tuple[int, tuple[bool, bool, bool]]] = set()
        self.defaults: dict[int, re.Match[str] | None] = {}

    def again(self, position: int, key: str) -> bool:
        place = (position, _reads_like(key))
        if place in self.places:
            return True
        self.places.add(place)
        return False


def _script_hits(text: str) -> Iterator[_Hit]:
    read = _Read()
    for offset, line in _lines(text):
        for match in _SCRIPT_KEY.finditer(_script_code(line)):
            key = match["key"].strip("\"'")
            if _is_model_key(key):
                # The value may follow a comment, or be on a later line.
                value = _past_script_blank(text, offset + match.end())
                yield from _script_value(text, value, key, read)


def _env_default(text: str, position: int, read: _Read) -> re.Match[str] | None:
    """The string after `||` or `??`, past line breaks and comments."""
    operator = _SCRIPT_OR.match(text, _past_script_blank(text, position))
    if not operator:
        return None
    value = _past_script_blank(text, operator.end())
    if value not in read.defaults:  # a long string is matched once
        read.defaults[value] = re.compile(_SCRIPT_STRING).match(text, value)
    return read.defaults[value]


def _script_value(text: str, offset: int, key: str, read: _Read) -> Iterator[_Hit]:
    if text.startswith(('"', "'", "`"), offset):
        quoted = re.compile(_SCRIPT_STRING)
        if not read.again(offset, key) and (found := quoted.match(text, offset)):
            yield _quoted_hit(offset, found[0], key)
        return
    env = _SCRIPT_ENV.match(text, offset)
    if env:
        name = _SCRIPT_ENV_NAME.search(env[0])
        secret = name is not None and _marks_secret(name[1])
        default = _env_default(text, env.end(), read)
        # `|| ""` is no default. Beside a secret, only a bundled ID is read.
        if (
            default
            and len(default[0]) > 2
            and (not secret or _is_bundled(default[0][1:-1]))
        ):
            if not read.again(default.start(), key):
                yield _quoted_hit(default.start(), default[0], key)
        else:
            end = default.end() if default else env.end()
            # Not the text up to `end`: comments can make that the whole file.
            yield _Hit(offset, end, env[0], key, runtime=True)
        return
    if text.startswith("{", offset) and _names_model(key):
        yield from _pair_hits(text, offset, yaml=False, read=read)
    elif text.startswith("[", offset):
        position = _past_script_blank(text, offset + 1)
        while not read.again(position, key):
            item = _SCRIPT_ITEM.match(text, position)
            if not item:
                return
            position = _past_script_blank(text, item.end())
            if not text.startswith((",", "]"), position):
                return
            if item["string"]:
                yield _quoted_hit(item.start("string"), item["string"], key)
            if text.startswith("]", position):
                return
            position = _past_script_blank(text, position + 1)


# Python, by its syntax tree.


@lru_cache(maxsize=1)  # the position and call-site readers share one parse
def parse_python(text: str) -> ast.Module | None:
    """The syntax tree of a Python source, or None when it does not parse."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return ast.parse(text.removeprefix("\ufeff"))
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None


def _python_hits(text: str) -> list[_Hit] | None:
    """The hits of a Python file, or None when it does not parse."""
    skip = 1 if text.startswith("\ufeff") else 0
    tree = parse_python(text)
    if tree is None:
        return None
    nodes = _relevant_nodes(tree)
    source = _PythonSource(text, skip)
    imported = _imported_names(nodes)
    slots = [slot for node in nodes for slot in _model_slots(node, imported)]
    bound = source.bound_names(nodes, slots)
    return [hit for slot in slots for hit in source.hits(*slot, bound)]


_SLOT_NODES = (ast.Assign, ast.AnnAssign, ast.arguments, ast.Dict, ast.Call)
_IMPORT_NODES = (ast.Import, ast.ImportFrom)
_LEAF_NODES = (ast.Constant, ast.Name, ast.expr_context)


def _relevant_nodes(tree: ast.AST) -> list[ast.AST]:
    """The imports and the nodes with a model slot, without recursion."""
    found: list[ast.AST] = []
    stack = [tree]
    while stack:
        node = stack.pop()
        if isinstance(node, _SLOT_NODES + _IMPORT_NODES):
            found.append(node)
        for name in node._fields:
            child = getattr(node, name, None)
            for item in child if isinstance(child, list) else (child,):
                if isinstance(item, ast.AST) and not isinstance(item, _LEAF_NODES):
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
    ) -> list[_Hit]:
        """The literals an expression can give; with none, whether it is built."""
        slot = runtime or _is_model_key(key)
        literals: list[_Hit] = []
        entries: list[_Hit] = []
        built = False
        for node in _values(expression):
            if isinstance(node, ast.Constant):
                if isinstance(node.value, str) and node.value:
                    literals.append(self.literal(node, node.value, key))
            elif isinstance(node, ast.JoinedStr):
                built = built or slot
            elif runtime and _name_of(node) not in bound:
                built = True
            elif isinstance(node, ast.Dict) and _names_model(key):
                entries.extend(self.entries(node))
        if literals or not built:
            return literals + entries
        start, end = self.span(expression)
        return [_Hit(start, end, "", key, runtime=True)]

    def entries(self, node: ast.Dict) -> Iterator[_Hit]:
        for name, value in zip(node.keys, node.values):
            if name and (key := _text(name)) and (text := _text(value)):
                yield _nested(self.literal(value, text, key))

    def bound_names(
        self, nodes: list[ast.AST], slots: list[tuple[ast.expr, str, bool]]
    ) -> set[str]:
        """Names bound to a literal the scan reports: passing one on adds nothing."""
        bundled = bundled_ids()
        at_position = {
            id(part)
            for expression, key, _ in slots
            for part in _values(expression)
            if (value := _text(part))
            and _kind(_Hit(0, 0, value, key), bundled) is not None
        }
        return {
            name
            for node in nodes
            for name, value in _assignments(node)
            if any(
                id(part) in at_position or self.is_family_string(part)
                for part in _values(value)
            )
        }

    def is_family_string(self, node: ast.expr) -> bool:
        """Whether the family rule reports exactly this literal."""
        value = _text(node)
        if not MODEL_PREFIX.match(value):
            return False
        written = self.text[slice(*self.span(node))]
        named = value.partition("@")[0]  # the family rule drops a date suffix
        return any(match["value"] == named for match in _QUOTED.finditer(written))

    def literal(self, node: ast.expr, value: str, key: str) -> _Hit:
        """The span inside the quotes; the whole expression when they differ."""
        start, end = self.span(node)
        quoted = re.fullmatch(
            r"(?s)[rRuU]*(\"\"\"|'''|\"|')(.*)\1", self.text[start:end]
        )
        if quoted and quoted[2] == value:
            start, end = start + quoted.start(2), start + quoted.end(2)
        return _Hit(start, end, value, key)


def _text(node: ast.expr) -> str:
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


def _dotted(node: ast.expr) -> str:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return ".".join(reversed(parts))


def _called(node: ast.Call) -> str:
    return _dotted(node.func).rsplit(".", 1)[-1]


def _keyword(node: ast.Call, name: str) -> ast.expr | None:
    return next((k.value for k in node.keywords if k.arg == name), None)


def _call_default(node: ast.AST) -> ast.expr | None:
    """The default of a lookup (`os.getenv`, `.get`) or a declared field."""
    if not isinstance(node, ast.Call):
        return None
    called = _called(node)
    if called in {"get", "getenv"}:
        return node.args[1] if len(node.args) > 1 else _keyword(node, "default")
    if not (called.endswith("Field") or called in {"field", "Option", "Argument"}):
        return None
    positional = called in {"Field", "Option", "Argument"} and bool(node.args)
    if positional and not _text(node.args[0]).startswith("-"):
        return node.args[0]
    return _keyword(node, "default")


def _option_slots(node: ast.Call) -> Iterator[tuple[ast.expr, str, bool]]:
    """The default of a command line option such as `--model`."""
    if _called(node) not in {"add_argument", "option"}:
        return
    default = _keyword(node, "default")
    for argument in node.args:
        flag = _text(argument)
        if default and flag.startswith("-") and _is_model_key(flag.lstrip("-")):
            yield default, flag.lstrip("-"), False


def _reads_secret(node: ast.expr) -> bool:
    """Whether this looks up a name that marks a secret."""
    if isinstance(node, ast.Subscript):
        return _marks_secret(_text(node.slice))
    if not isinstance(node, ast.Call) or _called(node) not in {"get", "getenv"}:
        return False
    return bool(node.args) and _marks_secret(_text(node.args[0]))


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
            and not (_reads_secret(node) and not _is_bundled(_text(default)))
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


def _assignments(node: ast.AST) -> Iterator[tuple[str, ast.expr]]:
    """Each name an assignment or parameter default gives a value."""
    if isinstance(node, ast.Assign | ast.AnnAssign) and node.value:
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        for target in targets:
            if name := _name_of(target):
                yield name, node.value
    elif isinstance(node, ast.arguments):
        positional = [*node.posonlyargs, *node.args]
        defaulted = positional[len(positional) - len(node.defaults) :]
        for argument, value in zip(defaulted, node.defaults):
            yield argument.arg, value
        for argument, default in zip(node.kwonlyargs, node.kw_defaults):
            if default:
                yield argument.arg, default


def _imported_names(nodes: list[ast.AST]) -> set[str]:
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
        for key, value in zip(node.keys, node.values):
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                yield value, key.value, False
    elif isinstance(node, ast.Call):
        for keyword in node.keywords:
            if keyword.arg:
                counted = keyword.arg in _RUNTIME_ARGUMENTS
                yield keyword.value, keyword.arg, counted
        first = node.args[0] if node.args else None
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            default = _call_default(node)
            if default and _called(node) in {"get", "getenv"}:
                yield default, first.value, False
        yield from _option_slots(node)
        yield from _shape_slots(node, imported)


def _called_shapes(node: ast.Call) -> Iterator[dict[str, Any]]:
    """The SDK shapes whose callable ends the call's dotted name."""
    called = f".{_dotted(node.func)}"
    return (s for s in SDK_SHAPES if called.endswith(f".{s['callable']}"))


def _imports(imported: set[str], module: str) -> bool:
    return any(n == module or n.startswith(f"{module}.") for n in imported)


def _shape_slots(
    node: ast.Call, imported: set[str]
) -> Iterator[tuple[ast.expr, str, bool]]:
    for shape in _called_shapes(node):
        argument = shape["model_arg"]
        if not _imports(imported, shape["module"]):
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
_SCRIPT_NAME_METHODS = {
    "delete",
    "endsWith",
    "get",
    "has",
    "hasOwnProperty",
    "includes",
    "indexOf",
    "set",
    "startsWith",
}
_EQUALITY = {"==", "===", "!=", "!=="}
# `m in set([...])` compares with the items, as `m in {...}` does.
_PYTHON_COLLECTIONS = {"frozenset", "list", "set", "tuple"}
# A `[` after one of these words opens a list or a type, not a lookup.
_BEFORE_LIST = {
    "as",
    "await",
    "case",
    "default",
    "delete",
    "do",
    "else",
    "extends",
    "in",
    "keyof",
    "new",
    "of",
    "return",
    "satisfies",
    "throw",
    "typeof",
    "void",
    "yield",
}
# The keywords a regex literal can follow that no JSX attribute is likely named.
_STATEMENT_WORDS = {
    "await",
    "case",
    "delete",
    "do",
    "else",
    "return",
    "throw",
    "typeof",
    "void",
    "yield",
}
_CONDITION_WORDS = {"for", "if", "while", "with"}
_OPENING = {")": "(", "]": "[", "}": "{"}
# What ends a TypeScript type written after a value.
_AFTER_TYPE = {"", ",", ";", ":", "=", "?", "&&", "||", "??", "in"} | _EQUALITY
# A type runs on to the next line when that line starts with one of these, or
# the line before ends with one.
_TYPE_LEADS = {"|", "&", "."}
_TYPE_TRAILS = _TYPE_LEADS | {"as", "keyof", "satisfies", "typeof"}
# What a template literal holds up to its end or to the next `${`.
_TEMPLATE_CHUNK = r"(?:[^`\\$]|\\[\s\S]|\$(?!\{))*"
_SCRIPT_TOKEN = re.compile(
    r"(?P<string>\"(?:[^\"\\\n]|\\.)*\"|'(?:[^'\\\n]|\\.)*'"
    rf"|`{_TEMPLATE_CHUNK}`)"
    rf"|(?P<template>`{_TEMPLATE_CHUNK}\$\{{)"
    r"|(?P<comment>//[^\n]*|/\*(?s:.*?)(?:\*/|\Z))"
    # A backslash outside a string escapes, so a quote after it opens nothing.
    r"|(?P<word>[\w$]+)"
    r"|(?P<punct>\\.|===|!==|==|!=|=>|\?\.|\|\||&&|\?\?|\+\+|--|\S)"
)
# The rest of a template literal, from the `}` that closes a substitution.
_TEMPLATE_REST = re.compile(rf"(?P<template>\}}{_TEMPLATE_CHUNK}(?:`|\$\{{))")
# A longer regex literal is not read as one, so that each `/` costs a bounded time.
_REGEX_LIMIT = 1000
_REGEX_LITERAL = re.compile(
    r"(?P<regex>/(?:[^/\\\[\n]|\\.|\[(?:[^\]\\\n]|\\.)*\])+/[a-z]*)"
)
# How far back or ahead TypeScript type arguments and casts are followed.
_TYPE_TOKENS = 50
# The JSON and TOML patterns of the scan, but an unclosed string runs to the end
# of its line, or of the file for a block, so that it is read once.
_NAME_JSON_TOKEN = re.compile(
    r'(?P<string>"(?:[^"\\\n]|\\.)*"?)|(?P<comment>//[^\n]*|/\*(?s:.*?)(?:\*/|\Z))'
    r"|(?P<punct>[\[\]{}:,])|(?P<bare>[^\s\[\]{}:,\"/]+)"
)
_NAME_TOML_TOKEN = re.compile(
    r'(?P<block>"""(?s:.*?)(?:"""|\Z)|' + r"'''(?s:.*?)(?:'''|\Z))"
    r"|(?P<string>\"(?:[^\"\\\n]|\\.)*\"?|'[^'\n]*'?)|(?P<comment>#[^\n]*)"
    r"|(?P<punct>[\[\]{}=,])|(?P<bare>[^\s\[\]{}=,\"'#]+)"
)
# How many dotted parts of a TOML key are followed to its `=`.
_KEY_PARTS = 32
_EXPRESSION = re.compile(r"\$\{\{(?s:.*?)(?:\}\}|\Z)")
# How much space may stand between `==` or `!=` and the string compared.
_COMPARED_SPACE = 80
_COMPARED_BEFORE = re.compile(r"(?:==|!=)\s*['\"]$")
_COMPARED_AFTER = re.compile(r"['\"]\s*(?:==|!=)")
_YAML_EXPLICIT_KEY = re.compile(r"[ \t]*(?:-[ \t]+)*\?[ \t]+['\"]")
_YAML_COLON = re.compile(r"[ \t]*:")


def naming_spans(
    text: str, suffix: str, spans: Iterable[tuple[int, int]]
) -> set[tuple[int, int]]:
    """The spans where an ID is a key, a comparison or a lookup, not a model used.

    Python is read by its syntax tree, and by the JavaScript rules when it does
    not parse.
    """
    suffix = suffix.casefold()
    if suffix == ".py" and (tree := parse_python(text)) is not None:
        return _within(spans, _python_names(text, tree))
    if suffix == ".py" or suffix in _JS_SUFFIXES:
        return _within(spans, _script_names(text))
    if suffix in _YAML_SUFFIXES:
        named = _yaml_keys(text, spans)
    elif suffix == ".json":
        named = _within(spans, _json_keys(text))
    elif suffix == ".toml":
        named = _within(spans, _toml_keys(text))
    else:
        return set()
    return named | _compared_in_expression(text, spans)


def _within(
    spans: Iterable[tuple[int, int]], outer: Iterable[tuple[int, int]]
) -> set[tuple[int, int]]:
    """The spans that lie inside one of the `outer` ones, which do not overlap."""
    ordered = sorted(outer)
    starts = [start for start, _ in ordered]
    return {
        (start, end)
        for start, end in spans
        if (index := bisect_right(starts, start) - 1) >= 0 and end <= ordered[index][1]
    }


def _python_names(text: str, tree: ast.Module) -> Iterator[tuple[int, int]]:
    source = _PythonSource(text, 1 if text.startswith("\ufeff") else 0)
    for parent in ast.walk(tree):
        stack = list(_named_expressions(parent))
        while stack:
            node = stack.pop()
            if isinstance(node, ast.List | ast.Tuple | ast.Set):
                stack.extend(node.elts)
            elif (
                isinstance(node, ast.Call) and _dotted(node.func) in _PYTHON_COLLECTIONS
            ):
                stack.extend(node.args)
            elif _text(node):
                yield source.span(node)


def _named_expressions(node: ast.AST) -> Iterator[ast.expr]:
    """What `node` uses as a key, compares or looks up."""
    if isinstance(node, ast.Dict):
        yield from (key for key in node.keys if key)
    elif isinstance(node, ast.DictComp):
        yield node.key
    elif isinstance(node, ast.Compare):
        left = node.left
        for operator, right in zip(node.ops, node.comparators):
            if isinstance(operator, ast.Eq | ast.NotEq | ast.In | ast.NotIn):
                yield from (left, right)
            left = right
    elif isinstance(node, ast.MatchValue):
        yield node.value
    elif isinstance(node, ast.MatchMapping):
        yield from node.keys
    elif isinstance(node, ast.Subscript):
        # `Literal["..."]` is a type, as a TypeScript union is.
        if _dotted(node.value).rsplit(".", 1)[-1] != "Literal":
            yield node.slice
    elif (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in _PYTHON_NAME_METHODS
    ):
        yield from node.args[:1]


def _script_tokens(text: str) -> Iterator[re.Match[str]]:
    """Tokens, with the code inside `${}` read as code and each regex as one."""
    braces: list[bool] = []  # for each open brace, whether it is a `${`
    conditions: list[bool] = []  # for each open `(`, whether it holds a condition
    before: re.Match[str] | None = None
    previous: re.Match[str] | None = None
    divides = False  # whether a `/` here would divide what is before it
    position = 0
    while token := _SCRIPT_TOKEN.search(text, position):
        value = token.group()
        if value == "/" and _opens_regex(text, previous, divides, token.start()):
            end = token.start() + _REGEX_LIMIT
            token = _REGEX_LITERAL.match(text, token.start(), end) or token
        elif value == "{":
            braces.append(False)
        elif value == "}" and braces and braces.pop():
            if rest := _TEMPLATE_REST.match(text, token.start()):
                token = rest
            else:  # no backtick is left, so no later `}` can continue one
                braces.clear()
        if token.lastgroup == "template" and token.group().endswith("${"):
            braces.append(True)
        position = token.end()
        if token.lastgroup == "comment":
            continue
        closes_condition = False
        if value == "(":
            conditions.append(_is_condition(before, previous))
        elif value == ")" and conditions:
            closes_condition = conditions.pop()
        divides = not closes_condition and _ends_value(text, previous, token, divides)
        before, previous = previous, token
        yield token


def _is_condition(before: re.Match[str] | None, previous: re.Match[str] | None) -> bool:
    """Whether a `(` after these two tokens holds what `if` or `while` tests."""
    if previous is None or previous.group() not in _CONDITION_WORDS:
        return False
    return before is None or before.group() not in (".", "?.")


def _ends_value(
    text: str,
    previous: re.Match[str] | None,
    token: re.Match[str],
    divides: bool,
) -> bool:
    """Whether what ends with `token` is a value, so a `/` after it divides."""
    value = token.group()
    if token.lastgroup in ("string", "regex"):
        return True
    if token.lastgroup == "template":
        return value.endswith("`")
    if token.lastgroup == "word":
        return not _is_keyword(value, previous.group() if previous else "")
    if value == "!":  # TypeScript `n!` on the line of its value, not `!x`
        return divides and (
            previous is not None and "\n" not in text[previous.end() : token.start()]
        )
    # `<` starts a JSX closing tag, whose `/` opens nothing.
    return value in (")", "]", "}", "++", "--", "<")


def _is_keyword(word: str, before: str) -> bool:
    """Whether a word is one a list or a regex can follow; `a.default` is not."""
    return word in _BEFORE_LIST and before not in (".", "?.")


def _opens_regex(
    text: str, previous: re.Match[str] | None, divides: bool, slash: int
) -> bool:
    """Whether the `/` at `slash` starts a regex literal and does not divide."""
    if previous is None:
        return True
    value = previous.group()
    closes_tag = text.startswith(">", slash + 1)
    if value == "}":  # a JSX `{}`, an object, or a block that ended its line
        return not closes_tag and "\n" in text[previous.end() : slash]
    if divides:
        return False
    # `<Route default />` closes a tag; `return />/` does not.
    attribute = previous.lastgroup == "word" and value not in _STATEMENT_WORDS
    return not (closes_tag and attribute)


class _Script:
    """The tokens of JavaScript or TypeScript, comments left out."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.tokens = list(_script_tokens(text))
        self.closers: dict[int, int] = {}
        self.openers: dict[int, int] = {}  # the bracket each token is directly in
        self.arguments: dict[int, int] = {}  # the commas before it in that bracket
        self._match_brackets()

    def _match_brackets(self) -> None:
        opened: list[list[int]] = []  # [token index, commas so far]
        counts = dict.fromkeys(_OPENING.values(), 0)
        for index, token in enumerate(self.tokens):
            value = token.group()
            # A closer with no opener is text; unclosed inner ones are dropped.
            if value in _OPENING and counts[_OPENING[value]]:
                while True:
                    start = opened.pop()[0]
                    counts[self.tokens[start].group()] -= 1
                    if self.tokens[start].group() == _OPENING[value]:
                        break
                self.closers[start] = index
            if opened:
                self.openers[index], self.arguments[index] = opened[-1]
                if value == ",":
                    opened[-1][1] += 1
            if value in counts:
                opened.append([index, 0])
                counts[value] += 1

    def at(self, index: int) -> str:
        return self.tokens[index].group() if 0 <= index < len(self.tokens) else ""

    def new_line(self, index: int) -> bool:
        """Whether a line ends between the token at `index` and the one before."""
        gap = self.text[self.tokens[index - 1].end() : self.tokens[index].start()]
        return "\n" in gap

    def is_name(self, index: int) -> bool:
        return self.is_key(index) or self.is_compared(index) or self.is_looked_up(index)

    def after_cast(self, index: int) -> int:
        """The token after the value at `index` and its TypeScript cast, if any."""
        if self.at(index + 1) not in ("as", "satisfies"):
            return index + 1
        depth = 0
        for ahead in range(index + 2, index + _TYPE_TOKENS):
            value = self.at(ahead)
            if value in ("(", "[", "{", "<"):
                depth += 1
            elif depth and value in (")", "]", "}", ">"):
                depth -= 1
            elif not depth and (
                value in (")", "]", "}")
                or value in _AFTER_TYPE
                or self.ends_type(ahead)
            ):
                return ahead
        return index + 1

    def ends_type(self, index: int) -> bool:
        """Whether a line end before `index` ends the type, with no semicolon."""
        return (
            self.new_line(index)
            and self.at(index) not in _TYPE_LEADS
            and self.at(index - 1) not in _TYPE_TRAILS
        )

    def is_key(self, index: int) -> bool:
        """`"a": 1` or `["a"]: 1`; a `? :` branch is not a key."""
        close = self.after_cast(index)
        if self.at(index - 1) == "[" and self.at(close) == "]":
            start, end = index - 1, close
        else:
            start, end = index, close - 1
        after = end + 2 if self.at(end + 1) == "?" else end + 1
        return self.at(after) == ":" and self.starts_entry(start)

    def starts_entry(self, index: int) -> bool:
        before = self.at(index - 1)
        if index == 0 or before in ("{", ",", ";"):
            return True
        ends_value = before in (")", "]", "}") or (
            self.tokens[index - 1].lastgroup in ("word", "string")
        )
        return ends_value and self.new_line(index)

    def is_compared(self, index: int) -> bool:
        before, after = self.at(index - 1), self.at(self.after_cast(index))
        if before == "case" or before in _EQUALITY or after in _EQUALITY | {"in"}:
            return True
        # `["a", "b"].includes(m)`
        opener = self.openers.get(index)
        if opener is None or self.at(opener) != "[":
            return False
        if before not in ("[", ",") or after not in (",", "]"):
            return False
        end = self.after_array(opener)
        method = self.at(end + 1)
        return self.at(end) in (".", "?.") and method in ("includes", "indexOf")

    def after_array(self, opener: int) -> int:
        """Past the list at `opener`, with the parentheses and cast around it."""
        end = self.closers.get(opener, len(self.tokens)) + 1
        if not self.is_grouping(opener - 1):
            return end
        if self.at(end) in ("as", "satisfies"):
            ahead = range(end, end + _TYPE_TOKENS)
            end = next((i for i in ahead if self.at(i) == ")"), end)
        return end + 1 if self.at(end) == ")" else end

    def is_grouping(self, paren: int) -> bool:
        """Whether the `(` at `paren` groups a value and does not call one."""
        if self.at(paren) != "(":
            return False
        before = self.at(paren - 1)
        if paren and self.tokens[paren - 1].lastgroup == "word":
            return _is_keyword(before, self.at(paren - 2))
        return before not in (")", "]", ">", "?.")

    def is_looked_up(self, index: int) -> bool:
        """`p["a"]`, or the argument of a method such as `.get` that is a key."""
        before, after = self.at(index - 1), self.at(self.after_cast(index))
        if before == "(":
            return self.is_first_key(index - 1, after)
        if before == ",":
            return self.is_own_property(index) and after in (",", ")")
        return before == "[" and after == "]" and self.is_indexed(index - 1)

    def is_first_key(self, paren: int, after: str) -> bool:
        """Whether the first argument of the call at `paren` is a key."""
        method = self.before_types(paren - 1)
        if self.at(method - 1) not in (".", "?."):
            return False
        name = self.at(method)
        if name == "set":  # with one argument it stores a value
            end = self.closers.get(paren, len(self.tokens))
            comma = self.after_cast(paren + 1)
            return self.at(comma) == "," and comma + 1 < end
        return name in _SCRIPT_NAME_METHODS and after in (",", ")")

    def is_own_property(self, index: int) -> bool:
        """The second argument of `Object.hasOwn` or `hasOwnProperty.call`."""
        paren = self.openers.get(index)
        if paren is None or self.at(paren) != "(" or self.arguments[index] != 1:
            return False
        owner, dot, method = (self.at(paren - offset) for offset in (3, 2, 1))
        return dot == "." and (owner, method) in (
            ("Object", "hasOwn"),
            ("hasOwnProperty", "call"),
        )

    def before_types(self, end: int) -> int:
        """The token before the `<...>` that ends at `end`, or `end` itself."""
        depth = 0
        for index in range(end, max(end - _TYPE_TOKENS, -1), -1):
            depth += {">": 1, "<": -1}.get(self.at(index), 0)
            if not depth:
                return index if index == end else index - 1
        return end

    def is_indexed(self, bracket: int) -> bool:
        """Whether the `[` at `bracket` indexes what is before it."""
        before = bracket - 1
        if self.at(before) == "!":  # TypeScript `p!["a"]`
            before -= 1
        if before < 0 or self.new_line(bracket):
            return False
        if self.at(before) in (")", "]", "}", "?."):
            return True
        kind = self.tokens[before].lastgroup
        if kind == "word":
            return not _is_keyword(self.at(before), self.at(before - 1))
        return kind == "string"


def _script_names(text: str) -> Iterator[tuple[int, int]]:
    script = _Script(text)
    for index, token in enumerate(script.tokens):
        if token.lastgroup == "string" and script.is_name(index):
            yield token.span()


def _json_keys(text: str) -> Iterator[tuple[int, int]]:
    tokens = [m for m in _NAME_JSON_TOKEN.finditer(text) if m.lastgroup != "comment"]
    for token, after in pairwise(tokens):
        if token.lastgroup == "string" and after.group() == ":":
            yield token.span()


def _toml_keys(text: str) -> Iterator[tuple[int, int]]:
    """Strings that are part of a key or of a table header."""
    tokens = [m for m in _NAME_TOML_TOKEN.finditer(text) if m.lastgroup != "comment"]
    depth, header, end = 0, False, 0
    for index, token in enumerate(tokens):
        if index == 0 or "\n" in text[end : token.start()]:
            header = depth == 0 and token.group() == "["
        end = token.end()
        if token.group() in ("[", "{"):
            depth += 1
        elif token.group() in ("]", "}"):
            depth -= 1
        elif token.lastgroup == "string" and (header or _assigned(tokens, index)):
            yield token.span()


def _assigned(tokens: list[re.Match[str]], index: int) -> bool:
    """Whether `=` follows the key part at `index` and its dotted parts."""
    index += 1
    for _ in range(_KEY_PARTS):
        if index >= len(tokens) or not tokens[index].group().startswith("."):
            break
        index += 2 if tokens[index].group().endswith(".") else 1
    return index < len(tokens) and tokens[index].group() == "="


def _yaml_keys(text: str, spans: Iterable[tuple[int, int]]) -> set[tuple[int, int]]:
    """The quoted keys, written `"a":` or `? "a"`."""
    split = list(_lines(text))  # as the YAML reader splits them
    starts = [offset for offset, _ in split]
    lines: dict[int, tuple[int, int]] = {}  # where code ends, and a `? "` key starts
    keys = set()
    for start, end in spans:
        number = bisect_right(starts, start) - 1
        if number not in lines:
            begin, line = split[number]
            explicit = _YAML_EXPLICIT_KEY.match(line)
            lines[number] = (
                begin + len(_without_comment(line)),
                begin + explicit.end() if explicit else -1,
            )
        code_end, explicit_start = lines[number]
        quote = text[start - 1 : start]
        if end > code_end or quote not in ("'", '"') or text[end : end + 1] != quote:
            continue
        if start == explicit_start or _YAML_COLON.match(text, end + 1):
            keys.add((start, end))
    return keys


def _compared_in_expression(
    text: str, spans: Iterable[tuple[int, int]]
) -> set[tuple[int, int]]:
    """The spans compared with `==` or `!=` inside a `${{ }}` expression."""
    expressions = [
        m.span() for m in _EXPRESSION.finditer(text) if m.group().endswith("}}")
    ]
    return {
        (start, end)
        for start, end in _within(spans, expressions)
        if _COMPARED_BEFORE.search(text, max(start - _COMPARED_SPACE, 0), start)
        or _COMPARED_AFTER.match(text, end)
    }


# Python SDK calls with what they pass and read back, for the call-site check.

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
    # Counts only if the scan shows the provider is used at all.
    needs_evidence: bool = False

    def literal(self, name: str) -> str | None:
        """The string an argument is written as; None for anything else."""
        value = self.arguments.get(name)
        return (_text(value.node) or None) if value else None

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
        if key and not _is_none(node):
            entries = _entries(node)
            if entries is None:
                return "unread"
            changed = changed or entries[1]
            if key not in entries[0]:
                return "unread" if changed else "absent"
            inner = self.scope.resolve(entries[0][key])
            node, changed = inner.node, changed or inner.changed
        if _is_none(node):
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
        return _scalar(self.scope.resolve(entries[0]["type"]).node) == "text"


def _is_none(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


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

    def resolve(self, node: ast.expr) -> _Value:
        """A name bound once to a literal as that literal; else the node itself."""
        if not isinstance(node, ast.Name):
            return _Value(node)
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
        # Whether a loop variable or copy only reads items; decided once per name.
        self._read_only: dict[tuple[ast.AST, str, bool], bool] = {}
        self._depth = 0
        nodes: list[ast.AST] = [tree]
        for node in nodes:  # grows while it is walked: parents come first
            inner = node if isinstance(node, _SCOPES) else self.scope_of[node]
            for child in ast.iter_child_nodes(node):
                self.parents[child] = node
                self.scope_of[child] = inner
                nodes.append(child)
            if isinstance(node, _SCOPES):
                self.scopes.setdefault(node, _Scope())
            if isinstance(node, ast.Global | ast.Nonlocal):
                self.scopes[inner].declared.update(node.names)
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
                or name not in self.outside.held
                and (name not in self.outside.read or _is_flat(values[0], module))
                and all(
                    _only_sends(self.parents, use)
                    for use in self.names.get((tree, name), [])
                    if isinstance(use.ctx, ast.Load)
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
        if isinstance(parent, ast.Starred):
            outer = self.parents[parent]
            if isinstance(outer, ast.List | ast.Tuple | ast.Set):
                return self._keeps_copy(outer)
            return not isinstance(outer, ast.Call)
        if isinstance(parent, ast.Dict):
            return any(
                k is None and v is node for k, v in zip(parent.keys, parent.values)
            )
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
        if isinstance(parent, ast.For | ast.AsyncFor | ast.comprehension):
            if node is parent.iter:
                return self._keeps_items(parent)
            return _only_looks(node, parent)
        if isinstance(parent, ast.BinOp):
            return not isinstance(parent.op, ast.Add) or self._keeps_copy(parent)
        if isinstance(parent, ast.Return):
            return True
        return _only_looks(node, parent)

    def _keeps_items(self, loop: ast.For | ast.AsyncFor | ast.comprehension) -> bool:
        """Whether the items a loop hands out are only read."""
        return self._keeps_name(loop.target, loop.iter, copy=False)

    def _keeps_copy(self, copy: ast.AST) -> bool:
        """Whether the items a shallow copy shares are left as they are."""
        parent = self.parents[copy]
        if isinstance(parent, ast.Assign) and len(parent.targets) == 1:
            return self._keeps_name(parent.targets[0], copy, copy=True)
        if self._depth >= _LOOP_DEPTH:  # as in `a + [b] + [c] + ...`
            return False
        self._depth += 1
        kept = self._keeps(copy)
        self._depth -= 1
        return kept

    def _keeps_name(self, target: ast.expr, source: ast.AST, copy: bool) -> bool:
        """Whether no use of `target` changes the items it got from `source`."""
        if not isinstance(target, ast.Name):
            return False
        if target.id in self.scopes[self.scope_of[target]].declared:
            return False
        key = (self.scope_of[source], target.id)
        found = (*key, copy)
        if found not in self._read_only:
            if self._depth >= _LOOP_DEPTH:
                return False
            # Until shown, and for a loop onto itself; a copy of itself is fine.
            self._read_only[found] = copy
            self._depth += 1
            uses = self.names.get(key, [])
            self._read_only[found] = all(self._keeps_use(use, copy) for use in uses)
            self._depth -= 1
        return self._read_only[found]

    def _keeps_use(self, use: ast.Name, copy: bool) -> bool:
        parent = self.parents[use]
        if not isinstance(use.ctx, ast.Load):
            # `item |= ...` changes the item in place; a copy only itself.
            return copy or not isinstance(parent, ast.AugAssign)
        if copy and isinstance(parent, ast.Attribute):
            added = parent.attr in {"append", "extend", "insert"}
            return added or self._keeps(use)
        if copy and isinstance(parent, ast.Subscript):
            stored = not isinstance(parent.ctx, ast.Load)  # replaces an entry,
            stored &= not isinstance(self.parents[parent], ast.AugAssign)  # not `|=`
            return stored or self._keeps(use)
        return self._keeps(use)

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
        _sdk_shape(call) is not None or _dotted(call.func) in _READERS
    )


def _only_sends(parents: dict[ast.AST, ast.AST], use: ast.expr) -> bool:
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


def _item_read(parents: dict[ast.AST, ast.AST], node: ast.expr) -> ast.expr | None:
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


def _use_of_imported(parents: dict[ast.AST, ast.AST], node: ast.expr) -> str | None:
    """What another file's use of a value may do to it.

    None when it cannot change it, `read` when it keeps an item of it, else
    `held`.
    """
    if _only_sends(parents, node):
        return None
    parent = parents[node]
    looped = isinstance(parent, ast.For | ast.AsyncFor | ast.comprehension)
    if looped and node is parent.iter:  # type: ignore[attr-defined]
        return "read"
    item = _item_read(parents, node)
    if item is None:
        return "held"
    while (inner := _item_read(parents, item)) is not None:
        item = inner
    return None if _only_sends(parents, item) else "read"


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
            for key, value in zip(node.keys, node.values)
        ]
    elif isinstance(node, ast.Call) and _dotted(node.func) == "dict":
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
            targets = parent.targets if isinstance(parent, ast.Assign) else None
            for target in targets or [parent.target]:  # type: ignore[union-attr]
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
            self.leaves |= _dotted(parent.func) not in _READERS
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
            target, body = loop.target, loop  # type: ignore[attr-defined]
        if not isinstance(target, ast.Name):
            return False
        for node in ast.walk(body):
            if isinstance(node, ast.Attribute) and node.attr == "type":
                checked: ast.expr = node.value
            elif isinstance(node, ast.Call) and node.args:
                if _dotted(node.func) not in {"isinstance", "hasattr", "getattr"}:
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
    return next((s for s in _called_shapes(node) if "provider" in s), None)


def python_calls(text: str, outside: Outside = NOTHING_OUTSIDE) -> list[Call] | None:
    """The calls of a Python file to an SDK whose rules can be checked.

    None when a file that may hold one does not parse.
    """
    if not any(
        shape["callable"].rsplit(".", 1)[-1] in text
        for shape in SDK_SHAPES
        if "provider" in shape
    ):
        return []
    tree = parse_python(text)
    if tree is None:
        return None
    nodes = _relevant_nodes(tree)
    imported = _imported_names(nodes)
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


def imports_sdk(text: str, provider: str) -> bool:
    """Whether a Python file imports an SDK of `provider`."""
    modules = {s["module"] for s in SDK_SHAPES if s.get("provider") == provider}
    if not any(module in text for module in modules):
        return False
    tree = parse_python(text)
    if tree is None:
        return False
    imported = _imported_names(_relevant_nodes(tree))
    return any(_imports(imported, module) for module in modules)


def _call(
    scopes: _Scopes, node: ast.Call, shape: dict[str, Any], imported: set[str]
) -> Call:
    scope = scopes.scopes[scopes.scope_of[node]]
    arguments, unread = _arguments(node, scope)
    unread_fields = _merge_body(arguments, shape.get("body_arg"), scope)
    response = _Response(scopes, node)
    return Call(
        node.lineno,
        shape["provider"],
        shape["api"],
        _imports(imported, shape["module"]),
        arguments,
        unread,
        scope,
        response.reads_first_block,
        response.leaves,
        unread_fields=unread_fields,
        via_threads="threads" in _dotted(node.func).split("."),
    )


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
        elif isinstance(node, ast.Call) and _called(node) == "import_module":
            roots = _imported_module(node)
        elif isinstance(node, ast.Subscript) and _dotted(node.value) == "sys.modules":
            roots = _module_named(_text(node.slice))
        return {(*root, *reversed(after)) for root in roots}


def _looks_up_a_module(node: ast.AST) -> bool:
    if isinstance(node, ast.Call):
        return _called(node) == "import_module"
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
    name = _text(call.args[0]) if call.args else ""
    rest = name.lstrip(".")
    above = len(name) - len(rest) - 1
    if above < 0:
        return _module_named(name)
    argument = call.args[1] if len(call.args) > 1 else _keyword(call, "package")
    package = _text(argument) if argument else ""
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
            if _dotted(node.func) in _ATTRIBUTE_WRITERS and len(node.args) > 1:
                name = _text(node.args[1]) or "*"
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
