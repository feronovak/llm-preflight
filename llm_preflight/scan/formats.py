"""Reading each format: JSON, TOML and scripts here, the others beside it."""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Iterable, Iterator
from itertools import pairwise

from .positions import (
    DATE_SUFFIX,
    MODEL_PREFIX,
    QUOTED_ID,
    STRING,
    Hit,
    Position,
    ReadPlaces,
    bundled_ids,
    hit_kind,
    is_bundled,
    is_model_key,
    line_starts,
    marks_secret,
    names_model,
    nested_hit,
    pair_hits,
    past_script_blank,
    quoted_hit,
    split_lines,
)
from .python import SDK_SHAPES, parse_python, python_hits, python_names
from .yaml import yaml_hits, yaml_keys

# A file holding none of these words has no model position, so it is not parsed.
_CLUES = {"model"} | {
    str(
        shape["model_arg"] if isinstance(shape["model_arg"], str) else shape["callable"]
    ).casefold()
    for shape in SDK_SHAPES
}
_JS_SUFFIXES = {".js", ".mjs", ".cjs", ".ts", ".tsx"}
_YAML_SUFFIXES = {".yaml", ".yml"}
_BACKTICKED = re.compile(
    r"`(?P<value>[A-Za-z0-9][A-Za-z0-9._:/-]*)" + DATE_SUFFIX + "`"
)
_YAML_MODEL = re.compile(
    r"\bmodel(?:_id)?\s*:\s*(?P<value>[A-Za-z0-9][A-Za-z0-9._:/-]*)"
)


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
        kind = hit_kind(hit, bundled)
        # A value counted without its name is one the family rule may report.
        unnamed = hit.nested or (kind != "reference" and marks_secret(hit.key))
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


def _family_strings(text: str, suffix: str) -> Iterator[tuple[int, int, str]]:
    """Strings with a known family prefix, wherever they are on a line."""
    for offset, line in split_lines(text):
        matches = list(QUOTED_ID.finditer(line)) if "'" in line or '"' in line else []
        if suffix in _JS_SUFFIXES:
            matches.extend(_BACKTICKED.finditer(line))
        if suffix in _YAML_SUFFIXES and "model" in line:
            matches.extend(_YAML_MODEL.finditer(line.split("#", 1)[0]))
        for match in matches:
            value = match.group("value")
            if MODEL_PREFIX.match(value):
                start, end = match.span("value")
                yield offset + start, offset + end, value


def _position_hits(text: str, suffix: str) -> Iterable[Hit]:
    folded = text.casefold()
    if not any(clue in folded for clue in _CLUES):
        return []
    if suffix == ".py":
        hits = python_hits(text)
        return _script_hits(text, python=True) if hits is None else hits
    if suffix in _JS_SUFFIXES:
        return _script_hits(text)
    if suffix in _YAML_SUFFIXES:
        return yaml_hits(text)
    if suffix in _TOKEN_FORMATS:
        hits = list(_token_hits(text, suffix))
        return [*hits, *_toml_table_hits(text)] if suffix == ".toml" else hits
    return []


# JSON and TOML: one token reader, for the models and for the keys.

# An unclosed string runs to the end of its line, or of the file for a block,
# so that it is read once.
_JSON_TOKEN = re.compile(
    r'(?P<string>"[^"\\\n]*(?:\\.[^"\\\n]*)*")|(?P<unclosed>"[^"\\\n]*(?:\\.[^"\\\n]*)*)'
    r"|(?P<comment>//[^\n]*|/\*(?s:.*?)(?:\*/|\Z))"
    r"|(?P<punct>[\[\]{}:,])|(?P<bare>[^\s\[\]{}:,\"/]+)"
)
_TOML_TOKEN = re.compile(
    # A block may end in one or two quotes of its own, before the closing three.
    r'(?P<block>"""[^"\\]*(?:(?:\\(?s:.)|"(?!""))[^"\\]*)*(?:"{3,5}|\\?\Z)'
    r"|'''(?s:.*?)(?:'{3,5}|\Z))"
    r"|(?P<string>\"[^\"\\\n]*(?:\\.[^\"\\\n]*)*\"|'[^'\n]*')"
    r"|(?P<unclosed>\"[^\"\\\n]*(?:\\.[^\"\\\n]*)*|'[^'\n]*)"
    r"|(?P<comment>#[^\n]*)"
    r"|(?P<punct>[\[\]{}=,])|(?P<bare>[^\s\[\]{}=,\"'#]+)"
)
# Each format's tokens and the sign between a key and its value.
_TOKEN_FORMATS = {".json": (_JSON_TOKEN, ":"), ".toml": (_TOML_TOKEN, "=")}


