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
from dataclasses import dataclass, replace
from functools import lru_cache
from typing import Any

from . import pricing, retirements
from .redaction import redact_secrets

MODEL_PREFIX = re.compile(
    r"^(?:openrouter/(?:[A-Za-z0-9_-]+/)?)?(?:(?:anthropic|openai|google|xai|x-ai|deepseek|qwen|alibaba|typesafe|z-ai|zai|moonshot|minimax|mistral|meta|cohere)/)?(?:kimi-[A-Za-z0-9]|muse-[A-Za-z0-9]|minimax-m[0-9]|mistral-large-[0-9]|command-a-plus-[0-9]|gpt-[A-Za-z0-9]|claude-[A-Za-z0-9]|gemini-[A-Za-z0-9]|grok-[A-Za-z0-9]|deepseek-[A-Za-z0-9]|qwen[A-Za-z0-9]|glm-[A-Za-z0-9]|jev-[A-Za-z0-9]|o[1-9](?:-|$))",
    re.IGNORECASE,
)

# Calls whose model argument is positional or has another name; `model=`
# keywords need no row. A row applies only in a file that imports `module`.
# `callable` is matched on the end of the dotted call name, and `model_arg` is
# a position (from 0) or a keyword.
SDK_SHAPES: tuple[dict[str, Any], ...] = (
    # https://platform.claude.com/docs/en/api/messages/create
    {"module": "anthropic", "callable": "messages.create", "model_arg": "model"},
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
_QUOTED = re.compile(
    r"(?P<quote>['\"])(?P<value>[A-Za-z0-9][A-Za-z0-9._:/-]*)(?P=quote)"
)
_BACKTICKED = re.compile(r"`(?P<value>[A-Za-z0-9][A-Za-z0-9._:/-]*)`")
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
# A key with one of these holds a credential: by position, only a bundled
# model ID is read from it.
_SECRET_PARTS = ("apikey", "credential", "passphrase", "passwd", "password", "secret")
# Whole words.
_SECRET_WORDS = {
    "access",
    "auth",
    "authorization",
    "bearer",
    "cookie",
    "cookies",
    "cred",
    "creds",
    "jwt",
    "oauth",
    "passcode",
    "pin",
    "psw",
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
_FILE_NAME = re.compile(
    r"\.(?:bin|ckpt|csv|gguf|h5|joblib|js|json|md|onnx|pkl|pt|pth|py|safetensors|"
    r"toml|ts|txt|yaml|yml)$",
    re.IGNORECASE,
)
_TEMPLATE = re.compile(r"\$\{|\{\{|\$\(|^\$[A-Za-z_]|^process\.env\b")


@dataclass(frozen=True)
class Position:
    line: int
    start: int
    end: int
    value: str
    key: str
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
    below: bool = False  # in a mapping, list or table under a secret-marked key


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
        or word.endswith(("key", "keys", "token", "tokens", "pass"))
        or any(part in word for part in _SECRET_PARTS)
        for word in words
    )


def _names_model(key: str) -> bool:
    return _is_model_key(key) and not _marks_secret(key)


def _is_bundled_id(value: str) -> bool:
    """Whether a bundled price or retirement row has exactly this ID, in any case."""
    wanted = value.casefold()
    return any(
        model.casefold() == wanted
        for table in (pricing.PUBLIC_PRICING, retirements.PUBLIC_RETIREMENTS)
        for _, model in table
    )


def _kind(hit: _Hit) -> str | None:
    """How a value at a model key is reported; None when it is not reported."""
    secret = hit.below or _marks_secret(hit.key)
    if not (_is_model_key(hit.key) or hit.runtime or hit.nested):
        return None
    value = hit.value
    if redact_secrets(value) != value:
        return None
    if secret:
        # A family prefix is no proof here: `o1-…` can start a password. Quoted
        # family strings are still reported by `_family_strings`.
        named = _is_model_key(hit.key) and not hit.nested
        return "reference" if named and _is_bundled_id(value) else None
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


def scan_positions(text: str, suffix: str) -> list[Position]:
    """Every model reference, runtime-built model and skipped value in `text`."""
    suffix = suffix.casefold()
    starts = _line_starts(text)
    found: dict[tuple[int, int], Position] = {}
    covered: list[tuple[int, int]] = []
    family = list(_family_strings(text, suffix))
    ends = {start: end for start, end, _ in family}
    # Nested values come last: one already reported is not counted again.
    for hit in sorted(_position_hits(text, suffix), key=lambda item: item.nested):
        kind = _kind(hit)
        if kind is None or (hit.nested and hit.start in ends):
            continue
        end = ends.get(hit.start, hit.end)
        if kind == "reference" and end < hit.end and text[end] == "@":
            continue  # `gpt-4@001` keeps the verdict of `gpt-4`
        line = bisect_right(starts, hit.start)
        found.setdefault(
            (hit.start, hit.end),
            Position(line, hit.start, hit.end, hit.value, hit.key, kind),
        )
        if kind == "reference":
            covered.append((hit.start, hit.end))
    covered.sort()
    begins = [start for start, _ in covered]
    for start, end, value in family:
        index = bisect_right(begins, start) - 1
        if (index >= 0 and start < covered[index][1]) or (start, end) in found:
            continue
        line = bisect_right(starts, start)
        found[(start, end)] = Position(
            line, start, end, value, "", "reference", by_position=False
        )
    return sorted(found.values(), key=lambda item: (item.start, item.end))


def _line_starts(text: str) -> list[int]:
    """Offsets where each line of `str.splitlines` begins."""
    starts = [0]
    for line in text.splitlines(keepends=True):
        starts.append(starts[-1] + len(line))
    return starts[:-1] or [0]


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
        if (parsed := _python_hits(text)) is not None:
            return parsed
        return _below(_script_hits(text), _script_secret_spans(text))
    if suffix in _JS_SUFFIXES:
        return _below(_script_hits(text), _script_secret_spans(text))
    if suffix in _YAML_SUFFIXES:
        return _below(_yaml_hits(text), _yaml_secret_spans(text))
    if suffix == ".json":
        hits = _token_hits(text, _JSON_TOKEN, ":")
        return _below(hits, _token_secret_spans(text, _JSON_TOKEN, ":"))
    if suffix == ".toml":
        return _below(
            [*_token_hits(text, _TOML_TOKEN, "="), *_toml_table_hits(text)],
            [
                *_token_secret_spans(text, _TOML_TOKEN, "="),
                *_toml_secret_tables(text),
            ],
        )
    return []


# What sits below a key that marks a secret, as spans of the text.


def _below(hits: Iterable[_Hit], spans: Iterable[tuple[int, int]]) -> Iterable[_Hit]:
    """The hits, with those inside one of the spans marked."""
    merged: list[tuple[int, int]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    if not merged:
        return hits
    starts = [start for start, _ in merged]
    return [
        replace(hit, below=True)
        if (index := bisect_right(starts, hit.start) - 1) >= 0
        and hit.start < merged[index][1]
        else hit
        for hit in hits
    ]


def _closing(text: str, offset: int, pattern: re.Pattern[str]) -> int:
    """Where the bracket at `offset` closes; the end of the text when it does not."""
    depth = 0
    for token in _tokens(pattern, text, offset):
        if token.group() in ("[", "{"):
            depth += 1
        elif token.group() in ("]", "}"):
            depth -= 1
            if not depth:
                return token.end()
    return len(text)


def _token_secret_spans(
    text: str, pattern: re.Pattern[str], separator: str
) -> Iterator[tuple[int, int]]:
    """The JSON and TOML objects and arrays held by a secret-marked key."""
    tokens = [m for m in _tokens(pattern, text) if m.lastgroup != "comment"]
    closers = _closers(tokens)
    for index in range(1, len(tokens) - 1):
        opener = tokens[index + 1]
        if tokens[index].group() != separator:
            continue
        first = index - 1
        # A dotted key holds names only: stopping at punctuation keeps this linear.
        while (
            first
            and tokens[first - 1].lastgroup != "punct"
            and (
                tokens[first].group()[0] == "." or tokens[first - 1].group()[-1] == "."
            )
        ):
            first -= 1
        name = " ".join(t.group().strip("\"'") for t in tokens[first:index])
        if not _marks_secret(name):
            continue
        if opener.group() not in ("[", "{"):
            yield opener.span()
        else:
            close = closers.get(index + 1)
            yield opener.start(), len(text) if close is None else tokens[close].end()


def _toml_secret_tables(text: str) -> Iterator[tuple[int, int]]:
    """The TOML tables whose header marks a secret, up to the next header."""
    depth, begin = 0, None
    for token in _TOML_TOKEN.finditer(text):
        value = token.group()
        if value == "[" and not depth:
            line = text.rfind("\n", 0, token.start()) + 1
            if not text[line : token.start()].strip():
                stop = text.find("\n", token.start())
                rest = text[token.start() : len(text) if stop < 0 else stop]
                if header := _TOML_HEADER.fullmatch(rest.strip()):
                    if begin is not None:
                        yield begin, token.start()
                    name = header[1].replace('"', "").replace("'", "")
                    begin = token.start() if _marks_secret(name) else None
        if value in ("[", "{"):
            depth += 1
        elif value in ("]", "}"):
            depth = max(depth - 1, 0)
    if begin is not None:
        yield begin, len(text)


# `client secrets:` names a block although `_YAML_KEY` reads no key with spaces.
_YAML_SPACED_KEY = re.compile(
    r"^[ \t]*(?:-[ \t]+)*(?P<key>[^\s#\-\[\]{}'\"&*!|>:][^\s:#\[\]{}'\"]*"
    r"(?:[ \t]+[^\s:#\[\]{}'\"]+)*)"
    r"[ \t]*:(?=\s|$)"
)
_FLOW_SPACED_KEY = re.compile(
    r"[{,][ \t]*(?P<key>[^\s#\-\[\]{}'\"&*!|>:,][^\s:#\[\]{}'\",]*"
    r"(?:[ \t]+[^\s:#\[\]{}'\",]+)+)[ \t]*:(?=\s|$)"
)


def _yaml_secret_spans(text: str) -> Iterator[tuple[int, int]]:
    """The YAML blocks and flow collections held by a secret-marked key."""
    block: tuple[int, bool, int] | None = None  # key column, takes items, start
    end = 0  # of the last flow collection
    for offset, line in _lines(text):
        code = _without_comment(line).rstrip()
        if block is not None:
            column, takes_items, begin = block
            stripped = code.lstrip()
            indent = len(code) - len(stripped)
            item = stripped == "-" or stripped.startswith("- ")
            if (
                not code
                or indent > column
                or (takes_items and item and indent == column)
            ):
                continue
            yield begin, offset
            block = None
        quoted = [m.span() for m in re.finditer(_STRING, code)]
        opens = [start for start, _ in quoted]
        spaced = _YAML_SPACED_KEY.match(code)
        keys = [*_YAML_KEY.finditer(code), *_FLOW_SPACED_KEY.finditer(code)]
        keys.sort(key=lambda match: match.start("key"))
        for match in filter(None, (spaced, *keys)):
            column = match.start("key")
            if offset + column < end:
                continue
            inside = bisect_left(opens, column) - 1
            if inside >= 0 and column < quoted[inside][1]:
                continue
            if not _marks_secret(match["key"].strip("\"'")):
                continue
            # Both patterns can match nothing, so `match` never returns None.
            after = _SPACES.match(code, match.end()).end()  # type: ignore[union-attr]
            value = _YAML_DECORATION.match(code, after).end()  # type: ignore[union-attr]
            if code.startswith(("{", "["), value):
                end = _closing(text, offset + value, _FLOW_BRACKET)
                yield offset + value, end
            elif value == len(code) or code.startswith(("|", ">"), value):
                block = (column, value == len(code), offset + len(line))
                break
    if block is not None:
        yield block[2], len(text)


def _script_secret_spans(text: str) -> Iterator[tuple[int, int]]:
    """The object and array literals held by a secret-marked key or name."""
    brackets = {
        token.start()
        for token in _tokens(_SCRIPT_TOKEN, text)
        if token.lastgroup == "punct"
    }
    end = 0
    for match in _SCRIPT_OPENER.finditer(text):
        start = match.start("open")
        secret = _marks_secret(match["key"].strip("\"'"))
        if secret and start >= end and start in brackets:
            end = _closing(text, start, _SCRIPT_TOKEN)
            yield start, end


# JSON and TOML: a key is the token before the separator.

# A block comment; `unclosed` matches when it never closes.
_BLOCK_COMMENT = r"|/\*(?s:.*?)(?:\*/|(?P<unclosed>\Z))"
_AFTER_UNCLOSED: dict[re.Pattern[str], re.Pattern[str]] = {}


def _commented(source: str) -> re.Pattern[str]:
    """The tokens of `source`, which says `<block>` where block comments go."""
    pattern = re.compile(source.replace("<block>", _BLOCK_COMMENT))
    _AFTER_UNCLOSED[pattern] = re.compile(source.replace("<block>", ""))
    return pattern


def _tokens(
    pattern: re.Pattern[str], text: str, offset: int = 0
) -> Iterator[re.Match[str]]:
    """`pattern.finditer`, taking a `/*` that never closes as no comment.

    Looking for its end again at every later `/*` would take quadratic time, and
    one inside a regular expression must not hide the brackets after it.
    """
    for token in pattern.finditer(text, offset):
        if "unclosed" in pattern.groupindex and token["unclosed"] is not None:
            yield from _AFTER_UNCLOSED[pattern].finditer(text, token.start() + 1)
            return
        yield token


_JSON_TOKEN = _commented(
    r'(?P<string>"(?:[^"\\\n]|\\.)*")|(?P<comment>//[^\n]*<block>)'
    r"|(?P<punct>[\[\]{}:,])|(?P<bare>[^\s\[\]{}:,\"/]+)"
)
_TOML_TOKEN = re.compile(
    r'(?P<block>"""(?s:.*?)"""|' + r"'''(?s:.*?)''')"
    r"|(?P<string>\"(?:[^\"\\\n]|\\.)*\"|'[^'\n]*')|(?P<comment>#[^\n]*)"
    r"|(?P<punct>[\[\]{}=,])|(?P<bare>[^\s\[\]{}=,\"'#]+)"
)


def _token_hits(text: str, pattern: re.Pattern[str], separator: str) -> Iterator[_Hit]:
    tokens = [m for m in _tokens(pattern, text) if m.lastgroup != "comment"]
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


_TOML_HEADER = re.compile(
    r"\[+((?:[\w.\- \t]|\"(?:[^\"\\\n]|\\.)*\"|'[^'\n]*')+)\]+[ \t]*(?:#.*)?"
)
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
_YAML_MAPPING = re.compile(r"(?:[^'\"\[{]*?|" + _STRING + r")[ \t]*:(?:\s|$)")
_FLOW_TOKEN = re.compile(
    rf"(?P<string>{_STRING})|(?P<comment>(?<!\S)#[^\n]*)|(?P<punct>[\[\]{{}},])"
    r"|(?P<bare>[^\s\[\]{},'\"#][^\[\]{},#\r\n]*)"
)
# The same for finding where a collection closes: a bare word also ends at `: `,
# so that a quote after it starts a string.
_FLOW_BRACKET = re.compile(
    rf"(?P<string>{_STRING})|(?P<comment>(?<!\S)#[^\n]*)|(?P<punct>[\[\]{{}},:])"
    r"|(?P<bare>[^\s\[\]{},'\"#:](?:[^\[\]{},#\r\n:]|:(?!\s))*)"
)
_YAML_NOT_TEXT = {"", "~", "null", "true", "false"}
_YAML_ENTRY = re.compile(
    r"[ \t]*(?P<key>\"[^\"]*\"|'[^']*'|[^\s:#\"'\[\]{}-][^\s:#]*)[ \t]*:[ \t]+"
    r"(?P<value>\S.*)"
)
# One `key: value` entry of an object written as `{...}`.
_PAIR = re.compile(
    r"\s*(?P<key>\"[^\"\n]*\"|'[^'\n]*'|[\w$.\-]+)\s*:\s*"
    r"(?:(?P<string>"
    + _STRING
    + r"|`[^`]*`)|(?P<bare>[^\s,{}\[\]\"'`](?:[^,{}\[\]\n]*[^\s,{}\[\]])?))"
    r"\s*(?:,|(?=\}))"
)


def _without_comment(line: str) -> str:
    for match in _YAML_COMMENT.finditer(line):
        if not match.group("string"):
            return line[: match.start()]
    return line


def _yaml_hits(text: str) -> Iterator[_Hit]:
    block: int | None = None  # indent of the key that opened a block scalar
    listing: tuple[str, int, int | None] | None = None  # key, indent, item indent
    child: int | None = None  # indent of the entries of a mapping under it
    for offset, line in _lines(text):
        indent = len(line) - len(line.lstrip())
        if block is not None:
            if not line.strip() or indent > block:
                continue
            block = None
        code = _without_comment(line).rstrip()
        if not code:
            continue
        item = _YAML_ITEM.fullmatch(code)
        if listing and item and indent >= listing[1]:
            key, key_indent, item_indent = listing
            if item_indent in (None, indent):
                listing = (key, key_indent, indent)
                if not _YAML_MAPPING.match(item["item"]):
                    yield from _yaml_value(
                        text, offset + item.start("item"), item["item"], key
                    )
        elif listing and indent <= listing[1]:
            listing = None
        elif listing and not item and listing[2] is None and _names_model(listing[0]):
            child = indent if child is None else child
            if indent == child and (entry := _YAML_ENTRY.fullmatch(code)):
                yield from _entry_hits(offset, entry)
        quoted = [m.span() for m in re.finditer(_STRING, code)]
        opens = [start for start, _ in quoted]
        for match in _YAML_KEY.finditer(code):
            column = match.start("key")
            inside = bisect_left(opens, column) - 1
            if inside >= 0 and column < quoted[inside][1]:
                continue
            key = match["key"].strip("\"'")
            # Both patterns can match nothing, so `match` never returns None;
            # the type stubs cannot say so.
            after = _SPACES.match(code, match.end()).end()  # type: ignore[union-attr]
            start = _YAML_DECORATION.match(code, after).end()  # type: ignore[union-attr]
            if code.startswith(("|", ">"), start):
                block = column
            elif not _is_model_key(key):
                continue
            elif start == len(code):
                listing, child = (key, column, None), None
            else:
                stop = None
                if match.group().lstrip().startswith(("{", ",")) and not (
                    code.startswith(("'", '"', "[", "{", "$"), start)
                ):
                    stop = _FLOW_END.search(code, start)
                rest = code[start : stop.start() if stop else None].rstrip()
                yield from _yaml_value(text, offset + start, rest, key)


def _entry_hits(offset: int, entry: re.Match[str]) -> Iterator[_Hit]:
    value, key = entry["value"], entry["key"].strip("\"'")
    start = offset + entry.start("value")
    if value.startswith(("'", '"')):
        if quoted := re.match(_STRING, value):
            yield _nested(_quoted_hit(start, quoted[0], key))
    elif value[0] not in "[{|>&*!$" and value.casefold() not in _YAML_NOT_TEXT:
        yield _nested(_Hit(start, start + len(value), value, key))


def _pair_hits(text: str, offset: int, bare: bool) -> Iterator[_Hit]:
    """The entries of the `{...}` at `offset`, up to the first nested value."""
    position = offset + 1
    while pair := _PAIR.match(text, position):
        key = pair["key"].strip("\"'")
        if string := pair["string"]:
            yield _nested(_quoted_hit(pair.start("string"), string, key))
        elif bare and (value := pair["bare"] or "").casefold() not in (_YAML_NOT_TEXT):
            start = pair.start("bare")
            yield _nested(_Hit(start, start + len(value), value, key))
        position = pair.end()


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
            yield from _pair_hits(text, offset, bare=True)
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
_SCRIPT_COMMENT = re.compile(rf"(?P<string>{_SCRIPT_STRING})|//|/\*")
_SCRIPT_ENV = re.compile(
    r"(?:process|import\.meta)\.env(?:\.\w+|\[[^\]]*\])"
    rf"(?:[ \t]*(?:\|\||\?\?)[ \t]*(?P<default>{_SCRIPT_STRING}))?"
)
_SCRIPT_ENV_NAME = re.compile(r"env(?:\.|\[\s*['\"`])([\w\-]+)")
_SCRIPT_ITEM = re.compile(
    rf"\s*(?:(?P<string>{_SCRIPT_STRING})|[\w$.]+)\s*(?:,|(?=\]))"
)


def _script_hits(text: str) -> Iterator[_Hit]:
    for offset, line in _lines(text):
        if line.lstrip().startswith(("//", "*", "/*", "#")):
            continue
        for comment in _SCRIPT_COMMENT.finditer(line):
            if not comment.group("string"):
                line = line[: comment.start()]
                break
        for match in _SCRIPT_KEY.finditer(line):
            key = match["key"].strip("\"'")
            if _is_model_key(key):
                yield from _script_value(text, offset + match.end(), key)


def _script_value(text: str, offset: int, key: str) -> Iterator[_Hit]:
    quoted = re.compile(_SCRIPT_STRING).match(text, offset)
    if quoted:
        yield _quoted_hit(offset, quoted[0], key)
        return
    env = _SCRIPT_ENV.match(text, offset)
    if env:
        name = _SCRIPT_ENV_NAME.search(env[0])
        secret = name is not None and _marks_secret(name[1])
        # `|| ""` is no default.
        if env["default"] and len(env["default"]) > 2 and not secret:
            yield _quoted_hit(env.start("default"), env["default"], key)
        else:
            yield _Hit(offset, env.end(), env[0], key, runtime=True)
        return
    if text.startswith("{", offset) and _names_model(key):
        yield from _pair_hits(text, offset, bare=False)
    elif text.startswith("[", offset):
        position = offset + 1
        while item := _SCRIPT_ITEM.match(text, position):
            if item["string"]:
                yield _quoted_hit(item.start("string"), item["string"], key)
            position = item.end()


# A quoted string ends with its line, so a stray apostrophe hides no bracket.
_SCRIPT_TOKEN = _commented(
    r"(?P<string>\"(?:[^\"\\\n]|\\.)*\"|'(?:[^'\\\n]|\\.)*'|`(?:[^`\\]|\\.)*`)"
    r"|(?P<comment>//[^\n]*<block>)|(?P<punct>[\[\]{}])"
)
# `name = {`, `name: [` and `name: Type = {`.
_SCRIPT_OPENER = re.compile(
    r"(?<![\w$.\-])(?<!\bcase )(?P<key>\"[^\"\\\n]+\"|'[^'\\\n]+'|[A-Za-z_$][\w$.]*)"
    r"\??\s*(?:(?::[^=\n{};]{0,200})?=|:)\s*(?P<open>[\[{])"
)


# Python, by its syntax tree.


def _python_hits(text: str) -> list[_Hit] | None:
    """The hits of a Python file, or None when it does not parse."""
    skip = 1 if text.startswith("\ufeff") else 0
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(text[skip:])
        nodes = _relevant_nodes(tree)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None
    source = _PythonSource(text, skip)
    imported = _imported_names(nodes)
    slots = [slot for node in nodes for slot in _model_slots(node, imported)]
    bound = source.bound_names(nodes, slots)
    hits = [hit for slot in slots for hit in source.hits(*slot, bound)]
    secret = [source.span(value) for node in nodes for value in _secret_values(node)]
    return list(_below(hits, secret))


def _chain(node: ast.expr) -> list[str]:
    """The names of a target such as `a.b["c"]`, outermost first."""
    names: list[str] = []
    while isinstance(node, ast.Attribute | ast.Subscript):
        names.append(
            node.attr if isinstance(node, ast.Attribute) else _text(node.slice)
        )
        node = node.value
    if isinstance(node, ast.Name):
        names.append(node.id)
    return names[::-1]


def _is_container(node: ast.expr) -> bool:
    if isinstance(node, ast.Call):
        return _called(node) == "dict"
    return isinstance(node, ast.Dict | ast.List | ast.Tuple | ast.Set)


def _secret_values(node: ast.AST) -> Iterator[ast.expr]:
    """The values this node puts below a name that marks a secret."""
    if isinstance(node, ast.Assign | ast.AnnAssign) and node.value:
        for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
            *above, name = _chain(target) or [""]
            if any(map(_marks_secret, above)) or (
                _marks_secret(name) and _is_container(node.value)
            ):
                yield node.value
    elif isinstance(node, ast.Dict):
        for key, value in zip(node.keys, node.values):
            if key and _marks_secret(_text(key)) and _is_container(value):
                yield value
    elif isinstance(node, ast.Call):
        for keyword in node.keywords:
            secret = keyword.arg is not None and _marks_secret(keyword.arg)
            if secret and _is_container(keyword.value):
                yield keyword.value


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
        for field in node._fields:
            child = getattr(node, field, None)
            for item in child if isinstance(child, list) else (child,):
                if isinstance(item, ast.AST) and not isinstance(item, _LEAF_NODES):
                    stack.append(item)
    found.reverse()
    return found


class _PythonSource:
    """Maps `ast` positions (UTF-8 columns, `\\n`-style lines) to text offsets."""

    def __init__(self, text: str, skip: int) -> None:
        self.text = text
        self.starts = [skip, *(m.end() for m in re.finditer(r"\r\n|\r|\n", text))]
        self.encoded: dict[int, bytes | None] = {}

    def offset(self, line: int, column: int) -> int:
        start = self.starts[line - 1]
        if line not in self.encoded:
            end = self.starts[line] if line < len(self.starts) else len(self.text)
            code = self.text[start:end]
            # In an ASCII line a byte column already is a character column.
            self.encoded[line] = None if code.isascii() else code.encode("utf-8")
        encoded = self.encoded[line]
        if encoded is None:
            return start + column
        return start + len(encoded[:column].decode("utf-8", "ignore"))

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
        at_position = {
            id(part)
            for expression, key, _ in slots
            for part in _values(expression)
            if (value := _text(part)) and _kind(_Hit(0, 0, value, key)) is not None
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
        return any(match["value"] == value for match in _QUOTED.finditer(written))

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
            # A literal beside a secret lookup is that secret's fallback.
            secret = any(_reads_secret(value) for value in node.values)
            stack.extend(v for v in node.values if not (secret and _text(v)))
        elif isinstance(node, ast.IfExp):
            stack.extend((node.body, node.orelse))
        elif isinstance(node, ast.List | ast.Tuple | ast.Set):
            stack.extend(node.elts)
        elif (
            (default := _call_default(node))
            and not _is_empty(default)
            and not _reads_secret(node)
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


def _shape_slots(
    node: ast.Call, imported: set[str]
) -> Iterator[tuple[ast.expr, str, bool]]:
    called = f".{_dotted(node.func)}"
    for shape in SDK_SHAPES:
        module, argument = shape["module"], shape["model_arg"]
        if not called.endswith(f".{shape['callable']}") or not any(
            name == module or name.startswith(f"{module}.") for name in imported
        ):
            continue
        if isinstance(argument, int):
            if len(node.args) > argument:
                yield node.args[argument], "model", True
        else:
            for keyword in node.keywords:
                if keyword.arg == argument:
                    yield keyword.value, "model", True