def _tokens(text: str, suffix: str) -> Iterator[re.Match[str]]:
    """The tokens of JSON or TOML, comments left out."""
    pattern = _TOKEN_FORMATS[suffix][0]
    return (m for m in pattern.finditer(text) if m.lastgroup != "comment")


def _token_hits(text: str, suffix: str) -> Iterator[Hit]:
    """The values at model keys: the key is the token before the separator.

    The tokens are read once and not kept, so a large file costs little memory.
    """
    separator = _TOKEN_FORMATS[suffix][1]
    # For each open bracket, the model key whose list or mapping it opens.
    opened: list[tuple[str, str | None]] = []
    name = previous = None
    for token in _tokens(text, suffix):
        value = token.group()
        entry = key = None  # `entry` is what this value is assigned to
        if name and previous and previous.group() == separator:
            entry = name.group().strip("\"'")
            if name.lastgroup in ("string", "bare") and is_model_key(entry):
                key = entry
        if token.lastgroup == "string":
            bracket, above = opened[-1] if opened else ("", None)
            if above is not None and bracket == "[":
                yield quoted_hit(token.start(), value, above)
            elif above is not None and entry is not None:  # an entry of a mapping
                yield nested_hit(quoted_hit(token.start(), value, entry))
            if key is not None:
                yield quoted_hit(token.start(), value, key)
        elif value in ("[", "{"):
            read = key is not None and (value == "[" or names_model(key))
            opened.append((value, key if read else None))
        elif value in ("]", "}") and opened:
            opened.pop()
        name, previous = previous, token


_TOML_HEADER = re.compile(r"\[+([\w.\-\"' ]+)\]+[ \t]*(?:#.*)?")
_TOML_ENTRY = re.compile(
    r"[ \t]*(?P<key>[\w.\-\"']+)[ \t]*=[ \t]*"
    r"(?P<value>\"(?:[^\"\\]|\\.)*\"|'[^']*')"
)


def _toml_table_hits(text: str) -> Iterator[Hit]:
    """The strings of a table named for models, such as `[models]`."""
    listed = False
    for offset, line in split_lines(text):
        if header := _TOML_HEADER.fullmatch(line):
            listed = names_model(header[1].split(".")[-1].strip(" \"'"))
        elif listed and (entry := _TOML_ENTRY.match(line)):
            key = entry["key"].strip("\"'")
            start = offset + entry.start("value")
            yield nested_hit(quoted_hit(start, entry["value"], key))


# JavaScript and TypeScript, and Python that does not parse.

_SCRIPT_STRING = STRING + r"|`(?:[^`\\]|\\.)*`"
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
# What may follow a string that is a whole item of a list.
_AFTER_ITEM = re.compile(r"[,\]]|(?:as|satisfies)\b")
# What changes where an item ends; a bracket in a string or a comment does not.
# A string ends with its line, and an escape opens none, so each is tried once.
_PART = (
    r"\\.|\"(?:[^\"\\\r\n]|\\.)*\"|'(?:[^'\\\r\n]|\\.)*'|`(?:[^`\\]|\\.)*`"
    r"|(?P<punct>[()\[\]{},;])|"
)
_SCRIPT_PART = re.compile(_PART + r"(?P<block>/\*)|//[^\r\n]*")
# The same for Python, whose comments start with `#`.
_PYTHON_PART = re.compile(_PART + r"#[^\r\n]*")
_PYTHON_COMMENT = re.compile(r"#[^\r\n]*")
_BRACKETS = {"(": ")", "[": "]", "{": "}"}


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


def _script_hits(text: str, python: bool = False) -> Iterator[Hit]:
    read = ReadPlaces()
    for offset, line in split_lines(text):
        for match in _SCRIPT_KEY.finditer(_script_code(line)):
            key = match["key"].strip("\"'")
            if is_model_key(key):
                # The value may follow a comment, or be on a later line.
                value = past_script_blank(text, offset + match.end())
                yield from _script_value(text, value, key, read, python)


def _env_default(text: str, position: int, read: ReadPlaces) -> re.Match[str] | None:
    """The string after `||` or `??`, past line breaks and comments."""
    operator = _SCRIPT_OR.match(text, past_script_blank(text, position))
    if not operator:
        return None
    value = past_script_blank(text, operator.end())
    if value not in read.defaults:  # a long string is matched once
        read.defaults[value] = re.compile(_SCRIPT_STRING).match(text, value)
    return read.defaults[value]


def _past_item_blank(text: str, position: int, python: bool) -> int:
    """The first offset from `position` in a list that is no space and no comment."""
    position = past_script_blank(text, position)
    while python and (comment := _PYTHON_COMMENT.match(text, position)):
        position = past_script_blank(text, comment.end())
    return position


def _next_part(
    text: str, position: int, part: re.Pattern[str]
) -> tuple[re.Match[str], int] | None:
    """The next punctuation or other part, and where to read on after it."""
    while found := part.search(text, position):
        if found.lastgroup != "block":
            return found, found.end()
        # A `/*` that never closes is no comment.
        position = max(past_script_blank(text, found.start()), found.end())
    return None


def _past_bracket(
    text: str, opener: int, part: re.Pattern[str], closed: dict[int, int | None]
) -> int | None:
    """The offset after the bracket that closes the one at `opener`, if any does.

    `closed` keeps the answer for every bracket passed, so each is read once.
    """
    opened = [] if opener in closed else [opener]
    position = opener + 1
    while opened and (step := _next_part(text, position, part)):
        found, position = step
        value = found["punct"]
        if value in _BRACKETS:
            if found.start() not in closed:
                opened.append(found.start())
                continue
            end = closed[found.start()]
            if end is None:
                break
            position = end
        elif value in _BRACKETS.values():
            if value != _BRACKETS[text[opened[-1]]]:
                break
            closed[opened.pop()] = position
    closed.update(dict.fromkeys(opened))
    return closed[opener]


def _item_end(
    text: str, position: int, python: bool, closed: dict[int, int | None]
) -> int | None:
    """Where the `,` or `]` is that ends the list item at `position`, if one does."""
    part = _PYTHON_PART if python else _SCRIPT_PART
    while step := _next_part(text, position, part):
        found, position = step
        value = found["punct"]
        if value in (",", "]"):
            return found.start()
        if value in _BRACKETS:
            end = _past_bracket(text, found.start(), part, closed)
            if end is None:
                return None
            position = end
        elif value:
            return None
    return None


def _script_list(
    text: str, opener: int, key: str, read: ReadPlaces, python: bool
) -> Iterator[Hit]:
    """The items of the list at `opener` that are a string."""
    position = _past_item_blank(text, opener + 1, python)
    while not read.again(position, key):
        item = _SCRIPT_ITEM.match(text, position)
        after = _past_item_blank(text, item.end(), python) if item else position
        if item and item["string"] and _AFTER_ITEM.match(text, after):
            yield quoted_hit(position, item["string"], key)
        end = _item_end(text, after, python, read.closed)
        if end is None or text[end] == "]":
            return
        position = _past_item_blank(text, end + 1, python)


def _script_value(
    text: str, offset: int, key: str, read: ReadPlaces, python: bool
) -> Iterator[Hit]:
    if text.startswith(('"', "'", "`"), offset):
        quoted = re.compile(_SCRIPT_STRING)
        if not read.again(offset, key) and (found := quoted.match(text, offset)):
            yield quoted_hit(offset, found[0], key)
        return
    env = _SCRIPT_ENV.match(text, offset)
    if env:
        name = _SCRIPT_ENV_NAME.search(env[0])
        secret = name is not None and marks_secret(name[1])
        default = _env_default(text, env.end(), read)
        # `|| ""` is no default. Beside a secret, only a bundled ID is read.
        if (
            default
            and len(default[0]) > 2
            and (not secret or is_bundled(default[0][1:-1]))
        ):
            if not read.again(default.start(), key):
                yield quoted_hit(default.start(), default[0], key)
        else:
            end = default.end() if default else env.end()
            # Not the text up to `end`: comments can make that the whole file.
            yield Hit(offset, end, env[0], key, runtime=True)
        return
    if text.startswith("{", offset) and names_model(key):
        yield from pair_hits(text, offset, yaml=False, read=read)
    elif text.startswith("[", offset):
        yield from _script_list(text, offset, key, read, python)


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
    r"(?P<string>\"(?:[^\"\\\r\n]|\\.)*\"|'(?:[^'\\\r\n]|\\.)*'"
    rf"|`{_TEMPLATE_CHUNK}`)"
    rf"|(?P<template>`{_TEMPLATE_CHUNK}\$\{{)"
    r"|(?P<comment>//[^\r\n]*|/\*(?s:.*?)(?:\*/|\Z))"
    # A backslash outside a string escapes, so a quote after it opens nothing.
    r"|(?P<word>[\w$]+)"
    r"|(?P<punct>\\.|===|!==|==|!=|=>|\?\.|\|\||&&|\?\?|\+\+|--|\S)"
)
# The rest of a template literal, from the `}` that closes a substitution.
_TEMPLATE_REST = re.compile(rf"(?P<template>\}}{_TEMPLATE_CHUNK}(?:`|\$\{{))")
# A longer regex literal is not read as one, so that each `/` costs a bounded time.
_REGEX_LIMIT = 1000
_REGEX_LITERAL = re.compile(
    r"(?P<regex>/(?:[^/\\\[\r\n]|\\.|\[(?:[^\]\\\r\n]|\\.)*\])+/[a-z]*)"
)
# How far back or ahead TypeScript type arguments and casts are followed.
_TYPE_TOKENS = 50
# How many dotted parts of a TOML key are followed to its `=`.
_KEY_PARTS = 32
_EXPRESSION = re.compile(r"\$\{\{(?s:.*?)(?:\}\}|\Z)")
# How much space may stand between `==` or `!=` and the string compared.
_COMPARED_SPACE = 80
_COMPARED_BEFORE = re.compile(r"(?:==|!=)\s*['\"]$")
_COMPARED_AFTER = re.compile(r"['\"]\s*(?:==|!=)")


def naming_spans(
    text: str, suffix: str, spans: Iterable[tuple[int, int]]
) -> set[tuple[int, int]]:
    """The spans where an ID is a key, a comparison or a lookup, not a model used.

    Python is read by its syntax tree, and by the JavaScript rules when it does
    not parse.
    """
    suffix = suffix.casefold()
    if suffix == ".py" and (tree := parse_python(text)) is not None:
        return _within(spans, python_names(text, tree))
    if suffix == ".py" or suffix in _JS_SUFFIXES:
        return _within(spans, _script_names(text))
    if suffix in _YAML_SUFFIXES:
        named = yaml_keys(text, spans)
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


def _ends_line(text: str, start: int, end: int) -> bool:
    """Whether a line of a script ends between two offsets."""
    return text.find("\n", start, end) >= 0 or text.find("\r", start, end) >= 0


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
            previous is not None and not _ends_line(text, previous.end(), token.start())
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
        return not closes_tag and _ends_line(text, previous.end(), slash)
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
        return _ends_line(
            self.text, self.tokens[index - 1].end(), self.tokens[index].start()
        )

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
        start, end = index, self.after_cast(index)
        while self.at(end) == ")" and self.is_grouping(start - 1):
            start, end = start - 1, self.after_cast(end)
        before, after = self.at(start - 1), self.at(end)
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
    for token, after in pairwise(_tokens(text, ".json")):
        if token.lastgroup in ("string", "unclosed") and after.group() == ":":
            yield token.span()


def _toml_keys(text: str) -> Iterator[tuple[int, int]]:
    """Strings that are part of a key or of a table header."""
    tokens = list(_tokens(text, ".toml"))
    depth, header, end = 0, False, 0
    for index, token in enumerate(tokens):
        if index == 0 or "\n" in text[end : token.start()]:
            header = depth == 0 and token.group() == "["
        end = token.end()
        if token.group() in ("[", "{"):
            depth += 1
        elif token.group() in ("]", "}"):
            depth -= 1
        elif token.lastgroup in ("string", "unclosed") and (
            header or _assigned(tokens, index)
        ):
            yield token.span()


def _assigned(tokens: list[re.Match[str]], index: int) -> bool:
    """Whether `=` follows the key part at `index` and its dotted parts."""
    index += 1
    for _ in range(_KEY_PARTS):
        if index >= len(tokens) or not tokens[index].group().startswith("."):
            break
        index += 2 if tokens[index].group().endswith(".") else 1
    return index < len(tokens) and tokens[index].group() == "="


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
